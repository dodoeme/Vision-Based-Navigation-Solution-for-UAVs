"""Observer on the Jetson: web dashboard for the camera and telemetry, and GUIDED commands after a pilot handover."""

import argparse
import json
import math
import signal
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from telemetry import Telemetry
from archive_camera import ArchiveCamera
from webrtc_preview import Preview


DEFAULT_CALIBRATION = Path.home() / ".local/share/jetson-observer/range-calibration.json"
# the run is recorded if this (empty) file exists, so recording can be switched without editing the service
RECORD_MARKER = Path.home() / ".config/jetson-observer/record"
DEFAULT_RUNS = Path.home() / "experiment-runs"

# POST address -> name of the setting it changes
SETTINGS = {
    "/settings/standoff": "standoff_m",
    "/settings/min-altitude": "min_alt_home_m",
    "/settings/no-video": "no_video",
}
BAD_NUMBER = b"Enter a positive, finite value in metres."
# what we get when a browser goes away in the middle of a request
DISCONNECTED = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)


def no_json_constants(name):
    # json.loads accepts NaN and Infinity, which are not real JSON and would break the log files
    raise ValueError(f"Invalid JSON number {name}")


def find_cpu_sensor():
    for zone in Path("/sys/class/thermal").glob("thermal_zone*"):
        try:
            if (zone / "type").read_text().strip() == "cpu-thermal":
                return zone / "temp"
        except OSError:
            continue
    return None


class ObserverServer(ThreadingHTTPServer):
    def __init__(self, address, camera, telemetry, observation, distance_deadzone_m):
        self.camera = camera
        self.telemetry = telemetry
        self.observation = observation
        self.distance_deadzone_m = distance_deadzone_m
        self.recorder = None
        self.recording_error = None
        # new id on every start, so a dashboard that is still open notices the restart
        self.session = uuid4().hex
        self.preview = Preview(self.select_preview_frame, lambda: self.recorder)
        self.closing = Event()
        self.cpu_sensor = find_cpu_sensor()
        self.page = Path(__file__).with_name("index.html").read_bytes()
        super().__init__(address, Handler)

    def select_preview_frame(self, click):
        """A click in the video. It arrives over the WebRTC data channel (see webrtc_preview.py)."""
        frame_id = click["frame_id"]
        reply = dict(id=click["id"], frame_id=frame_id, accepted=False)
        try:
            if click["session"] != self.session:
                raise ValueError("Observer session expired")
            if frame_id is None:
                raise ValueError("Displayed frame is unknown or expired")
            with self.observation.lock:
                self.apply_action(dict(action="select", revision=click["revision"], frame_id=frame_id,
                                       x=click["x"], y=click["y"], viewer=click["viewer"]))
                reply.update(accepted=True, selected_id=self.observation.selected,
                             revision=self.observation.revision)
        except ValueError as exc:
            reply["reason"] = str(exc)
        if self.recorder:
            args = {}
            for key in ("id", "frame_id", "rtp_timestamp", "revision", "x", "y"):
                args[key] = click[key]
            self.recorder.event("operator_action", action="select", transport="webrtc", viewer_id=click["viewer"],
                                args=args, accepted=reply["accepted"], reason=reply.get("reason"))
        return reply

    def apply_action(self, data):
        with self.observation.lock:
            if data.get("action") == "select":
                # with video the target is clicked, without video it is picked from the list
                from_list = "track_id" in data
                if self.preview.no_video and not from_list:
                    raise ValueError("Video clicks are disabled in no-video mode")
                if not self.preview.no_video and from_list:
                    raise ValueError("Enable no-video mode to select from the track list")
            self.observation.click(data)

    def server_close(self):
        self.closing.set()
        self.preview.close()
        super().server_close()

    def status(self):
        """Everything the dashboard shows, polled twice a second."""
        frame = self.camera.snapshot()
        age = None
        if frame.received_at is not None:
            age = max(0, time.monotonic() - frame.received_at)
        temperature = None
        if self.cpu_sensor:
            try:
                temperature = int(self.cpu_sensor.read_text()) / 1000
            except (OSError, ValueError):
                pass
        snapshot_time = time.monotonic()
        telemetry = self.telemetry.snapshot()
        capture = self.camera.capture_stats()

        recording = None
        if self.recorder:
            recording = self.recorder.status()
            recording["snapshot_ms"] = self.recorder.ms(snapshot_time)
            recording["capture"] = capture
            warnings = [recording.get("warning"), capture.get("archive_error"), telemetry.get("recording_error")]
            recording["warning"] = " | ".join(w for w in warnings if w) or None
        elif self.recording_error:
            recording = dict(active=False, warning=self.recording_error)

        camera_status = {
            "sequence": frame.sequence,
            "age_s": age,
            "error": frame.error,
            "fps": self.camera.fps,  # same as requested_hz, the older recordings have this field
            "requested_hz": self.camera.fps,
            "last_negotiated_hz": capture.get("fps"),
            "received_hz": capture.get("received_hz"),
        }
        observation_status = self.observation.status()
        guided_plan = {
            "min_alt_home_m": self.telemetry.handover.min_alt_home_m,
            "standoff_m": self.observation.standoff_m,
            "standoff_kind": "estimated",
            "distance_deadzone_m": self.distance_deadzone_m,
        }
        return {
            "session": self.session,
            "no_video": self.preview.no_video,
            "recording": recording,
            "camera": camera_status,
            "telemetry": telemetry,
            "cpu_temp_c": temperature,
            "server_time": snapshot_time,
            "phase": observation_status,  # called "phase" in the dashboard and in the recordings
            "guided_plan": guided_plan,
        }


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(10)  # the 4G link can hang for a few seconds

    def log_message(self, fmt, *args):
        pass  # no line in the journal for every request

    def reply(self, code, kind, body=b"", status_rx=None, cache="no-store"):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Session", self.server.session)
        recorder = self.server.recorder
        if recorder and status_rx is not None:
            # Jetson times of this request, the laptop recorder uses them to compare the two clocks
            self.send_header("X-Jetson-Request-Rx-Ms", str(recorder.ms(status_rx)))
            self.send_header("X-Jetson-Reply-Start-Ms", str(recorder.ms()))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def reply_logged(self, code, kind, body, log):
        """Reply to an operator request and write it to the recording with its result."""
        recorder = self.server.recorder
        if recorder:
            reason = None
            if code >= 300:
                reason = body.decode("utf-8", errors="replace")
            recorder.event("operator_action", **log, accepted=200 <= code < 300, http_status=code, reason=reason)
        self.reply(code, kind, body)

    def do_GET(self):
        received = time.monotonic()
        url = urlsplit(self.path)
        server = self.server
        try:
            if url.path == "/":
                self.reply(200, "text/html; charset=utf-8", server.page)
            elif url.path in ("/phase.js", "/recorder.js", "/preview.js"):
                script = Path(__file__).with_name(url.path[1:]).read_bytes()
                self.reply(200, "text/javascript; charset=utf-8", script)
            elif url.path == "/preview/ice":
                self.get_preview_ice()
            elif url.path.startswith("/cards/"):
                self.get_card(url.path)
            elif server.recorder and url.path == "/recording/header/" + server.recorder.header["run_id"]:
                # the header of a run never changes, so the browser may cache it
                body = json.dumps(server.recorder.header, separators=(",", ":")).encode()
                self.reply(200, "application/json", body, cache="private, max-age=31536000, immutable")
            elif url.path == "/status":
                viewer = parse_qs(url.query).get("viewer", [None])[0]
                server.observation.viewer(viewer)
                body = json.dumps(server.status(), separators=(",", ":")).encode()
                self.reply(200, "application/json", body, status_rx=received)
            else:
                self.reply(404, "text/plain", b"Not found")
        except DISCONNECTED:
            pass

    def get_preview_ice(self):
        preview = self.server.preview
        if preview.no_video:
            self.reply(409, "text/plain", b"No-video mode is enabled")
            return
        try:
            stun_url = preview.start_ice()
        except (OSError, ValueError, RuntimeError) as error:
            self.reply(503, "text/plain", str(error).encode())
            return
        self.reply(200, "application/json", json.dumps({"url": stun_url}).encode())

    def get_card(self, path):
        # /cards/<session>/<card id>
        parts = path.split("/")
        card = None
        if len(parts) == 4 and parts[2] == self.server.session and parts[3].isdigit() and len(parts[3]) <= 12:
            with self.server.observation.lock:
                card = self.server.observation.cards.get(int(parts[3]))
        if card:
            self.reply(200, "image/jpeg", card.frame.jpeg)
        else:
            self.reply(404, "text/plain", b"Unknown card")

    def do_POST(self):
        if self.path in ("/preview/offer", "/preview/close"):
            try:
                self.preview_request()
            except DISCONNECTED:
                pass
            return
        if self.path != "/phase/action" and self.path not in SETTINGS:
            self.reply(405, "text/plain", b"Method not allowed")
            return

        # Everything from here on is something the operator did, so it is logged with its result.
        log = dict(action=self.path, args={}, viewer_id=None)
        if self.headers.get_content_type() != "application/json":
            self.reply_logged(415, "text/plain", b"Expected application/json", log)
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 1024:
                raise ValueError("bad length")
            data = json.loads(self.rfile.read(length), parse_constant=no_json_constants)
            if not isinstance(data, dict):
                raise ValueError("not an object")
        except ValueError:
            self.reply_logged(400, "text/plain", BAD_NUMBER, log)
            return

        viewer_id = data.pop("viewer_id", None) or data.get("viewer") or self.headers.get("X-Viewer-Id")
        args = {key: value for key, value in data.items() if key not in ("session", "viewer")}
        log = dict(action=data.get("action", self.path), args=args, viewer_id=viewer_id)
        if data.get("session") != self.server.session:
            self.reply_logged(409, "text/plain", b"Observer session expired", log)
            return

        if self.path == "/phase/action":
            try:
                self.server.apply_action(data)
            except ValueError as error:
                # the action is not possible right now, the text is shown on the dashboard
                self.reply_logged(409, "text/plain", str(error).encode(), log)
                return
            self.reply_logged(200, "application/json", b"{}", log)
        else:
            self.change_setting(SETTINGS[self.path], data, log)

    def change_setting(self, field, data, log):
        if set(data) != {"session", field}:
            self.reply_logged(400, "text/plain", BAD_NUMBER, log)
            return
        value = data[field]
        # type() and not isinstance(), because True would pass as the number 1
        if field == "no_video":
            if type(value) is not bool:
                self.reply_logged(400, "text/plain", b"Expected a boolean setting on a video-capable observer", log)
                return
        elif type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            self.reply_logged(400, "text/plain", BAD_NUMBER, log)
            return

        observation = self.server.observation
        if field == "no_video":
            self.server.preview.set_no_video(value)
        elif field == "min_alt_home_m":
            observation.set_min_altitude(value)
        else:
            with observation.lock:
                observation.standoff_m = value
        if self.server.recorder:
            self.server.recorder.event("setting_changed", setting=field, value=value, reason="operator request")
        self.reply_logged(200, "application/json", json.dumps({field: value}).encode(), log)

    def preview_request(self):
        """WebRTC signalling: the browser posts its offer and gets our answer, or closes its video."""
        if self.headers.get_content_type() != "application/json":
            self.reply(415, "text/plain", b"Expected application/json")
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 65536:
                raise ValueError("Invalid signaling message length")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("Invalid signaling message")
            peer = data.get("id")
            if self.path == "/preview/close":
                self.server.preview.close_peer(peer)
                answer = {}
            else:
                if not isinstance(data.get("sdp"), str):
                    raise ValueError("Missing SDP offer")
                answer = {"sdp": self.server.preview.offer(peer, data["sdp"])}
        except ValueError as exc:
            self.reply(400, "text/plain", str(exc).encode())
            return
        except Exception as exc:
            self.reply(503, "text/plain", f"WebRTC preview unavailable: {exc}".encode())
            return
        self.reply(200, "application/json", json.dumps(answer).encode())


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    parser.add_argument("--host", default="127.0.0.1", help="Listen address")
    parser.add_argument("--port", type=int, default=8082, help="HTTP port")
    parser.add_argument("--sensor-id", type=int, default=0, help="CSI sensor index")
    parser.add_argument("--width", type=int, default=960, help="Frame width in pixels (even)")
    parser.add_argument("--quality", type=int, default=60, help="JPEG quality of the recording (1-100)")
    parser.add_argument("--telemetry", required=True, help="Serial device of the Pixhawk, e.g. /dev/ttyUSB0")
    parser.add_argument("--baud", type=int, default=57600, help="Serial baud rate")
    parser.add_argument("--system-id", type=int, default=1, help="MAVLink system ID of the aircraft")
    parser.add_argument("--calibration", type=Path, default=DEFAULT_CALIBRATION,
                        help="JSON file with the distance calibration (read at start, written after a calibration)")
    parser.add_argument("--calibration-frames", type=int, default=30,
                        help="Number of frames used for one calibration")
    parser.add_argument("--record-root", type=Path, help="Record this run into a new folder below this directory")
    parser.add_argument("--run-kind", choices=("unknown", "bench", "flight", "replay", "simulation"), default="unknown",
                        help="Stored in the recording header")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Port must be 1-65535")
    if args.calibration_frames < 1:
        parser.error("Calibration requires at least one frame")
    if args.record_root is None and RECORD_MARKER.is_file():
        args.record_root = DEFAULT_RUNS
    try:
        telemetry = Telemetry(args.telemetry, baud=args.baud, system_id=args.system_id)
        camera = ArchiveCamera(args.sensor_id, args.width, args.quality, telemetry.heading_at)
    except ValueError as error:
        parser.error(str(error))

    # imported here because they are slow (and --help should not need them)
    from guidance import guidance
    from guided import GuidedObservation
    from perception import process_camera
    from ranges import RangeCalibration

    calibration = None
    try:
        calibration = RangeCalibration.read(args.calibration)
    except FileNotFoundError:
        pass  # not calibrated yet, the file is created by the first calibration
    except (OSError, ValueError) as exc:
        print(f"Distance unavailable: {exc}", flush=True)

    observation = GuidedObservation(telemetry, calibration, args.calibration, args.calibration_frames)
    guidance.bind(telemetry)
    deadzone = guidance.control.dist_deadzone
    with ObserverServer((args.host, args.port), camera, telemetry, observation, deadzone) as server:
        if args.record_root:
            from experiment import startup_header
            from perception import ENGINE, TRACKER
            from recording import Recorder
            try:
                header = startup_header(args, camera, observation, deadzone, ENGINE, TRACKER)
                server.recorder = Recorder(args.record_root, header)
                camera.recorder = observation.recorder = telemetry.recorder = server.recorder
                observation.record_state("run started")
            except (OSError, ValueError) as exc:
                server.recording_error = f"Recorder startup failed: {exc}"
                print(server.recording_error, file=sys.stderr, flush=True)

        # systemd stops us with SIGTERM. Handle it like Ctrl+C so the finally below runs.
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        worker = None
        try:
            camera.start()
            telemetry.start()
            Thread(target=observation.run, args=(server.closing,), daemon=True).start()
            worker = Thread(target=process_camera, args=(camera, observation, server.closing, server.preview.publish),
                            daemon=True)
            worker.start()
            print(f"Observer listening on http://{args.host}:{args.port}/", flush=True)
            server.serve_forever(poll_interval=0.25)
        except KeyboardInterrupt:
            pass
        finally:
            server.closing.set()
            camera.stop()
            telemetry.stop()
            if worker:
                worker.join(timeout=8)
            if server.recorder:
                server.recorder.close("observer stopped")


if __name__ == "__main__":
    main()

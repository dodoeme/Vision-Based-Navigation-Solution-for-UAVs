"""Experiment recording on the Jetson: camera.mjpg, events.jsonl and telemetry.csv.

The camera, telemetry and detector threads only put things in a queue here.
One writer thread does the JPEG encoding and all the disk writes, so a slow SD card
cannot block them. If the queue is full the row/image is dropped and counted.
"""

from collections import deque
import csv
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import threading
import time
import uuid


TELEMETRY_COLUMNS = ("jetson_rx_ms", "system_id", "component_id", "packet_seq", "message_type", "payload_json")
MAX_QUEUED_IMAGES = 16
MAX_QUEUED_ROWS = 2048


def json_value(value):
    """MAVLink payloads can contain bytes, NaN and inf, which plain JSON cannot store."""
    if isinstance(value, float) and not math.isfinite(value):
        if math.isnan(value):
            return "NaN"
        return "Infinity" if value > 0 else "-Infinity"
    if isinstance(value, (bytes, bytearray)):
        return list(value)
    if isinstance(value, dict):
        return {key: json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_value(item) for item in value]
    return value


def json_line(row):
    return json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"


def encode_clean_jpeg(pixels, width, height, quality):
    import cv2
    import numpy as np

    bgr = np.frombuffer(pixels, dtype=np.uint8).reshape(height, width, 3)
    try:
        ok, encoded = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, quality])
    except cv2.error as error:
        raise ValueError(f"Clean JPEG conversion failed: {error}") from error
    if not ok:
        raise ValueError("Clean JPEG encoder returned no image")
    return encoded.tobytes()


class Recorder:
    def __init__(self, root, header):
        self._start = time.monotonic()  # t_ms in every row is relative to this
        utc = datetime.now(timezone.utc)
        run_id = utc.strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:12]
        self.header = {"format_version": 1, "run_kind": "unknown"}
        for name, value in header.items():
            if value is not None:
                self.header[name] = value
        self.header["run_id"] = run_id
        self.header["start_monotonic_ms"] = self._start * 1000
        self.header["start_utc"] = utc.isoformat(timespec="milliseconds").replace("+00:00", "Z")

        self.directory = Path(root) / run_id / "jetson"
        self.directory.parent.mkdir(parents=True, exist_ok=False)
        self.directory.mkdir()

        self._changed = threading.Condition()
        self._work = deque()   # (kind, data), kind is "event", "telemetry" or "image"
        self._notices = []     # warnings from the recorder itself, written before the queue
        self._warnings = {}    # first warning per source, shown on the dashboard
        self._failed = set()   # kinds whose file had a write error, we stop writing those
        self._image_depth = 0  # images in the queue right now
        self._image_peak = 0
        self._images_saved = 0
        self._image_drops = 0
        self._log_drops = 0
        self._stop_reason = None

        self._video = self._events = self._telemetry_file = None
        try:
            # "x" so an existing run is never overwritten. The video file is unbuffered so the
            # JPEG is really written before its image_saved row.
            self._video = (self.directory / "camera.mjpg").open("xb", buffering=0)
            self._events = (self.directory / "events.jsonl").open("x", encoding="utf-8", newline="\n", buffering=1)
            self._events.write(json_line({"event": "run_started", "t_ms": 0.0, "header": self.header}))
            self._telemetry_file = (self.directory / "telemetry.csv").open(
                "x", encoding="utf-8", newline="", buffering=1)
            self._csv = csv.writer(self._telemetry_file)
            self._csv.writerow(TELEMETRY_COLUMNS)
            self._thread = threading.Thread(target=self._run, name="experiment-writer", daemon=True)
            self._thread.start()
        except BaseException:
            self._close_files()
            raise

    def _close_files(self):
        for file in (self._telemetry_file, self._events, self._video):
            if file is not None:
                try:
                    file.close()
                except OSError:
                    pass  # e.g. disk full, still close the others

    def ms(self, monotonic_s=None):
        """Milliseconds since the start of the run, for now or for a given time.monotonic() value."""
        if monotonic_s is None:
            monotonic_s = time.monotonic()
        return (monotonic_s - self._start) * 1000

    # ---- called from the other threads ----

    def event(self, name, at=None, **fields):
        fields["event"] = name
        fields["t_ms"] = self.ms(at)
        return self._offer("event", fields)

    def raw_image(self, frame_id, pixels, width, height, quality):
        """Queue one raw BGR frame, it is encoded to JPEG later on the writer thread."""
        return self._offer("image", (frame_id, pixels, (width, height, quality)))

    def telemetry(self, now, sysid, compid, seq, kind, payload):
        return self._offer("telemetry", (self.ms(now), sysid, compid, seq, kind, payload))

    def status(self):
        with self._changed:
            return dict(active=self._stop_reason is None, run_id=self.header["run_id"],
                        warning=" | ".join(self._warnings.values()) or None, images_saved=self._images_saved,
                        image_drops=self._image_drops, log_drops=self._log_drops,
                        image_queue_depth=self._image_depth, image_queue_peak=self._image_peak)

    def close(self, reason="shutdown"):
        with self._changed:
            if self._stop_reason is None:
                self._stop_reason = str(reason)
                self._changed.notify()
        self._thread.join()

    def _offer(self, kind, data):
        """Put one item in the queue. Returns False if it was dropped."""
        with self._changed:
            if self._stop_reason is not None:
                return False
            if kind == "image":
                # image_saved rows go to events.jsonl, so without that file images are useless too
                if "image" in self._failed or "event" in self._failed:
                    self._image_drops += 1
                    return False
                if self._image_depth >= MAX_QUEUED_IMAGES:
                    self._image_drops += 1
                    self._warn("image_queue", "Recorder image queue full", data[0])
                    return False
                self._image_depth += 1
                self._image_peak = max(self._image_peak, self._image_depth)
            else:
                if kind in self._failed:
                    self._log_drops += 1
                    return False
                queued_rows = len(self._work) - self._image_depth
                if queued_rows >= MAX_QUEUED_ROWS:
                    self._log_drops += 1
                    self._warn("log_queue", "Recorder event/telemetry queue full")
                    return False
            self._work.append((kind, data))
            self._changed.notify()
            return True

    def _warn(self, source, reason, frame_id=None):
        # call with self._changed held. Only the first warning of each source is kept.
        if source in self._warnings:
            return
        self._warnings[source] = reason
        notice = dict(event="diagnostic", t_ms=self.ms(), source=source, severity="warning", reason=reason)
        if frame_id is not None:
            notice["frame_id"] = frame_id
        self._notices.append(notice)
        self._changed.notify()

    # ---- writer thread ----

    def _run(self):
        try:
            while True:
                with self._changed:
                    self._changed.wait_for(lambda: self._notices or self._work or self._stop_reason is not None)
                    if self._notices:
                        kind, data = "event", self._notices.pop(0)
                    elif self._work:
                        kind, data = self._work.popleft()
                        if kind == "image":
                            self._image_depth -= 1
                    else:
                        break  # stopped and everything is written
                self._write(kind, data)
            self._write("event", dict(event="recording_stopped", t_ms=self.ms(), reason=self._stop_reason,
                                      image_drops=self._image_drops, log_drops=self._log_drops))
        finally:
            self._close_files()

    def _count_drop(self, kind):
        if kind == "image":
            self._image_drops += 1
        else:
            self._log_drops += 1

    def _write(self, kind, data):
        failed_file = kind
        frame_id = data[0] if kind == "image" else None
        try:
            if kind in self._failed or (kind == "image" and "event" in self._failed):
                with self._changed:
                    self._count_drop(kind)
                return
            if kind == "event":
                self._events.write(json_line(data))
            elif kind == "telemetry":
                received_ms, system_id, component_id, sequence, message_type, payload = data
                payload_json = json.dumps(json_value(payload), allow_nan=False, ensure_ascii=False,
                                          separators=(",", ":"))
                self._csv.writerow((received_ms, system_id, component_id, sequence, message_type, payload_json))
            else:
                _, pixels, (width, height, quality) = data
                jpeg = encode_clean_jpeg(pixels, width, height, quality)
                if not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9"):
                    raise ValueError("incomplete JPEG")
                offset = self._video.tell()
                if self._video.write(jpeg) != len(jpeg):
                    raise OSError("short write to camera.mjpg")
                # from here on a failure is a problem with events.jsonl, not with the video file
                failed_file = "event"
                self._events.write(json_line(dict(event="image_saved", t_ms=self.ms(), frame_id=frame_id,
                                                  offset=offset, bytes=len(jpeg))))
                with self._changed:
                    self._images_saved += 1
        except Exception as error:
            with self._changed:
                if isinstance(error, (OSError, ImportError)):
                    self._failed.add(failed_file)  # disk problem, don't try this file again
                self._count_drop(kind)
                self._warn(failed_file, f"Recorder {failed_file} write failed: {error}", frame_id)

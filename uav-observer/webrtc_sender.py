"""WebRTC sender for one browser: encodes the annotated frames to H.264 and sends them with webrtcbin.

Started by webrtc_preview.py with the system python, because GStreamer's python bindings (gi)
are only installed there. The SDP offer and then the raw BGR frames come in on stdin, the SDP
answer goes out on stdout. Clicks and send statistics go over the socket given as argv[1].
"""

from collections import deque
import json
import os
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time

import gi
import numpy as np

for package in ("Gst", "GstSdp", "GstWebRTC"):
    gi.require_version(package, "1.0")
from gi.repository import GLib, Gst, GstSdp, GstWebRTC

try:
    gi.require_version("Nice", "0.1")
    from gi.repository import Nice  # needed for the socket priority below, optional
except (ValueError, ImportError):
    pass


CLICK_KEYS = {"action", "id", "session", "viewer", "revision", "rtp_timestamp", "x", "y"}


def valid_click(click, last_request):
    """Check a click message from the browser: exactly the expected keys with sane values."""
    request_id = click.get("id")
    # ids have to go up, 2**53 - 1 is the biggest integer JavaScript can count to exactly
    if type(request_id) is not int or not last_request < request_id <= 2**53 - 1:
        return False
    if set(click) != CLICK_KEYS:
        return False
    if click["action"] != "select" or type(click["revision"]) is not int:
        return False
    stamp = click["rtp_timestamp"]
    if type(stamp) is not int or not 0 <= stamp < 2**32:
        return False
    for key in ("viewer", "session"):
        if not isinstance(click[key], str) or not 0 < len(click[key]) <= 64:
            return False
    for key in ("x", "y"):
        if type(click[key]) not in (int, float) or not 0 <= click[key] <= 1:
            return False
    return True


class Peer:
    """The connection to one browser: encoder pipeline, data channel and the main loop."""

    def __init__(self, control):
        self.control = control
        self.control.setblocking(False)
        self.channel = None
        self.last_request = 0
        self.pending_request = None
        self.input_frames = deque(maxlen=32)
        self.sent_frames = deque(maxlen=128)
        # the frame whose RTP packets are going out right now (frame id, packet count, bytes)
        self.packetizing = None
        self.reports = deque(maxlen=512)
        self.frame_lock = threading.Lock()
        self.latest = None
        self.stop = threading.Event()
        self.pipeline = None
        self.last_image = None
        self.last_size = None
        self.last_report = None
        self.last_feedback_at = None
        self.last_push_at = 0
        self.recent_rtts = deque()
        self.priority_checked = False
        self.maximum = 1000  # kbit/s
        self.rate = 500  # kbit/s at the start, adapt() changes it

    def read_offer(self, text):
        result, sdp = GstSdp.SDPMessage.new_from_text(text)
        if result != GstSdp.SDPResult.OK or sdp.medias_len() not in (1, 2):
            raise ValueError("Expected a receive-only video track with optional selection channel")
        sections = [sdp.get_media(i) for i in range(sdp.medias_len())]
        videos = [section for section in sections if section.get_media() == "video"]
        if len(videos) != 1 or any(section.get_media() != "video" and not (
                section.get_media() == "application" and section.get_proto() == "UDP/DTLS/SCTP"
                and section.get_format(0) == "webrtc-datachannel") for section in sections):
            raise ValueError("Unexpected WebRTC media section")
        media = videos[0]
        attrs = [media.get_attribute(i).key for i in range(media.attributes_len())]
        if media.get_media() != "video" or "recvonly" not in attrs:
            raise ValueError("Expected one receive-only video track")
        for i in range(media.formats_len()):
            value = media.get_format(i)
            if not value.isdecimal():
                continue
            pt = int(value)
            caps = media.get_caps_from_media(pt)
            if not caps or caps.is_empty():
                continue
            fields = caps.get_structure(0)
            profile = fields.get_string("profile-level-id") or "42e01f"
            if (fields.get_string("encoding-name") == "H264" and profile.lower().startswith("42")
                    and fields.get_string("packetization-mode") == "1"):
                return GstWebRTC.WebRTCSessionDescription.new(GstWebRTC.WebRTCSDPType.OFFER, sdp), pt
        raise ValueError("Browser did not offer baseline H.264 with packetization mode 1")

    def make_pipeline(self, pt):
        address = subprocess.check_output(["tailscale", "ip", "-4"], text=True, timeout=3).strip()
        ssrc = secrets.randbits(32)
        self.pipeline = Gst.parse_launch(
            "webrtcbin name=rtc bundle-policy=max-bundle "
            "appsrc name=frames is-live=true format=time block=false "
            "max-buffers=1 leaky-type=downstream ! videoconvert ! video/x-raw,format=I420 ! "
            f"x264enc name=encoder speed-preset=ultrafast tune=zerolatency bitrate={self.rate} "
            "vbv-buf-capacity=200 bframes=0 key-int-max=20 threads=2 ! "
            "video/x-h264,profile=constrained-baseline ! "
            f"rtph264pay config-interval=-1 aggregate-mode=zero-latency mtu=1100 pt={pt} ssrc={ssrc} ! "
            f"application/x-rtp,media=video,encoding-name=H264,clock-rate=90000,payload={pt},ssrc=(uint){ssrc} ! rtc."
        )
        self.rtc = self.pipeline.get_by_name("rtc")
        self.rtc.connect("on-data-channel", self.on_channel)
        self.appsrc = self.pipeline.get_by_name("frames")
        self.appsrc.set_property("caps", Gst.Caps.from_string(
            "video/x-raw,format=BGRx,width=638,height=480,framerate=10/1"))
        self.encoder = self.pipeline.get_by_name("encoder")
        # Keep references to these objects in self, otherwise python frees the wrappers too early
        # (GStreamer 1.20 on JetPack 6).
        self.ice = self.rtc.get_property("ice-agent")
        # Workaround: with this GStreamer version python takes over webrtcbin's own reference
        # of the ICE agent. Add one back, otherwise it gets released twice at the end.
        if self.ice.__grefcount__ == 1:
            self.ice._ref()
        self.ice.set_property("ice-tcp", False)
        if not self.ice.emit("add-local-ip-address", address):
            raise RuntimeError("Could not bind preview to its Tailscale address")
        self.pad = self.rtc.get_static_pad("sink_0")
        self.pad.add_probe(Gst.PadProbeType.BUFFER | Gst.PadProbeType.BUFFER_LIST, self.on_rtp)
        self.transceiver = self.pad.get_property("transceiver")
        self.transceiver.set_property("direction", GstWebRTC.WebRTCRTPTransceiverDirection.SENDONLY)
        self.sender = self.transceiver.get_property("sender")
        self.sender.set_priority(GstWebRTC.WebRTCPriorityType.VERY_LOW)
        if self.pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise RuntimeError("Could not start preview encoder or ICE transport")

    def on_rtp(self, pad, info):
        # Pad probe on the RTP packets. The running time of a packet tells which camera frame
        # it belongs to (the pts itself can be shifted by x264), the RTP timestamp is read
        # from bytes 4..7 of the header.
        event = pad.get_sticky_event(Gst.EventType.SEGMENT, 0)
        if event is None:
            return Gst.PadProbeReturn.OK
        if info.type & Gst.PadProbeType.BUFFER_LIST:
            buffers = info.get_buffer_list()
            packets = (buffers.get(i) for i in range(buffers.length()))
        else:
            packets = (info.get_buffer(),)
        segment = event.parse_segment()
        for packet in packets:
            if packet.pts == Gst.CLOCK_TIME_NONE or packet.get_size() < 12:
                continue
            pts = segment.to_running_time(Gst.Format.TIME, packet.pts)
            timestamp = int.from_bytes(packet.extract_dup(4, 4), "big")
            now, size = time.monotonic(), packet.get_size()
            with self.frame_lock:
                current = self.packetizing
                if current is not None and current["rtp_timestamp"] == timestamp:
                    current.update(packets=current["packets"] + 1, bytes=current["bytes"] + size, last_at=now)
                    continue
                if current is not None:
                    self.reports.append(current)
                frame_id = None
                for stamp, frame in reversed(self.input_frames):
                    if stamp == pts:
                        frame_id = frame
                        break
                self.packetizing = dict(kind="packetized", rtp_timestamp=timestamp, frame_id=frame_id,
                                        first_at=now, last_at=now, packets=1, bytes=size)
                if frame_id is not None:
                    self.sent_frames.append((timestamp, frame_id, now))
        return Gst.PadProbeReturn.OK

    def send_reports(self, final=False):
        """Send the collected reports to the observer (for the recording). Never blocks."""
        with self.frame_lock:
            if final and self.packetizing is not None:
                self.reports.append(self.packetizing)
                self.packetizing = None
        while True:
            with self.frame_lock:
                if not self.reports:
                    return
                report = self.reports.popleft()
            try:
                self.control.send(json.dumps(report, allow_nan=False).encode())
            except BlockingIOError:
                with self.frame_lock:
                    self.reports.appendleft(report)
                return
            except OSError:
                return

    def on_channel(self, rtc, channel):
        if channel.get_property("label") != "selection" or self.channel is not None:
            channel.emit("close")
            return
        self.channel = channel
        channel.connect("on-message-string", self.on_click)

    def on_click(self, channel, message):
        ident = None
        try:
            if not isinstance(message, str) or len(message) > 1024:
                raise ValueError("Invalid selection message")
            click = json.loads(message)
            if not isinstance(click, dict):
                raise ValueError("Invalid selection message")
            ident = click.get("id")
            if not valid_click(click, self.last_request):
                raise ValueError("Invalid selection request")
            if self.pending_request is not None:
                raise ValueError("A selection is pending")
            self.last_request = ident
            # which camera frame was sent with this RTP timestamp (not older than 10 s)
            with self.frame_lock:
                cutoff = time.monotonic() - 10
                click["frame_id"] = None
                for stamp, frame, at in reversed(self.sent_frames):
                    if stamp == click["rtp_timestamp"] and at >= cutoff:
                        click["frame_id"] = frame
                        break
            self.pending_request = ident
            try:
                self.control.send(json.dumps(click, allow_nan=False).encode())
            except OSError:
                self.pending_request = None
                raise ValueError("Observer unavailable")
        except ValueError as error:
            channel.emit("send-string", json.dumps(dict(id=ident if type(ident) is int else None,
                                                       accepted=False, reason=str(error))))

    def deliver_reply(self):
        try:
            message = self.control.recv(2048)
        except BlockingIOError:
            return
        reply = json.loads(message)
        if self.channel is not None and reply["id"] == self.pending_request:
            self.pending_request = None
            self.channel.emit("send-string", message.decode())

    def request(self, name, *args):
        finished = threading.Event()
        promise = Gst.Promise.new_with_change_func(lambda *_: finished.set(), None)
        self.rtc.emit(name, *args, promise)
        deadline = time.monotonic() + 5
        while not finished.wait(.05):
            if self.stop.is_set() or time.monotonic() >= deadline:
                promise.interrupt()
                raise RuntimeError(f"WebRTC {name} interrupted")
        if promise.wait() != Gst.PromiseResult.REPLIED:
            raise RuntimeError("WebRTC negotiation interrupted")
        result = promise.get_reply()
        if result is not None and result.has_field("error"):
            raise RuntimeError(f"WebRTC {name} failed")
        return result.copy() if result is not None else None

    def push_latest(self):
        import cv2

        latest = self.latest
        if latest is None or latest is self.last_image:
            return
        frame_id, image = latest
        height, width = image.shape[:2]
        scale = min(640 / width, 480 / height, 1)
        size = tuple(max(2, 2 * round(n * scale / 2)) for n in (width, height))
        if size != self.last_size:
            caps = f"video/x-raw,format=BGRx,width={size[0]},height={size[1]},framerate=10/1"
            self.appsrc.set_property("caps", Gst.Caps.from_string(caps))
            self.last_size = size
        scaled = cv2.resize(image, size, interpolation=cv2.INTER_AREA)
        # BGRx (4 bytes per pixel), with 3 bytes GStreamer wants padded rows for a 638 px wide image
        pixels = cv2.cvtColor(scaled, cv2.COLOR_BGR2BGRA).tobytes()
        buf = Gst.Buffer.new_wrapped(pixels)
        clock = self.pipeline.get_clock()
        if clock is None:
            return
        buf.pts = clock.get_time() - self.pipeline.get_base_time()
        with self.frame_lock:
            self.input_frames.append((buf.pts, frame_id))
        buf.duration = Gst.SECOND // 10
        if self.appsrc.emit("push-buffer", buf) != Gst.FlowReturn.OK:
            raise RuntimeError("Preview encoder stopped accepting frames")
        self.last_image = latest
        self.last_push_at = time.monotonic()

    def set_socket_priority(self):
        # Mark the video packets as low priority, so that other traffic on the link goes first.
        # There is one ICE stream with one component (RTP and RTCP together), so it is socket (1, 1).
        try:
            agent = self.ice.get_property("agent")
            selected = agent.get_selected_socket(1, 1)
            with socket.fromfd(selected.get_fd(), socket.AF_INET, socket.SOCK_DGRAM) as udp:
                udp.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 8 << 2)  # DSCP CS1
                udp.setsockopt(socket.SOL_SOCKET, socket.SO_PRIORITY, 1)
                if udp.getsockopt(socket.SOL_SOCKET, socket.SO_PRIORITY) != 1:
                    raise OSError("Priority readback failed")
        except (AttributeError, OSError) as exc:
            print(f"WebRTC socket priority unavailable: {exc}", file=sys.stderr, flush=True)

    def adapt(self):
        # Bitrate control from the RTCP receiver reports of the browser. Runs once a second, but
        # only does something when a new report has arrived.
        stats = self.request("get-stats", None)
        if stats is None:
            return
        for i in range(stats.n_fields()):
            item = stats.get_value(stats.nth_field_name(i))
            if item.get_name() != "remote-inbound-rtp":
                continue
            source = item.get_value("gst-rtpsource-stats")
            if not source or not source.get_value("have-rb"):
                continue
            report = tuple(source.get_value(k) for k in ("rb-exthighestseq", "rb-lsr", "rb-dlsr"))
            if report == self.last_report:
                continue
            self.last_report = report
            now = self.last_feedback_at = time.monotonic()
            loss = item.get_value("fraction-lost") or 0
            rtt = item.get_value("round-trip-time") or 0
            congested = False
            if rtt > 0:
                # congested = RTT clearly above the best RTT of the last 20 s
                while self.recent_rtts and self.recent_rtts[0][0] < now - 20:
                    self.recent_rtts.popleft()
                self.recent_rtts.append((now, rtt))
                base_rtt = min(sample for _, sample in self.recent_rtts)
                congested = rtt > base_rtt * 1.5 + .08
            rate = self.rate
            if loss > .02 or congested:
                rate = max(min(48, self.maximum), int(rate * .72))
            elif loss < .01:
                rate = min(self.maximum, rate + max(8, rate // 16))
            if rate != self.rate:
                self.encoder.set_property("bitrate", rate)
                self.rate = rate
            with self.frame_lock:
                self.reports.append(dict(kind="feedback", at=now, fraction_lost=loss, rtt_s=rtt or None,
                                         target_kbps=self.rate, congested=congested))
            break

    def run(self, sdp):
        try:
            offer, pt = self.read_offer(sdp)
            self.make_pipeline(pt)
            self.request("set-remote-description", offer)
            created = self.request("create-answer", None)
            answer = created.get_value("answer")
            self.request("set-local-description", answer)
            until = time.monotonic() + 5
            while self.rtc.get_property("ice-gathering-state").value_nick != "complete":
                if self.stop.wait(.025) or time.monotonic() > until:
                    raise RuntimeError("Preview ICE gathering did not finish")
            local = self.rtc.get_property("local-description")
            sdp_answer = local.sdp.as_text()
            if "a=candidate:" not in sdp_answer or "a=sendonly" not in sdp_answer:
                raise RuntimeError("No usable H.264/UDP answer")
            print(json.dumps({"sdp": sdp_answer}), flush=True)
            last_connected = time.monotonic()
            next_stats = 0
            bus = self.pipeline.get_bus()
            context = GLib.MainContext.default()
            while not self.stop.is_set():
                now = time.monotonic()
                while context.pending():
                    context.iteration(False)
                self.deliver_reply()
                # push frames right away, not only once connected: without input the encoder
                # never negotiates its caps and the connection does not come up
                self.push_latest()
                state = self.rtc.get_property("connection-state").value_nick
                if state == "connected":
                    last_connected = now
                    if not self.priority_checked:
                        self.set_socket_priority()
                        self.priority_checked = True
                    if self.last_feedback_at is None or now - self.last_push_at > 3:
                        self.last_feedback_at = now
                    if now >= next_stats:
                        self.adapt()
                        # a closed browser tab can still look "connected", so give up after 35 s without reports
                        if now - self.last_feedback_at > 35:
                            break
                        next_stats = now + 1
                elif state in ("failed", "closed") or now - last_connected > 25:
                    break
                if bus.pop_filtered(Gst.MessageType.ERROR):
                    raise RuntimeError("Preview pipeline reported an error")
                self.send_reports()
                self.stop.wait(max(0, .1 - (time.monotonic() - now)))
        finally:
            if self.pipeline is not None:
                self.pipeline.set_state(Gst.State.NULL)
            self.send_reports(final=True)

    def read_frames(self):
        # Thread that reads the frames from stdin. It reads from a dup of the descriptor so the
        # process can exit while this thread is still blocked in read().
        stream = os.fdopen(os.dup(sys.stdin.fileno()), "rb")
        try:
            while not self.stop.is_set():
                header = stream.read(16)
                if len(header) != 16:
                    break
                frame_id, width, height = struct.unpack("!QII", header)
                pixels = stream.read(width * height * 3)
                if len(pixels) != width * height * 3:
                    break
                self.latest = (frame_id, np.frombuffer(pixels, dtype=np.uint8).reshape(height, width, 3))
        finally:
            stream.close()
            self.stop.set()


if __name__ == "__main__":
    try:
        offer = json.loads(sys.stdin.buffer.readline())["sdp"]
        Gst.init(None)
        with socket.socket(fileno=int(sys.argv[1])) as control:
            peer = Peer(control)
            threading.Thread(target=peer.read_frames, name="preview-input", daemon=True).start()
            peer.run(offer)
    except Exception as error:
        print(json.dumps({"error": str(error)}), flush=True)
        print(f"WebRTC preview: {error}", file=sys.stderr, flush=True)

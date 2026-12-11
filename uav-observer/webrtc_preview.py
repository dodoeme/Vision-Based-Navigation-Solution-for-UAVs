"""Live video for the dashboard over WebRTC.

Every browser gets its own sender process (webrtc_sender.py, system python with GStreamer).
This module starts and stops these processes, passes them the newest annotated image and
forwards the clicks that come back over the data channel.
"""

import json
from pathlib import Path
import re
import select
import socket
import struct
import subprocess
import threading
import time
import zlib


class Preview:
    def __init__(self, select_frame, recorder):
        self.select_frame = select_frame  # called with a click from the video
        self.recorder = recorder  # function that returns the recorder (or None)
        self.latest = None  # (frame id, image) for the senders
        self.peers = {}
        self.cancelled = {}  # peer id -> time until which an offer with this id is refused
        self.lock = threading.Lock()
        self.closed = False
        self.no_video = False
        self.stun = None
        self.stun_until = 0

    def publish(self, image, frame_id):
        # called by the detector thread, must not block. The sender threads pick the image up.
        self.latest = (frame_id, image) if self.peers and not self.no_video else None

    def start_ice(self):
        """Start our own small STUN server on the Tailscale address and return its url.

        The browser asks it for its own Tailscale address, so the video goes over the VPN
        and no public STUN server is needed. It stops by itself after 15 s.
        """
        try:
            address = subprocess.check_output(["tailscale", "ip", "-4"], text=True, timeout=3).strip()
            if not address or address == "0.0.0.0":
                raise RuntimeError("Tailscale has no IPv4 address for preview discovery")
            socket.inet_pton(socket.AF_INET, address)
            with self.lock:
                if self.closed or self.no_video:
                    raise RuntimeError("Preview is closing")
                self.stun_until = time.monotonic() + 15
                if self.stun is None:
                    listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    try:
                        listener.bind((address, 0))
                        listener.settimeout(.25)
                    except OSError:
                        listener.close()
                        raise
                    self.stun = listener
                    threading.Thread(target=self.serve_stun, args=(listener,), name="preview-ice", daemon=True).start()
                ip, port = self.stun.getsockname()
                return f"stun:{ip}:{port}"
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError("Private preview ICE discovery unavailable") from exc

    def serve_stun(self, listener):
        # Answers STUN binding requests (RFC 8489): success response with XOR-MAPPED-ADDRESS and FINGERPRINT
        cookie = 0x2112A442
        with listener:
            while True:
                with self.lock:
                    if self.closed or time.monotonic() >= self.stun_until:
                        self.stun = None
                        return
                try:
                    request, client = listener.recvfrom(513)
                    if not 20 <= len(request) <= 512:
                        continue
                    kind, size, magic, transaction = struct.unpack("!HHI12s", request[:20])
                    if kind != 1 or magic != cookie or size != len(request) - 20 or size % 4:
                        continue
                    ip = int.from_bytes(socket.inet_aton(client[0]), "big")
                    mapped = struct.pack("!HHBBHI", 0x20, 8, 0, 1, client[1] ^ (cookie >> 16), ip ^ cookie)
                    reply = struct.pack("!HHI12s", 0x101, len(mapped) + 8, cookie, transaction) + mapped
                    fingerprint = zlib.crc32(reply) ^ 0x5354554e
                    listener.sendto(reply + struct.pack("!HHI", 0x8028, 4, fingerprint), client)
                except TimeoutError:
                    continue
                except OSError:
                    with self.lock:
                        if self.closed:
                            return

    def offer(self, peer_id, sdp):
        if not isinstance(peer_id, str) or not re.fullmatch(r"[0-9a-f]{32}", peer_id):
            raise ValueError("Invalid preview ID")
        if not isinstance(sdp, str) or len(sdp) > 65536:
            raise ValueError("Invalid preview offer")
        with self.lock:
            now = time.monotonic()
            if self.no_video:
                raise ValueError("No-video mode is enabled")
            self.cancelled = {k: end for k, end in self.cancelled.items() if end > now}
            if self.closed or peer_id in self.peers or peer_id in self.cancelled:
                raise ValueError("Preview session already closed or in use")
            peer = Sender(self, peer_id, sdp)
            self.peers[peer_id] = peer
            peer.thread.start()
        if not peer.ready.wait(15):
            peer.cancel()
            raise RuntimeError("Preview negotiation timed out")
        if peer.answer is None:
            raise RuntimeError(peer.error or "Preview closed during negotiation")
        return peer.answer

    def close_peer(self, peer_id):
        if not isinstance(peer_id, str) or not re.fullmatch(r"[0-9a-f]{32}", peer_id):
            raise ValueError("Invalid preview ID")
        with self.lock:
            peer = self.peers.get(peer_id)
            if peer is None:
                # the close can overtake its own offer on the network, remember it for 20 s
                now = time.monotonic()
                self.cancelled = {k: end for k, end in self.cancelled.items() if end > now}
                self.cancelled[peer_id] = now + 20
        if peer:
            peer.cancel()
            peer.thread.join(3)

    def set_no_video(self, enabled):
        with self.lock:
            self.no_video = enabled
            if not enabled:
                return
            self.stun_until = 0
            self.latest = None
            peers = list(self.peers.values())
            for peer in peers:
                peer.cancel()
        for peer in peers:
            peer.thread.join(3)

    def close(self):
        with self.lock:
            self.closed = True
            if self.stun is not None:
                self.stun.close()
                self.stun = None
        self.set_no_video(True)


class Sender:
    def __init__(self, preview, peer_id, sdp):
        self.preview = preview
        self.id = peer_id
        self.sdp = sdp
        self.thread = threading.Thread(target=self.run, name="preview-pipe", daemon=True)
        self.stop = threading.Event()
        self.ready = threading.Event()
        self.process = None
        self.answer = self.error = None

    def cancel(self):
        self.stop.set()
        proc = self.process
        if proc is not None:
            proc.terminate()  # this also unblocks run() if it hangs in a write to the pipe

    def record(self, name, at=None, **fields):
        recorder = self.preview.recorder()
        if recorder:
            recorder.event(name, at=at, stream_id=self.id, **fields)

    def receive(self, control, clicks=True):
        """Read all waiting messages from the sender process. Returns False if this sender has to stop."""
        while True:
            try:
                message = control.recv(4096)
            except BlockingIOError:
                return True
            if not message:
                return True
            data = json.loads(message)
            kind = data.pop("kind", None)
            if kind == "packetized":
                first, last = data.pop("first_at"), data.pop("last_at")
                recorder = self.preview.recorder()
                if recorder:
                    self.record("frame_packetized", at=first, last_packet_ms=recorder.ms(last), **data)
            elif kind == "feedback":
                self.record("webrtc_feedback", at=data.pop("at"), **data)
            elif not clicks:
                continue
            else:
                with self.preview.lock:
                    if self.stop.is_set() or self.preview.peers.get(self.id) is not self:
                        return False
                    reply = self.preview.select_frame(data)
                control.send(json.dumps(reply, allow_nan=False).encode())

    def run(self):
        proc = None
        control = worker_control = None
        try:
            control, worker_control = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
            control.setblocking(False)
            worker = Path(__file__).with_name("webrtc_sender.py")
            fd = worker_control.fileno()
            proc = subprocess.Popen(["/usr/bin/python3", "-B", "-u", "-X", "faulthandler", str(worker), str(fd)],
                                    pass_fds=(fd,), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            worker_control.close()
            self.process = proc
            proc.stdin.write(json.dumps({"sdp": self.sdp}).encode() + b"\n")
            proc.stdin.flush()
            while not self.stop.is_set():
                if select.select([proc.stdout], [], [], .1)[0]:
                    line = proc.stdout.readline(70000)
                    if not line:
                        raise RuntimeError("Native WebRTC sender exited before replying")
                    result = json.loads(line)
                    if "error" in result:
                        raise RuntimeError(result["error"])
                    self.answer = result["sdp"]
                    self.ready.set()
                    self.record("preview_opened")
                    break
            previous = None
            while not self.stop.is_set() and proc.poll() is None:
                started = time.monotonic()
                if not self.receive(control):
                    break
                latest = self.preview.latest
                if latest is not None and latest is not previous:
                    frame_id, image = latest
                    height, width = image.shape[:2]
                    self.record("send_started", frame_id=frame_id, stream_kind="annotated", transport="webrtc")
                    proc.stdin.write(struct.pack("!QII", frame_id, width, height))
                    proc.stdin.write(memoryview(image).cast("B") if image.flags.c_contiguous else image.tobytes())
                    proc.stdin.flush()
                    previous = latest
                self.stop.wait(max(0, .1 - (time.monotonic() - started)))
        except (OSError, ValueError, KeyError, RuntimeError) as error:
            self.error = str(error)
        finally:
            if worker_control is not None:
                worker_control.close()
            if proc is not None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                for pipe in (proc.stdin, proc.stdout):
                    try:
                        pipe.close()
                    except BrokenPipeError:
                        pass
            if control is not None:
                try:
                    self.receive(control, clicks=False)  # log what the sender still reported before it ended
                except (OSError, ValueError, KeyError):
                    pass
                control.close()
            if self.answer is not None:
                self.record("preview_closed", reason=self.error or ("closed by observer" if self.stop.is_set()
                                                                    else "native sender exited"))
            self.ready.set()
            with self.preview.lock:
                self.preview.peers.pop(self.id, None)
                if not self.preview.peers:
                    self.preview.latest = None

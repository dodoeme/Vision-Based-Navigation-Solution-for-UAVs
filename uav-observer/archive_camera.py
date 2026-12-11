"""CSI camera through OpenCV, used for both the recording and the detector.

The pip OpenCV in the venv has no GStreamer support, so the camera is opened by
opencv_capture.py with the system python (JetPack OpenCV has GStreamer). That process
sends the raw BGR frames back to us over a socket pair.
"""

from collections import deque
from pathlib import Path
import json
import socket
import subprocess
import time

import numpy as np

from opencv_capture import FRAME_HEADER
from video import Camera, VideoFrame


class ArchiveCamera(Camera):
    SENSOR_FPS = 30

    def __init__(self, sensor_id, width, quality, heading_at):
        super().__init__(sensor_id, width, quality, heading_at)
        self.fps = self.SENSOR_FPS
        self.height = 2 * round(width * 1232 / 1640 / 2)  # keep the sensor's 1640x1232 aspect ratio, even height
        self.frame_bytes = width * self.height * 3
        self.recorder = None  # set from main() if this run is recorded
        self._raw_count = 0
        self._live_count = 0
        self._raw_first = self._raw_last = None
        self._live_first = self._live_last = None
        self._caps = {}
        self._receipt_times = deque()  # arrival times of the last 2 s, for the measured fps
        self._archive_error = None
        self._restarts = 0

    def capture_stats(self):
        with self._changed:
            now = time.monotonic()
            received_hz = None
            if self._raw_first is not None and now - self._raw_first >= 2:
                recent = [t for t in self._receipt_times if 0 <= now - t < 2]
                received_hz = len(recent) / 2
            stats = dict(self._caps)
            stats.update(raw_frames=self._raw_count, live_frames=self._live_count,
                         received_hz=received_hz, frame_bytes=self.frame_bytes,
                         raw_first=self._raw_first, raw_last=self._raw_last,
                         live_first=self._live_first, live_last=self._live_last,
                         restarts=self._restarts, archive_error=self._archive_error)
            return stats

    def _raw_frame(self, pixels, received_at, frame_id, utc):
        if frame_id != self._raw_count + 1 or len(pixels) != self.frame_bytes:
            raise ValueError("Incomplete or out-of-order OpenCV frame")
        heading, heading_time = self.heading_at(received_at)
        with self._changed:
            self._raw_count = frame_id
            if self._raw_first is None:
                self._raw_first = received_at
            self._raw_last = received_at
            while self._receipt_times and self._receipt_times[0] <= received_at - 2:
                self._receipt_times.popleft()
            self._receipt_times.append(received_at)

        if self.recorder is not None:
            try:
                heading_ms = None
                if heading_time is not None:
                    heading_ms = self.recorder.ms(heading_time)
                self.recorder.event("frame_received", at=received_at, frame_id=frame_id, heading_deg=heading,
                                    heading_sample_jetson_ms=heading_ms)
                # pixels is bytes (immutable), so the boxes drawn later don't end up in the recording
                self.recorder.raw_image(frame_id, pixels, self.width, self.height, self.quality)
            except Exception as error:
                self._archive_error = f"Raw frame recording failed: {error}"

        # no copy here, the array just points at the received bytes
        image = np.frombuffer(pixels, np.uint8).reshape(self.height, self.width, 3)
        with self._changed:
            self._latest = VideoFrame(frame_id, None, received_at, None, utc, heading, heading_time,
                                      decoded_bgr=image)
            self._live_count += 1
            if self._live_first is None:
                self._live_first = received_at
            self._live_last = received_at
            self._changed.notify_all()

    def _set_error(self, message):
        is_new = self.snapshot().error != message
        super()._set_error(message)
        # log it once, not every 2 s while the camera keeps failing
        if is_new and self.recorder and not self._stop.is_set():
            self._camera_event("diagnostic", source="camera", severity="warning", reason=message)

    def _camera_event(self, name, **fields):
        if self.recorder is not None:
            try:
                self.recorder.event(name, **fields)
            except Exception as error:
                self._archive_error = f"Camera event recording failed: {error}"

    def _open_pipeline(self):
        reader, writer = socket.socketpair()
        try:
            with writer:
                fd = writer.fileno()
                helper = Path(__file__).with_name("opencv_capture.py")
                # frame ids continue after a restart, so the helper gets the next id to use
                command = ["/usr/bin/python3", "-B", str(helper), str(fd), str(self.sensor_id),
                           str(self.width), str(self.height), str(self._raw_count + 1)]
                process = subprocess.Popen(command, stdin=subprocess.DEVNULL, pass_fds=(fd,))
        except (OSError, ValueError):
            reader.close()
            raise
        return process, reader

    def _receive(self, stream, reader):
        reader.settimeout(15)  # opening the sensor takes a few seconds
        line = stream.readline(1024)
        if not line.endswith(b"\n"):
            raise EOFError("OpenCV camera did not return its settings")
        settings = json.loads(line)
        got = (settings["backend"], settings["format"], settings["width"], settings["height"], settings["fps"])
        if got != ("GSTREAMER", "BGR", self.width, self.height, self.fps):
            raise ValueError(f"Unexpected OpenCV camera settings: {settings}")
        with self._changed:
            self._caps = settings
        self._camera_event("setting_changed", setting="negotiated_camera_caps", value=settings,
                           reason="OpenCV opened CSI capture")
        while not self._stop.is_set():
            header = stream.read(FRAME_HEADER.size)
            if len(header) != FRAME_HEADER.size:
                raise EOFError("OpenCV camera disconnected before the next complete frame header")
            frame_id, received_at, utc = FRAME_HEADER.unpack(header)
            pixels = stream.read(self.frame_bytes)
            self._raw_frame(pixels, received_at, frame_id, utc)
            reader.settimeout(5)

    def _capture(self):
        process = None
        try:
            process, reader = self._open_pipeline()
            with self._changed:
                self._process = process
                self._reader = reader
            with reader, reader.makefile("rb") as stream:
                self._receive(stream, reader)
        except Exception as error:
            if not self._stop.is_set():
                self._restarts += 1
            # Camera._run only handles OSError/ValueError/EOFError, so turn everything into OSError
            raise OSError(str(error)) from error
        finally:
            with self._changed:
                self._reader = None
            self._close_process(process)

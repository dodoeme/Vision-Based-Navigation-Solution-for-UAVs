"""Camera frame type and the generic camera thread (start, stop, restart on error)."""

from dataclasses import dataclass, field
import socket
import subprocess
import threading


@dataclass(frozen=True)
class VideoFrame:
    sequence: int
    jpeg: bytes | None
    received_at: float | None  # time.monotonic() on the Jetson when the frame was read
    error: str | None
    received_unix_s: float | None = None
    heading_deg: float | None = None
    heading_at: float | None = None  # monotonic time of the heading sample
    result: dict | None = None  # what the detector logged for this frame (only when recording)
    # numpy image. Kept out of repr and == because it is big
    decoded_bgr: object = field(default=None, repr=False, compare=False)


class Camera:
    """Keeps the newest frame and restarts the capture when it fails. _capture() is in the subclass."""

    def __init__(self, sensor_id, width, quality, heading_at):
        if sensor_id < 0:
            raise ValueError("sensor_id must be a nonnegative integer")
        if width < 2 or width > 1640 or width % 2 != 0:
            raise ValueError("width must be an even integer from 2 to 1640")
        if quality < 1 or quality > 100:
            raise ValueError("quality must be an integer from 1 to 100")
        self.sensor_id = sensor_id
        self.width = width
        self.quality = quality
        self.heading_at = heading_at
        self._changed = threading.Condition()
        self._stop = threading.Event()
        self._thread = None
        self._reader = None
        self._process = None
        self._latest = VideoFrame(0, None, None, None)

    def start(self):
        with self._changed:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._latest = VideoFrame(self._latest.sequence, None, None, None)
            self._thread = threading.Thread(target=self._run, name="csi-camera", daemon=True)
            self._thread.start()

    def stop(self):
        with self._changed:
            self._stop.set()
            if self._reader is not None:
                # unblock the thread if it is waiting in a read
                try:
                    self._reader.shutdown(socket.SHUT_RD)
                except OSError:
                    pass
            self._changed.notify_all()
            thread = self._thread
            process = self._process
        self._close_process(process)
        if thread:
            thread.join()

    def snapshot(self):
        with self._changed:
            return self._latest

    def wait_after(self, sequence, timeout=1.0):
        """Wait for a frame newer than `sequence` and return the latest frame (may still be the old one)."""
        with self._changed:
            self._changed.wait_for(lambda: self._latest.sequence > sequence or self._stop.is_set(), timeout)
            return self._latest

    def _set_error(self, message):
        with self._changed:
            self._latest = VideoFrame(self._latest.sequence, None, self._latest.received_at, message)
            self._changed.notify_all()

    def _close_process(self, process):
        with self._changed:
            if process is None or self._process is not process:
                return
            self._process = None
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    def _run(self):
        while not self._stop.is_set():
            try:
                self._capture()
            except (OSError, ValueError, EOFError) as exc:
                self._set_error(f"Camera unavailable: {exc}")
            self._stop.wait(2)  # wait a bit before reopening the camera
        self._set_error("Camera stopped")

"""Helper process: reads the CSI camera with the system OpenCV and writes raw BGR frames to a socket.

Started by archive_camera.py with /usr/bin/python3, see the comment there.
"""

import json
import signal
import socket
import struct
import sys
import time


# frame id, monotonic time and unix time, taken right after camera.read() returns
FRAME_HEADER = struct.Struct("!Qdd")


def capture(channel, sensor, width, height, first_id):
    import cv2

    pipeline = (
        f"nvarguscamerasrc sensor-id={sensor} ! "
        "video/x-raw(memory:NVMM),format=NV12,width=1640,height=1232,framerate=30/1 ! "
        f"nvvidconv ! video/x-raw,format=BGRx,width={width},height={height} ! "
        "videoconvert ! video/x-raw,format=BGR ! queue max-size-buffers=1 leaky=downstream ! "
        "appsink max-buffers=1 drop=true sync=false"
    )
    camera = cv2.VideoCapture(pipeline, cv2.CAP_GSTREAMER)
    try:
        if not camera.isOpened():
            raise OSError("System OpenCV could not open the CSI GStreamer pipeline")
        settings = dict(backend=camera.getBackendName(), capture_opencv=cv2.__version__,
                        format="BGR", width=int(camera.get(cv2.CAP_PROP_FRAME_WIDTH)),
                        height=int(camera.get(cv2.CAP_PROP_FRAME_HEIGHT)), fps=camera.get(cv2.CAP_PROP_FPS))
        channel.sendall((json.dumps(settings) + "\n").encode("ascii"))
        frame_id = first_id
        while True:
            ok, frame = camera.read()
            received_at = time.monotonic()
            utc = time.time()
            if not ok or frame is None:
                raise EOFError("OpenCV CSI read ended")
            if frame.shape != (height, width, 3) or frame.dtype.name != "uint8" or not frame.flags.c_contiguous:
                raise ValueError("Unexpected OpenCV BGR camera layout")
            channel.sendall(FRAME_HEADER.pack(frame_id, received_at, utc))
            channel.sendall(memoryview(frame).cast("B"))
            frame_id += 1
    finally:
        camera.release()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    descriptor, sensor, width, height, first_id = map(int, sys.argv[1:])
    with socket.socket(fileno=descriptor) as channel:
        try:
            capture(channel, sensor, width, height, first_id)
        except (BrokenPipeError, ConnectionResetError):
            pass  # observer closed the socket, normal at shutdown

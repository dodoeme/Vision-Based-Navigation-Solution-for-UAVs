"""Visual tracking of the selected target.

The control law is Luca's (classes/visual_control.py) with the gains from his config.yaml.
It is called once for every processed frame while a track is selected, and the result goes
to the Pixhawk as forward speed + yaw rate.
"""

import math
import sys
import time
from pathlib import Path

# Luca's classes are in the other project folder on the Jetson
DEMO = Path.home() / "uav-video-test/demo"
if str(DEMO) not in sys.path:
    sys.path.insert(0, str(DEMO))

from classes.config import AppConfig
from classes.visual_control import tracking_velocity


class VisualGuidance:
    def __init__(self):
        self.control = AppConfig.load(DEMO / "classes/config.yaml").control
        self.telemetry = None
        self.reset()

    def bind(self, telemetry):
        self.telemetry = telemetry

    def reset(self):
        # errors of the previous frame, for the derivative part of the controller
        self.track_id = None
        self.previous = None
        self.previous_at = None

    def release(self, now):
        """The selection ended. Send one zero command so the copter does not keep the last speed.

        Returns a warning text if the stop could not be sent.
        """
        telemetry = self.telemetry
        self.reset()
        with telemetry.lock:
            if telemetry.handover.reference is None:
                return None
            if telemetry.commanded is None or telemetry.commanded == (0.0, 0.0):
                return None  # nothing sent, or already stopped
            try:
                telemetry.send_guidance(now, 0.0, 0.0)
            except OSError as exc:
                telemetry.handover.reset(f"stop delivery failed: {exc}")
                return f"Selection cleared. Stop delivery unconfirmed: {exc}"
            telemetry.commanded = None
        return None

    def observe(self, view, selected, standoff, distance):
        """Compute the command for this frame and send it."""
        telemetry = self.telemetry
        box = view.track(selected)
        usable = box is not None and distance is not None and box.inside_image(view.width, view.height)
        if not usable or selected != self.track_id:
            self.reset()  # lost or different target: no derivative over the gap

        vx = yaw = 0.0
        if usable:
            # horizontal error: -1 at the left edge, 0 in the centre, +1 at the right edge
            e_x = (box.xyxy[0] + box.xyxy[2]) / view.width - 1
            e_dist = distance - standoff
            # the vertical error is always 0, we don't change altitude
            errors = (e_x, 0.0, e_dist)
            stamp = view.frame.received_at
            dt = 0 if self.previous_at is None else stamp - self.previous_at
            vx, _, yaw = tracking_velocity(self.control, errors, self.previous or errors, dt)
            self.track_id = selected
            self.previous = errors
            self.previous_at = stamp
        if not math.isfinite(vx) or not math.isfinite(yaw):
            vx = yaw = 0.0

        with telemetry.lock:
            if telemetry.handover.reference is None:
                # the pilot has not handed over (or took back) control, send nothing
                self.reset()
                return
            telemetry.send_guidance(view.processed_at or time.monotonic(), vx, yaw)


guidance = VisualGuidance()

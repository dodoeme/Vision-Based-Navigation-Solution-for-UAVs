"""Pilot handover and the part of the session that sends commands to the Pixhawk.

The observer may only command the aircraft after the pilot hands it over:
hold LOITER for 3 s, then switch to GUIDED. Any other mode change (or a failed
check) takes the control away again.
"""

import time

from guidance import guidance
from panorama import PanoramaSession
from views import DEFAULT_MIN_ALT_HOME_M

PANORAMA_TIMEOUT_S = 15
SAVED_VIEW_TIMEOUT_S = 10  # the 4G link of the laptop sometimes hangs for a few seconds
LOITER_HOLD_S = 3


class HoverHandover:
    """Follows the telemetry and decides if we have a valid handover.

    reference is (lat, lon, altitude above home) at the moment of the handover, or None
    when we have no control. All methods are called with the telemetry lock held.
    """

    def __init__(self):
        self.generation = 0  # counts up whenever a handover starts, ends or is reset
        self.losses = 0
        self.reference = None
        self.loss_reason = None
        self.min_alt_home_m = DEFAULT_MIN_ALT_HOME_M
        # result of the last check, only shown on the dashboard
        self.last_failed = None
        self.last_mode = None
        self.last_checked = None
        self.reset()

    def reset(self, reason="telemetry link lost"):
        """Drop the handover. If we had one, try to send a stop so the copter does not keep its last speed."""
        lost = self.reference is not None
        if lost:
            self.losses += 1
            self.loss_reason = reason
        self.reference = None
        self.stable_since = None
        self.previous_mode = None
        self.last_update = None
        self.generation += 1

        telemetry = guidance.telemetry
        if telemetry is None or telemetry.handover is not self:
            return  # still starting up
        if lost:
            try:
                telemetry.send_guidance(time.monotonic(), 0.0, 0.0)
                note = "Zero-velocity stop sent."
            except OSError as exc:
                note = f"Zero-velocity stop not delivered: {exc}"
            if telemetry.recorder:
                telemetry.recorder.event("diagnostic", severity="warning", source="guidance",
                                         reason=f"Pilot handover lost ({reason}). {note}")
        telemetry.commanded = None
        guidance.reset()

    def failed_check(self, data):
        """First reason why a handover is not allowed with this telemetry, or None."""
        age = data.get("heartbeat_age_s")
        altitude = data.get("alt_home_m")
        if age is None or not 0 <= age < 2:
            return "no fresh heartbeat"
        if data.get("armed") is not True:
            return "disarmed"
        if data.get("position_received_at") is None or data.get("position_deg") is None:
            return "no position"
        if altitude is None or altitude < self.min_alt_home_m:
            return f"below {self.min_alt_home_m:g} m"
        if data.get("heading_deg") is None:
            return "no heading"
        if data.get("error"):
            return "telemetry error"
        if data.get("rc_failsafe"):
            return "RC failsafe"
        if data.get("position_unhealthy"):
            return "EKF failsafe"
        if data.get("critical"):
            return "critical autopilot status"
        if data.get("rc_link") == "Unhealthy":
            return "RC link unhealthy"
        return None

    def update(self, data, now):
        """data is a telemetry snapshot. Called for every received message and from the session."""
        if self.last_update is not None and now - self.last_update >= 1:
            self.reset("telemetry updates paused")
        self.last_update = now

        failed = self.failed_check(data)
        mode = data.get("mode") if failed is None else None
        if mode == "GUIDED" and self.previous_mode == "LOITER":
            # the pilot just switched LOITER -> GUIDED
            if self.stable_since is not None and now - self.stable_since >= LOITER_HOLD_S:
                lat, lon = data["position_deg"]
                self.reference = (lat, lon, data["alt_home_m"])
                self.generation += 1
        elif mode != "GUIDED" and self.reference is not None:
            self.reset(failed or f"mode changed to {mode}")

        if mode == "LOITER":
            if self.stable_since is None:
                self.stable_since = now
        else:
            self.stable_since = None
        self.previous_mode = mode
        self.last_failed = failed
        self.last_mode = data.get("mode")
        self.last_checked = now

    def readiness(self, now):
        """Text for the dashboard, so the pilot sees what is still missing."""
        if self.reference is not None:
            return "Handover active"
        if self.last_checked is None or not 0 <= now - self.last_checked < 2:
            return "Not ready · no telemetry updates"
        if self.last_failed:
            return f"Not ready · {self.last_failed}"
        if self.last_mode == "LOITER":
            held = 0.0 if self.stable_since is None else now - self.stable_since
            if held >= LOITER_HOLD_S:
                return "Ready · switch to GUIDED"
            return f"Not ready · holding LOITER {held:.1f}/3 s"
        if self.last_mode == "GUIDED":
            return "Not ready · return to LOITER, then GUIDED"
        return f"Not ready · switch to LOITER (now {self.last_mode or 'unknown'})"


class GuidedObservation(PanoramaSession):
    """The session object used by the app. Connects the scan and the selection with the Pixhawk link."""

    def __init__(self, telemetry, calibration, calibration_path, capture_frames):
        super().__init__(calibration, calibration_path, capture_frames)
        self.telemetry = telemetry
        self.generation = None  # handover generation we have seen, see sync()
        self.losses_seen = 0
        self.owner = None  # viewer id of the dashboard that started the scan
        self.owner_seen = 0.0
        self.last_tick = None
        self.sent = None  # last heading that was sent

    def armed_state(self):
        """True or False from the heartbeat, None if there is no fresh heartbeat."""
        return self.telemetry.snapshot().get("armed")

    def no_pixhawk(self):
        """True if no heartbeat was received at all, i.e. no Pixhawk is connected (bench test)."""
        return self.telemetry.snapshot().get("heartbeat_age_s") is None

    def standby(self):
        was_seeking = self.action == "seeking"
        super().standby()
        if was_seeking:
            warning = guidance.release(time.monotonic())
            if warning:
                self.scan_message = warning
                if self.recorder:
                    self.recorder.event("diagnostic", severity="warning", source="guidance", reason=warning)

    def set_min_altitude(self, value):
        with self.lock, self.telemetry.lock:
            handover = self.telemetry.handover
            if value == handover.min_alt_home_m:
                return
            handover.min_alt_home_m = value
            handover.stable_since = None
            # a handover that was taken below the new minimum is not valid any more
            if handover.reference is not None and handover.reference[2] < value:
                handover.reset(f"minimum altitude raised to {value:g} m")
            self.sync(time.monotonic())

    def sync(self, now):
        """Update the handover from the newest telemetry and react if it started or ended.

        Returns the telemetry snapshot.
        """
        data = self.telemetry._snapshot(now)
        handover = self.telemetry.handover
        handover.update(data, now)
        if self.generation != handover.generation:
            if handover.losses != self.losses_seen:
                self.losses_seen = handover.losses
                self.scan_message = f"Flight authority ended · {handover.loss_reason}"
            elif handover.reference is not None:
                self.scan_message = ""  # new handover, clear the old message
            if self.action in ("panorama", "returning"):
                self.standby()
            if handover.reference is not None or self.action == "seeking":
                self.range_capture = None
                self.standby()
            self.generation = handover.generation
            self.revision += 1
            self.owner = None
            self.sent = None
        return data

    def viewer_timeout(self):
        if self.action == "panorama":
            return PANORAMA_TIMEOUT_S
        return SAVED_VIEW_TIMEOUT_S

    def viewer(self, viewer_id):
        """Called on every status poll. A scan stops when its dashboard is not polling any more."""
        with self.lock:
            if viewer_id and viewer_id == self.owner:
                now = time.monotonic()
                if now - self.owner_seen < self.viewer_timeout():
                    self.owner_seen = now

    def handle(self, name, data, now):
        # the telemetry thread takes the same lock, so the mode cannot change while we are in here
        with self.telemetry.lock:
            now = time.monotonic()
            snapshot = self.sync(now)
            ready = self.telemetry.handover.reference is not None
            if data.get("revision") != self.revision:
                raise ValueError("Flight authority changed. Refresh the controls.")

            if name in ("turn", "cancel") or (name == "card" and ready):
                if not ready:
                    raise ValueError("Waiting for a stationary pilot handover")
                if name != "cancel":
                    # refuse old requests that were stuck somewhere on the link
                    seen = data.get("observed_at")
                    viewer = data.get("viewer")
                    timeout = PANORAMA_TIMEOUT_S if name == "turn" else SAVED_VIEW_TIMEOUT_S
                    if type(seen) not in (int, float) or not 0 <= now-seen < timeout:
                        raise ValueError("Dashboard request expired")
                    if not isinstance(viewer, str) or not 0 < len(viewer) <= 64:
                        raise ValueError("Dashboard request expired")
                self.panorama_action(name, data, now, snapshot["heading_deg"])
                if name == "cancel":
                    try:
                        self.hold_heading(now, snapshot["heading_deg"])
                    except OSError as exc:
                        self.telemetry.handover.reset(f"panorama output failed: {exc}")
                        self.sync(now)
                        raise ValueError(f"Panorama output unavailable · {exc}") from exc
                    self.owner = None
                else:
                    self.owner = viewer
                    self.owner_seen = now
            elif self.action in ("panorama", "returning"):
                raise ValueError("Stop the scan before selecting a live box")
            else:
                super().handle(name, data, now)

    def hold_heading(self, now, heading):
        if heading != self.sent:
            self.telemetry.send_panorama(now, self.telemetry.handover.reference, heading)
            self.sent = heading

    def tick(self):
        with self.lock, self.telemetry.lock:
            now = time.monotonic()
            gap = self.last_tick is not None and now-self.last_tick >= 1  # this thread was stuck
            self.last_tick = now
            snapshot = self.sync(now)
            if self.action not in ("panorama", "returning"):
                return

            timed_out = gap or now-self.owner_seen >= self.viewer_timeout()
            if self.turn and self.turn.offset == 360 and now-self.turn.deadline > 30:
                timed_out = True  # scan finished but the start heading was never reached
            if self.action == "returning" and now-self.return_started > 30:
                timed_out = True
            if timed_out:
                self.standby()
                self.scan_message = "Stopped · control or return timed out"
                self.hold_heading(now, snapshot["heading_deg"])
            else:
                self.refresh_panorama(now, snapshot["heading_deg"])
                if self.heading_request is not None:
                    self.hold_heading(now, self.heading_request)
            if self.action == "standby":
                self.owner = None

    def run(self, closing):
        """Thread: 20 times a second."""
        while not closing.wait(.05):
            try:
                self.tick()
            except OSError as exc:
                with self.lock, self.telemetry.lock:
                    self.telemetry.handover.reset(f"panorama output failed: {exc}")
                    self.sync(time.monotonic())
                    self.scan_message = f"Panorama output unavailable · {exc}"

    def status(self):
        with self.lock, self.telemetry.lock:
            self.sync(time.monotonic())
            status = super().status()
            status["panorama_ready"] = self.telemetry.handover.reference is not None
            status["panorama_output"] = "aircraft"
            status["handover_readiness"] = self.telemetry.handover.readiness(time.monotonic())
            return status

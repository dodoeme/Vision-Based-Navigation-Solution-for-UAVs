"""Panorama scan: turn in steps, save a card at each step, and turn back to a saved card.

Only the timing and the wanted heading are decided here (heading_request).
Sending it to the Pixhawk is done in guided.py.
"""

from views import ObservationSession, angle_error


class Panorama:
    """State of one scan. offset is how far we have turned from the start heading (origin)."""

    def __init__(self, origin, step, period, now):
        self.origin = origin
        self.step = step
        self.period = period
        self.offset = step
        self.started = now  # when the current step started
        self.deadline = now + period

    def heading(self):
        return (self.origin + self.offset) % 360

    def advance(self, now, sample):
        """Go to the next step when the period is over. Returns True when the full circle is done."""
        while now >= self.deadline:
            if self.offset == 360:
                return True
            sample(now, self.offset, self.started, self.heading(), deadline=self.deadline)
            self.offset = min(360, self.offset + self.step)
            self.started = now
            self.deadline += self.period
        return False


class PanoramaSession(ObservationSession):
    heading_tolerance_deg = 1.0  # heading counts as reached within this

    def __init__(self, calibration, calibration_path, capture_frames):
        super().__init__(calibration, calibration_path, capture_frames)
        self.turn = None  # the running Panorama
        self.card_heading = None
        self.heading_request = None
        self.return_started = None
        self.review_id = None
        self.scan_message = ""

    def standby(self):
        super().standby()
        self.turn = None
        self.card_heading = None
        self.heading_request = None
        self.return_started = None

    def panorama_action(self, name, data, now, heading):
        if name == "turn" and self.action == "standby":
            step, period = data.get("step"), data.get("period")
            if type(step) is not int or not 1 <= step < 180:
                raise ValueError("Choose a step from 1 to 179 degrees")
            if type(period) not in (int, float) or not .1 <= period <= 300:
                raise ValueError("Choose a period from 0.1 to 300 seconds")
            if period < step/18:
                raise ValueError("Allow at least the turn time at 18 degrees per second")
            self.samples.clear()
            self.scan_message = ""
            self.sample_view(now, 0, target=heading)  # card of the start heading
            self.turn = Panorama(heading, step, period, now)
            self.action = "panorama"
            self.heading_request = self.turn.heading()
        elif name == "cancel" and self.action in ("panorama", "returning"):
            self.standby()
            self.scan_message = "Stopped"
        elif name == "card" and self.action in ("standby", "panorama", "returning"):
            card_id = data.get("id")
            if type(card_id) is not int or card_id not in self.cards:
                raise ValueError("Unknown card")
            self.standby()
            self.review_id = card_id
            self.card_heading = self.cards[card_id].frame.heading_deg
            self.heading_request = self.card_heading
            self.return_started = now
            self.action = "returning"
            self.scan_message = "Returning to saved view"
        else:
            raise ValueError("Action unavailable in the current state")

    def refresh_panorama(self, now, measured):
        """Called every tick while scanning or returning. measured is the current heading."""
        if self.action == "panorama":
            finished = self.turn.advance(now, self.sample_view)
            if not finished:
                self.heading_request = self.turn.heading()
                return
            # all steps done, now wait until we are back at the start heading
            target = self.turn.heading()
            since = self.turn.started
        elif self.action == "returning":
            target = self.card_heading
            since = self.return_started
        else:
            return

        view = self.fresh_view(now)
        arrived = abs(angle_error(target, measured)) <= self.heading_tolerance_deg
        if arrived and view and self.view_problem(view.frame, now, since, target) is None:
            if self.action == "returning":
                self.scan_message = f"Return confirmed on frame {view.frame.sequence}"
            else:
                missed = 0
                for sample in self.samples:
                    if sample["outcome"] not in ("saved", "empty"):
                        missed += 1
                self.scan_message = f"Back at starting heading · {missed} missed"
            self.standby()
        else:
            self.heading_request = target

    def status(self):
        with self.lock:
            status = super().status()
            status["review_id"] = self.review_id
            status["scan_message"] = self.scan_message
            return status

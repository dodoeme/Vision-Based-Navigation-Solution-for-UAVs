"""Boxes and processed views, plus the base of the dashboard session.

ObservationSession holds what the operator works with: the latest detections, the
selected track, the saved cards and the distance calibration. It never talks to the
aircraft. panorama.py and guided.py add the scan and the Pixhawk part on top of it.
"""

from collections import deque
from dataclasses import dataclass, replace
import threading
import time

from ranges import RangeCapture
from video import VideoFrame


DEFAULT_MIN_ALT_HOME_M = 5.0
CLICK_SECONDS = 10  # the video can lag, a click may refer to a frame that is this old
JPEG_QUALITY = 75  # for the saved cards


def angle_error(target, measured):
    """Signed difference of two headings in degrees, in -180..180."""
    return (target - measured + 180) % 360 - 180


@dataclass(frozen=True)
class Box:
    label: str
    track_id: int | None  # None while ByteTrack has not confirmed the detection
    xyxy: tuple
    confidence: float = 1.0

    def inside_image(self, width, height):
        # a box that touches the border is probably cut off, so its area can't be trusted
        left, top, right, bottom = self.xyxy
        return 0 < left < right < width and 0 < top < bottom < height

    def metadata(self):
        return dict(label=self.label, track_id=self.track_id, xyxy=self.xyxy, confidence=self.confidence)


@dataclass(frozen=True)
class View:
    """One processed frame with its boxes."""
    frame: VideoFrame
    boxes: tuple
    width: int
    height: int
    processed_at: float | None = None

    def metadata(self):
        frame = self.frame
        return dict(frame_id=frame.sequence, heading_deg=frame.heading_deg, received_at=frame.received_at,
                    received_unix_s=frame.received_unix_s, heading_at=frame.heading_at,
                    width=self.width, height=self.height, boxes=[box.metadata() for box in self.boxes])

    def track(self, track_id):
        if track_id is None:
            return None
        for box in self.boxes:
            if box.track_id == track_id:
                return box
        return None


def draw_view(frame, boxes, selected, publish_preview):
    """Draw the boxes, hand the image to the video preview and return the View with the JPEG."""
    import cv2

    image = frame.decoded_bgr
    if boxes:
        image = image.copy()  # the camera array is read-only (and it is also what gets recorded)
    for box in boxes:
        x1, y1, x2, y2 = [round(v) for v in box.xyxy]
        if selected is not None and box.track_id == selected:
            color = (0, 245, 255)  # yellow (BGR)
        else:
            color = (75, 230, 90)  # green
        label = box.label
        if box.track_id is not None:
            label += f" #{box.track_id}"
        cv2.rectangle(image, (x1, y1), (x2, y2), color, 2)
        cv2.putText(image, label, (x1, max(16, y1-4)), cv2.FONT_HERSHEY_SIMPLEX, .55, color, 2)
    if publish_preview is not None:
        publish_preview(image, frame.sequence)
    ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
    if not ok:
        raise ValueError("Could not encode processed view")
    height, width = image.shape[:2]
    frame = replace(frame, jpeg=encoded.tobytes(), decoded_bgr=None)
    return View(frame, tuple(boxes), width, height)


class ObservationSession:
    freshness = 1.0  # seconds, an older view is not used for anything

    def __init__(self, calibration, calibration_path, capture_frames, grace_frames=50):
        self.grace_frames = grace_frames  # frames a selected track may be missing before we give up
        self.calibration = calibration
        self.calibration_path = calibration_path
        self.capture_frames = capture_frames
        self.range_capture = None
        self.capture_started_at = None
        self.calibration_message = ""
        self.lock = threading.RLock()
        self.recent = deque(maxlen=48)
        self.click_views = deque(maxlen=30 * CLICK_SECONDS)  # 30 fps max
        self.cards = {}
        self.next_card = 1
        self.samples = deque(maxlen=360)
        self.processed = 0
        self.error = "Waiting for inference"
        # action is the state of the session: standby, seeking, calibration, panorama or returning
        self.action = "standby"
        self.revision = 0  # goes up with every change, the dashboard has to send the current one
        self.selected = None
        self.misses = 0
        self.standoff_m = 20.0
        self.recorder = None
        self.tracker_epoch = 0
        self._recorded_state = None

    def record_state(self, reason, frame_id=None):
        """Log a state_changed row, but only if something really changed."""
        state = (self.action, self.selected, self.tracker_epoch)
        if self.recorder and state != self._recorded_state:
            self.recorder.event("state_changed", app_state=self.action, selected_id=self.selected,
                                tracker_epoch=self.tracker_epoch, reason=reason, frame_id=frame_id)
            self._recorded_state = state

    def standby(self):
        self.action = "standby"
        self.selected = None
        self.misses = 0
        self.revision += 1
        self.record_state("standby")

    def publish(self, view):
        """Called by the detector thread for every processed frame."""
        with self.lock:
            self.recent.append(view)
            # for clicks only the boxes are needed, so don't keep 300 JPEGs around
            light_frame = replace(view.frame, jpeg=None, decoded_bgr=None, result=None)
            self.click_views.append(replace(view, frame=light_frame))
            self.processed += 1
            self.error = None
            if self.range_capture:
                self.advance_calibration(view)
            if self.selected is not None:
                if view.track(self.selected) is None:
                    if self.action == "calibration":
                        self.selected = None
                        self.revision += 1
                    # guidance sends zero speed while the track is missing
                    self.misses += 1
                    if self.misses > self.grace_frames:
                        self.standby()
                else:
                    self.misses = 0
            self.record_state("frame", view.frame.sequence)

    def unavailable(self, reason):
        """No usable detector output (camera error, inference error)."""
        with self.lock:
            self.error = reason
            self.recent.clear()
            self.click_views.clear()
            if self.action == "calibration":
                if self.range_capture or self.selected is not None:
                    self.range_capture = None
                    self.selected = None
                    self.calibration_message = reason
                    self.revision += 1
            elif self.selected is not None:
                self.standby()
            self.record_state("unavailable")

    def fresh_view(self, now):
        if not self.recent or self.error:
            return None
        view = self.recent[-1]
        if 0 <= now - view.frame.received_at < self.freshness:
            return view
        return None

    def view_problem(self, frame, now, since, target):
        """Why this frame can't be used as a view of heading `target` (None = it is fine)."""
        if frame.heading_deg is None or not 0 <= frame.heading_deg < 360:
            return "Heading unavailable"
        if frame.heading_at is None or not 0 <= frame.received_at - frame.heading_at < 3:
            return "Heading unavailable"
        if since is not None and (frame.received_at <= since or frame.heading_at <= since):
            return "Frame or heading predates this step"
        if target is not None:
            if now - frame.heading_at >= self.freshness:
                return "Paired heading expired"
            if abs(angle_error(target, frame.heading_deg)) > self.heading_tolerance_deg:
                return "Requested heading not reached"
        return None

    def sample_view(self, now, offset=None, since=None, target=None, deadline=None):
        """Try to save the current view as a card, and note in self.samples how it went."""
        view = self.fresh_view(now)
        if deadline is not None and view:
            # scan step: take the newest view that was already processed at the deadline
            view = None
            for candidate in reversed(self.recent):
                done_at = candidate.processed_at or candidate.frame.received_at
                if done_at <= deadline and 0 <= now-candidate.frame.received_at < self.freshness:
                    view = candidate
                    break
        outcome = "missed"
        reason = "No fresh inference"
        frame_id = None
        if view:
            frame_id = view.frame.sequence
            reason = self.view_problem(view.frame, now, since, target)
            if reason is None:
                if not view.boxes:
                    outcome = "empty"
                elif len(self.cards) >= 360:
                    outcome = "gallery full"
                else:
                    self.cards[self.next_card] = view
                    self.next_card += 1
                    outcome = "saved"
        self.samples.append(dict(offset_deg=offset, target_deg=target, outcome=outcome,
                                 frame_id=frame_id, reason=reason))

    def select_live(self, data, now):
        """Select the track under a click in the video. x and y are 0..1 inside the frame that was shown."""
        latest = self.fresh_view(now)
        if latest is None or type(data.get("frame_id")) is not int:
            raise ValueError("Fresh processed image required")
        x, y = data.get("x"), data.get("y")
        for value in (x, y):
            if type(value) not in (int, float) or not 0 <= value <= 1:
                raise ValueError("Click inside the image")

        # look up the frame the operator actually saw
        clicked = None
        for view in reversed(self.click_views):
            if view.frame.sequence == data["frame_id"]:
                clicked = view
                break
        if clicked is None or not 0 <= now - clicked.frame.received_at < CLICK_SECONDS:
            raise ValueError("Displayed image expired")

        hits = []
        for box in clicked.boxes:
            left, top, right, bottom = box.xyxy
            if box.track_id is None:
                continue
            if left <= x*clicked.width <= right and top <= y*clicked.height <= bottom:
                hits.append(((right-left)*(bottom-top), box.track_id))
        # if several boxes are under the click the biggest one wins. It must still exist in the newest frame
        current = latest.track(max(hits)[1]) if hits else None
        if current is None:
            raise ValueError("No current confirmed track at that point")
        if self.action == "calibration" and current.label != clicked.track(current.track_id).label:
            raise ValueError("No current confirmed track at that point")
        self.select_track(current.track_id)

    def select_listed(self, data, now):
        """Select by track id from the list (no-video mode)."""
        track_id = data.get("track_id")
        view = self.fresh_view(now)
        box = None
        if view and type(track_id) is int:
            box = view.track(track_id)
        if box is None or box.label not in ("person", "car"):
            raise ValueError("That person or car track is no longer visible")
        self.select_track(track_id)

    def select_track(self, track_id):
        self.selected = track_id
        if self.action != "calibration":
            self.action = "seeking"
        self.misses = 0

    def calibration_guard(self):
        """Empty string if a calibration capture is allowed now, otherwise the text for the operator."""
        # armed_state() and no_pixhawk() are in GuidedObservation, which has the telemetry
        armed = self.armed_state()
        if armed is False:
            return ""
        if armed is True:
            return "Disarm the aircraft to capture a calibration."
        if self.no_pixhawk():
            return ""  # on the bench without a Pixhawk the calibration is allowed
        return "Waiting for a fresh disarmed Pixhawk heartbeat to capture."

    def advance_calibration(self, view):
        capture = self.range_capture
        try:
            guard = self.calibration_guard()
            if guard:
                raise ValueError(guard)
            if view.frame.received_at < self.capture_started_at:
                return
            if self.fresh_view(time.monotonic()) is None:
                raise ValueError("Camera frame expired. Retry the capture.")
            if not capture.add(view):
                return  # not enough frames yet
            self.calibration = capture.save(self.calibration_path)
            if self.recorder:
                from experiment import optional_json
                self.recorder.event("setting_changed", setting="calibration",
                                    value=optional_json(self.calibration_path),
                                    reason="calibration saved", frame_id=view.frame.sequence)
            self.calibration_message = f"Saved {capture.label} calibration from {capture.count()} frames."
        except (ValueError, OSError) as exc:
            self.calibration_message = f"Capture stopped. {exc}"
        # finished or failed, either way the capture is over
        self.range_capture = None
        self.revision += 1

    def handle_calibration(self, name, data, now):
        if name == "calibration_enter" and self.action in ("standby", "seeking"):
            self.standby()
            self.action = "calibration"
            self.calibration_message = ""
        elif name == "calibration_exit":
            self.range_capture = None
            self.calibration_message = ""
            self.standby()
        elif self.range_capture:
            raise ValueError("Capture in progress. Exit to cancel.")
        elif name == "select":
            if "track_id" in data:
                self.select_listed(data, now)
            else:
                self.select_live(data, now)
            self.calibration_message = ""
        elif name == "calibration_capture":
            guard = self.calibration_guard()
            if guard:
                raise ValueError(guard)
            view = self.fresh_view(now)
            if view is None or view.track(self.selected) is None:
                raise ValueError("Select a visible confirmed track first.")
            self.range_capture = RangeCapture(view, self.selected, data.get("distance_m"), self.capture_frames)
            self.capture_started_at = now
            self.calibration_message = ""
        else:
            raise ValueError("Action unavailable in calibration mode.")

    def handle(self, name, data, now):
        """Do one dashboard action. Raises ValueError with a text for the operator if it is not possible."""
        if self.action == "calibration" or name == "calibration_enter":
            self.handle_calibration(name, data, now)
        elif name == "stop" and self.selected is not None:
            self.standby()
        elif name == "select" and self.action in ("standby", "panorama", "returning"):
            if "track_id" in data:
                self.select_listed(data, now)
            else:
                self.select_live(data, now)
            self.action = "seeking"
        elif name == "clear" and self.action == "standby":
            self.cards.clear()
            self.samples.clear()
        elif name == "sample" and self.action == "standby":
            self.sample_view(now)
        elif name == "card" and self.action == "standby":
            if type(data.get("id")) is not int or data["id"] not in self.cards:
                raise ValueError("Unknown card")
        else:
            raise ValueError("Action unavailable in the current state")

    def click(self, data):
        with self.lock:
            if data.get("revision") != self.revision:
                raise ValueError("Controls changed. Check the current state.")
            self.handle(data.get("action"), data, time.monotonic())
            self.revision += 1
            self.record_state(data.get("action"), data.get("frame_id"))

    def estimated_distance(self, view, track_id):
        """Returns (distance in metres or None, True if the box is cut off at the image border)."""
        box = view.track(track_id) if view else None
        clipped = bool(box and not box.inside_image(view.width, view.height))
        distance = None
        if self.calibration and box and not clipped:
            distance = self.calibration.estimate(box, (view.width, view.height))
        return distance, clipped

    def status(self):
        with self.lock:
            view = self.fresh_view(time.monotonic())
            box = view.track(self.selected) if view else None
            distance, clipped = self.estimated_distance(view, self.selected)

            calibrated = False
            reference_kind = None
            if self.calibration:
                reference_kind = self.calibration.distance_kind
                if box and box.label in self.calibration.models:
                    calibrated = self.calibration.size == (view.width, view.height)
            guard = self.calibration_guard()
            bench = not guard and self.no_pixhawk()
            capture = self.range_capture
            calibration_status = dict(active=self.action == "calibration", disarmed=not guard,
                                      guard_message=guard, required=self.capture_frames,
                                      capturing=capture is not None, count=capture.count() if capture else 0,
                                      message=self.calibration_message, bench=bench, calibrated=calibrated)

            cards = []
            for card_id, card in self.cards.items():
                entry = dict(id=card_id)
                entry.update(card.metadata())
                cards.append(entry)

            # simulated and distance_kind never change any more. They stay in so the status
            # has the same fields as in the earlier recordings.
            return dict(simulated=False, action=self.action, revision=self.revision,
                        selected=self.selected, misses=self.misses, processed=self.processed,
                        calibration=calibration_status,
                        distance_m=distance, distance_kind="estimated",
                        calibration_reference_kind=reference_kind, distance_clipped=clipped,
                        error=self.error, live=view.metadata() if view else None,
                        samples=list(self.samples), cards=cards)

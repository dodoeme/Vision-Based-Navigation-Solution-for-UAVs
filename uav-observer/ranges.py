"""Distance calibration of the observer.

For every class (person, car) one optical constant is stored. It is measured on the
ground with the aircraft disarmed: the target stands at a known distance and we fit the
constant from the box areas of a few frames (Luca's single-distance fit).
The profile is a small JSON file and is only valid for one image size.
"""

import json
import math
import os
from pathlib import Path


def positive_number(value):
    # bool is not accepted on purpose (type() instead of isinstance)
    try:
        return type(value) in (int, float) and value > 0 and math.isfinite(value)
    except OverflowError:
        return False


class RangeCalibration:
    def __init__(self, size, distance_kind, constants):
        from classes.distance_estimator import DistanceEstimator

        self.size = tuple(size)
        self.distance_kind = distance_kind
        self.models = {}
        for label in ("person", "car"):
            constant = constants.get(label)
            if positive_number(constant):
                self.models[label] = DistanceEstimator(None, optical_constant=constant)

    @classmethod
    def read(cls, path):
        record = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_record(record)

    @classmethod
    def from_record(cls, record):
        if not isinstance(record, dict):
            raise ValueError("Expected a calibration profile")
        width, height = record.get("width"), record.get("height")
        if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
            raise ValueError("Calibration dimensions must be positive whole pixels")
        kind = record.get("distance_kind")
        if kind not in ("slant", "horizontal", "optical depth", "reference"):
            raise ValueError("Specify what distance was measured during calibration")
        if not isinstance(record.get("constants"), dict):
            raise ValueError("Expected calibration constants by class")
        return cls((width, height), kind, record["constants"])

    def estimate(self, box, size):
        """Distance in metres from the area of the box, or None if this class/size is not calibrated."""
        if box is None or tuple(size) != self.size:
            return None
        model = self.models.get(box.label)
        left, top, right, bottom = box.xyxy
        area = (right-left)*(bottom-top)
        if not model or right <= left or bottom <= top or not math.isfinite(area) or area <= 0:
            return None
        distance = model.distance_to(area)
        if not math.isfinite(distance):
            return None
        return distance


class RangeCapture:
    """One running calibration: collects the box area of the selected track over N new frames."""

    def __init__(self, view, track_id, distance_m, frames=30):
        if not positive_number(distance_m):
            raise ValueError("Enter a positive, finite measured distance in metres")
        if type(frames) is not int or frames < 1:
            raise ValueError("The sample count must be a positive whole number")
        box = view.track(track_id)
        if box is None or box.label not in ("person", "car"):
            raise ValueError("Select a current person or car track")
        self.size = (view.width, view.height)
        self.track_id = track_id
        self.label = box.label
        self.distance_m = distance_m
        self.required = frames
        self.samples = []
        self.last_frame = view.frame.sequence
        self._area(box)  # fails right away if the box is cut off by the image border

    def count(self):
        return len(self.samples)

    def _area(self, box):
        left, top, right, bottom = box.xyxy
        if not box.inside_image(*self.size):
            raise ValueError("Keep the entire selected box inside the image and retry")
        area = (right - left) * (bottom - top)
        if not positive_number(area):
            raise ValueError("The selected box has no valid area")
        return area

    def add(self, view):
        """Add the next processed view. Returns True when enough samples are collected."""
        frame = view.frame
        if self.count() == self.required:
            return True
        if frame.sequence == self.last_frame:
            return False  # same frame again
        if frame.sequence < self.last_frame or (view.width, view.height) != self.size:
            raise ValueError("The camera stream changed. Start a new calibration")
        box = view.track(self.track_id)
        if box is None or box.label != self.label:
            raise ValueError("The selected track was lost or changed class. Select it and retry")
        self.samples.append(dict(frame_id=frame.sequence, received_unix_s=frame.received_unix_s,
                                 xyxy=list(box.xyxy), area_px2=self._area(box)))
        self.last_frame = frame.sequence
        return self.count() == self.required

    def save(self, path):
        """Fit the constant, store it in the profile file and return the new RangeCalibration."""
        from classes.distance_estimator import DistanceEstimator

        if self.count() != self.required:
            raise ValueError("The calibration sample is incomplete")
        path = Path(path)
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            record = dict(width=self.size[0], height=self.size[1], distance_kind="slant", constants={})
        previous = RangeCalibration.from_record(record)
        if previous.size != self.size or previous.distance_kind != "slant":
            raise ValueError("Existing profile has different image dimensions or distance meaning. "
                             "Use a separate profile for this camera and straight-line measurement")
        measurements = record.setdefault("measurements", {})
        if not isinstance(measurements, dict):
            raise ValueError("Invalid measurements in the existing profile. Use a separate profile")

        areas = [sample["area_px2"] for sample in self.samples]
        try:
            constant, rms_error = DistanceEstimator.fit_single_distance(self.distance_m, areas)
        except OverflowError as exc:
            raise ValueError("Measured distance is outside the supported range") from exc
        if not positive_number(constant) or not math.isfinite(rms_error):
            raise ValueError("The measurement did not produce a finite positive constant")

        # the other class keeps its constant, only this label is replaced
        record["constants"][self.label] = constant
        measurements[self.label] = dict(distance_m=self.distance_m, track_id=self.track_id,
                                        samples=self.samples, rms_error_m=rms_error)
        calibration = RangeCalibration.from_record(record)
        contents = json.dumps(record, indent=2, allow_nan=False) + "\n"

        # write to a temp file and rename it, so a crash can't leave a half written profile
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        with open(temporary, "w", encoding="utf-8") as file:
            file.write(contents)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        return calibration

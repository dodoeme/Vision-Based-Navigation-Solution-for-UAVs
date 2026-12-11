"""Detector thread: YOLO + ByteTrack on the newest camera frame, then publish the result."""

import os
from dataclasses import replace
import time

from views import Box, draw_view
from experiment import result_fields
from guidance import DEMO, guidance

ENGINE = DEMO / "models/tensorrt-fp16-544x960/yolo26n.engine"
TRACKER = DEMO / "bytetrack.yaml"


class PersonCarDetector:
    def __init__(self, publish_preview):
        os.environ.setdefault("YOLO_AUTOINSTALL", "false")  # no pip installs in flight
        from ultralytics import YOLO
        from ultralytics.trackers.byte_tracker import BYTETracker
        from ultralytics.utils import IterableSimpleNamespace, YAML

        self.publish_preview = publish_preview
        self.model = YOLO(str(ENGINE), task="detect")
        self.tracker = BYTETracker(args=IterableSimpleNamespace(**YAML.load(str(TRACKER))))
        self.classes = [i for i, label in self.model.names.items() if label in ("person", "car")]
        if len(self.classes) != 2:
            raise ValueError("Engine must contain both person and car classes")

    def detect(self, frame, selected, recorder, app_state, tracker_epoch, calibration):
        image = frame.decoded_bgr
        if image is None:
            raise ValueError("Missing BGR camera image")
        result = self.model.predict(image, imgsz=(544, 960), classes=self.classes, conf=.10,
                                    device=0, rect=False, verbose=False, save=False)[0]
        detections = result.boxes.cpu().numpy()
        tracks = self.tracker.update(detections, image)

        # track row: x1, y1, x2, y2, track id, score, class, index of the detection
        track_ids = {}
        for row in tracks:
            track_ids[int(row[-1])] = int(row[4])
        boxes = []
        for i, xyxy in enumerate(detections.xyxy):
            label = result.names[int(detections.cls[i])]
            # detections without a track get id None, they are drawn but can't be selected
            boxes.append(Box(label, track_ids.get(i), tuple(map(float, xyxy)), float(detections.conf[i])))

        if recorder:
            height, width = image.shape[:2]
            fields = result_fields(boxes, selected, calibration, width, height)
            fields.update(app_state=app_state, tracker_epoch=tracker_epoch)
            finished = time.monotonic()
            logged_boxes = []
            for box in boxes:
                logged_boxes.append({"class": box.label, "xyxy_px": box.xyxy, "confidence": box.confidence,
                                     "track_id": box.track_id})
            recorder.event("processing_finished", at=finished, frame_id=frame.sequence, **fields,
                           boxes=logged_boxes)
            frame = replace(frame, result=fields)
        return draw_view(frame, boxes, selected, self.publish_preview)


def process_camera(camera, observation, stop, publish_preview):
    detector = None
    last = -1  # sequence number of the last processed frame
    recorder = observation.recorder
    while not stop.is_set():
        try:
            if detector is None:
                detector = PersonCarDetector(publish_preview)
            frame = camera.wait_after(last, 1)
            if stop.is_set():
                break
            too_old = frame.received_at is None or time.monotonic() - frame.received_at >= observation.freshness
            if frame.error or frame.decoded_bgr is None or frame.sequence == last or too_old:
                observation.unavailable(frame.error or "Camera frame unavailable")
                # after a gap the old tracks are meaningless
                detector.tracker.reset()
                if recorder:
                    with observation.lock:
                        observation.tracker_epoch += 1
                        observation.record_state("tracker reset after camera unavailable")
                stop.wait(.1)
                continue

            last = frame.sequence
            if recorder:
                recorder.event("processing_started", frame_id=last)
            with observation.lock:
                selected = observation.selected
                app_state = observation.action
                tracker_epoch = observation.tracker_epoch
                calibration = observation.calibration
            view = detector.detect(frame, selected, recorder, app_state, tracker_epoch, calibration)
            view = replace(view, processed_at=time.monotonic())
            with observation.lock:
                observation.publish(view)
                if observation.action == "seeking":
                    distance, _ = observation.estimated_distance(view, observation.selected)
                    guidance.observe(view, observation.selected, observation.standoff_m, distance)
        except Exception as exc:
            observation.unavailable(f"Inference unavailable: {exc}")
            if recorder:
                recorder.event("diagnostic", severity="error", source="inference", reason=str(exc), frame_id=last)
                if detector is not None:
                    with observation.lock:
                        observation.tracker_epoch += 1
                        observation.record_state("tracker discarded after inference exception")
            # build a new detector after a short pause
            detector = None
            stop.wait(3)

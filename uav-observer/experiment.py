"""Things that describe a recorded run: the header written at startup and the distance fields logged per frame."""

import hashlib
import importlib.metadata
import json
import platform
import subprocess
from pathlib import Path


def runtime_digest(directory):
    """One hash over all source files of the observer, to know later which version produced a run."""
    digest = hashlib.sha256()
    for file in sorted(Path(directory).iterdir()):
        if file.suffix in (".py", ".html", ".js") and file.is_file():
            digest.update(file.name.encode() + b"\0" + hashlib.sha256(file.read_bytes()).digest())
    return digest.hexdigest()


def optional_json(path):
    """Content of a JSON file, or None if it is missing or cannot be parsed."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def startup_header(args, camera, observation, deadzone, engine, tracker):
    height = 2 * round(camera.width * 1232 / 1640 / 2)
    header = {
        "run_kind": args.run_kind,
        "python": platform.python_version(),
        "kernel": platform.release(),
        "camera": {
            "source": "CSI", "sensor_id": camera.sensor_id, "sensor_size_px": [1640, 1232],
            "requested_hz": camera.fps, "format": "BGR", "backend": "OpenCV CAP_GSTREAMER",
            "image_size_px": [camera.width, height], "archive_quality": camera.quality,
            "timestamp": "complete scaled BGR at VideoCapture.read() return",
        },
        "stream": {"transport": "WebRTC/UDP", "codec": "H.264"},
        "detector": {
            "engine": engine.name, "input_wh": [960, 544], "precision": "FP16",
            "preprocessing": "raw scaled BGR, Ultralytics fixed-size letterbox (rect=False), BGR to RGB and normalization",
            "classes": ["person", "car"], "confidence": 0.10,
        },
        "tracker": {"name": "ByteTrack"},
        "desired_distance_m": observation.standoff_m,
        "distance_deadband_m": deadzone,
        "min_alt_home_m": observation.telemetry.handover.min_alt_home_m,
        "telemetry": {"source": args.telemetry, "system_id": args.system_id, "component_id": 1,
                      "dialect": "ardupilotmega", "baud": args.baud},
    }

    # The rest is nice to have. If something cannot be read the key is just left out.
    try:
        header["source_sha256"] = runtime_digest(Path(__file__).parent)
    except OSError:
        pass
    try:
        header["detector"]["sha256"] = hashlib.sha256(engine.read_bytes()).hexdigest()
    except OSError:
        pass

    import yaml
    try:
        settings = yaml.safe_load(tracker.read_text())
        if isinstance(settings, dict):
            header["tracker"]["settings"] = settings
    except (OSError, ValueError, yaml.YAMLError):
        pass
    try:
        # we don't pass iou to predict(), so log the default that ultralytics uses
        defaults = importlib.metadata.distribution("ultralytics").locate_file("ultralytics/cfg/default.yaml")
        header["detector"]["iou"] = yaml.safe_load(defaults.read_text())["iou"]
    except Exception:
        pass

    if observation.calibration is not None:
        calibration = optional_json(args.calibration)
        if calibration is not None:
            header["calibration"] = calibration

    try:
        header["hardware_model"] = Path("/proc/device-tree/model").read_bytes().rstrip(b"\0").decode()
    except (OSError, UnicodeError):
        pass
    try:
        query = subprocess.run(["nvpmodel", "-q"], capture_output=True, text=True, timeout=2)
        if query.returncode == 0:
            for line in query.stdout.splitlines():
                if "NV Power Mode:" in line:
                    header["power_profile"] = line.split("NV Power Mode:")[1].strip()
                    break
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        pass
    for name in ("ultralytics", "tensorrt", "opencv-python"):
        try:
            header[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            pass
    return header


def result_fields(boxes, selected, calibration, width, height):
    """Distance of the selected track for the processing_finished row, with the reason when there is none."""
    box = None
    if selected is not None:
        for candidate in boxes:
            if candidate.track_id == selected:
                box = candidate
                break

    distance = None
    if selected is None:
        status = "no_selection"
    elif box is None:
        status = "track_missing"
    elif not (box.xyxy[2] > box.xyxy[0] and box.xyxy[3] > box.xyxy[1]):
        status = "invalid_box"
    elif not box.inside_image(width, height):
        status = "clipped"
    elif calibration is None or box.label not in calibration.models:
        status = "uncalibrated"
    elif calibration.size != (width, height):
        status = "size_mismatch"
    else:
        distance = calibration.estimate(box, (width, height))
        status = "ok" if distance is not None else "invalid_box"
    return dict(selected_id=selected, range_m=distance, range_status=status)

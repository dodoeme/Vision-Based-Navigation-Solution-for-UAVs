# Jetson Observer – Vision-Based Navigation on a UAV

> **Origin:** This repository is the software of the BSc thesis *Integration and Evaluation of a Vision-Based
> Navigation Solution on a UAV Platform*. It integrates the vision-based control of Luca Boninsegna's MSc thesis:
> https://github.com/LucaBoni28/Vision-Based-Control-for-small-UAVs

This is the onboard software of the observer drone and the recorder that runs on the operator's laptop. It runs on
an NVIDIA Jetson Orin companion computer connected to an ArduPilot flight controller over MAVLink.

---

## What the Program Does

The observer detects and tracks people and cars in the camera image (YOLO TensorRT engine + ByteTrack). The
operator picks a target on a web dashboard, and the observer estimates its distance from the box size. After a
pilot handover to GUIDED, it sends velocity and yaw-rate commands so the drone keeps the target centred at the set
distance. It can also scan a panorama, save targets as cards and return to them. Every run can be recorded on the
Jetson and on the laptop.

---

## Repository Structure

The folders mirror the home directory on the Jetson (`/home/rtd-2`), because the observer loads Luca's classes and
the model from `~/uav-video-test/demo`.

| Path | What it is |
|---|---|
| `uav-observer/` | The observer: `app.py`, its modules and the dashboard (`index.html`, `*.js`) |
| `uav-video-test/demo/classes/` | Luca's config, control law and distance estimator (see below) |
| `uav-video-test/demo/bytetrack.yaml` | Tracker settings |
| `uav-video-test/demo/export_jetson.py` | Builds the TensorRT engine; `models/.../export-settings.json` records the flown build |
| `systemd/` | Service unit and `jetson-observer.env` with the arguments |
| `laptop/` | `laptop_recorder.cjs` and its worker (Node.js) |

### Observer Modules (`uav-observer/`)
- **App**: `app.py` – dashboard HTTP server, starts everything.
- **Perception**: `perception.py` (detector thread), `video.py`, `archive_camera.py`, `opencv_capture.py` (camera).
- **Targets & distance**: `views.py` (boxes, target selection, cards), `ranges.py` (distance calibration).
- **Flight & control**: `telemetry.py` (MAVLink over serial, heartbeat, GUIDED targets), `guided.py` (pilot
  handover: LOITER 3 s, then GUIDED), `guidance.py` (calls Luca's control law), `panorama.py` (scan and return).
- **Recording & preview**: `recording.py`, `experiment.py`, `webrtc_preview.py`, `webrtc_sender.py`.
- **Dashboard**: `index.html`, `phase.js`, `preview.js`, `recorder.js`.

---


## Attribution: Luca Boninsegna's Code

The control and distance estimation come from Luca Boninsegna's MSc thesis:
https://github.com/LucaBoni28/Vision-Based-Control-for-small-UAVs

| File | Origin |
|---|---|
| `classes/config.py`, `config.yaml` | His files, unchanged. Controller gains, dead zones and speed limits used in flight |
| `classes/distance_estimator.py` | His file. Added one constructor option (`optical_constant`) for a constant per class, removed an unused import of his detector module |
| `classes/visual_control.py` | His control law (PD equations, dead zones and limits from his `mission_controller.py`) moved into one function, equations unchanged |

`guidance.py` calls the control law for every processed frame of the selected target, `ranges.py` uses his distance
formula and single-distance fit, and `telemetry.py` sends the result in the same MAVLink message as his system
(`SET_POSITION_TARGET_LOCAL_NED`, body frame, velocity and yaw rate only). Everything else in `uav-observer/` and
`laptop/` was written for this thesis.

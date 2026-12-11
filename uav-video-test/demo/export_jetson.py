"""Build the TensorRT FP16 engine of the detector on the Jetson (JetPack 6.0).

Run it once in the venv:  python export_jetson.py --imgsz 960
The result goes to models/tensorrt-fp16-<height>x<width>/ together with export-settings.json,
which records the settings and versions of the build.
"""

import argparse
import hashlib
import importlib
import json
import os
import shutil
import subprocess
import sys
import sysconfig
from datetime import datetime
from pathlib import Path

FOLDER = Path(__file__).resolve().parent
# --imgsz -> (height, width), the height has to be a multiple of 32
INPUT_SHAPES = {640: (384, 640), 960: (544, 960), 1280: (736, 1280)}
os.environ["YOLO_CONFIG_DIR"] = str(FOLDER)
os.environ["YOLO_AUTOINSTALL"] = "false"


def load_tensorrt():
    """Import tensorrt. JetPack only installs it for the system python, so make it visible in the venv if needed."""
    try:
        return importlib.import_module("tensorrt")
    except ModuleNotFoundError as error:
        if error.name != "tensorrt":
            raise
    if sys.prefix == sys.base_prefix:
        raise RuntimeError("Activate ~/uav-video-test/.venv first.")
    # ask the system python where its tensorrt is and add that folder with a .pth file
    probe = subprocess.run(
        ["/usr/bin/python3", "-c",
         "import pathlib, tensorrt; print(pathlib.Path(tensorrt.__file__).resolve().parent.parent)"],
        capture_output=True, text=True, check=True,
    )
    package_path = probe.stdout.strip()
    if not Path(package_path, "tensorrt").is_dir():
        raise RuntimeError(f"Cannot locate JetPack TensorRT bindings: {package_path}")
    path_file = Path(sysconfig.get_path("purelib")) / "jetson-system-packages.pth"
    path_file.write_text(package_path + "\n", encoding="utf-8")
    sys.path.append(package_path)
    print("Enabled system bindings in this venv:", package_path, flush=True)
    return importlib.import_module("tensorrt")


def write_manifest(folder, manifest):
    (folder / "export-settings.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--imgsz", type=int, choices=INPUT_SHAPES, default=640)
    args = parser.parse_args()
    height, width = INPUT_SHAPES[args.imgsz]
    if not Path("/etc/nv_tegra_release").is_file():
        raise RuntimeError("Run this on the Jetson, where the engine will be used.")
    trt = load_tensorrt()
    import onnx
    import torch
    import ultralytics

    print("TensorRT:", trt.__version__, "PyTorch:", torch.__version__,
          "CUDA:", torch.version.cuda, "Ultralytics:", ultralytics.__version__, flush=True)
    # only tested with these versions
    if not trt.__version__.startswith("8.6.") or ultralytics.__version__ != "8.4.171":
        raise RuntimeError("This recipe expects TensorRT 8.6.x and Ultralytics 8.4.171; check versions first.")
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is unavailable in this Python environment.")
    source = FOLDER / "models" / "yolo26n.pt"
    if not source.is_file():
        raise FileNotFoundError(source)

    output = FOLDER / "models" / f"tensorrt-fp16-{height}x{width}"
    output.mkdir()  # fails if the folder exists, so an earlier export is never overwritten
    copied = output / source.name
    shutil.copy2(source, copied)
    settings = dict(format="engine", imgsz=(height, width), batch=1, dynamic=False,
                    quantize=16, device=0, workspace=2, opset=17, simplify=False, nms=None)
    manifest = dict(created=datetime.now().isoformat(), settings=settings,
                    source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                    tensorrt=trt.__version__, torch=torch.__version__, cuda=torch.version.cuda,
                    ultralytics=ultralytics.__version__, onnx=onnx.__version__,
                    gpu=torch.cuda.get_device_name(0),
                    l4t=Path("/etc/nv_tegra_release").read_text().strip())
    # written before the build too, so the settings are there even if the build fails
    write_manifest(output, manifest)
    print(f"Building an FP16-enabled engine at {height}x{width}, batch 1. This can take several minutes.", flush=True)
    engine = ultralytics.YOLO(str(copied), task="detect").export(**settings)
    manifest["engine"] = str(engine)
    manifest["engine_sha256"] = hashlib.sha256(Path(engine).read_bytes()).hexdigest()
    write_manifest(output, manifest)
    print("Engine ready:", engine, flush=True)


if __name__ == "__main__":
    main()

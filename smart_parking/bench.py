"""Model export for edge accelerators, and a benchmark to size a device.

Export (needs ``pip install -r requirements-vision.txt``):

    python -m smart_parking export-model models/plate_yolo.pt --format onnx
    python -m smart_parking export-model models/plate_yolo.pt --format engine --half   # TensorRT on Jetson
    python -m smart_parking export-model models/plate_yolo.pt --format ncnn            # Raspberry Pi CPU

Then point ``detector.weights`` at the exported file (``.onnx``, ``.engine``,
``*_ncnn_model``...). Ultralytics loads every one of these the same way.
For a Hailo-8/8L on a Raspberry Pi 5, export ONNX and compile it to ``.hef``
with Hailo's Dataflow Compiler.

Benchmark:

    python -m smart_parking benchmark --frames 200                    # synthetic frames
    python -m smart_parking benchmark --source gate.mp4 --weights models/plate_yolo.onnx

Reports per-stage latency (p50/p95) and how many lanes the device can serve
at ``--target-fps``. Stages whose libraries are missing are skipped, so the
command also runs on a bare install (plate logic only).
"""
from __future__ import annotations

import platform
import random
import statistics
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

FORMATS = {
    "onnx": "ONNX: portable, runs on onnxruntime (CPU, CUDA, OpenVINO, Hailo DFC input)",
    "engine": "TensorRT engine: fastest on NVIDIA Jetson / GPUs (build it on the target device)",
    "openvino": "OpenVINO: Intel CPUs, iGPUs and NPUs",
    "ncnn": "NCNN: ARM CPUs such as the Raspberry Pi 5",
    "tflite": "TensorFlow Lite: Coral / Android",
    "coreml": "Core ML: Apple silicon",
}


def export_model(weights: str, fmt: str = "onnx", imgsz: int = 640, half: bool = False,
                 int8: bool = False, device: Optional[str] = None, data: Optional[str] = None,
                 yolo_cls=None) -> str:
    """Export YOLO weights for an accelerator. Returns the path of the exported model."""
    if fmt not in FORMATS:
        raise ValueError(f"format must be one of {sorted(FORMATS)}")
    if not Path(weights).exists():
        raise FileNotFoundError(f"weights not found: {weights}")
    if int8 and fmt in ("engine", "openvino", "tflite") and not data:
        raise ValueError("INT8 calibration needs --data (a dataset yaml with sample plate images)")
    if yolo_cls is None:
        try:
            from ultralytics import YOLO as yolo_cls
        except ImportError:
            raise RuntimeError("export needs ultralytics: pip install -r requirements-vision.txt") from None
    kwargs = {"format": fmt, "imgsz": imgsz, "half": half, "int8": int8}
    if device:
        kwargs["device"] = device
    if data:
        kwargs["data"] = data
    if fmt == "onnx":
        kwargs.update(simplify=True, dynamic=False)
    return str(yolo_cls(weights).export(**kwargs))


@dataclass
class StageTiming:
    name: str
    ms: list = field(default_factory=list)

    def summary(self) -> dict:
        if not self.ms:
            return {"stage": self.name, "runs": 0}
        s = sorted(self.ms)
        p95 = s[min(len(s) - 1, int(round(0.95 * (len(s) - 1))))]
        return {"stage": self.name, "runs": len(s), "mean_ms": round(statistics.fmean(s), 2),
                "p50_ms": round(statistics.median(s), 2), "p95_ms": round(p95, 2)}


def time_stage(fn: Callable, inputs: list, warmup: int = 3, name: str = "stage") -> tuple[StageTiming, list]:
    """Run fn over inputs (after a few warm-up calls) and record each call's latency."""
    for x in inputs[:warmup]:
        fn(x)
    t, out = StageTiming(name), []
    for x in inputs:
        start = time.perf_counter()
        out.append(fn(x))
        t.ms.append((time.perf_counter() - start) * 1000)
    return t, out


def _synthetic_frames(n: int, seed: int = 1) -> list:
    import tempfile

    import cv2

    from .demo import render_frame, random_plate
    rng = random.Random(seed)
    frames = []
    with tempfile.TemporaryDirectory() as tmp:
        for i in range(min(n, 50)):  # render a few, reuse them
            path = Path(tmp) / f"f{i}.jpg"
            render_frame(random_plate(rng), "ev" if i % 7 == 0 else "private", path, rng)
            frames.append(cv2.imread(str(path)))
    return [frames[i % len(frames)] for i in range(n)]


def _video_frames(source: str, n: int) -> list:
    import cv2
    cap = cv2.VideoCapture(int(source) if source.isdigit() else source)
    frames = []
    while len(frames) < n:
        ok, f = cap.read()
        if not ok:
            break
        frames.append(f)
    cap.release()
    if not frames:
        raise FileNotFoundError(f"no frames read from '{source}'")
    return frames


def benchmark(cfg, frames: int = 100, source: Optional[str] = None, weights: Optional[str] = None,
              target_fps: float = 10.0, ocr: bool = True) -> dict:
    """Time each pipeline stage on this device."""
    from .plates import get_validator
    from .voting import PlateVoter

    report = {"device": f"{platform.machine()} / {platform.system()} / Python {platform.python_version()}",
              "frames": frames, "stages": [], "skipped": []}
    try:
        import cv2  # noqa: F401
        imgs = _video_frames(source, frames) if source else _synthetic_frames(frames)
    except ImportError:
        imgs = None
        report["skipped"].append("frames (opencv not installed)")

    per_frame_ms = 0.0
    crops = []
    measured = set()
    if imgs is not None:
        weights = weights or cfg.detector.weights
        try:
            from .vision import PlateDetector, crop
            det = PlateDetector(weights, cfg.detector.conf_threshold, cfg.detector.device, cfg.detector.imgsz)
            t, dets = time_stage(det.detect, imgs, name=f"detect ({Path(weights).name})")
            report["stages"].append(t.summary())
            per_frame_ms += statistics.median(t.ms)
            measured.add("detector")
            crops = [crop(img, d[0]) for img, d in zip(imgs, dets) if d]
        except (ImportError, FileNotFoundError) as e:
            report["skipped"].append(f"detector ({e.__class__.__name__}: {str(e)[:80]})")
            crops = [img[220:290, 140:460] for img in imgs]  # where the synthetic plate sits

        from .plate_color import classify_plate_color
        from .vision import preprocess
        if crops:
            t, pre = time_stage(preprocess, crops, name="preprocess")
            report["stages"].append(t.summary())
            per_frame_ms += statistics.median(t.ms)
            t, _ = time_stage(classify_plate_color, crops, name="plate colour")
            report["stages"].append(t.summary())
            per_frame_ms += statistics.median(t.ms)
            if ocr:
                try:
                    from .vision import PlateReader
                    reader = PlateReader()
                    t, _ = time_stage(reader.read, pre[: max(10, len(pre) // 4)], name="ocr (PaddleOCR)")
                    report["stages"].append(t.summary())
                    per_frame_ms += statistics.median(t.ms)
                    measured.add("ocr")
                except ImportError:
                    report["skipped"].append("ocr (paddleocr not installed)")

    validator = get_validator(cfg.plates.format)
    reads = [("MH12AB1234", 0.9), ("MH12A81234", 0.6), ("MHI2AB1234", 0.7)] * 3

    def vote(_):
        v = PlateVoter(validator, cfg.ocr.min_votes)
        for text, conf in reads:
            v.add(text, conf)
        return v.result()

    t, _ = time_stage(vote, list(range(max(frames, 50))), name="plate vote (9 reads)")
    report["stages"].append(t.summary())

    report["per_frame_ms"] = round(per_frame_ms, 2)
    if measured != {"detector", "ocr"}:
        report["note"] = ("detector and OCR were not both measured, so there is no FPS or lane estimate; "
                          "install requirements-vision.txt and pass --weights")
    elif per_frame_ms > 0:
        fps = 1000 / per_frame_ms
        report["max_fps"] = round(fps, 1)
        report["target_fps"] = target_fps
        report["lanes_at_target"] = int(fps // target_fps)
    return report


def format_report(r: dict) -> str:
    lines = [f"Device: {r['device']}", f"{'stage':<32}{'runs':>6}{'mean':>10}{'p50':>10}{'p95':>10}"]
    for s in r["stages"]:
        if s.get("runs"):
            lines.append(f"{s['stage']:<32}{s['runs']:>6}{s['mean_ms']:>9.2f}ms{s['p50_ms']:>8.2f}ms"
                         f"{s['p95_ms']:>8.2f}ms")
    for s in r["skipped"]:
        lines.append(f"  skipped: {s}")
    if r.get("note"):
        lines.append(f"Note: {r['note']}")
    if r.get("max_fps"):
        lines.append(f"Per frame {r['per_frame_ms']:.1f} ms -> {r['max_fps']:.1f} FPS. "
                     f"Lanes at {r['target_fps']:g} FPS each: {r['lanes_at_target']}")
    return "\n".join(lines)

"""YOLO plate detection and PaddleOCR reading.

Heavy dependencies (ultralytics, paddleocr, cv2) are imported lazily so the
rest of the system (billing, database, CLI) works without them installed.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass
class Detection:
    x1: int
    y1: int
    x2: int
    y2: int
    confidence: float


class PlateDetector:
    """Wraps an Ultralytics YOLO model trained to detect licence plates."""

    def __init__(self, weights: str, conf_threshold: float = 0.4, device: str = "", imgsz: int = 640):
        if not Path(weights).exists():
            raise FileNotFoundError(
                f"YOLO plate weights not found at '{weights}'. Train or download a "
                "licence-plate model and set detector.weights in config.yaml."
            )
        from ultralytics import YOLO

        # .pt, .onnx, .engine (TensorRT), *_openvino_model/, *_ncnn_model/ all load the same way
        self.model = YOLO(weights, task="detect")
        self.conf = conf_threshold
        self.opts = {"imgsz": imgsz, **({"device": device} if device else {})}

    def detect(self, frame) -> list[Detection]:
        result = self.model(frame, conf=self.conf, verbose=False, **self.opts)[0]
        out = []
        for box, conf in zip(result.boxes.xyxy.tolist(), result.boxes.conf.tolist()):
            x1, y1, x2, y2 = (int(v) for v in box)
            out.append(Detection(x1, y1, x2, y2, float(conf)))
        return sorted(out, key=lambda d: d.confidence, reverse=True)


COCO_VEHICLES = {2: "car", 3: "bike", 5: "bus", 7: "truck"}


class VehicleClassifier:
    """Optional COCO YOLO model that tells car / bike / bus / truck apart,
    so each vehicle is billed at the right rate."""

    def __init__(self, weights: str = "yolov8n.pt", conf_threshold: float = 0.3):
        from ultralytics import YOLO

        self.model = YOLO(weights)
        self.conf = conf_threshold

    def classify(self, frame, plate: "Detection | None" = None) -> str | None:
        result = self.model(frame, conf=self.conf, classes=list(COCO_VEHICLES), verbose=False)[0]
        best, best_score = None, 0.0
        for box, cls, conf in zip(result.boxes.xyxy.tolist(), result.boxes.cls.tolist(),
                                  result.boxes.conf.tolist()):
            score = conf
            if plate is not None:  # prefer the vehicle that contains the plate
                x1, y1, x2, y2 = box
                cx, cy = (plate.x1 + plate.x2) / 2, (plate.y1 + plate.y2) / 2
                if not (x1 <= cx <= x2 and y1 <= cy <= y2):
                    score *= 0.2
            if score > best_score:
                best, best_score = COCO_VEHICLES[int(cls)], score
        return best


class PlateTracker(PlateDetector):
    """Plate detector + ByteTrack/BoT-SORT: every plate keeps an ID while in view."""

    def __init__(self, weights: str, conf_threshold: float = 0.4, tracker: str = "bytetrack.yaml",
                 device: str = "", imgsz: int = 640):
        super().__init__(weights, conf_threshold, device, imgsz)
        self.tracker = tracker

    def track(self, frame) -> list[tuple[int, Detection]]:
        result = self.model.track(frame, conf=self.conf, persist=True, tracker=self.tracker, verbose=False,
                                  **self.opts)[0]
        if result.boxes is None or result.boxes.id is None:
            return []
        out = []
        for box, conf, tid in zip(result.boxes.xyxy.tolist(), result.boxes.conf.tolist(),
                                  result.boxes.id.int().tolist()):
            x1, y1, x2, y2 = (int(v) for v in box)
            out.append((tid, Detection(x1, y1, x2, y2, float(conf))))
        return out


def crop(frame, det: Detection, pad: float = 0.05):
    h, w = frame.shape[:2]
    px, py = int((det.x2 - det.x1) * pad), int((det.y2 - det.y1) * pad)
    return frame[max(det.y1 - py, 0):min(det.y2 + py, h), max(det.x1 - px, 0):min(det.x2 + px, w)]


def preprocess(plate_img):
    """Upscale small crops and boost contrast; helps OCR on dim or small plates."""
    import cv2

    h = plate_img.shape[0]
    if h < 64:
        scale = 64 / max(h, 1)
        plate_img = cv2.resize(plate_img, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    lab = cv2.cvtColor(plate_img, cv2.COLOR_BGR2LAB)
    l, a, b = cv2.split(lab)
    l = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(l)
    return cv2.cvtColor(cv2.merge((l, a, b)), cv2.COLOR_LAB2BGR)


class PlateReader:
    """PaddleOCR wrapper that returns (text, confidence) for a plate crop.

    Two-line plates are joined top-to-bottom. Supports both the PaddleOCR 2.x
    (`.ocr`) and 3.x (`.predict`) APIs.
    """

    def __init__(self, lang: str = "en"):
        from paddleocr import PaddleOCR

        try:  # PaddleOCR 3.x
            self.ocr = PaddleOCR(lang=lang, use_doc_orientation_classify=False,
                                 use_doc_unwarping=False, use_textline_orientation=False)
            self._v3 = hasattr(self.ocr, "predict")
        except TypeError:  # PaddleOCR 2.x
            self.ocr = PaddleOCR(lang=lang, use_angle_cls=False, show_log=False)
            self._v3 = False

    def read(self, plate_img) -> tuple[str, float]:
        lines: list[tuple[float, str, float]] = []  # (top y, text, conf)
        if self._v3:
            for res in self.ocr.predict(plate_img):
                data = res.json.get("res", res.json) if hasattr(res, "json") else res
                for text, score, poly in zip(data.get("rec_texts", []), data.get("rec_scores", []),
                                             data.get("rec_polys", data.get("dt_polys", []))):
                    top = min(p[1] for p in poly) if len(poly) else 0
                    lines.append((top, text, float(score)))
        else:
            for page in self.ocr.ocr(plate_img, cls=False) or []:
                for box, (text, score) in page or []:
                    lines.append((min(p[1] for p in box), text, float(score)))
        if not lines:
            return "", 0.0
        lines.sort(key=lambda x: x[0])
        text = "".join(t for _, t, _ in lines)
        conf = sum(c for _, _, c in lines) / len(lines)
        return text, conf

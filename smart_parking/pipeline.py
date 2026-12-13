"""Turn a stream of per-frame plate reads into gate events.

Single-lane gate: one vehicle passes the camera at a time. A pass starts with
the first frame where a plate is read and ends after `gap_frames` frames with
no plate, or after `max_frames_per_vehicle` reads. During a pass we also vote
on the vehicle type and the plate colour (EV detection).
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

from .config import Config
from .parking import Outcome, ParkingService
from .plates import get_validator
from .voting import PlateVoter


class GatePass:
    def __init__(self, cfg: Config, gate: str, service: ParkingService,
                 on_outcome: Optional[Callable[[Outcome], None]] = None):
        if gate not in ("entry", "exit"):
            raise ValueError("gate must be 'entry' or 'exit'")
        self.cfg, self.gate, self.service = cfg, gate, service
        self.on_outcome = on_outcome or (lambda o: None)
        self.voter = PlateVoter(get_validator(cfg.plates.format), cfg.ocr.min_votes)
        self.outcomes: list[Outcome] = []
        self._reset()

    def _reset(self) -> None:
        self.voter.reset()
        self.idle_frames = 0
        self.best_image: Optional[str] = None
        self.last_seen: Optional[datetime] = None
        self.vehicle_types: Counter = Counter()
        self.categories: Counter = Counter()

    @property
    def active(self) -> bool:
        return self.voter.total_reads > 0

    def observe(self, reads: list[tuple[str, float]], ts: datetime, image: Optional[str] = None,
                vehicle_type: Optional[str] = None, plate_category: Optional[str] = None
                ) -> Optional[Outcome]:
        """Feed one processed frame. `reads` are (text, confidence) OCR results."""
        if reads:
            for text, conf in reads:
                self.voter.add(text, conf)
            if vehicle_type:
                self.vehicle_types[vehicle_type] += 1
            if plate_category and plate_category != "unknown":
                self.categories[plate_category] += 1
            self.idle_frames = 0
            self.last_seen = ts
            if image:
                self.best_image = image
            if self.voter.total_reads >= self.cfg.ocr.max_frames_per_vehicle:
                return self.finish()
        elif self.active:
            self.idle_frames += 1
            if self.idle_frames >= self.cfg.ocr.gap_frames:
                return self.finish()
        return None

    def finish(self) -> Optional[Outcome]:
        if not self.active:
            return None
        vote = self.voter.result()
        ts = self.last_seen or datetime.now()
        if self.gate == "entry":
            vtype = self.vehicle_types.most_common(1)[0][0] if self.vehicle_types else None
            cat = self.categories.most_common(1)[0][0] if self.categories else None
            outcome = self.service.record_entry(vote, ts, self.best_image, vtype, cat)
        else:
            outcome = self.service.record_exit(vote, ts, self.best_image)
        self.outcomes.append(outcome)
        self.on_outcome(outcome)
        self._reset()
        return outcome


def _reopen(cap, source, stop=None, wait: float = 2.0):
    """Reconnect to a live camera after the stream drops."""
    import time

    import cv2
    cap.release()
    while True:
        if stop is not None and stop.wait(wait):
            return cap
        if stop is None:
            time.sleep(wait)
        cap = cv2.VideoCapture(source)
        if cap.isOpened():
            return cap


def process_video(video: str, gate: str, service: ParkingService, cfg: Config,
                  start_time: Optional[datetime] = None,
                  on_outcome: Optional[Callable[[Outcome], None]] = None,
                  stats=None, stop=None) -> list[Outcome]:
    """Run detection + OCR over a video file (or camera index / RTSP URL).

    Event times are `start_time` plus the video timestamp, so a recording can
    be replayed as if it were live.
    """
    import cv2

    from .plate_color import classify_plate_color
    from .vision import PlateDetector, PlateReader, VehicleClassifier, crop, preprocess

    detector = PlateDetector(cfg.detector.weights, cfg.detector.conf_threshold, cfg.detector.device,
                             cfg.detector.imgsz)
    classifier = VehicleClassifier(cfg.detector.vehicle_weights) if cfg.detector.vehicle_weights else None
    reader = PlateReader()
    gate_pass = GatePass(cfg, gate, service, on_outcome)
    frames_dir = Path(cfg.frames_dir)
    frames_dir.mkdir(parents=True, exist_ok=True)

    source = int(video) if str(video).isdigit() else video
    cap = cv2.VideoCapture(source)
    if not cap.isOpened():
        raise FileNotFoundError(f"Cannot open video source '{video}'")
    fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    live = isinstance(source, int) or str(video).startswith(("rtsp://", "http://", "https://"))
    start_time = start_time or datetime.now().replace(microsecond=0)
    stride = max(cfg.detector.frame_stride, 1)
    index, best_conf = 0, -1.0
    try:
        while True:
            if stop is not None and stop.is_set():
                break
            ok, frame = cap.read()
            if not ok:
                if not live:
                    break
                cap = _reopen(cap, source, stop)  # camera dropped: keep retrying, heartbeats show 0 FPS
                continue
            index += 1
            if index % stride:
                continue
            ts = datetime.now().replace(microsecond=0) if live else start_time + timedelta(seconds=index / fps)
            reads, image, vtype, category = [], None, None, None
            dets = detector.detect(frame)
            if dets:
                raw_crop = crop(frame, dets[0])
                text, conf = reader.read(preprocess(raw_crop))
                if text:
                    reads.append((text, conf))
                    category = classify_plate_color(raw_crop).category
                    if classifier and gate == "entry":
                        vtype = classifier.classify(frame, dets[0])
                    if not gate_pass.active:
                        best_conf = -1.0
                    if conf > best_conf:  # keep the clearest frame of this pass
                        best_conf = conf
                        image = str(frames_dir / f"{gate}_{ts:%Y%m%d_%H%M%S}_{index}.jpg")
                        d = dets[0]
                        annotated = frame.copy()
                        cv2.rectangle(annotated, (d.x1, d.y1), (d.x2, d.y2), (0, 255, 0), 2)
                        cv2.putText(annotated, text, (d.x1, max(d.y1 - 8, 12)),
                                    cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 0), 2)
                        cv2.imwrite(image, annotated)
            if stats is not None:
                stats.frame(detected=bool(dets), read=bool(reads))
            gate_pass.observe(reads, ts, image, vtype, category)
        gate_pass.finish()
    finally:
        cap.release()
    return gate_pass.outcomes


def process_video_tracked(video: str, service: ParkingService, cfg: Config, gate: Optional[str] = None,
                          start_time: Optional[datetime] = None,
                          on_outcome: Optional[Callable[[Outcome], None]] = None,
                          stats=None, stop=None) -> list[Outcome]:
    """Multi-vehicle / multi-lane version of `process_video` using object tracking.

    Lanes come from `config.yaml`; without lanes the whole frame is `gate`.
    """
    import cv2
    import numpy as np

    from .plate_color import classify_plate_color
    from .tracking import MultiLaneTracker, TrackObservation
    from .vision import PlateReader, PlateTracker, VehicleClassifier, crop, preprocess

    detector = PlateTracker(cfg.detector.weights, cfg.detector.conf_threshold, cfg.tracking.tracker,
                            cfg.detector.device, cfg.detector.imgsz)
    classifier = VehicleClassifier(cfg.detector.vehicle_weights) if cfg.detector.vehicle_weights else None
    reader = PlateReader()
    tracker = MultiLaneTracker(cfg, service, default_gate=gate, on_outcome=on_outcome)
    frames_dir = Path(cfg.frames_dir)
    frames_dir.mkdir(parents=True, exist_ok=True)

    source = int(video) if str(video).isdigit() else video
    cap = cv2.VideoCapture(source)
    if not cap.isOpened():
        raise FileNotFoundError(f"Cannot open video source '{video}'")
    fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    live = isinstance(source, int) or str(video).startswith(("rtsp://", "http://", "https://"))
    start_time = start_time or datetime.now().replace(microsecond=0)
    stride = max(cfg.detector.frame_stride, 1)
    index = processed = 0
    best: dict[int, float] = {}
    try:
        while True:
            if stop is not None and stop.is_set():
                break
            ok, frame = cap.read()
            if not ok:
                if not live:
                    break
                cap = _reopen(cap, source, stop)  # camera dropped: keep retrying, heartbeats show 0 FPS
                continue
            index += 1
            if index % stride:
                continue
            processed += 1
            ts = datetime.now().replace(microsecond=0) if live else start_time + timedelta(seconds=index / fps)
            observations = []
            for tid, det in detector.track(frame):
                raw_crop = crop(frame, det)
                text, conf = reader.read(preprocess(raw_crop))
                ob = TrackObservation(tid, (det.x1, det.y1, det.x2, det.y2), text, conf)
                if text:
                    ob.plate_category = classify_plate_color(raw_crop).category
                    if classifier:
                        ob.vehicle_type = classifier.classify(frame, det)
                    if conf > best.get(tid, -1.0):
                        best[tid] = conf
                        ob.image = str(frames_dir / f"track{tid}_{ts:%Y%m%d_%H%M%S}_{index}.jpg")
                        annotated = frame.copy()
                        cv2.rectangle(annotated, (det.x1, det.y1), (det.x2, det.y2), (0, 255, 0), 2)
                        cv2.putText(annotated, f"#{tid} {text}", (det.x1, max(det.y1 - 8, 12)),
                                    cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 0), 2)
                        for lane in cfg.lanes:
                            pts = np.array(lane.polygon, dtype=np.int32)
                            cv2.polylines(annotated, [pts], True, (255, 200, 0), 2)
                        cv2.imwrite(ob.image, annotated)
                observations.append(ob)
            if stats is not None:
                stats.frame(detected=bool(observations), read=any(o.text for o in observations))
            tracker.observe(processed, ts, observations)
        tracker.finish()
    finally:
        cap.release()
    return tracker.outcomes

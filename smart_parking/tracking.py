"""Multi-lane, multi-vehicle tracking.

ByteTrack (through Ultralytics) gives every plate a track ID that stays the
same while the vehicle is in view. Each track gets its own voter, so several
cars on one camera are read independently. When a track disappears for
`lost_frames` frames (or has collected enough reads) its plate is decided and
sent to the gate of the lane it was seen in most.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Optional

from .config import Config, LaneConfig
from .parking import Outcome, ParkingService
from .plates import get_validator
from .voting import PlateVoter


@dataclass
class TrackObservation:
    """One tracked plate in one frame."""
    track_id: int
    bbox: tuple[float, float, float, float]   # x1, y1, x2, y2 in pixels
    text: str = ""
    confidence: float = 0.0
    vehicle_type: Optional[str] = None
    plate_category: Optional[str] = None
    image: Optional[str] = None

    @property
    def center(self) -> tuple[float, float]:
        x1, y1, x2, y2 = self.bbox
        return (x1 + x2) / 2, (y1 + y2) / 2


@dataclass
class TrackState:
    voter: PlateVoter
    first_frame: int
    last_frame: int
    last_ts: datetime
    lanes: Counter = field(default_factory=Counter)
    vehicle_types: Counter = field(default_factory=Counter)
    categories: Counter = field(default_factory=Counter)
    best_image: Optional[str] = None
    best_conf: float = -1.0


class MultiLaneTracker:
    def __init__(self, cfg: Config, service: ParkingService, lanes: Optional[list[LaneConfig]] = None,
                 default_gate: Optional[str] = None,
                 on_outcome: Optional[Callable[[Outcome], None]] = None):
        self.cfg, self.service = cfg, service
        self.lanes = cfg.lanes if lanes is None else lanes
        if not self.lanes and default_gate not in ("entry", "exit"):
            raise ValueError("configure lanes in config.yaml or pass a default gate")
        self.default_gate = default_gate
        self.on_outcome = on_outcome or (lambda o: None)
        self.validator = get_validator(cfg.plates.format)
        self.tracks: dict[int, TrackState] = {}
        self.outcomes: list[Outcome] = []
        self.decided: list[dict] = []   # (track_id, lane, gate, plate) for inspection / tests

    def lane_for(self, x: float, y: float) -> Optional[LaneConfig]:
        for lane in self.lanes:
            if lane.contains(x, y):
                return lane
        return None

    def observe(self, frame_index: int, ts: datetime, observations: list[TrackObservation]) -> list[Outcome]:
        """Feed one processed frame's tracked plates. Returns outcomes decided on this frame."""
        for ob in observations:
            st = self.tracks.get(ob.track_id)
            if st is None:
                st = self.tracks[ob.track_id] = TrackState(
                    PlateVoter(self.validator, self.cfg.ocr.min_votes), frame_index, frame_index, ts)
            st.last_frame, st.last_ts = frame_index, ts
            lane = self.lane_for(*ob.center) if self.lanes else None
            if self.lanes and lane is None:
                continue  # outside every lane (e.g. parked cars, the opposite road)
            if lane:
                st.lanes[lane.name] += 1
            if ob.text:
                st.voter.add(ob.text, ob.confidence)
                if ob.confidence > st.best_conf and ob.image:
                    st.best_conf, st.best_image = ob.confidence, ob.image
            if ob.vehicle_type:
                st.vehicle_types[ob.vehicle_type] += 1
            if ob.plate_category and ob.plate_category != "unknown":
                st.categories[ob.plate_category] += 1

        decided = []
        for tid in list(self.tracks):
            st = self.tracks[tid]
            gone = frame_index - st.last_frame >= self.cfg.tracking.lost_frames
            full = st.voter.total_reads >= self.cfg.ocr.max_frames_per_vehicle
            if gone or full:
                out = self._decide(tid)
                if out:
                    decided.append(out)
        return decided

    def finish(self) -> list[Outcome]:
        """Decide every open track (end of video / shutdown)."""
        return [o for o in (self._decide(tid) for tid in list(self.tracks)) if o]

    def _decide(self, track_id: int) -> Optional[Outcome]:
        st = self.tracks.pop(track_id)
        if st.voter.total_reads < self.cfg.tracking.min_reads:
            return None
        if self.lanes:
            if not st.lanes:
                return None
            lane_name = st.lanes.most_common(1)[0][0]
            gate = next(l.gate for l in self.lanes if l.name == lane_name)
        else:
            lane_name, gate = None, self.default_gate
        vote = st.voter.result()
        if gate == "entry":
            vtype = st.vehicle_types.most_common(1)[0][0] if st.vehicle_types else None
            cat = st.categories.most_common(1)[0][0] if st.categories else None
            out = self.service.record_entry(vote, st.last_ts, st.best_image, vtype, cat, lane_name)
        else:
            out = self.service.record_exit(vote, st.last_ts, st.best_image, lane_name)
        out.extra.update({"track_id": track_id, "lane": lane_name, "gate": gate})
        self.decided.append({"track_id": track_id, "lane": lane_name, "gate": gate, "plate": vote.plate})
        self.outcomes.append(out)
        self.on_outcome(out)
        return out

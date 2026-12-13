"""Multi-frame OCR voting.

A single OCR read is unreliable (glare, blur, angle). For each vehicle pass we
collect reads from many frames, validate each one against the plate format,
and let the valid readings vote, weighted by OCR confidence.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional

from .plates import PlateValidator, normalize


@dataclass
class VoteResult:
    plate: Optional[str]       # winning plate, None if nothing valid was read
    confidence: float          # winner's share of the total vote weight (0-1)
    votes: int                 # number of valid reads for the winner
    total_reads: int           # all reads, valid or not
    candidates: dict = field(default_factory=dict)  # plate -> weight
    best_raw: str = ""         # highest-confidence raw read (for review)


class PlateVoter:
    def __init__(self, validator: PlateValidator, min_votes: int = 3):
        self.validator = validator
        self.min_votes = min_votes
        self.reset()

    def reset(self) -> None:
        self._weights: dict[str, float] = defaultdict(float)
        self._counts: dict[str, int] = defaultdict(int)
        self._total_reads = 0
        self._best_raw = ("", -1.0)

    def add(self, text: str, confidence: float) -> None:
        self._total_reads += 1
        raw = normalize(text)
        if confidence > self._best_raw[1]:
            self._best_raw = (raw, confidence)
        match = self.validator.validate(raw)
        if match is None:
            return
        # reads that needed corrections count a little less
        weight = confidence * (0.9 ** match.corrections)
        self._weights[match.plate] += weight
        self._counts[match.plate] += 1

    @property
    def total_reads(self) -> int:
        return self._total_reads

    @property
    def ready(self) -> bool:
        return bool(self._counts) and max(self._counts.values()) >= self.min_votes

    def result(self) -> VoteResult:
        total = sum(self._weights.values())
        if not total:
            return VoteResult(None, 0.0, 0, self._total_reads, {}, self._best_raw[0])
        plate = max(self._weights, key=self._weights.get)
        share = self._weights[plate] / total
        # too few supporting reads lowers confidence
        if self._counts[plate] < self.min_votes:
            share *= self._counts[plate] / self.min_votes
        return VoteResult(
            plate=plate,
            confidence=round(share, 4),
            votes=self._counts[plate],
            total_reads=self._total_reads,
            candidates={k: round(v, 4) for k, v in self._weights.items()},
            best_raw=self._best_raw[0],
        )

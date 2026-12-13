"""Load config.yaml into typed settings."""
from __future__ import annotations

from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Optional

import yaml

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


@dataclass
class FacilityConfig:
    name: str = "Smart Parking"
    capacity: int = 100
    timezone_note: str = "local time"


@dataclass
class VehicleRate:
    rate_per_hour: float = 40.0
    minimum_fee: float = 20.0
    daily_cap: Optional[float] = 300.0


@dataclass
class PeakWindow:
    days: list = field(default_factory=lambda: list(DAYS))
    start: str = "00:00"
    end: str = "00:00"
    multiplier: float = 1.0

    def __post_init__(self):
        self.days = [d.lower()[:3] for d in self.days]
        bad = set(self.days) - set(DAYS)
        if bad:
            raise ValueError(f"Unknown day(s) in peak_hours: {sorted(bad)}")
        self._start = _minutes(self.start)
        self._end = _minutes(self.end)

    def applies(self, day_index: int, minute_of_day: int) -> bool:
        if DAYS[day_index] not in self.days:
            return False
        if self._start <= self._end:
            return self._start <= minute_of_day < self._end
        return minute_of_day >= self._start or minute_of_day < self._end  # crosses midnight


def _minutes(hhmm: str) -> int:
    h, m = str(hhmm).split(":")
    return int(h) * 60 + int(m)


@dataclass
class PricingConfig:
    currency: str = "INR"
    free_minutes: int = 15
    billing_unit_minutes: int = 60
    default_vehicle_type: str = "car"
    vehicle_types: dict = field(default_factory=lambda: {"car": VehicleRate()})
    peak_hours: list = field(default_factory=list)
    ev_discount_percent: float = 0.0

    def __post_init__(self):
        self.vehicle_types = {k: v if isinstance(v, VehicleRate) else VehicleRate(**v)
                              for k, v in self.vehicle_types.items()}
        self.peak_hours = [p if isinstance(p, PeakWindow) else PeakWindow(**p)
                           for p in self.peak_hours]
        if self.default_vehicle_type not in self.vehicle_types:
            raise ValueError("default_vehicle_type must be one of vehicle_types")

    def rate_for(self, vehicle_type: Optional[str]) -> VehicleRate:
        return self.vehicle_types.get(vehicle_type or "", self.vehicle_types[self.default_vehicle_type])


@dataclass
class ReservationConfig:
    early_grace_minutes: int = 30
    late_grace_minutes: int = 60


@dataclass
class PlateConfig:
    format: str = "india"
    min_confidence: float = 0.80


@dataclass
class OcrConfig:
    min_votes: int = 3
    max_frames_per_vehicle: int = 30
    gap_frames: int = 15


@dataclass
class DetectorConfig:
    weights: str = "models/plate_yolo.pt"
    vehicle_weights: Optional[str] = None
    conf_threshold: float = 0.4
    frame_stride: int = 2


@dataclass
class MatchingConfig:
    allow_fuzzy_exit: bool = True


@dataclass
class PaymentConfig:
    upi_vpa: str = ""
    payee_name: str = "Parking"


@dataclass
class ReportConfig:
    out_dir: str = "reports"


@dataclass
class Config:
    database: str = "data/parking.db"
    frames_dir: str = "review_frames"
    facility: FacilityConfig = field(default_factory=FacilityConfig)
    pricing: PricingConfig = field(default_factory=PricingConfig)
    reservations: ReservationConfig = field(default_factory=ReservationConfig)
    plates: PlateConfig = field(default_factory=PlateConfig)
    ocr: OcrConfig = field(default_factory=OcrConfig)
    detector: DetectorConfig = field(default_factory=DetectorConfig)
    matching: MatchingConfig = field(default_factory=MatchingConfig)
    payment: PaymentConfig = field(default_factory=PaymentConfig)
    reports: ReportConfig = field(default_factory=ReportConfig)




def load_config(path: str | Path = "config.yaml") -> Config:
    """Read a YAML config file; missing keys fall back to defaults."""
    path = Path(path)
    raw = (yaml.safe_load(path.read_text()) if path.exists() else None) or {}
    kwargs = {}
    for f in fields(Config):
        if f.name not in raw:
            continue
        value = raw[f.name]
        if isinstance(value, dict):
            cls = f.default_factory
            unknown = set(value) - {x.name for x in fields(cls)}
            if unknown:
                raise ValueError(f"Unknown keys in '{f.name}' config: {sorted(unknown)}")
            value = cls(**value)
        kwargs[f.name] = value
    unknown = set(raw) - {f.name for f in fields(Config)}
    if unknown:
        raise ValueError(f"Unknown config sections: {sorted(unknown)}")
    return Config(**kwargs)

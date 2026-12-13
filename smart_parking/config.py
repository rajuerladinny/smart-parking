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
    device: str = ""                  # "" = auto, "cpu", "0" (first GPU), "mps"
    imgsz: int = 640                  # inference size; must match the size an exported model was built for


@dataclass
class MatchingConfig:
    allow_fuzzy_exit: bool = True


def secret(value: Optional[str]) -> str:
    """Config values written as `env:NAME` are read from the environment,
    so API keys never have to be committed in config.yaml."""
    import os

    if value and str(value).startswith("env:"):
        return os.environ.get(str(value)[4:], "")
    return value or ""


@dataclass
class PaymentConfig:
    upi_vpa: str = ""
    payee_name: str = "Parking"
    gateway: str = "none"                 # none | razorpay
    razorpay_key_id: str = "env:RAZORPAY_KEY_ID"
    razorpay_key_secret: str = "env:RAZORPAY_KEY_SECRET"
    webhook_secret: str = "env:PAYMENT_WEBHOOK_SECRET"
    public_url: str = "http://localhost:8000"   # used for payment-link callbacks
    low_balance_alert: float = 100.0      # warn wallet owners below this balance


@dataclass
class NotificationConfig:
    channels: list = field(default_factory=lambda: ["log"])  # log | webhook | sms | whatsapp
    webhook_url: str = ""
    twilio_account_sid: str = "env:TWILIO_ACCOUNT_SID"
    twilio_auth_token: str = "env:TWILIO_AUTH_TOKEN"
    sms_from: str = "env:TWILIO_SMS_FROM"
    whatsapp_from: str = "env:TWILIO_WHATSAPP_FROM"
    operator_phone: str = ""              # receives alerts (blacklisted vehicles, facility full)
    reminder_minutes_before: int = 30
    max_attempts: int = 5


@dataclass
class LaneConfig:
    """A lane drawn on the camera image. `polygon` is a list of [x, y] pixel points."""
    name: str
    gate: str                       # entry | exit
    polygon: list = field(default_factory=list)

    def __post_init__(self):
        if self.gate not in ("entry", "exit"):
            raise ValueError(f"lane '{self.name}': gate must be entry or exit")
        if len(self.polygon) < 3:
            raise ValueError(f"lane '{self.name}': polygon needs at least 3 points")

    def contains(self, x: float, y: float) -> bool:
        """Ray-casting point-in-polygon test."""
        inside = False
        pts = self.polygon
        j = len(pts) - 1
        for i in range(len(pts)):
            xi, yi = pts[i]
            xj, yj = pts[j]
            if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-9) + xi:
                inside = not inside
            j = i
        return inside


@dataclass
class TrackingConfig:
    tracker: str = "bytetrack.yaml"   # Ultralytics tracker config (bytetrack.yaml or botsort.yaml)
    lost_frames: int = 20             # processed frames a track may be missing before it is decided
    min_reads: int = 2                # tracks with fewer OCR reads are treated as noise


@dataclass
class ForecastConfig:
    horizon_hours: int = 12
    history_days: int = 28
    full_threshold: float = 0.95      # "full" means this share of capacity


@dataclass
class SecurityConfig:
    auth_required: bool = False          # turn on operator logins + API keys
    auth_database: str = "data/control.db"   # users, sessions, API keys, audit log (shared by all sites)
    session_hours: int = 12


@dataclass
class SiteConfig:
    """One car park in a multi-site deployment. Unset values inherit the top-level config."""
    id: str
    name: str
    database: str
    capacity: Optional[int] = None
    upi_vpa: Optional[str] = None
    frames_dir: Optional[str] = None

    def __post_init__(self):
        import re
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", self.id):
            raise ValueError(f"site id '{self.id}' must be lowercase letters, digits, - or _")


@dataclass
class HealthConfig:
    """Camera health as seen by the server (from heartbeats)."""
    camera_dark_after_seconds: int = 90    # no heartbeat for this long = camera dark (alert)
    min_fps: float = 3.0                   # below this a camera is "degraded"
    check_interval_seconds: int = 15


@dataclass
class EdgeConfig:
    """Settings for `python -m smart_parking edge` on a device beside the barrier."""
    server_url: str = ""                    # central server, e.g. https://parking.example.com
    api_key: str = "env:SMART_PARKING_API_KEY"
    site: str = ""                          # site id on the server (multi-site deployments)
    camera_id: str = ""                     # defaults to the device hostname
    outbox: str = "data/edge_outbox.db"     # events wait here while the network is down
    heartbeat_seconds: int = 30
    flush_seconds: int = 5
    offline_entry: str = "open"             # open | hold: barrier action at entry while offline
    offline_exit: str = "hold"              # hold = attendant lets the car out; fee is settled later
    upload_images: bool = True              # send the best frame so the review queue can show it
    request_timeout: float = 5.0

    def __post_init__(self):
        for name in ("offline_entry", "offline_exit"):
            if getattr(self, name) not in ("open", "hold"):
                raise ValueError(f"edge.{name} must be 'open' or 'hold'")


@dataclass
class ReportConfig:
    out_dir: str = "reports"
    insights_days: int = 28                 # period covered by the insights report
    schedule: str = "off"                   # off | daily | weekly
    send_at: str = "07:00"                  # local time the scheduled report goes out
    weekday: str = "mon"                    # for weekly reports
    email_to: list = field(default_factory=list)
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = "env:SMTP_USER"
    smtp_password: str = "env:SMTP_PASSWORD"
    smtp_from: str = ""
    smtp_starttls: bool = True

    def __post_init__(self):
        if self.schedule not in ("off", "daily", "weekly"):
            raise ValueError("reports.schedule must be off, daily or weekly")
        self.weekday = self.weekday.lower()[:3]
        if self.weekday not in DAYS:
            raise ValueError("reports.weekday must be a day name")
        _minutes(self.send_at)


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
    tracking: TrackingConfig = field(default_factory=TrackingConfig)
    forecast: ForecastConfig = field(default_factory=ForecastConfig)
    notifications: NotificationConfig = field(default_factory=NotificationConfig)
    security: SecurityConfig = field(default_factory=SecurityConfig)
    health: HealthConfig = field(default_factory=HealthConfig)
    edge: EdgeConfig = field(default_factory=EdgeConfig)
    lanes: list = field(default_factory=list)
    sites: list = field(default_factory=list)

    def __post_init__(self):
        self.sites = [x if isinstance(x, SiteConfig) else SiteConfig(**x) for x in self.sites or []]
        ids = [x.id for x in self.sites]
        if len(ids) != len(set(ids)):
            raise ValueError("site ids must be unique")
        self.lanes = [l if isinstance(l, LaneConfig) else LaneConfig(**l) for l in self.lanes or []]
        names = [l.name for l in self.lanes]
        if len(names) != len(set(names)):
            raise ValueError("lane names must be unique")




def load_config(path: str | Path = "config.yaml") -> Config:
    """Read a YAML config file; missing keys fall back to defaults."""
    path = Path(path)
    raw = (yaml.safe_load(path.read_text()) if path.exists() else None) or {}
    kwargs = {}
    for f in fields(Config):
        if f.name not in raw:
            continue
        value = raw[f.name]
        if isinstance(value, dict) and f.name not in ("lanes", "sites"):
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


def site_configs(cfg: Config) -> dict[str, Config]:
    """Per-site configs. Without `sites:` there is a single site called 'main'."""
    import copy

    if not cfg.sites:
        return {"main": cfg}
    out = {}
    for site in cfg.sites:
        c = copy.deepcopy(cfg)
        c.database = site.database
        c.facility.name = site.name
        if site.capacity is not None:
            c.facility.capacity = site.capacity
        if site.upi_vpa:
            c.payment.upi_vpa = site.upi_vpa
        c.frames_dir = site.frames_dir or f"{cfg.frames_dir}/{site.id}"
        out[site.id] = c
    return out

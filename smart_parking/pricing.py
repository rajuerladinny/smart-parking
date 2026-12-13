"""Fee calculation with vehicle types, peak hours, daily caps, EV discount
and prepaid (booking) credit. Every fee comes with an itemised breakdown so
the driver and the dashboard can see exactly how it was computed."""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from .config import PricingConfig

MINUTES_PER_DAY = 24 * 60


@dataclass
class FeeBreakdown:
    minutes: float
    vehicle_type: str
    units: int = 0
    base: float = 0.0            # units x hourly rate, no surcharges
    peak_surcharge: float = 0.0
    cap_savings: float = 0.0     # reduction from the daily cap
    minimum_adjustment: float = 0.0
    ev_discount: float = 0.0
    prepaid_credit: float = 0.0
    total: float = 0.0
    notes: list = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        for k, v in d.items():
            if isinstance(v, float):
                d[k] = round(v, 2)
        return d


def duration_minutes(entry: datetime, exit_: datetime) -> float:
    if exit_ < entry:
        raise ValueError("exit time is before entry time")
    return (exit_ - entry).total_seconds() / 60.0


def peak_multiplier(cfg: PricingConfig, at: datetime) -> float:
    minute = at.hour * 60 + at.minute
    return max((p.multiplier for p in cfg.peak_hours if p.applies(at.weekday(), minute)), default=1.0)


def calculate_fee(cfg: PricingConfig, entry: datetime, exit_: datetime,
                  vehicle_type: Optional[str] = None, is_ev: bool = False,
                  prepaid: float = 0.0, pass_holder: bool = False) -> FeeBreakdown:
    vtype = vehicle_type if vehicle_type in cfg.vehicle_types else cfg.default_vehicle_type
    rate = cfg.rate_for(vtype)
    minutes = duration_minutes(entry, exit_)
    fb = FeeBreakdown(minutes=minutes, vehicle_type=vtype)

    if pass_holder:
        fb.notes.append("Monthly pass / whitelist: no charge")
        return fb
    if minutes <= cfg.free_minutes:
        fb.notes.append(f"Within {cfg.free_minutes} free minutes")
        return fb

    unit = cfg.billing_unit_minutes
    unit_price = rate.rate_per_hour * unit / 60.0
    fb.units = math.ceil(minutes / unit)

    blocks: dict[int, float] = {}
    for i in range(fb.units):
        start = entry + timedelta(minutes=i * unit)
        mult = peak_multiplier(cfg, start)
        fb.base += unit_price
        fb.peak_surcharge += unit_price * (mult - 1)
        block = (i * unit) // MINUTES_PER_DAY
        blocks[block] = blocks.get(block, 0.0) + unit_price * mult

    gross = fb.base + fb.peak_surcharge
    capped = sum(min(v, rate.daily_cap) if rate.daily_cap else v for v in blocks.values())
    fb.cap_savings = gross - capped
    if fb.cap_savings > 0:
        fb.notes.append(f"Daily cap of {rate.daily_cap:g} applied")

    amount = capped
    if amount < rate.minimum_fee:
        fb.minimum_adjustment = rate.minimum_fee - amount
        amount = rate.minimum_fee

    if is_ev and cfg.ev_discount_percent:
        fb.ev_discount = amount * cfg.ev_discount_percent / 100
        amount -= fb.ev_discount
        fb.notes.append(f"EV discount {cfg.ev_discount_percent:g}%")

    if prepaid:
        fb.prepaid_credit = min(prepaid, amount)
        amount -= fb.prepaid_credit
        fb.notes.append(f"Prepaid booking credit {fb.prepaid_credit:.2f}")

    fb.total = round(max(amount, 0.0), 2)
    return fb

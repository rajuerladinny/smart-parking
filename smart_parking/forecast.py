"""Occupancy forecasting.

Model (simple, explainable, no ML dependencies):
1. Rebuild hourly occupancy for the last `history_days` from ticket entry/exit times.
2. Build a profile: typical occupancy for each (weekday, hour), with its spread.
3. Forecast = profile for the coming hours + today's deviation from the profile,
   fading out over a few hours (today's surprise matters now, less so later).
4. If there isn't enough history yet, fall back to extrapolating the last two
   hours' net flow (arrivals minus departures).

Each point carries an 80% range, and we report when the car park is expected
to be full.
"""
from __future__ import annotations

import math
import sqlite3
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timedelta
from statistics import mean, pstdev
from typing import Optional

from .config import Config

Z80 = 1.28          # z-score for an 80% interval
DECAY = 0.8         # how fast today's deviation fades per hour
MIN_SAMPLES = 3     # profile slots need this many past days to be trusted


def _floor_hour(t: datetime) -> datetime:
    return t.replace(minute=0, second=0, microsecond=0)


def occupancy_series(conn: sqlite3.Connection, start: datetime, end: datetime,
                     step: timedelta = timedelta(hours=1)) -> list[tuple[datetime, int]]:
    """Number of parked vehicles at each step between start and end (inclusive)."""
    s, e = start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")
    rows = conn.execute(
        "SELECT entry_time, exit_time FROM tickets WHERE entry_time <= ? AND (exit_time IS NULL OR exit_time > ?)",
        (e, s)).fetchall()
    entries = sorted(r[0] for r in rows)
    exits = sorted(r[1] for r in rows if r[1])
    out, t = [], start
    while t <= end:
        ts = t.isoformat(timespec="seconds")
        out.append((t, bisect_right(entries, ts) - bisect_right(exits, ts)))
        t += step
    return out


def _day_type(t: datetime) -> str:
    return "weekend" if t.weekday() >= 5 else "weekday"


def build_profile(series: list[tuple[datetime, int]], exclude_day: Optional[datetime] = None
                  ) -> dict[tuple, list[int]]:
    """Typical occupancy per hour at three levels of detail: exact weekday,
    weekday/weekend, and all days. The most specific level with enough history
    is used (exact weekday needs several weeks, so it captures e.g. busy Fridays)."""
    prof: dict[tuple, list[int]] = defaultdict(list)
    for t, occ in series:
        if exclude_day and t.date() == exclude_day.date():
            continue
        prof[("dow", t.weekday(), t.hour)].append(occ)
        prof[("type", _day_type(t), t.hour)].append(occ)
        prof[("all", t.hour)].append(occ)
    return prof


WEEKDAY_MIN_WEEKS = 6


def _slot(prof, t: datetime) -> Optional[tuple[float, float]]:
    vals = prof.get(("dow", t.weekday(), t.hour), [])
    if len(vals) < WEEKDAY_MIN_WEEKS:
        vals = prof.get(("type", _day_type(t), t.hour), [])
    if len(vals) < MIN_SAMPLES:
        vals = prof.get(("all", t.hour), [])
    if len(vals) < MIN_SAMPLES:
        return None
    return mean(vals), pstdev(vals)


def _profile_at(prof, t: datetime) -> Optional[float]:
    """Profile value at an exact time, interpolated between hours."""
    a, b = _slot(prof, _floor_hour(t)), _slot(prof, _floor_hour(t) + timedelta(hours=1))
    if a is None or b is None:
        return None
    frac = t.minute / 60
    return a[0] * (1 - frac) + b[0] * frac


def forecast(conn: sqlite3.Connection, cfg: Config, now: Optional[datetime] = None) -> dict:
    now = (now or datetime.now()).replace(microsecond=0)
    fc = cfg.forecast
    cap = cfg.facility.capacity
    start = _floor_hour(now) - timedelta(days=fc.history_days)
    first = conn.execute("SELECT MIN(entry_time) FROM tickets").fetchone()[0]
    if first:  # days before the system went live would look like an empty car park
        first_day = datetime.fromisoformat(first).replace(hour=0, minute=0, second=0, microsecond=0)
        start = max(start, first_day + timedelta(days=1))
    series = occupancy_series(conn, start, _floor_hour(now))
    prof = build_profile(series, exclude_day=now)
    history_days = len({t.date() for t, _ in series if t.date() != now.date()})

    current = occupancy_series(conn, now, now)[0][1]
    expected_now = _profile_at(prof, now)
    method = "profile" if expected_now is not None else "trend"

    if method == "trend":
        two_h = (now - timedelta(hours=2)).isoformat(timespec="seconds")
        n = now.isoformat(timespec="seconds")
        n_in = conn.execute("SELECT COUNT(*) FROM tickets WHERE entry_time > ? AND entry_time <= ?",
                            (two_h, n)).fetchone()[0]
        n_out = conn.execute("SELECT COUNT(*) FROM tickets WHERE exit_time > ? AND exit_time <= ?",
                             (two_h, n)).fetchone()[0]
        rate = (n_in - n_out) / 2.0

    points = []
    level = float(current)
    for h in range(1, fc.horizon_hours + 1):
        t = _floor_hour(now) + timedelta(hours=h)
        if method == "profile":
            slot = _slot(prof, t)
            if slot is None:  # gap in the profile: carry the last value
                pred, sd = (points[-1]["predicted"] if points else current), 3.0
            else:
                m, sd = slot
                pred = m + (current - expected_now) * DECAY ** h
            sd = max(sd, 1.0)
        else:
            level += rate * (0.7 ** (h - 1))
            pred, sd = level, 2.0 + 1.5 * h
        booked = conn.execute(
            "SELECT COUNT(*) FROM reservations WHERE status='booked' AND start_time <= ? AND end_time > ?",
            (t.isoformat(), t.isoformat())).fetchone()[0]
        pred = min(max(pred, 0.0), cap)
        points.append({
            "time": t.isoformat(timespec="minutes"),
            "predicted": round(pred, 1),
            "low": round(max(pred - Z80 * sd, 0.0), 1),
            "high": round(min(pred + Z80 * sd, cap), 1),
            "bookings": booked,
        })

    threshold = cap * fc.full_threshold
    full_at = next((p["time"] for p in points if p["predicted"] >= threshold), None)
    peak = max(points, key=lambda p: p["predicted"]) if points else None
    recent = occupancy_series(conn, _floor_hour(now) - timedelta(hours=fc.horizon_hours), _floor_hour(now))
    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "method": method,
        "history_days": history_days,
        "capacity": cap,
        "current": current,
        "expected_now": None if expected_now is None else round(expected_now, 1),
        "points": points,
        "recent": [{"time": t.isoformat(timespec="minutes"), "occupancy": o} for t, o in recent]
                  + [{"time": now.isoformat(timespec="minutes"), "occupancy": current}],
        "full_at": full_at,
        "peak": peak,
    }


def backtest(conn: sqlite3.Connection, cfg: Config, at: datetime) -> float:
    """Mean absolute error of a forecast made at `at` against what actually happened."""
    f = forecast(conn, cfg, at)
    actual = dict(occupancy_series(conn, _floor_hour(at) + timedelta(hours=1),
                                   _floor_hour(at) + timedelta(hours=cfg.forecast.horizon_hours)))
    errs = [abs(p["predicted"] - actual[datetime.fromisoformat(p["time"])]) for p in f["points"]
            if datetime.fromisoformat(p["time"]) in actual]
    return sum(errs) / len(errs) if errs else math.nan

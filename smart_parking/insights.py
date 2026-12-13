"""Insights: what happened over a period, and what to change.

``analytics()`` answers the questions an operator asks every week:

* how much each parking slot earned per hour it was available (revenue per slot-hour)
* how full the car park was (utilisation) and when demand peaks (day x hour heatmap)
* how long people stay (dwell-time distribution, median, 90th percentile)
* how many bookings were no-shows, how many cars were turned away, how often reads needed review

``recommendations()`` turns that into concrete pricing and policy suggestions,
each with the evidence behind it and the config change to make. They are
suggestions for a person to approve, never applied automatically.
"""
from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Optional

from .config import DAYS, Config
from .forecast import occupancy_series

DWELL_BUCKETS = [(0, 30, "< 30 min"), (30, 60, "30-60 min"), (60, 120, "1-2 h"), (120, 240, "2-4 h"),
                 (240, 480, "4-8 h"), (480, 10 ** 9, "8 h +")]
DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _period(now: datetime, days: int) -> tuple[datetime, datetime]:
    end = now.replace(minute=0, second=0, microsecond=0)
    start = (end - timedelta(days=days)).replace(hour=0)
    return start, end


def _percentile(values: list[float], p: float) -> Optional[float]:
    if not values:
        return None
    s = sorted(values)
    return s[min(len(s) - 1, int(round(p * (len(s) - 1))))]


def _hhmm(minutes: float) -> str:
    m = int(round(minutes))
    return f"{m // 60:02d}:{m % 60:02d}"


def analytics(conn, cfg: Config, now: Optional[datetime] = None, days: int = 28) -> dict:
    now = (now or datetime.now()).replace(microsecond=0)
    start, end = _period(now, days)
    first = conn.execute("SELECT MIN(entry_time) FROM tickets").fetchone()[0]
    if first and datetime.fromisoformat(first) > start:  # don't count days before go-live as empty
        start = datetime.fromisoformat(first).replace(hour=0, minute=0, second=0)
    s, e = start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")
    cap = max(cfg.facility.capacity, 1)
    hours = max((end - start).total_seconds() / 3600, 1e-9)

    exited = conn.execute(
        "SELECT duration_minutes, fee, payment_status, vehicle_type, access_type, plate_category FROM tickets "
        "WHERE exit_time >= ? AND exit_time < ?", (s, e)).fetchall()
    entries = conn.execute("SELECT COUNT(*) FROM tickets WHERE entry_time >= ? AND entry_time < ?",
                           (s, e)).fetchone()[0]
    billed = sum(r["fee"] or 0 for r in exited)
    collected = sum(r["fee"] or 0 for r in exited if r["payment_status"] == "paid")

    # occupancy every 15 minutes: utilisation, heatmap, when the car park filled
    series = occupancy_series(conn, start, end, timedelta(minutes=15)) if first and end > start else []
    occ_hours = sum(o for _, o in series) * 0.25
    heat_sum, heat_n = defaultdict(float), defaultdict(int)
    by_day: dict = defaultdict(list)
    for t, o in series:
        heat_sum[(t.weekday(), t.hour)] += o
        heat_n[(t.weekday(), t.hour)] += 1
        by_day[t.date()].append((t, o))
    heatmap = [[round(heat_sum[(d, h)] / heat_n[(d, h)] / cap, 3) if heat_n[(d, h)] else None
                for h in range(24)] for d in range(7)]
    full_level = cfg.forecast.full_threshold * cap
    full_days = []
    for day, pts in sorted(by_day.items()):
        if day == end.date() and end.hour < 23:
            continue  # today is not over: it can't tell us whether the day fills
        hit = next((t for t, o in pts if o >= full_level), None)
        peak = max(o for _, o in pts)
        full_days.append({"date": day.isoformat(), "weekday": day.weekday(), "peak": peak,
                          "peak_share": round(peak / cap, 3), "filled_at": hit.strftime("%H:%M") if hit else None})
    peak_cell = max(((d, h) for d in range(7) for h in range(24) if heatmap[d][h] is not None),
                    key=lambda dh: heatmap[dh[0]][dh[1]], default=None)

    durations = [r["duration_minutes"] for r in exited if r["duration_minutes"] is not None]
    dwell = [{"bucket": label, "vehicles": sum(1 for d in durations if lo <= d < hi)}
             for lo, hi, label in DWELL_BUCKETS]

    mix: dict = defaultdict(lambda: {"vehicles": 0, "revenue": 0.0})
    for r in exited:
        m = mix[r["vehicle_type"] or "unknown"]
        m["vehicles"] += 1
        m["revenue"] = round(m["revenue"] + (r["fee"] or 0), 2)
    access: dict = defaultdict(int)
    for r in exited:
        access[r["access_type"]] += 1

    res = conn.execute(
        "SELECT status, COUNT(*) FROM reservations WHERE start_time >= ? AND start_time < ? GROUP BY status",
        (s, e)).fetchall()
    res_counts = {r[0]: r[1] for r in res}
    due = sum(res_counts.get(k, 0) for k in ("checked_in", "completed", "expired"))
    turned_away = conn.execute(
        "SELECT COUNT(*) FROM events WHERE kind='denied' AND message LIKE 'Facility full%' AND ts >= ? AND ts < ?",
        (s, e)).fetchone()[0]
    reviews = conn.execute("SELECT COUNT(*) FROM review_queue WHERE created_at >= ? AND created_at < ?",
                           (s, e)).fetchone()[0]
    capped = 0
    for r in exited:
        rate = cfg.pricing.rate_for(r["vehicle_type"])
        if rate.daily_cap and r["fee"] and abs(r["fee"] - rate.daily_cap) < 0.01:
            capped += 1

    return {
        "period": {"start": s, "end": e, "days": round(hours / 24, 1)},
        "capacity": cap, "currency": cfg.pricing.currency,
        "entries": entries, "exits": len(exited),
        "revenue": {"billed": round(billed, 2), "collected": round(collected, 2),
                    "per_slot_hour": round(billed / (cap * hours), 2),
                    "per_vehicle": round(billed / len(exited), 2) if exited else 0.0,
                    "collection_rate": round(collected / billed, 3) if billed else None},
        "utilisation": round(occ_hours / (cap * hours), 3),
        "dwell": {"buckets": dwell, "median_minutes": _percentile(durations, 0.5),
                  "p90_minutes": _percentile(durations, 0.9),
                  "mean_minutes": round(statistics.fmean(durations), 1) if durations else None},
        "peak": {"heatmap": heatmap, "busiest": {"day": DAY_NAMES[peak_cell[0]], "hour": peak_cell[1],
                                                 "share": heatmap[peak_cell[0]][peak_cell[1]]} if peak_cell else None,
                 "days": full_days,
                 "days_full": sum(1 for d in full_days if d["filled_at"])},
        "vehicle_mix": dict(mix), "access_mix": dict(access),
        "bookings": {"total": sum(res_counts.values()), "by_status": res_counts,
                     "no_show_rate": round(res_counts.get("expired", 0) / due, 3) if due else None},
        "turned_away": turned_away,
        "review_rate": round(reviews / max(entries + len(exited), 1), 3),
        "hit_daily_cap": capped,
    }


def _peak_multiplier(cfg: Config, weekday: int, minute: int) -> float:
    m = 1.0
    for w in cfg.pricing.peak_hours:
        if w.applies(weekday, minute):
            m = max(m, w.multiplier)
    return m


def recommendations(conn, cfg: Config, now: Optional[datetime] = None, days: int = 28,
                    a: Optional[dict] = None) -> list[dict]:
    """Pricing and policy suggestions with the evidence for each. Nothing is applied automatically."""
    a = a or analytics(conn, cfg, now, days)
    recs: list[dict] = []
    if not (a["entries"] or a["exits"] or a["bookings"]["total"]):
        return recs
    cap = a["capacity"]
    days_seen = defaultdict(list)
    for d in a["peak"]["days"]:
        days_seen[d["weekday"]].append(d)

    # 1. days that fill up: raise the price before they fill so late drivers still find a space
    for wd, ds in sorted(days_seen.items()):
        filled = [d for d in ds if d["filled_at"]]
        if len(ds) < 2 or len(filled) / len(ds) < 0.5:
            continue
        times = sorted(int(d["filled_at"][:2]) * 60 + int(d["filled_at"][3:]) for d in filled)
        typical = statistics.median(times)
        window_start = max(0, int(typical // 60) - 1) * 60
        current = _peak_multiplier(cfg, wd, int(typical))
        suggested = round(min(current + 0.25, 3.0), 2)
        recs.append({
            "id": f"raise-peak-{DAYS[wd]}", "kind": "pricing", "priority": "high",
            "title": f"{DAY_NAMES[wd]}s fill up: raise the price from {_hhmm(window_start)}",
            "detail": (f"The car park reached {cfg.forecast.full_threshold:.0%} on {len(filled)} of the last {len(ds)} "
                       f"{DAY_NAMES[wd]}s, typically at {_hhmm(typical)}. A higher rate from an hour earlier "
                       f"nudges long stays elsewhere so late arrivals still find a space"
                       + (f"; {a['turned_away']} cars were turned away in the period." if a["turned_away"] else ".")),
            "evidence": {"days_full": len(filled), "days_seen": len(ds), "typical_fill_time": _hhmm(typical),
                         "current_multiplier": current},
            "change": {"pricing.peak_hours": {"days": [DAYS[wd]], "start": _hhmm(window_start),
                                              "end": _hhmm(min(typical + 240, 23 * 60 + 59)),
                                              "multiplier": suggested}},
        })

    # 2. peak windows that never get busy: the surcharge just annoys customers
    for w in cfg.pricing.peak_hours:
        if w.multiplier <= 1.0:
            continue
        cells = [a["peak"]["heatmap"][DAYS.index(d)][h] for d in w.days for h in range(24)
                 if w.applies(DAYS.index(d), h * 60 + 30) and a["peak"]["heatmap"][DAYS.index(d)][h] is not None]
        if len(cells) >= 2 and statistics.fmean(cells) < 0.5:
            recs.append({
                "id": f"lower-peak-{w.start}-{w.end}", "kind": "pricing", "priority": "medium",
                "title": f"The {w.start}-{w.end} peak surcharge isn't matched by demand",
                "detail": (f"Average occupancy in that window was only {statistics.fmean(cells):.0%}. "
                           f"Lowering the x{w.multiplier:g} multiplier, or moving the window, would be fairer "
                           "and may attract more visitors."),
                "evidence": {"avg_occupancy": round(statistics.fmean(cells), 3), "multiplier": w.multiplier},
                "change": {"pricing.peak_hours": {"days": w.days, "start": w.start, "end": w.end,
                                                  "multiplier": round(max(1.0, w.multiplier - 0.25), 2)}},
            })

    # 3. quiet hours: an off-peak offer fills idle slots
    quiet = [(d, h) for d in range(7) for h in range(8, 20)
             if a["peak"]["heatmap"][d][h] is not None and a["peak"]["heatmap"][d][h] < 0.25]
    if len(quiet) >= 12 and a["utilisation"] < 0.5:
        by_day = defaultdict(list)
        for d, h in quiet:
            by_day[d].append(h)
        worst = max(by_day.items(), key=lambda kv: len(kv[1]))
        recs.append({
            "id": "off-peak-offer", "kind": "pricing", "priority": "low",
            "title": "Daytime hours sit mostly empty: try an off-peak rate",
            "detail": (f"{len(quiet)} daytime hour slots a week average under 25% full "
                       f"(most on {DAY_NAMES[worst[0]]}). Overall utilisation was {a['utilisation']:.0%}. "
                       "A discount in those hours, or monthly passes for nearby offices, would use idle space."),
            "evidence": {"quiet_hour_slots": len(quiet), "utilisation": a["utilisation"]},
            "change": {"pricing.peak_hours": {"days": [DAYS[worst[0]]],
                                              "start": _hhmm(min(worst[1]) * 60), "end": _hhmm((max(worst[1]) + 1) * 60),
                                              "multiplier": 0.8}},
        })

    # 4. bookings that never show up hold slots others could use
    rate = a["bookings"]["no_show_rate"]
    if rate is not None and rate >= 0.15 and a["bookings"]["total"] >= 5:
        recs.append({
            "id": "no-shows", "kind": "policy", "priority": "medium",
            "title": f"{rate:.0%} of bookings were no-shows",
            "detail": ("Each no-show held a slot that a walk-in could have paid for. Shorten the late grace "
                       f"period (now {cfg.reservations.late_grace_minutes} min) so held slots are released sooner."),
            "evidence": {"no_show_rate": rate, "bookings": a["bookings"]["total"]},
            "change": {"reservations.late_grace_minutes": max(15, cfg.reservations.late_grace_minutes // 2)},
        })

    # 5. daily cap reached often: long stays are cheaper than they look
    if a["exits"] >= 20 and a["hit_daily_cap"] / a["exits"] >= 0.1:
        share = a["hit_daily_cap"] / a["exits"]
        recs.append({
            "id": "daily-cap", "kind": "pricing", "priority": "low",
            "title": f"{share:.0%} of stays hit the daily cap",
            "detail": ("Many vehicles stay all day for the capped price. If the car park fills, raising the cap or "
                       "selling monthly passes to these regulars frees space for shorter, higher-value visits."),
            "evidence": {"capped_stays": a["hit_daily_cap"], "exits": a["exits"]},
            "change": None,
        })

    # 6. too many reads need a person
    if a["review_rate"] >= 0.08 and a["entries"] >= 20:
        recs.append({
            "id": "review-load", "kind": "operations", "priority": "medium",
            "title": f"{a['review_rate']:.0%} of gate events needed manual review",
            "detail": ("Check camera angle, lighting and focus on the gates with the most reviews (Cameras panel "
                       "shows read rate per camera). Fine-tuning the plate model on your own footage also helps."),
            "evidence": {"review_rate": a["review_rate"]},
            "change": None,
        })

    order = {"high": 0, "medium": 1, "low": 2}
    return sorted(recs, key=lambda r: order[r["priority"]])

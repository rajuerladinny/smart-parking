import random
from datetime import datetime, timedelta

from smart_parking.db import connect
from smart_parking.forecast import backtest, forecast, occupancy_series
from smart_parking.parking import ParkingService, manual_vote


def fill_history(svc, days, per_day=60, seed=1, base=datetime(2026, 11, 2)):
    """Each day: cars arrive 08:00-16:00 and stay 2-4h -> midday peak."""
    rng = random.Random(seed)
    n = 0
    for d in range(days):
        day = base + timedelta(days=d)
        for i in range(per_day):
            plate = f"MH{(n % 99) + 1:02d}AB{n % 10000:04d}"
            n += 1
            t_in = day.replace(hour=8) + timedelta(minutes=rng.randint(0, 480))
            svc.record_entry(manual_vote(plate), t_in)
            svc.record_exit(manual_vote(plate), t_in + timedelta(minutes=rng.randint(120, 240)))
    return base + timedelta(days=days)


def test_occupancy_series(svc):
    svc.record_entry(manual_vote("MH12AB1234"), datetime(2026, 12, 1, 9))
    svc.record_exit(manual_vote("MH12AB1234"), datetime(2026, 12, 1, 11, 30))
    s = dict(occupancy_series(svc.conn, datetime(2026, 12, 1, 8), datetime(2026, 12, 1, 12)))
    assert [s[datetime(2026, 12, 1, h)] for h in (8, 9, 10, 11, 12)] == [0, 1, 1, 1, 0]


def test_profile_forecast_is_accurate(cfg):
    cfg.facility.capacity = 200
    svc = ParkingService(connect(":memory:"), cfg)
    end = fill_history(svc, 21)
    # forecast made at 09:00 on a day that already happened in the data
    mae = backtest(svc.conn, cfg, end - timedelta(days=2) + timedelta(hours=9))
    assert mae < 5
    f = forecast(svc.conn, cfg, end - timedelta(days=2) + timedelta(hours=9))
    assert f["method"] == "profile" and f["history_days"] >= 15
    peak = max(f["points"], key=lambda p: p["predicted"])
    assert 11 <= int(peak["time"][11:13]) <= 15        # midday peak
    assert all(p["low"] <= p["predicted"] <= p["high"] for p in f["points"])


def test_full_at_warning(cfg):
    cfg.facility.capacity = 25
    svc = ParkingService(connect(":memory:"), cfg)
    end = fill_history(svc, 14, per_day=60)
    f = forecast(svc.conn, cfg, end - timedelta(days=1) + timedelta(hours=8))
    assert f["full_at"] is not None


def test_trend_fallback_without_history(svc, cfg):
    now = datetime(2026, 12, 14, 10)
    for i in range(3):
        svc.record_entry(manual_vote(f"MH12AB12{i:02d}"), now - timedelta(minutes=30 + i))
    f = forecast(svc.conn, cfg, now)
    assert f["method"] == "trend" and f["current"] == 3
    assert len(f["points"]) == cfg.forecast.horizon_hours

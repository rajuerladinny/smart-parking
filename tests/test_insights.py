"""Analytics, pricing recommendations and the scheduled insights report."""
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from smart_parking import insight_report
from smart_parking.api import create_app
from smart_parking.config import ReportConfig
from smart_parking.db import connect
from smart_parking.insights import analytics, recommendations
from smart_parking.parking import ParkingService, manual_vote

from conftest import MON

PLATES = ["MH12AB1234", "KA01MN4321", "DL3CAF0001", "TN09BC5555"]


def fill_mondays(svc, weeks=3, full_at=9):
    """Each Monday the 3-slot car park fills at `full_at` and a 4th car is turned away."""
    for w in range(weeks):
        day = MON - timedelta(days=7 * (weeks - w))
        for i, p in enumerate(PLATES[:3]):
            svc.record_entry(manual_vote(p), day.replace(hour=full_at, minute=i * 5))
        svc.record_entry(manual_vote(PLATES[3]), day.replace(hour=full_at, minute=30))   # full: turned away
        for i, p in enumerate(PLATES[:3]):
            svc.record_exit(manual_vote(p), day.replace(hour=full_at + 2 + i, minute=0))


@pytest.fixture
def busy(cfg):
    cfg.forecast.full_threshold = 1.0
    svc = ParkingService(connect(":memory:"), cfg)
    fill_mondays(svc)
    return svc


def test_analytics_numbers(busy, cfg):
    a = analytics(busy.conn, cfg, now=MON.replace(hour=8), days=28)
    assert a["entries"] == 9 and a["exits"] == 9
    assert a["turned_away"] == 3
    assert a["peak"]["days_full"] == 3
    mondays = [d for d in a["peak"]["days"] if d["weekday"] == 0]
    assert all(d["filled_at"] == "09:15" for d in mondays)     # 15-minute resolution
    assert a["peak"]["heatmap"][0][10] == 1.0                   # Mondays 10:00 always full
    assert a["dwell"]["median_minutes"] == 175                  # 2h55m stays in the middle
    assert sum(b["vehicles"] for b in a["dwell"]["buckets"]) == 9
    slot_hours = 3 * (datetime.fromisoformat(a["period"]["end"]) -
                      datetime.fromisoformat(a["period"]["start"])).total_seconds() / 3600
    assert a["revenue"]["per_slot_hour"] == round(a["revenue"]["billed"] / slot_hours, 2)
    assert 0 < a["utilisation"] < 0.2


def test_recommends_raising_price_on_days_that_fill(busy, cfg):
    recs = recommendations(busy.conn, cfg, now=MON.replace(hour=8))
    r = next(r for r in recs if r["id"] == "raise-peak-mon")
    assert r["priority"] == "high" and recs[0] is r
    assert r["evidence"]["days_full"] == 3 and r["evidence"]["typical_fill_time"] == "09:15"
    change = r["change"]["pricing.peak_hours"]
    assert change["days"] == ["mon"] and change["start"] == "08:00"
    assert change["multiplier"] == 1.75          # Monday 09:15 is already in the x1.5 peak window


def test_flags_peak_window_without_demand(cfg):
    svc = ParkingService(connect(":memory:"), cfg)
    for w in range(3):   # one car at a time in the 08-10 weekday peak: never busy
        day = MON - timedelta(days=7 * (w + 1))
        svc.record_entry(manual_vote(PLATES[0]), day.replace(hour=8))
        svc.record_exit(manual_vote(PLATES[0]), day.replace(hour=9, minute=30))
    ids = [r["id"] for r in recommendations(svc.conn, cfg, now=MON.replace(hour=7))]
    assert "lower-peak-08:00-10:00" in ids and not any(i.startswith("raise-peak") for i in ids)


def test_no_show_recommendation(cfg):
    svc = ParkingService(connect(":memory:"), cfg)
    for i in range(6):
        start = MON - timedelta(days=6 - i, hours=-10)
        svc.create_reservation(PLATES[i % 4], start, start + timedelta(hours=2), ts=start - timedelta(days=1))
    svc._expire_reservations(MON)                 # nobody came
    recs = recommendations(svc.conn, cfg, now=MON)
    r = next(r for r in recs if r["id"] == "no-shows")
    assert r["evidence"]["no_show_rate"] == 1.0
    assert r["change"]["reservations.late_grace_minutes"] == 30


def test_empty_database_is_fine(cfg):
    conn = connect(":memory:")
    a = analytics(conn, cfg)
    assert a["exits"] == 0 and a["dwell"]["median_minutes"] is None
    assert recommendations(conn, cfg, a=a) == []
    assert "No changes suggested" in insight_report.build_html(a, [], "Test")


def test_html_and_pdf_report(busy, cfg):
    a = analytics(busy.conn, cfg, now=MON.replace(hour=8))
    recs = recommendations(busy.conn, cfg, a=a)
    html = insight_report.build_html(a, recs, "Test Parking")
    assert "Mondays fill up" in html or "Mons fill up" in html
    pytest.importorskip("reportlab")
    pdf = insight_report.build_pdf(a, recs, "Test Parking")
    assert pdf.startswith(b"%PDF") and len(pdf) > 2000


class FakeSMTP:
    sent = []

    def __init__(self, host, port, timeout=None):
        self.host = host

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self):
        pass

    def login(self, user, pw):
        pass

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)


def test_scheduled_weekly_report_sent_once(busy, cfg):
    FakeSMTP.sent = []
    cfg.reports = ReportConfig(schedule="weekly", weekday="mon", send_at="07:00", email_to=["ops@example.com"],
                               smtp_host="smtp.example.com", smtp_from="parking@example.com")
    assert insight_report.run_scheduled(busy.conn, cfg, now=MON.replace(hour=6, minute=59), smtp_cls=FakeSMTP) is None
    key = insight_report.run_scheduled(busy.conn, cfg, now=MON.replace(hour=7, minute=1), smtp_cls=FakeSMTP)
    assert key == "weekly:2026-12-14" and len(FakeSMTP.sent) == 1
    msg = FakeSMTP.sent[0]
    assert msg["To"] == "ops@example.com" and "insights" in msg["Subject"]
    assert insight_report.run_scheduled(busy.conn, cfg, now=MON.replace(hour=9), smtp_cls=FakeSMTP) is None
    assert len(FakeSMTP.sent) == 1                                    # same period: not sent again
    assert insight_report.run_scheduled(busy.conn, cfg, now=MON.replace(hour=9) + timedelta(days=1),
                                        smtp_cls=FakeSMTP) is None   # Tuesday: not due


def test_report_needs_email_settings(busy, cfg):
    with pytest.raises(ValueError):
        insight_report.send_report(busy.conn, cfg, smtp_cls=FakeSMTP)


def test_insights_api(cfg):
    client = TestClient(create_app(cfg, connect(":memory:")))
    r = client.get("/api/insights?days=7")
    assert r.status_code == 200 and "analytics" in r.json() and "recommendations" in r.json()
    assert client.get("/api/reports/insights.html").text.startswith("<!DOCTYPE html>")
    assert client.post("/api/reports/insights/send").status_code == 400   # no SMTP configured

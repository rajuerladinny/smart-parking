from datetime import timedelta

import pytest
from conftest import at

from smart_parking.config import LaneConfig
from smart_parking.parking import manual_vote
from smart_parking.tracking import MultiLaneTracker, TrackObservation

LEFT = LaneConfig("Lane 1 (in)", "entry", [[0, 0], [640, 0], [640, 720], [0, 720]])
RIGHT = LaneConfig("Lane 2 (out)", "exit", [[640, 0], [1280, 0], [1280, 720], [640, 720]])


def ob(tid, x, text, conf=0.9, **kw):
    return TrackObservation(tid, (x - 50, 400, x + 50, 440), text, conf, **kw)


def test_lane_polygon():
    assert LEFT.contains(100, 100) and not LEFT.contains(700, 100)
    with pytest.raises(ValueError):
        LaneConfig("x", "sideways", [[0, 0], [1, 0], [1, 1]])


def test_two_vehicles_two_lanes_same_camera(svc, cfg):
    cfg.tracking.lost_frames = 3
    svc.record_entry(manual_vote("KA01AB1234"), at(10))  # car that will leave via lane 2
    tr = MultiLaneTracker(cfg, svc, lanes=[LEFT, RIGHT])
    t = at(12)
    for f in range(1, 6):
        tr.observe(f, t + timedelta(seconds=f), [
            ob(1, 200, "MH12AB1234" if f != 3 else "MH12A81234", plate_category="ev"),
            ob(2, 900, "KA01AB1234" if f != 2 else "KAO1AB1234"),
        ])
    for f in range(6, 10):
        tr.observe(f, t + timedelta(seconds=f), [])
    by_track = {d["track_id"]: d for d in tr.decided}
    assert by_track[1] == {"track_id": 1, "lane": "Lane 1 (in)", "gate": "entry", "plate": "MH12AB1234"}
    assert by_track[2]["gate"] == "exit" and by_track[2]["plate"] == "KA01AB1234"
    entry = svc.open_ticket("MH12AB1234")
    assert entry["entry_lane"] == "Lane 1 (in)" and entry["plate_category"] == "ev"
    exited = svc._one("SELECT * FROM tickets WHERE plate='KA01AB1234'")
    assert exited["status"] == "exited" and exited["exit_lane"] == "Lane 2 (out)"
    assert any(e["lane"] == "Lane 1 (in)" for e in svc.events())


def test_track_outside_lanes_and_noise_ignored(svc, cfg):
    tr = MultiLaneTracker(cfg, svc, lanes=[LaneConfig("L", "entry", [[0, 0], [100, 0], [100, 100], [0, 100]])])
    tr.observe(1, at(12), [ob(1, 500, "MH12AB1234")])    # outside the lane
    tr.observe(2, at(12), [ob(2, 50, "MH12AB1234")])     # inside, but a single read
    assert tr.finish() == []


def test_without_lanes_uses_default_gate(svc, cfg):
    tr = MultiLaneTracker(cfg, svc, lanes=[], default_gate="entry")
    for f in range(3):
        tr.observe(f, at(12), [ob(7, 300, "DL3CAF0001")])
    out = tr.finish()
    assert out[0].status == "ticket_issued" and out[0].extra["track_id"] == 7
    with pytest.raises(ValueError):
        MultiLaneTracker(cfg, svc, lanes=[])


def test_long_track_decided_at_max_reads(svc, cfg):
    cfg.ocr.max_frames_per_vehicle = 5
    tr = MultiLaneTracker(cfg, svc, lanes=[], default_gate="entry")
    outs = []
    for f in range(6):
        outs += tr.observe(f, at(12), [ob(1, 300, "MH12AB1234")])
    assert len(outs) == 1

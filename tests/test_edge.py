"""Edge agent: offline buffering, replay without double counting, camera health."""
import base64
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from smart_parking.api import create_app
from smart_parking.config import EdgeConfig
from smart_parking.db import connect
from smart_parking.edge import EdgeAgent, Unreachable
from smart_parking.health import CameraStats, check_cameras, record_heartbeat
from smart_parking.parking import ParkingService, manual_vote


class Link:
    """Transport that sends to a TestClient and can be cut like a network cable."""

    def __init__(self, client):
        self.client, self.up, self.calls = client, True, 0

    def __call__(self, method, path, body):
        self.calls += 1
        if not self.up:
            raise Unreachable("network down")
        r = self.client.request(method, path, json=body)
        if r.status_code >= 500:
            raise Unreachable(str(r.status_code))
        if r.status_code >= 400:
            raise ValueError(f"server refused ({r.status_code}): {r.text}")
        return r.json()


@pytest.fixture
def server(cfg):
    app = create_app(cfg, connect(":memory:"))
    return app, TestClient(app)


def agent(client, **kw):
    link = Link(client)
    cfg = EdgeConfig(server_url="http://server", outbox=":memory:", camera_id="cam-entry-1", **kw)
    return EdgeAgent(cfg, gate="entry", lane="L1", transport=link), link


def parked(app):
    return app.state.service.occupancy()["parked"]


def test_online_event_goes_straight_through(server):
    app, client = server
    a, link = agent(client)
    o = a.record_entry(manual_vote("MH12AB1234"), datetime.now())
    assert o.status == "ticket_issued" and o.gate_open
    assert a.backlog() == 0 and a.online is True
    assert parked(app) == 1


def test_network_drop_buffers_and_replays_in_order(server):
    app, client = server
    a, link = agent(client)
    link.up = False
    t0 = datetime.now().replace(microsecond=0) - timedelta(minutes=10)
    o1 = a.record_entry(manual_vote("MH12AB1234"), t0)
    o2 = a.record_exit(manual_vote("MH12AB1234"), t0 + timedelta(minutes=5))
    o3 = a.record_entry(manual_vote("KA01MN4321"), t0 + timedelta(minutes=6))
    assert o1.status == "queued_offline" and o1.gate_open          # offline_entry: open
    assert not o2.gate_open                                        # offline_exit: hold
    assert a.backlog() == 3 and parked(app) == 0
    calls = link.calls
    a.record_entry(manual_vote("DL3CAF0001"), t0 + timedelta(minutes=7))
    assert link.calls == calls, "known offline: no network wait at the barrier"

    link.up = True
    r = a.flush()
    assert r == {"sent": 4, "rejected": 0, "queued": 0}
    t = app.state.service.conn.execute(
        "SELECT entry_time, exit_time, status FROM tickets WHERE plate='MH12AB1234'").fetchone()
    assert t["status"] == "exited"                              # exit replayed after its entry
    assert t["entry_time"].startswith(t0.isoformat()[:16])     # original event time kept
    assert parked(app) == 2


def test_replay_after_timeout_is_not_counted_twice(server):
    app, client = server
    body = {"plate": "MH12AB1234", "event_id": "evt-12345678", "time": datetime.now().isoformat()}
    first = client.post("/api/gate/entry", json=body).json()
    again = client.post("/api/gate/entry", json=body).json()
    assert first["status"] == "ticket_issued" and again["replayed"] is True
    assert again["ticket"]["token"] == first["ticket"]["token"]
    assert app.state.service.conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 1


def test_offline_decision_conflict_raises_alert(server):
    app, client = server
    app.state.service.add_to_list("MH12AB1234", "blacklist")
    a, link = agent(client)
    link.up = False
    a.record_entry(manual_vote("MH12AB1234"), datetime.now())
    link.up = True
    a.flush()
    alerts = [e for e in app.state.service.events() if e["kind"] == "alert" and "Offline entry" in e["message"]]
    assert alerts and alerts[0]["severity"] == "alert"


def test_rejected_event_does_not_block_queue(server):
    app, client = server
    a, link = agent(client)
    link.up = False
    a._submit("entry", {"time": datetime.now().isoformat()}, None)   # no plate or reads: server says 400
    a.record_entry(manual_vote("MH12AB1234"), datetime.now())
    link.up = True
    r = a.flush()
    assert r["sent"] == 1 and r["rejected"] == 1 and parked(app) == 1
    assert a.status()["rejected"] == 1


def test_image_is_uploaded_for_review(server, tmp_path):
    app, client = server
    img = tmp_path / "best.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 100)
    a, link = agent(client)
    a.record_entry(manual_vote("MH12AB1234"), datetime.now(), image=str(img))
    path = app.state.service.conn.execute("SELECT entry_image FROM tickets").fetchone()[0]
    assert path and path.endswith(".jpg") and open(path, "rb").read()[:2] == b"\xff\xd8"


def test_non_jpeg_upload_refused(server):
    _, client = server
    r = client.post("/api/gate/entry", json={"plate": "MH12AB1234",
                                              "image_jpeg": base64.b64encode(b"<svg/>").decode()})
    assert r.status_code == 400


def test_outbox_survives_restart(server, tmp_path):
    app, client = server
    link = Link(client)
    link.up = False
    cfg = EdgeConfig(server_url="http://server", outbox=str(tmp_path / "outbox.db"), camera_id="cam1")
    EdgeAgent(cfg, transport=link).record_entry(manual_vote("MH12AB1234"), datetime.now())
    link.up = True
    restarted = EdgeAgent(cfg, transport=link)          # device rebooted
    assert restarted.backlog() == 1
    assert restarted.flush()["sent"] == 1 and parked(app) == 1


def test_heartbeat_and_camera_dark_alert(cfg):
    svc = ParkingService(connect(":memory:"), cfg)
    t = datetime(2026, 12, 14, 9, 0)
    cam = record_heartbeat(svc, {"camera_id": "cam1", "gate": "entry", "fps": 12.0, "frames": 500,
                                 "detections": 40, "plates_read": 36, "backlog": 0}, t)
    assert cam["status"] == "online" and cam["read_rate"] == 0.9
    cams = check_cameras(svc, t + timedelta(seconds=cfg.health.camera_dark_after_seconds + 1))
    assert cams[0]["status"] == "dark"
    assert any(e["kind"] == "alert" and "went dark" in e["message"] for e in svc.events())
    assert svc.conn.execute("SELECT COUNT(*) FROM notifications WHERE template='alert_camera_dark'").fetchone()[0] == 1
    check_cameras(svc, t + timedelta(seconds=200))   # still dark: no second alert
    assert svc.conn.execute("SELECT COUNT(*) FROM notifications WHERE template='alert_camera_dark'").fetchone()[0] == 1
    cam = record_heartbeat(svc, {"camera_id": "cam1", "fps": 12.0, "frames": 900}, t + timedelta(seconds=300))
    assert cam["status"] == "online"
    assert any("back online" in e["message"] for e in svc.events())


def test_low_fps_is_degraded_and_zero_fps_is_dark(cfg):
    svc = ParkingService(connect(":memory:"), cfg)
    t = datetime(2026, 12, 14, 9, 0)
    assert record_heartbeat(svc, {"camera_id": "new", "fps": 0.0, "frames": 0}, t)["status"] == "online"
    assert record_heartbeat(svc, {"camera_id": "c", "fps": 1.5, "frames": 10}, t)["status"] == "degraded"
    assert record_heartbeat(svc, {"camera_id": "c", "fps": 0.0, "frames": 10}, t)["status"] == "dark"


def test_heartbeat_api_and_camera_key(cfg):
    from smart_parking.auth import AuthStore
    from smart_parking.config import SecurityConfig
    cfg.security = SecurityConfig(auth_required=True, auth_database=":memory:")
    store = AuthStore(":memory:")
    key, _ = store.create_api_key("edge-1", "camera")
    client = TestClient(create_app(cfg, connect(":memory:"), auth_store=store))
    hb = {"camera_id": "cam1", "gate": "entry", "fps": 10, "frames": 10}
    assert client.post("/api/cameras/heartbeat", json=hb).status_code == 401
    r = client.post("/api/cameras/heartbeat", json=hb, headers={"X-API-Key": key})
    assert r.status_code == 200 and r.json()["status"] == "online"
    assert client.get("/api/cameras", headers={"X-API-Key": key}).status_code == 403   # cameras can't read


def test_edge_agent_heartbeat(server):
    app, client = server
    a, link = agent(client)
    a.stats.frame(detected=True, read=True)
    assert a.heartbeat()
    cams = client.get("/api/cameras").json()["cameras"]
    assert cams[0]["camera_id"] == "cam-entry-1" and cams[0]["lane"] == "L1"
    link.up = False
    assert not a.heartbeat() and a.online is False


def test_camera_stats_fps():
    s = CameraStats()
    for _ in range(5):
        s.frame(detected=True, read=False)
    snap = s.snapshot()
    assert snap["frames"] == 5 and snap["detections"] == 5 and snap["plates_read"] == 0
    assert snap["fps"] > 0

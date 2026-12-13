from fastapi.testclient import TestClient

from smart_parking.api import create_app
from smart_parking.db import connect


def client(cfg):
    return TestClient(create_app(cfg, connect(":memory:")))


def test_full_flow(cfg):
    c = client(cfg)
    assert c.get("/").status_code == 200
    r = c.post("/api/gate/entry", json={"reads": [["MH12AB1234", 0.9], ["MH12A81234", 0.6], ["MH12AB1234", 0.92]],
                                        "time": "2026-12-14T12:00:00"}).json()
    assert r["status"] == "ticket_issued"
    token = r["ticket"]["token"]
    assert "estimate" in c.get(f"/api/tickets/{token}").json()
    assert c.get(f"/api/tickets/{token}/qr.svg").headers["content-type"].startswith("image/svg")
    r = c.post("/api/gate/exit", json={"plate": "MH12AB1234", "time": "2026-12-14T14:30:00"}).json()
    assert r["status"] == "awaiting_payment" and r["pay_url"] == f"/t/{token}"
    assert c.get(f"/api/tickets/{token}/payment-qr.svg").status_code == 200
    assert c.post(f"/api/tickets/{token}/pay", json={"payment_ref": "x"}).json()["payment_status"] == "paid"
    assert c.get(f"/api/tickets/{token}/payment-qr.svg").status_code == 404
    assert "MH12AB1234" in c.get("/api/reports/tickets.csv").text
    assert c.get("/api/stats").status_code == 200
    assert len(c.get("/api/events").json()) >= 3


def test_bookings_lists_reviews(cfg):
    c = client(cfg)
    q = c.post("/api/quote", json={"start": "2026-12-14T12:00", "end": "2026-12-14T14:00"}).json()
    assert q["total"] == 80
    b = c.post("/api/reservations", json={"plate": "MH12AB1234", "start": "2030-01-01T10:00",
                                          "end": "2030-01-01T12:00"}).json()
    assert b["code"].startswith("BK-")
    assert c.delete(f"/api/reservations/{b['code']}").json()["status"] == "cancelled"
    assert c.post("/api/reservations", json={"plate": "bad", "start": "2030-01-01T10:00",
                                             "end": "2030-01-01T12:00"}).status_code == 400
    assert c.post("/api/lists", json={"plate": "KA01AB1234", "list_type": "blacklist"}).status_code == 200
    r = c.post("/api/gate/entry", json={"plate": "KA01AB1234"}).json()
    assert r["status"] == "denied"
    reviews = c.get("/api/reviews").json()
    assert reviews[0]["reason"] == "blacklisted"
    assert c.post(f"/api/reviews/{reviews[0]['id']}/resolve", json={"action": "dismiss"}).status_code == 200
    assert c.delete("/api/lists/blacklist/KA01AB1234").json() == {"ok": True}


def test_frames_path_traversal_blocked(cfg):
    c = client(cfg)
    assert c.get("/frames/..%2Fconfig.yaml").status_code == 404


def test_websocket_pushes_events(cfg):
    c = client(cfg)
    c.post("/api/gate/entry", json={"plate": "MH12AB1234"})
    with c.websocket_connect("/ws/events") as ws:
        msg = ws.receive_json()
        assert msg["events"][0]["kind"] == "entry"


def test_forecast_endpoint(cfg):
    c = client(cfg)
    c.post("/api/gate/entry", json={"plate": "MH12AB1234"})
    f = c.get("/api/forecast").json()
    assert f["current"] == 1 and len(f["points"]) == cfg.forecast.horizon_hours


def test_remote_gate_client(cfg, monkeypatch):
    """Camera worker posting to the server through RemoteGate."""
    import json as _json

    from smart_parking import remote
    from smart_parking.parking import manual_vote

    app_client = client(cfg)

    class Resp:
        def __init__(self, r):
            self.r = r

        def read(self):
            return self.r.content

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=10):
        path = req.full_url.split("://", 1)[1].split("/", 1)[1]
        r = app_client.post("/" + path, content=req.data, headers=dict(req.header_items()))
        return Resp(r)

    monkeypatch.setattr(remote.urllib.request, "urlopen", fake_urlopen)
    gate = remote.RemoteGate("http://server", "spk_test")
    o = gate.record_entry(manual_vote("MH12AB1234"), lane="Lane 1 (in)")
    assert o.status == "ticket_issued" and o.ticket["entry_lane"] == "Lane 1 (in)"
    o = gate.record_exit(manual_vote("MH12AB1234"))
    assert o.status in ("exited", "awaiting_payment")

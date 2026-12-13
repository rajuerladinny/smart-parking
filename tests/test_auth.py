import pytest
from fastapi.testclient import TestClient

from smart_parking.api import create_app
from smart_parking.auth import AuthStore, allowed, hash_password, required_role, verify_password, Principal
from smart_parking.config import Config, PaymentConfig, SecurityConfig
from smart_parking.db import connect


def test_password_hashing():
    h = hash_password("correct horse")
    assert h.startswith("scrypt$") and verify_password("correct horse", h)
    assert not verify_password("wrong", h) and not verify_password("x", "garbage")


def test_permission_rules():
    assert required_role("GET", "/t/PK-1") is None
    assert required_role("POST", "/api/payments/webhook/razorpay") is None
    assert required_role("GET", "/api/stats") == "viewer"
    assert required_role("POST", "/api/gate/exit") == "camera"
    assert required_role("POST", "/api/reviews/1/resolve") == "attendant"
    assert required_role("POST", "/api/lists") == "admin"
    assert required_role("GET", "/api/audit") == "admin"
    cam = Principal("key:cam", "camera", "key")
    assert allowed(cam, "camera") and not allowed(cam, "viewer")
    att = Principal("a", "attendant", "user")
    assert allowed(att, "camera") and allowed(att, "attendant") and not allowed(att, "admin")


def test_user_rules():
    s = AuthStore(":memory:")
    admin = s.create_user("admin", "password123", "admin")
    with pytest.raises(ValueError):
        s.create_user("admin", "password123", "viewer")       # duplicate
    with pytest.raises(ValueError):
        s.create_user("bob", "short", "viewer")
    with pytest.raises(ValueError):
        s.update_user(admin["id"], role="viewer")             # last admin can't be demoted
    with pytest.raises(PermissionError):
        s.login("admin", "nope")
    s.update_user(admin["id"], password="newpassword1")
    with pytest.raises(PermissionError):
        s.login("admin", "password123")


@pytest.fixture
def secured(cfg):
    cfg.security.auth_required = True
    store = AuthStore(":memory:")
    store.create_user("boss", "password123", "admin")
    store.create_user("gate1", "password123", "attendant")
    store.create_user("watch", "password123", "viewer")
    app = create_app(cfg, connect(":memory:"), auth_store=store)
    return TestClient(app), store


def login(c, user):
    r = c.post("/api/auth/login", json={"username": user, "password": "password123"})
    assert r.status_code == 200
    return r.json()["token"]


def test_login_required_and_roles(secured):
    c, store = secured
    assert c.get("/api/stats").status_code == 401
    assert c.get("/").status_code == 200                       # page loads, then shows login
    assert c.get("/api/auth/me").json()["kind"] == "anonymous"
    assert c.post("/api/auth/login", json={"username": "boss", "password": "bad"}).status_code == 401

    viewer = {"Authorization": f"Bearer {login(c, 'watch')}"}
    c.cookies.clear()
    assert c.get("/api/stats", headers=viewer).status_code == 200
    assert c.post("/api/gate/entry", json={"plate": "MH12AB1234"}, headers=viewer).status_code == 403

    att = {"Authorization": f"Bearer {login(c, 'gate1')}"}
    c.cookies.clear()
    assert c.post("/api/gate/entry", json={"plate": "MH12AB1234"}, headers=att).json()["status"] == "ticket_issued"
    assert c.post("/api/lists", json={"plate": "KA01AB1234", "list_type": "vip"}, headers=att).status_code == 403
    assert c.get("/api/users", headers=att).status_code == 403

    admin = {"Authorization": f"Bearer {login(c, 'boss')}"}
    c.cookies.clear()
    assert c.post("/api/lists", json={"plate": "KA01AB1234", "list_type": "vip"}, headers=admin).status_code == 200
    assert {u["username"] for u in c.get("/api/users", headers=admin).json()} == {"boss", "gate1", "watch"}

    log = store.audit_log()
    assert any(a["actor"] == "gate1" and a["action"] == "POST /api/gate/entry" and a["status"] == 200 for a in log)
    assert any(a["action"] == "LOGIN failed" for a in log)


def test_cookie_session_and_logout(secured):
    c, _ = secured
    login(c, "watch")                                          # sets HttpOnly cookie
    assert c.get("/api/stats").status_code == 200
    c.post("/api/auth/logout")
    assert c.get("/api/stats").status_code == 401


def test_camera_api_key(secured):
    c, store = secured
    key, _ = store.create_api_key("gate-cam-1")
    h = {"X-API-Key": key}
    assert c.post("/api/gate/entry", json={"plate": "MH12AB1234", "confidence": 0.95, "lane": "Lane 1"},
                  headers=h).json()["status"] == "ticket_issued"
    assert c.get("/api/stats", headers=h).status_code == 403   # cameras can't read the dashboard
    assert c.post("/api/tickets/X/pay", headers=h).status_code == 403
    store.revoke_api_key(1)
    assert c.post("/api/gate/entry", json={"plate": "MH12AB1235"}, headers=h).status_code == 401
    log = store.audit_log()
    assert any(a["actor"] == "key:gate-cam-1" and a["status"] == 200 for a in log)
    assert any(a["actor"] == "key:gate-cam-1" and a["action"] == "POST /api/tickets/X/pay" and a["status"] == 403
               for a in log)
    assert log[0]["actor"] == "anonymous" and log[0]["status"] == 401   # revoked key


def test_public_ticket_page_still_works(secured):
    c, store = secured
    key, _ = store.create_api_key("cam")
    t = c.post("/api/gate/entry", json={"plate": "MH12AB1234"}, headers={"X-API-Key": key}).json()["ticket"]
    assert c.get(f"/api/tickets/{t['token']}").status_code == 200
    assert c.get(f"/t/{t['token']}").status_code == 200


def test_admin_manages_users_and_keys(secured):
    c, _ = secured
    h = {"Authorization": f"Bearer {login(c, 'boss')}"}
    u = c.post("/api/users", json={"username": "night", "password": "password123", "role": "attendant"}, headers=h).json()
    assert c.patch(f"/api/users/{u['id']}", json={"active": False}, headers=h).json()["active"] == 0
    assert c.post("/api/auth/login", json={"username": "night", "password": "password123"}).status_code == 401
    k = c.post("/api/api-keys", json={"name": "cam9"}, headers=h).json()
    assert k["key"].startswith("spk_") and "key" not in c.get("/api/api-keys", headers=h).json()[0]


def test_multi_site_isolation(tmp_path):
    cfg = Config(
        frames_dir=str(tmp_path / "frames"),
        payment=PaymentConfig(upi_vpa="x@upi"),
        security=SecurityConfig(auth_required=True, auth_database=":memory:"),
        sites=[{"id": "mall", "name": "Mall", "database": str(tmp_path / "mall.db"), "capacity": 400},
               {"id": "hosp", "name": "Hospital", "database": str(tmp_path / "hosp.db"), "capacity": 50}],
    )
    store = AuthStore(":memory:")
    store.create_user("boss", "password123", "admin")
    store.create_user("mallguard", "password123", "attendant", sites="mall")
    c = TestClient(create_app(cfg, auth_store=store))
    assert [s["id"] for s in c.get("/api/sites").json()] == ["mall", "hosp"]
    h = {"Authorization": f"Bearer {login(c, 'boss')}"}
    c.cookies.clear()
    c.post("/api/gate/entry?site=mall", json={"plate": "MH12AB1234"}, headers=h)
    assert c.get("/api/stats?site=mall", headers=h).json()["occupancy"]["parked"] == 1
    hosp = c.get("/api/stats", headers={**h, "X-Site": "hosp"}).json()
    assert hosp["occupancy"] == {"capacity": 50, "parked": 0, "held_for_bookings": 0, "available": 50}
    assert c.get("/api/stats?site=nowhere", headers=h).status_code == 404
    g = {"Authorization": f"Bearer {login(c, 'mallguard')}"}
    c.cookies.clear()
    assert c.get("/api/stats?site=mall", headers=g).status_code == 200
    assert c.get("/api/stats?site=hosp", headers=g).status_code == 403
    assert any(a["site"] == "mall" for a in store.audit_log())

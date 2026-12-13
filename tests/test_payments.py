import hashlib
import hmac
import json

import pytest
from conftest import at
from fastapi.testclient import TestClient

from smart_parking.api import create_app
from smart_parking.db import connect
from smart_parking.gateway import RazorpayGateway, parse_webhook, verify_signature
from smart_parking.parking import ParkingService, manual_vote


def exit_unpaid(svc, plate="MH12AB1234"):
    svc.record_entry(manual_vote(plate), at(12))
    return svc.record_exit(manual_vote(plate), at(14, 10)).ticket  # 120 due


# ------------------------------------------------------------------ wallet
def test_wallet_auto_pay_opens_gate(svc):
    a = svc.create_account("Fleet", "+910000000001", ["MH12AB1234"], ts=at(0))
    svc.topup(a["id"], 500, ts=at(0))
    svc.record_entry(manual_vote("MH12AB1234"), at(12))
    o = svc.record_exit(manual_vote("MH12AB1234"), at(14, 10))
    assert o.status == "exited" and o.gate_open and o.ticket["payment_status"] == "paid"
    acct = svc.account(a["id"])
    assert acct["balance"] == 380
    assert [t["kind"] for t in acct["transactions"]] == ["debit", "topup"]


def test_wallet_insufficient_falls_back_to_payment(svc):
    a = svc.create_account("Low", "", ["MH12AB1234"], ts=at(0))
    svc.topup(a["id"], 50, ts=at(0))
    t = exit_unpaid(svc)
    assert t["payment_status"] == "unpaid" and svc.account(a["id"])["balance"] == 50


def test_credit_limit_allows_post_paid(svc):
    a = svc.create_account("Corp", "", ["MH12AB1234"], credit_limit=200, ts=at(0))
    svc.record_entry(manual_vote("MH12AB1234"), at(12))
    o = svc.record_exit(manual_vote("MH12AB1234"), at(14, 10))
    assert o.gate_open and svc.account(a["id"])["balance"] == -120


def test_plate_cannot_join_two_accounts(svc):
    svc.create_account("A", plates=["MH12AB1234"], ts=at(0))
    with pytest.raises(ValueError):
        svc.create_account("B", plates=["MH12AB1234"], ts=at(0))


# ------------------------------------------------------------------ online payments
def test_record_payment_idempotent_and_partial(svc):
    t = exit_unpaid(svc)
    assert svc.record_payment(t["token"], "razorpay", "pay_1", 50)["status"] == "partial"
    assert svc.ticket(t["token"])["payment_status"] == "unpaid"
    assert svc.record_payment(t["token"], "razorpay", "pay_2", 120)["status"] == "paid"
    assert svc.record_payment(t["token"], "razorpay", "pay_2", 120)["status"] == "duplicate"
    assert svc.record_payment(t["token"], "razorpay", "pay_3", 120)["status"] == "excess"
    assert svc.ticket(t["token"])["payment_status"] == "paid"


def test_topup_by_reference(svc):
    a = svc.create_account("A", ts=at(0))
    r = svc.record_payment(f"TOPUP-{a['id']}", "razorpay", "pay_9", 250)
    assert r["status"] == "topped_up" and r["account"]["balance"] == 250


def test_webhook_parsing_and_signature():
    body = {"event": "payment_link.paid", "payload": {
        "payment_link": {"entity": {"id": "plink_1", "reference_id": "PK-ABC"}},
        "payment": {"entity": {"id": "pay_1", "amount": 12000}}}}
    wp = parse_webhook(body)
    assert (wp.reference, wp.provider_ref, wp.amount) == ("PK-ABC", "pay_1", 120.0)
    assert parse_webhook({"event": "refund.created"}) is None
    raw = json.dumps(body).encode()
    sig = hmac.new(b"s3cret", raw, hashlib.sha256).hexdigest()
    assert verify_signature(raw, sig, "s3cret")
    assert not verify_signature(raw, sig, "other") and not verify_signature(raw, "", "s3cret")


def test_payment_link_request(cfg):
    calls = []

    def fake_post(url, data, headers):
        calls.append((url, json.loads(data), headers))
        return 200, json.dumps({"id": "plink_1", "short_url": "https://rzp.io/i/x"})

    cfg.payment.razorpay_key_id, cfg.payment.razorpay_key_secret = "rzp_test_k", "secret"
    gw = RazorpayGateway(cfg.payment, post=fake_post)
    link = gw.create_payment_link("PK-ABC", 120.5, "Parking")
    assert link["url"] == "https://rzp.io/i/x"
    url, body, headers = calls[0]
    assert url.endswith("/payment_links") and body["amount"] == 12050 and body["reference_id"] == "PK-ABC"
    assert headers["Authorization"].startswith("Basic ")


def test_webhook_endpoint_end_to_end(cfg, monkeypatch):
    monkeypatch.setenv("PAYMENT_WEBHOOK_SECRET", "whsec")
    cfg.payment.webhook_secret = "env:PAYMENT_WEBHOOK_SECRET"
    conn = connect(":memory:")
    c = TestClient(create_app(cfg, conn))
    svc = ParkingService(conn, cfg)
    token = exit_unpaid(svc)["token"]
    body = json.dumps({"event": "payment.captured", "payload": {"payment": {"entity": {
        "id": "pay_77", "amount": 12000, "notes": {"reference": token}}}}}).encode()
    bad = c.post("/api/payments/webhook/razorpay", content=body, headers={"X-Razorpay-Signature": "nope"})
    assert bad.status_code == 401
    sig = hmac.new(b"whsec", body, hashlib.sha256).hexdigest()
    r = c.post("/api/payments/webhook/razorpay", content=body, headers={"X-Razorpay-Signature": sig})
    assert r.json() == {"status": "paid"}
    r = c.post("/api/payments/webhook/razorpay", content=body, headers={"X-Razorpay-Signature": sig})
    assert r.json() == {"status": "duplicate"}
    assert c.get(f"/api/tickets/{token}").json()["payment_status"] == "paid"


# ------------------------------------------------------------------ refunds
def test_cancel_booking_creates_refund(svc):
    r = svc.create_reservation("MH12AB1234", at(12), at(14), contact="+910000000003", ts=at(9))
    svc.cancel_reservation(r["code"], ts=at(10))
    refunds = svc.refunds()
    assert refunds[0]["amount"] == 80 and refunds[0]["status"] == "pending"
    assert svc.reservation(r["code"])["refund_status"] == "pending"
    svc.complete_refund(refunds[0]["id"], "rfnd_1")
    assert svc.reservation(r["code"])["refund_status"] == "processed"
    # reminder for the cancelled booking is withdrawn
    rem = svc._one("SELECT status FROM notifications WHERE template='booking_reminder'")
    assert rem["status"] == "cancelled"


def test_refund_via_gateway_endpoint(cfg):
    calls = []

    class FakeGW:
        def refund(self, payment_id, amount):
            calls.append((payment_id, amount))
            return {"id": "rfnd_9", "status": "processed"}

    conn = connect(":memory:")
    c = TestClient(create_app(cfg, conn, gateway=FakeGW()))
    svc = ParkingService(conn, cfg)
    r = svc.create_reservation("MH12AB1234", at(12, day=30), at(14, day=30), ts=at(9))
    svc.record_payment(r["code"], "razorpay", "pay_bk1", r["prepaid_amount"])
    svc.cancel_reservation(r["code"])
    rid = svc.refunds()[0]["id"]
    out = c.post(f"/api/refunds/{rid}/process", json={}).json()
    assert out["status"] == "processed" and calls == [("pay_bk1", 80)]

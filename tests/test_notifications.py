import json

from conftest import at

from smart_parking.notifications import Dispatcher, Sender
from smart_parking.parking import manual_vote


def queued(svc, template=None):
    sql = "SELECT * FROM notifications" + (" WHERE template=?" if template else "")
    return svc._all(sql, (template,) if template else ())


def test_booking_confirmation_and_scheduled_reminder(svc, cfg):
    cfg.notifications.channels = ["sms", "log"]
    svc.create_reservation("MH12AB1234", at(12), at(14), contact="+910000000003", ts=at(9))
    conf = queued(svc, "booking_confirmed")
    assert {n["channel"] for n in conf} == {"sms", "log"}
    rem = queued(svc, "booking_reminder")[0]
    assert rem["send_after"] == at(11, 30).isoformat(timespec="seconds")


def test_sms_skipped_without_phone(svc, cfg):
    cfg.notifications.channels = ["sms"]
    svc.create_reservation("MH12AB1234", at(12), at(14), ts=at(9))
    assert queued(svc) == []


def test_wallet_debit_and_low_balance_messages(svc, cfg):
    cfg.payment.low_balance_alert = 100
    a = svc.create_account("P", "+910000000002", ["MH12AB1234"], ts=at(0))
    svc.topup(a["id"], 150, ts=at(0))
    svc.record_entry(manual_vote("MH12AB1234"), at(12))
    svc.record_exit(manual_vote("MH12AB1234"), at(13, 30))  # 80 -> balance 70
    templates = [n["template"] for n in queued(svc)]
    assert {"topup_receipt", "entry_welcome", "wallet_debit", "low_balance"} <= set(templates)


def test_blacklist_alerts_operator(svc, cfg):
    cfg.notifications.operator_phone = "+910000000009"
    cfg.notifications.channels = ["sms"]
    svc.add_to_list("MH12AB1234", "blacklist", ts=at(0))
    svc.record_entry(manual_vote("MH12AB1234"), at(12))
    n = queued(svc, "alert_blacklist")[0]
    assert n["recipient"] == "+910000000009" and "MH12AB1234" in n["message"]


def test_dispatcher_sends_retries_and_respects_schedule(svc, cfg):
    cfg.notifications.channels = ["whatsapp", "webhook"]
    cfg.notifications.webhook_url = "https://example.test/hook"
    cfg.notifications.twilio_account_sid, cfg.notifications.twilio_auth_token = "AC1", "tok"
    cfg.notifications.whatsapp_from = "+14155238886"
    svc.create_reservation("MH12AB1234", at(12), at(14), contact="+910000000003", ts=at(9))
    posts, fail = [], {"n": 1}

    def fake_post(url, data, headers):
        posts.append((url, data))
        if "example.test" in url and fail["n"]:
            fail["n"] -= 1
            return 500, "boom"
        return 201, "{}"

    d = Dispatcher(svc.conn, cfg.notifications, sender=Sender(cfg.notifications, post=fake_post))
    r = d.run_once(at(9, 1))
    assert r == {"sent": 1, "failed": 1}          # whatsapp ok, webhook failed once
    wa = [p for p in posts if "twilio" in p[0]][0]
    assert b"whatsapp%3A%2B910000000003" in wa[1]
    hook = queued(svc, "booking_confirmed")
    retry = [n for n in hook if n["channel"] == "webhook"][0]
    assert retry["status"] == "queued" and retry["attempts"] == 1 and "500" in retry["last_error"]
    d.run_once(at(9, 5))                            # after backoff: webhook succeeds
    assert {n["status"] for n in queued(svc, "booking_confirmed")} == {"sent"}
    assert all(n["status"] == "queued" for n in queued(svc, "booking_reminder"))  # not due yet
    d.run_once(at(11, 31))
    assert all(n["status"] == "sent" for n in queued(svc, "booking_reminder"))
    body = json.loads([p for p in posts if "example.test" in p[0]][-1][1])
    assert body["template"] == "booking_reminder"


def test_gives_up_after_max_attempts(svc, cfg):
    cfg.notifications.channels = ["webhook"]
    cfg.notifications.max_attempts = 2
    svc.create_reservation("MH12AB1234", at(12), at(14), contact="+910000000003", ts=at(9))
    d = Dispatcher(svc.conn, cfg.notifications)                     # webhook_url empty -> error
    d.run_once(at(9, 1))
    d.run_once(at(10))
    n = queued(svc, "booking_confirmed")[0]
    assert n["status"] == "failed" and n["attempts"] == 2

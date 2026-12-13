"""Notifications: SMS, WhatsApp, webhook and log.

Uses an outbox: the parking engine only writes rows to the `notifications`
table, and a background dispatcher sends them. A slow or failing SMS
provider can never hold up a barrier, and failed messages are retried.
"""
from __future__ import annotations

import base64
import json
import logging
import sqlite3
import threading
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from typing import Callable, Optional

from .config import NotificationConfig, secret

log = logging.getLogger("smart_parking.notify")

TEMPLATES = {
    "entry_welcome": "Welcome to {facility}! {plate} entered at {time}. Ticket {token}.",
    "booking_checked_in": "{plate} checked in for booking {code} at {time}. Enjoy your visit.",
    "payment_due": "{plate}: parking {duration}, {amount} due. Pay here: {pay_url}",
    "wallet_debit": "{plate}: {amount} paid from your parking wallet for {duration}. Balance {balance}.",
    "low_balance": "Your parking wallet balance is {balance}. Top up to keep exits ticketless.",
    "payment_receipt": "Payment of {amount} received for {plate} (ticket {token}). Have a safe trip!",
    "booking_confirmed": "Booking {code} confirmed for {plate}: {start} to {end}. Prepaid {amount}. "
                         "Just drive in, the gate recognises your plate.",
    "booking_reminder": "Reminder: your parking booking {code} for {plate} starts at {start}.",
    "booking_cancelled": "Booking {code} cancelled. Refund of {amount} is {refund_status}.",
    "topup_receipt": "Wallet top-up of {amount} received. New balance {balance}.",
    "alert_blacklist": "ALERT {facility}: blacklisted vehicle {plate} at the entry gate ({time}).",
    "alert_full": "{facility} is full ({time}). Visitors are being turned away.",
    "alert_camera_dark": "ALERT {facility}: camera {camera} ({gate}) stopped reporting at {last_seen}.",
    "alert_camera_back": "{facility}: camera {camera} is back online ({time}).",
}

PHONE_CHANNELS = {"sms", "whatsapp"}


def render(template: str, **ctx) -> str:
    return TEMPLATES[template].format(**ctx)


def enqueue(conn: sqlite3.Connection, cfg: NotificationConfig, template: str, recipient: Optional[str],
            ts: datetime, send_after: Optional[datetime] = None, ref: Optional[str] = None, **ctx) -> int:
    """Queue a message on every configured channel that can reach the recipient.

    Must be called inside the caller's transaction. Returns rows queued.
    """
    message = render(template, **ctx)
    n = 0
    for channel in cfg.channels:
        if channel in PHONE_CHANNELS and not recipient:
            continue
        conn.execute(
            """INSERT INTO notifications (created_at, send_after, channel, recipient, template, message, ref)
               VALUES (?,?,?,?,?,?,?)""",
            (ts.isoformat(timespec="seconds"), (send_after or ts).isoformat(timespec="seconds"),
             channel, recipient if channel in PHONE_CHANNELS else recipient or "", template, message, ref))
        n += 1
    return n


def cancel(conn: sqlite3.Connection, ref: str, template: Optional[str] = None) -> None:
    sql = "UPDATE notifications SET status='cancelled' WHERE status='queued' AND ref=?"
    args: tuple = (ref,)
    if template:
        sql += " AND template=?"
        args += (template,)
    conn.execute(sql, args)


# ----------------------------------------------------------------- channels
HttpPost = Callable[[str, bytes, dict], tuple[int, str]]


def http_post(url: str, data: bytes, headers: dict) -> tuple[int, str]:
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


class Sender:
    """Delivers one notification row. `post` is injectable for tests."""

    def __init__(self, cfg: NotificationConfig, post: HttpPost = http_post):
        self.cfg, self.post = cfg, post

    def send(self, row: dict) -> None:
        ch = row["channel"]
        if ch == "log":
            log.info("[notify] to=%s %s", row["recipient"] or "-", row["message"])
            print(f"[notify] {row['recipient'] or '-'}: {row['message']}", flush=True)
        elif ch == "webhook":
            if not self.cfg.webhook_url:
                raise RuntimeError("notifications.webhook_url is not set")
            body = json.dumps({k: row[k] for k in ("id", "template", "recipient", "message", "created_at")})
            status, text = self.post(self.cfg.webhook_url, body.encode(), {"Content-Type": "application/json"})
            if status >= 300:
                raise RuntimeError(f"webhook HTTP {status}: {text[:200]}")
        elif ch in PHONE_CHANNELS:
            self._twilio(row, whatsapp=ch == "whatsapp")
        else:
            raise RuntimeError(f"unknown channel {ch}")

    def _twilio(self, row: dict, whatsapp: bool) -> None:
        sid, token = secret(self.cfg.twilio_account_sid), secret(self.cfg.twilio_auth_token)
        sender = secret(self.cfg.whatsapp_from if whatsapp else self.cfg.sms_from)
        if not (sid and token and sender):
            raise RuntimeError("Twilio credentials / sender are not configured")
        to = row["recipient"]
        if whatsapp:
            to, sender = f"whatsapp:{to}", f"whatsapp:{sender}"
        data = urllib.parse.urlencode({"To": to, "From": sender, "Body": row["message"]}).encode()
        auth = base64.b64encode(f"{sid}:{token}".encode()).decode()
        status, text = self.post(f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json", data,
                                 {"Authorization": f"Basic {auth}",
                                  "Content-Type": "application/x-www-form-urlencoded"})
        if status >= 300:
            raise RuntimeError(f"Twilio HTTP {status}: {text[:200]}")


class Dispatcher:
    """Sends queued notifications; retries with backoff until max_attempts."""

    def __init__(self, conn: sqlite3.Connection, cfg: NotificationConfig, lock: Optional[threading.Lock] = None,
                 sender: Optional[Sender] = None):
        self.conn, self.cfg = conn, cfg
        self.lock = lock or threading.Lock()
        self.sender = sender or Sender(cfg)

    def run_once(self, now: Optional[datetime] = None, limit: int = 50) -> dict:
        now = now or datetime.now().replace(microsecond=0)
        with self.lock:
            rows = [dict(r) for r in self.conn.execute(
                "SELECT * FROM notifications WHERE status='queued' AND send_after <= ? ORDER BY id LIMIT ?",
                (now.isoformat(timespec="seconds"), limit))]
        sent = failed = 0
        for row in rows:
            try:
                self.sender.send(row)   # network call happens outside the DB lock
                update = ("UPDATE notifications SET status='sent', attempts=attempts+1, sent_at=?, last_error=NULL "
                          "WHERE id=?", (now.isoformat(timespec="seconds"), row["id"]))
                sent += 1
            except Exception as e:  # noqa: BLE001 - any provider error is retried
                attempts = row["attempts"] + 1
                give_up = attempts >= self.cfg.max_attempts
                retry_at = now + timedelta(minutes=2 ** attempts)
                update = ("UPDATE notifications SET status=?, attempts=?, last_error=?, send_after=? WHERE id=?",
                          ("failed" if give_up else "queued", attempts, str(e)[:300],
                           retry_at.isoformat(timespec="seconds"), row["id"]))
                failed += 1
            with self.lock, self.conn:
                self.conn.execute(*update)
        return {"sent": sent, "failed": failed}

    def run_forever(self, stop: threading.Event, interval: float = 5.0) -> None:
        while not stop.wait(interval):
            try:
                self.run_once()
            except Exception:  # noqa: BLE001
                log.exception("notification dispatch failed")

"""Online payment gateway (Razorpay).

- Payment links: the driver taps a link (or scans), pays by UPI/card/netbanking.
- Webhooks: Razorpay calls us when the payment is captured; we verify the
  HMAC-SHA256 signature, then mark the ticket paid and open the barrier.
- Refunds for cancelled bookings.

All HTTP goes through an injectable `post` function so it can be tested offline.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass
from typing import Optional

from .config import PaymentConfig, secret
from .notifications import HttpPost, http_post

API = "https://api.razorpay.com/v1"


@dataclass
class WebhookPayment:
    reference: str        # our reference: ticket token, booking code or TOPUP-<account id>
    provider_ref: str     # Razorpay payment id
    amount: float         # rupees
    event: str
    site: str = ""        # site id (multi-site deployments)


def verify_signature(body: bytes, signature: str, webhook_secret: str) -> bool:
    if not webhook_secret or not signature:
        return False
    expected = hmac.new(webhook_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def parse_webhook(payload: dict) -> Optional[WebhookPayment]:
    """Extract a captured payment from a Razorpay webhook body, or None to ignore."""
    event = payload.get("event", "")
    p = payload.get("payload", {})
    payment = (p.get("payment") or {}).get("entity") or {}
    if event == "payment_link.paid":
        link = (p.get("payment_link") or {}).get("entity") or {}
        notes = link.get("notes") or {}
        ref = notes.get("reference") or link.get("reference_id")
    elif event in ("payment.captured", "order.paid"):
        notes = payment.get("notes") or {}
        ref = notes.get("reference")
    else:
        return None
    if not ref or not payment.get("id"):
        return None
    site = notes.get("site") or (payment.get("notes") or {}).get("site") or ""
    return WebhookPayment(ref, payment["id"], round(payment.get("amount", 0) / 100.0, 2), event, site)


class RazorpayGateway:
    def __init__(self, cfg: PaymentConfig, post: HttpPost = http_post):
        self.cfg = cfg
        self.key_id = secret(cfg.razorpay_key_id)
        self.key_secret = secret(cfg.razorpay_key_secret)
        self.post = post

    @property
    def configured(self) -> bool:
        return bool(self.key_id and self.key_secret)

    def _call(self, path: str, body: dict) -> dict:
        if not self.configured:
            raise ValueError("Razorpay keys are not configured")
        auth = base64.b64encode(f"{self.key_id}:{self.key_secret}".encode()).decode()
        status, text = self.post(f"{API}{path}", json.dumps(body).encode(),
                                 {"Authorization": f"Basic {auth}", "Content-Type": "application/json"})
        data = json.loads(text or "{}")
        if status >= 300:
            msg = (data.get("error") or {}).get("description") or text[:200]
            raise ValueError(f"Razorpay error ({status}): {msg}")
        return data

    def create_payment_link(self, reference: str, amount: float, description: str,
                            phone: Optional[str] = None, site: str = "") -> dict:
        notes = {"reference": reference}
        callback = f"{self.cfg.public_url.rstrip('/')}/t/{reference}"
        if site:
            notes["site"] = site
            callback += f"?site={site}"
        body = {
            "amount": int(round(amount * 100)),
            "currency": "INR",
            "reference_id": f"{site}-{reference}" if site else reference,
            "description": description[:2048],
            "notes": notes,
            "callback_url": callback,
            "callback_method": "get",
        }
        if phone:
            body["customer"] = {"contact": phone}
            body["notify"] = {"sms": False, "email": False}  # we send our own messages
        data = self._call("/payment_links", body)
        return {"id": data.get("id"), "url": data.get("short_url")}

    def refund(self, payment_id: str, amount: float) -> dict:
        data = self._call(f"/payments/{payment_id}/refund", {"amount": int(round(amount * 100))})
        return {"id": data.get("id"), "status": data.get("status", "pending")}

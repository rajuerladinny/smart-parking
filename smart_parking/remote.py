"""Send gate events to a central server instead of a local database.

Used by camera workers on separate machines (and later edge devices). They
authenticate with an API key that can only call the gate endpoints.

    python -m smart_parking process rtsp://cam1 --gate entry \\
        --remote https://parking.example.com --api-key spk_... --site mall
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import datetime
from typing import Optional

from .parking import Outcome
from .voting import VoteResult


class RemoteGate:
    """Drop-in for ParkingService.record_entry / record_exit over HTTP."""

    def __init__(self, base_url: str, api_key: str, site: Optional[str] = None, timeout: float = 10.0):
        self.base = base_url.rstrip("/")
        self.api_key, self.site, self.timeout = api_key, site, timeout

    def _post(self, gate: str, body: dict) -> Outcome:
        url = f"{self.base}/api/gate/{gate}" + (f"?site={self.site}" if self.site else "")
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-API-Key": self.api_key})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                d = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:200]
            return Outcome("error", False, f"server refused ({e.code}): {detail}")
        except (urllib.error.URLError, TimeoutError) as e:
            return Outcome("error", False, f"server unreachable: {e}")
        return Outcome(d["status"], d["gate_open"], d["message"], d.get("ticket"), d.get("review_id"), d.get("fee"))

    @staticmethod
    def _body(vote: VoteResult, ts: Optional[datetime], **extra) -> dict:
        body = {"plate": vote.plate or "", "confidence": vote.confidence,
                "time": ts.isoformat(timespec="seconds") if ts else None, **extra}
        if not vote.plate:  # nothing readable: send raw text so the server queues a review
            body = {"reads": [[vote.best_raw or "?", 0.0]], "time": body["time"], **extra}
        return {k: v for k, v in body.items() if v is not None}

    def record_entry(self, vote: VoteResult, ts=None, image=None, vehicle_type=None,
                     plate_category=None, lane=None) -> Outcome:
        return self._post("entry", self._body(vote, ts, vehicle_type=vehicle_type,
                                              plate_category=plate_category, lane=lane))

    def record_exit(self, vote: VoteResult, ts=None, image=None, lane=None) -> Outcome:
        return self._post("exit", self._body(vote, ts, lane=lane))

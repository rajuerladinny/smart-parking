"""Edge agent: runs on a device beside the barrier (Jetson, Raspberry Pi, mini PC).

It replaces RemoteGate when the link to the central server can drop:

* every gate event gets an ``event_id`` and its real time **before** it is sent
* events go into a local SQLite outbox first and are sent in order; if the
  server cannot be reached they wait there and are replayed when it comes back
* the server remembers event ids, so a replay after a timeout never counts a
  car twice
* while offline the barrier follows ``edge.offline_entry`` / ``edge.offline_exit``
  so traffic keeps moving; the server raises an alert if it later disagrees
  (for example a blacklisted plate let in during an outage)
* a heartbeat thread reports FPS, read rate and outbox backlog

    python -m smart_parking edge rtsp://cam1/stream --gate entry
"""
from __future__ import annotations

import base64
import json
import logging
import socket
import sqlite3
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from . import __version__
from .config import EdgeConfig, secret
from .health import CameraStats
from .parking import Outcome
from .voting import VoteResult

log = logging.getLogger("smart_parking.edge")

OUTBOX_SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id   TEXT NOT NULL UNIQUE,
    gate       TEXT NOT NULL,
    body       TEXT NOT NULL,           -- JSON for /api/gate/{gate}
    image      TEXT,                    -- local path of the best frame, uploaded on send
    created_at TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'queued',   -- queued | sent | rejected
    attempts   INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    sent_at    TEXT,
    response   TEXT
);
CREATE INDEX IF NOT EXISTS outbox_queue ON outbox(status, id);
"""

MAX_IMAGE_BYTES = 1_500_000


class Unreachable(Exception):
    """Network error or a 5xx from the server: keep the event and retry later."""


class EdgeAgent:
    """Drop-in for ParkingService.record_entry / record_exit with store-and-forward."""

    def __init__(self, cfg: EdgeConfig, gate: Optional[str] = None, lane: Optional[str] = None,
                 stats: Optional[CameraStats] = None, transport=None):
        if not cfg.server_url:
            raise ValueError("edge.server_url is not set")
        self.cfg = cfg
        self.base = cfg.server_url.rstrip("/")
        self.api_key = secret(cfg.api_key)
        self.camera_id = cfg.camera_id or socket.gethostname()
        self.gate, self.lane = gate, lane
        self.stats = stats or CameraStats()
        self._transport = transport or self._http
        self._send_lock = threading.Lock()
        if cfg.outbox != ":memory:":
            Path(cfg.outbox).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(cfg.outbox, check_same_thread=False, timeout=10)
        self.db.row_factory = sqlite3.Row
        if cfg.outbox != ":memory:":
            self.db.execute("PRAGMA journal_mode = WAL")
        self.db.executescript(OUTBOX_SCHEMA)
        self.online: Optional[bool] = None

    # ------------------------------------------------------------ transport
    def _http(self, method: str, path: str, body: Optional[dict]) -> dict:
        sep = "&" if "?" in path else "?"
        url = f"{self.base}{path}" + (f"{sep}site={self.cfg.site}" if self.cfg.site else "")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Content-Type": "application/json", "X-API-Key": self.api_key})
        try:
            with urllib.request.urlopen(req, timeout=self.cfg.request_timeout) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            if e.code >= 500 or e.code in (408, 429):
                raise Unreachable(f"server error {e.code}") from None
            raise ValueError(f"server refused ({e.code}): {detail}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            raise Unreachable(str(e)) from None

    def _set_online(self, ok: bool) -> None:
        if ok != self.online:
            log.warning("server %s", "reachable" if ok else "UNREACHABLE: buffering events locally")
        self.online = ok

    # ------------------------------------------------------------ outbox
    def _enqueue(self, gate: str, body: dict, image: Optional[str]) -> int:
        with self.db:
            cur = self.db.execute("INSERT INTO outbox (event_id, gate, body, image, created_at) VALUES (?,?,?,?,?)",
                                  (body["event_id"], gate, json.dumps(body), image, body["time"]))
        return cur.lastrowid

    def backlog(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM outbox WHERE status='queued'").fetchone()[0]

    def oldest_queued(self) -> Optional[str]:
        row = self.db.execute("SELECT MIN(created_at) FROM outbox WHERE status='queued'").fetchone()
        return row[0]

    def _payload(self, row) -> dict:
        body = json.loads(row["body"])
        if self.cfg.upload_images and row["image"]:
            try:
                data = Path(row["image"]).read_bytes()
                if len(data) <= MAX_IMAGE_BYTES:
                    body["image_jpeg"] = base64.b64encode(data).decode()
            except OSError:
                pass
        return body

    def flush(self, limit: int = 500) -> dict:
        """Send queued events oldest first. Stops at the first network failure so order is kept."""
        sent = rejected = 0
        with self._send_lock:
            rows = self.db.execute("SELECT * FROM outbox WHERE status='queued' ORDER BY id LIMIT ?",
                                   (limit,)).fetchall()
            for row in rows:
                try:
                    resp = self._transport("POST", f"/api/gate/{row['gate']}", self._payload(row))
                except Unreachable as e:
                    with self.db:
                        self.db.execute("UPDATE outbox SET attempts=attempts+1, last_error=? WHERE id=?",
                                        (str(e)[:300], row["id"]))
                    self._set_online(False)
                    break
                except ValueError as e:  # 4xx: retrying will not help; keep it for inspection
                    with self.db:
                        self.db.execute("UPDATE outbox SET status='rejected', attempts=attempts+1, last_error=? "
                                        "WHERE id=?", (str(e)[:300], row["id"]))
                    rejected += 1
                    log.error("event %s rejected: %s", row["event_id"], e)
                    continue
                with self.db:
                    self.db.execute("UPDATE outbox SET status='sent', attempts=attempts+1, sent_at=?, "
                                    "response=?, last_error=NULL WHERE id=?",
                                    (datetime.now().isoformat(timespec="seconds"), json.dumps(resp), row["id"]))
                self._set_online(True)
                sent += 1
        return {"sent": sent, "rejected": rejected, "queued": self.backlog()}

    def purge(self, keep_days: int = 7) -> int:
        cutoff = (datetime.now() - timedelta(days=keep_days)).isoformat(timespec="seconds")
        with self.db:
            return self.db.execute("DELETE FROM outbox WHERE status='sent' AND sent_at < ?", (cutoff,)).rowcount

    # ------------------------------------------------------------ gate API
    def _submit(self, gate: str, body: dict, image: Optional[str]) -> Outcome:
        body = {k: v for k, v in body.items() if v is not None}
        body.update(event_id=uuid.uuid4().hex, camera_id=self.camera_id)
        self.stats.vehicle()
        outbox_id = self._enqueue(gate, body, image)
        if self.online is not False:  # known offline: decide at once, the flusher retries in the background
            self.flush()
        row = self.db.execute("SELECT status, response, last_error FROM outbox WHERE id=?", (outbox_id,)).fetchone()
        if row["status"] == "sent":
            d = json.loads(row["response"])
            return Outcome(d["status"], d["gate_open"], d["message"], d.get("ticket"), d.get("review_id"),
                           d.get("fee"))
        if row["status"] == "rejected":
            return Outcome("error", False, f"server rejected the event: {row['last_error']}")
        # offline: decide locally, record the decision so the server can check it later
        policy = self.cfg.offline_entry if gate == "entry" else self.cfg.offline_exit
        body["offline_decision"] = policy
        with self.db:
            self.db.execute("UPDATE outbox SET body=? WHERE id=?", (json.dumps(body), outbox_id))
        plate = body.get("plate") or "unreadable plate"
        msg = (f"OFFLINE: {plate} {'let through' if policy == 'open' else 'held for the attendant'}; "
               f"{self.backlog()} event(s) buffered")
        return Outcome("queued_offline", policy == "open", msg)

    @staticmethod
    def _body(vote: VoteResult, ts: Optional[datetime], **extra) -> dict:
        t = (ts or datetime.now()).isoformat(timespec="seconds")
        if not vote.plate:  # nothing readable: send raw text so the server queues a review
            return {"reads": [[vote.best_raw or "?", 0.0]], "time": t, **extra}
        return {"plate": vote.plate, "confidence": vote.confidence, "time": t, **extra}

    def record_entry(self, vote: VoteResult, ts=None, image=None, vehicle_type=None,
                     plate_category=None, lane=None) -> Outcome:
        return self._submit("entry", self._body(vote, ts, vehicle_type=vehicle_type, plate_category=plate_category,
                                                lane=lane or self.lane), image)

    def record_exit(self, vote: VoteResult, ts=None, image=None, lane=None) -> Outcome:
        return self._submit("exit", self._body(vote, ts, lane=lane or self.lane), image)

    # ------------------------------------------------------------ heartbeat
    def heartbeat(self) -> bool:
        body = {"camera_id": self.camera_id, "gate": self.gate, "lane": self.lane, "backlog": self.backlog(),
                "oldest_queued": self.oldest_queued(), "version": __version__, **self.stats.snapshot()}
        try:
            self._transport("POST", "/api/cameras/heartbeat", {k: v for k, v in body.items() if v is not None})
        except Unreachable:
            self._set_online(False)
            return False
        except ValueError as e:
            log.error("heartbeat refused: %s", e)
            return False
        self._set_online(True)
        return True

    def run_background(self, stop: threading.Event) -> list[threading.Thread]:
        """Heartbeats plus a flusher that drains the outbox as soon as the server is back."""
        def beat():
            while True:
                self.heartbeat()
                if stop.wait(self.cfg.heartbeat_seconds):
                    return

        def drain():
            n = 0
            while not stop.wait(self.cfg.flush_seconds):
                n += 1
                if n % 720 == 0:
                    self.purge()
                if self.backlog():
                    r = self.flush()
                    if r["sent"]:
                        log.warning("replayed %d buffered event(s), %d still queued", r["sent"], r["queued"])

        threads = [threading.Thread(target=beat, daemon=True, name="edge-heartbeat"),
                   threading.Thread(target=drain, daemon=True, name="edge-flush")]
        for t in threads:
            t.start()
        return threads

    def status(self) -> dict:
        counts = {r[0]: r[1] for r in self.db.execute("SELECT status, COUNT(*) FROM outbox GROUP BY status")}
        return {"camera_id": self.camera_id, "server": self.base, "online": self.online,
                "queued": counts.get("queued", 0), "sent": counts.get("sent", 0),
                "rejected": counts.get("rejected", 0), "oldest_queued": self.oldest_queued(), **self.stats.snapshot()}

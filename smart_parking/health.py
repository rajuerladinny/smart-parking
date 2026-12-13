"""Camera health: heartbeats from camera workers and edge devices.

Each worker posts a heartbeat every few seconds with its frame rate, how many
plates it detected and read, and how many events are waiting in its offline
outbox. The server marks a camera:

* ``online``   heartbeats arriving, frame rate fine
* ``degraded`` heartbeats arriving but FPS below ``health.min_fps``
* ``dark``     no heartbeat for ``health.camera_dark_after_seconds``, or the
               device reports that its video feed stopped (0 FPS)

Going dark raises an alert on the dashboard feed and notifies the operator;
coming back logs a recovery event.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from .parking import ParkingService, iso, now as _now

FIELDS = ("gate", "lane", "fps", "frames", "detections", "plates_read", "vehicles", "backlog", "version")


@dataclass
class CameraStats:
    """Counters a camera worker keeps while it processes frames (thread-safe)."""
    started: float = field(default_factory=time.monotonic)
    frames: int = 0
    detections: int = 0
    plates_read: int = 0
    vehicles: int = 0
    _window: list = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def frame(self, detected: bool = False, read: bool = False) -> None:
        t = time.monotonic()
        with self._lock:
            self.frames += 1
            self.detections += int(detected)
            self.plates_read += int(read)
            self._window.append(t)
            cutoff = t - 10
            while self._window and self._window[0] < cutoff:
                self._window.pop(0)

    def vehicle(self) -> None:
        with self._lock:
            self.vehicles += 1

    @property
    def fps(self) -> float:
        """Frames processed per second over the last 10 seconds (0 when the video stopped)."""
        t = time.monotonic()
        with self._lock:
            w = [x for x in self._window if x >= t - 10]
            self._window = w
            if len(w) < 2:
                return 0.0
            return round(len(w) / max(t - w[0], 1e-6), 1)

    def snapshot(self) -> dict:
        return {"fps": self.fps, "frames": self.frames, "detections": self.detections,
                "plates_read": self.plates_read, "vehicles": self.vehicles,
                "uptime_seconds": round(time.monotonic() - self.started)}


def record_heartbeat(svc: ParkingService, hb: dict, ts: Optional[datetime] = None,
                     address: str = "") -> dict:
    ts = ts or _now()
    cam = hb["camera_id"]
    values = {k: hb.get(k) for k in FIELDS}
    started = (ts - timedelta(seconds=hb["uptime_seconds"])) if hb.get("uptime_seconds") is not None else None
    with svc.conn:
        exists = svc.conn.execute("SELECT 1 FROM cameras WHERE camera_id=?", (cam,)).fetchone()
        if exists:
            sets = ", ".join(f"{k}=?" for k in values)
            svc.conn.execute(f"UPDATE cameras SET {sets}, last_seen=?, address=?, started_at=COALESCE(?, started_at) "
                             "WHERE camera_id=?",
                             (*values.values(), iso(ts), address, iso(started) if started else None, cam))
        else:
            cols = ", ".join(values)
            svc.conn.execute(f"INSERT INTO cameras (camera_id, {cols}, last_seen, address, started_at, status, "
                             f"status_since) VALUES (?, {', '.join('?' * len(values))}, ?, ?, ?, 'online', ?)",
                             (cam, *values.values(), iso(ts), address, iso(started) if started else None, iso(ts)))
            svc._event(ts, "camera", f"Camera {cam} connected ({hb.get('gate') or 'gate?'})", lane=hb.get("lane"))
    return check_cameras(svc, ts, only=cam)[0]


def _status(row: dict, cfg, ts: datetime) -> str:
    silent = (ts - datetime.fromisoformat(row["last_seen"])).total_seconds()
    if silent > cfg.health.camera_dark_after_seconds:
        return "dark"
    if not row["frames"] or row["fps"] is None:
        return "online"     # just started, no frames yet
    if row["fps"] < 0.5:
        return "dark"       # device is alive but the video feed stopped
    if row["fps"] < cfg.health.min_fps:
        return "degraded"
    return "online"


def check_cameras(svc: ParkingService, ts: Optional[datetime] = None, only: Optional[str] = None) -> list[dict]:
    """Recompute every camera's status; raise an alert when one goes dark or recovers."""
    ts = ts or _now()
    q = "SELECT * FROM cameras" + (" WHERE camera_id=?" if only else "") + " ORDER BY gate, camera_id"
    rows = [dict(r) for r in svc.conn.execute(q, (only,) if only else ())]
    changed = False
    for row in rows:
        status = _status(row, svc.cfg, ts)
        if status != row["status"]:
            cam, gate = row["camera_id"], row["gate"] or "gate"
            if status == "dark":
                silent = (ts - datetime.fromisoformat(row["last_seen"])).total_seconds()
                why = (f"no heartbeat since {row['last_seen'][11:19]}"
                       if silent > svc.cfg.health.camera_dark_after_seconds else "video feed stopped (0 FPS)")
                svc._event(ts, "alert", f"Camera {cam} ({gate}) went dark: {why}", severity="alert",
                           lane=row["lane"])
                svc._notify("alert_camera_dark", svc.cfg.notifications.operator_phone, ts,
                            camera=cam, gate=gate, last_seen=row["last_seen"][11:16])
            elif row["status"] == "dark":
                svc._event(ts, "camera", f"Camera {cam} is back online", lane=row["lane"])
                svc._notify("alert_camera_back", svc.cfg.notifications.operator_phone, ts, camera=cam)
            elif status == "degraded":
                svc._event(ts, "camera", f"Camera {cam} is slow: {row['fps']:.1f} FPS", severity="warning",
                           lane=row["lane"])
            svc.conn.execute("UPDATE cameras SET status=?, status_since=? WHERE camera_id=?",
                             (status, iso(ts), cam))
            row["status"], row["status_since"] = status, iso(ts)
            changed = True
        row["seconds_since_seen"] = round((ts - datetime.fromisoformat(row["last_seen"])).total_seconds())
        row["read_rate"] = round(row["plates_read"] / row["detections"], 3) if row["detections"] else None
    if changed:
        svc.conn.commit()
    return rows


def remove_camera(svc: ParkingService, camera_id: str) -> None:
    with svc.conn:
        if svc.conn.execute("DELETE FROM cameras WHERE camera_id=?", (camera_id,)).rowcount == 0:
            raise ValueError(f"No camera '{camera_id}'")


def run_health_checks(services: dict, lock: threading.Lock, stop: threading.Event, interval: int = 15) -> None:
    """Background loop for `serve`: spot cameras that went dark between heartbeats."""
    while not stop.wait(interval):
        for svc in services.values():
            with lock:
                check_cameras(svc)

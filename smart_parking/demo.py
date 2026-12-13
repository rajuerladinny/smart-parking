"""Demo mode: simulate a day of traffic with realistic, noisy OCR so the
dashboard, voting, review queue, bookings and payments can be seen working
without any cameras or model weights."""
from __future__ import annotations

import random
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from .config import Config
from .parking import ParkingService, manual_vote, now
from .plates import TO_DIGIT, TO_LETTER, get_validator
from .voting import PlateVoter

STATES = ["MH", "DL", "KA", "TN", "TS", "GJ", "UP", "RJ", "KL", "WB", "HR", "PB"]
TYPES = ["car"] * 14 + ["bike"] * 4 + ["truck", "bus"]
CONFUSE = {**{k: v for k, v in TO_DIGIT.items() if k in "OBSZGI"}, **{k: v for k, v in TO_LETTER.items() if k in "0851"}}


def random_plate(rng: random.Random) -> str:
    series = "".join(rng.choice("ABCDEFGHJKLMNPRSTUVWXYZ") for _ in range(rng.choice((1, 2, 2, 2))))
    return f"{rng.choice(STATES)}{rng.randint(1, 50):02d}{series}{rng.randint(1, 9999):04d}"


def noisy_reads(plate: str, rng: random.Random, frames: int = 8, quality: float = 0.85) -> list[tuple[str, float]]:
    """Simulate OCR over several frames: look-alike swaps, dropped chars, junk."""
    reads = []
    for _ in range(frames):
        if rng.random() > quality:
            chars = list(plate)
            for _ in range(rng.randint(1, 2)):
                i = rng.randrange(len(chars))
                r = rng.random()
                if r < 0.6 and chars[i] in CONFUSE:
                    chars[i] = CONFUSE[chars[i]]
                elif r < 0.8:
                    chars.pop(i)
                else:
                    chars[i] = rng.choice("ABCDEFGH0123456789")
            text, conf = "".join(chars), rng.uniform(0.45, 0.8)
        else:
            text, conf = plate, rng.uniform(0.82, 0.99)
        if rng.random() < 0.15:
            text = text[:4] + " " + text[4:]  # OCR splitting lines / adding spaces
        reads.append((text, round(conf, 3)))
    return reads


def render_frame(plate: str, category: str, path: Path, rng: random.Random) -> Optional[str]:
    """Draw a simple synthetic gate-camera frame so the review queue has photos."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None
    img = np.zeros((360, 640, 3), np.uint8)
    img[:] = (38, 34, 30)
    cv2.rectangle(img, (0, 260), (640, 360), (60, 58, 55), -1)  # road
    look = random.Random(plate)  # same car looks the same at entry and exit
    body = tuple(int(c) for c in look.choice([(40, 40, 150), (130, 130, 130), (45, 45, 45), (140, 80, 30), (200, 200, 200)]))
    x = look.randint(60, 120)
    cv2.rectangle(img, (x, 60), (x + 460, 320), body, -1, cv2.LINE_AA)
    cv2.rectangle(img, (x + 50, 75), (x + 410, 165), (80, 70, 60), -1)  # windscreen
    bg, fg = ((40, 150, 30), (255, 255, 255)) if category == "ev" else ((235, 235, 235), (20, 20, 20))
    pw, ph = 300, 64
    px, py = x + 80, 220
    cv2.rectangle(img, (px, py), (px + pw, py + ph), bg, -1)
    cv2.rectangle(img, (px, py), (px + pw, py + ph), (0, 0, 0), 3)
    scale = 1.25 if len(plate) <= 9 else 1.1
    (tw, th), _ = cv2.getTextSize(plate, cv2.FONT_HERSHEY_SIMPLEX, scale, 3)
    cv2.putText(img, plate, (px + (pw - tw) // 2, py + (ph + th) // 2), cv2.FONT_HERSHEY_SIMPLEX,
                scale, fg, 3, cv2.LINE_AA)
    cv2.rectangle(img, (px - 6, py - 6), (px + pw + 6, py + ph + 6), (0, 255, 0), 2)
    if rng.random() < 0.3:  # glare / blur on some frames
        img = cv2.GaussianBlur(img, (7, 7), 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(path), img)
    return str(path)


def vote(cfg: Config, reads):
    v = PlateVoter(get_validator(cfg.plates.format), cfg.ocr.min_votes)
    for text, conf in reads:
        v.add(text, conf)
    return v.result()


ENTRY_LANES = ["Lane 1 (in)", "Lane 2 (in)"]
EXIT_LANES = ["Lane 3 (out)"]


def seed_history(svc: ParkingService, cfg: Config, days: int = 21, vehicles: int = 260) -> int:
    """Simulate previous days (no photos or incidents) so the forecast has history."""
    today = now()
    total = 0
    for back in range(days, 0, -1):
        day = today - timedelta(days=back)
        total += seed_day(svc, cfg, day=day, vehicles=vehicles, seed=1000 + back,
                          extras=False, images=False)["entries"]
    with svc.conn:  # past reviews would have been handled by staff at the time
        svc.conn.execute("UPDATE review_queue SET resolved=1, resolution='confirm (history)', "
                         "resolved_at=created_at WHERE resolved=0 AND created_at < ?",
                         (today.replace(hour=0, minute=0, second=0).isoformat(),))
    return total


def seed_day(svc: ParkingService, cfg: Config, day: Optional[datetime] = None,
             vehicles: int = 260, seed: int = 7, extras: bool = True, images: bool = True) -> dict:
    """Fill the database with one day of traffic (today: up to the current time)."""
    rng = random.Random(seed)
    end = now() if day is None else day.replace(hour=23, minute=59, second=0, microsecond=0)
    start = end.replace(hour=6, minute=30, second=0)
    if day is None and end <= start + timedelta(hours=1):  # early morning: use yesterday
        start -= timedelta(days=1)
    full_day_end = start.replace(hour=23, minute=0)
    span = (full_day_end - start).total_seconds()
    if (day or end).weekday() >= 5:      # quieter weekends
        vehicles = int(vehicles * 0.7)

    actions: list[tuple[datetime, str, dict]] = []
    pass_plates: list[str] = []
    vip = None
    if extras:
        pass_plates, vip, booked = _extras(svc, rng, start, end, span, actions)
    else:
        booked = []

    for i in range(vehicles):
        regulars = pass_plates + ([vip] if vip else [])
        plate = regulars[i // 15] if i % 15 == 0 and i // 15 < len(regulars) else random_plate(rng)
        t_in = start + timedelta(seconds=span * rng.betavariate(2, 2.2))
        stay = timedelta(minutes=rng.choice([8, 25, 45, 70, 95, 130, 180, 240, 330]) + rng.randint(0, 20))
        is_ev = rng.random() < 0.15
        actions.append((t_in, "entry", dict(plate=plate, vtype=rng.choice(TYPES), lane=rng.choice(ENTRY_LANES),
                                             cat="ev" if is_ev else "private", quality=rng.uniform(0.75, 0.97))))
        actions.append((t_in + stay, "exit", dict(plate=plate, quality=rng.uniform(0.75, 0.97),
                                                  lane=EXIT_LANES[0], pay=not extras or rng.random() < 0.85)))
    for p, bstart in booked:
        actions.append((bstart + timedelta(minutes=10), "entry",
                        dict(plate=p, vtype="car", cat="private", quality=0.9, lane=ENTRY_LANES[0])))
        actions.append((bstart + timedelta(hours=4), "exit",
                        dict(plate=p, quality=0.9, pay=True, lane=EXIT_LANES[0])))
    # past days run until the next morning so late cars leave; today stops at "now"
    cutoff = end if day is None else start + timedelta(hours=23, minutes=30)
    return _run_actions(svc, cfg, rng, actions, cutoff, images)


def _extras(svc, rng, start, end, span, actions):
    """Passes, VIP, blacklist, bookings and a few incidents for the review queue."""
    pass_plates = [random_plate(rng) for _ in range(3)]
    for p in pass_plates:
        svc.add_to_list(p, "pass", valid_to=end + timedelta(days=20), note="Monthly pass", ts=start)
    vip = random_plate(rng)
    svc.add_to_list(vip, "vip", note="Hospital staff", ts=start)
    bad = random_plate(rng)
    svc.add_to_list(bad, "blacklist", note="Unpaid dues x3", ts=start)
    # wallet accounts (fictional numbers): a fleet that pays automatically, one low on balance
    fleet = [random_plate(rng), random_plate(rng)]
    a = svc.create_account("Swift Logistics (fleet)", "+910000000001", fleet, credit_limit=500, ts=start)
    svc.topup(a["id"], 1500, "counter", ts=start)
    commuter = random_plate(rng)
    b = svc.create_account("Priya (commuter)", "+910000000002", [commuter], ts=start)
    svc.topup(b["id"], 150, "counter", ts=start)
    pass_plates = pass_plates + fleet + [commuter]

    def at(frac: float) -> datetime:
        return start + timedelta(seconds=span * frac)

    # bookings made the evening before: two honoured, one no-show, one future
    booked = []
    for frac, show in ((0.15, True), (0.45, True), (0.25, False)):
        p = random_plate(rng)
        bstart = at(frac).replace(second=0)
        svc.create_reservation(p, bstart, bstart + timedelta(hours=3), "car", ts=start - timedelta(hours=12))
        if show:
            booked.append((p, bstart))
    fut = end + timedelta(hours=2)
    svc.create_reservation(random_plate(rng), fut, fut + timedelta(hours=4), "car", ts=start)

    actions.append((at(0.55), "entry", dict(plate=bad, vtype="car", cat="private", quality=0.95)))
    actions.append((at(0.62), "entry_unreadable", {}))
    actions.append((at(0.7), "exit_unknown", dict(plate=random_plate(rng))))

    return pass_plates, vip, booked


def _run_actions(svc, cfg, rng, actions, end, images) -> dict:
    actions = [a for a in actions if a[0] <= end]
    actions.sort(key=lambda a: a[0])
    counts = {"entries": 0, "exits": 0, "reviews": 0}
    admitted: set[str] = set()
    frames = Path(cfg.frames_dir)
    cats: dict[str, str] = {}
    for n, (ts, kind, a) in enumerate(actions):
        img = None
        if "plate" in a:
            cats.setdefault(a["plate"], a.get("cat", "private"))
            if images:
                img = render_frame(a["plate"], cats[a["plate"]],
                                   frames / f"demo_{ts:%Y%m%d}_{kind}_{n:04d}.jpg", rng)
        if kind == "entry":
            o = svc.record_entry(vote(cfg, noisy_reads(a["plate"], rng, quality=a["quality"])), ts,
                                 img, a["vtype"], a["cat"], a.get("lane"))
            if o.status == "ticket_issued":
                counts["entries"] += 1
                admitted.add(a["plate"])
        elif kind == "exit":
            if a["plate"] not in admitted:   # turned away at entry (full / blacklisted)
                continue
            admitted.discard(a["plate"])
            o = svc.record_exit(vote(cfg, noisy_reads(a["plate"], rng, quality=a["quality"])), ts, img,
                                a.get("lane"))
            counts["exits"] += o.status in ("exited", "awaiting_payment")
            if o.status == "awaiting_payment" and a["pay"]:
                svc.mark_paid(o.ticket["token"], "UPI-DEMO", ts + timedelta(minutes=1))
        elif kind == "entry_unreadable":
            svc.record_entry(vote(cfg, [("#@!", 0.2), ("", 0.1), ("M1", 0.3)]), ts)
        elif kind == "exit_unknown":
            svc.record_exit(manual_vote(a["plate"]), ts, img)
    counts["reviews"] = len(svc.pending_reviews())
    return counts


def demo_cameras() -> list[dict]:
    lanes = [(lane, "entry") for lane in ENTRY_LANES] + [(lane, "exit") for lane in EXIT_LANES]
    cams = [{"camera_id": f"edge-cam-{i + 1}", "gate": gate, "lane": lane, "fps": 14.0 if gate == "entry" else 12.0}
            for i, (lane, gate) in enumerate(lanes)]
    for c in cams:
        c.update(frames=0, detections=0, plates_read=0, vehicles=0, uptime_seconds=0, version="demo")
    return cams


def _demo_heartbeats(svc: ParkingService, cams: list[dict], rng: random.Random) -> None:
    """Simulated edge devices: one lane camera drops out now and then and comes back."""
    from .health import check_cameras, record_heartbeat
    for i, c in enumerate(cams):
        if i == len(cams) - 1 and (time.time() // 300) % 4 == 3:
            continue   # last camera goes quiet for 5 minutes in every 20 so the alert shows
        n = rng.randint(60, 110)
        c["frames"] += n
        c["detections"] += n // 6
        c["plates_read"] += int(n // 6 * rng.uniform(0.86, 0.97))
        c["vehicles"] += rng.randint(0, 1)
        c["uptime_seconds"] += 6
        record_heartbeat(svc, {**c, "fps": round(c["fps"] + rng.uniform(-1.5, 1.5), 1), "backlog": 0})
    check_cameras(svc)


def live_traffic(svc: ParkingService, cfg: Config, lock: threading.Lock,
                 stop: threading.Event, interval: float = 6.0, seed: int = 99) -> None:
    """Background thread: keep cars arriving and leaving so the dashboard moves."""
    rng = random.Random(seed)
    cams = demo_cameras()
    while not stop.wait(rng.uniform(interval * 0.5, interval * 1.5)):
        with lock:
            _demo_heartbeats(svc, cams, rng)
            parked = svc.open_tickets()
            try:
                if parked and (rng.random() < 0.45 or len(parked) > cfg.facility.capacity * 0.85):
                    t = rng.choice(parked)
                    img = render_frame(t["plate"], t["plate_category"] or "private",
                                       Path(cfg.frames_dir) / f"live_exit_{time.time_ns()}.jpg", rng)
                    o = svc.record_exit(vote(cfg, noisy_reads(t["plate"], rng, quality=0.85)), None, img,
                                        EXIT_LANES[0])
                    if o.status == "awaiting_payment" and rng.random() < 0.8:
                        svc.mark_paid(o.ticket["token"], "UPI-LIVE")
                else:
                    plate, cat = random_plate(rng), "ev" if rng.random() < 0.15 else "private"
                    img = render_frame(plate, cat, Path(cfg.frames_dir) / f"live_entry_{time.time_ns()}.jpg", rng)
                    svc.record_entry(vote(cfg, noisy_reads(plate, rng, quality=rng.uniform(0.75, 0.97))),
                                     None, img, rng.choice(TYPES), cat, rng.choice(ENTRY_LANES))
            except ValueError:
                pass

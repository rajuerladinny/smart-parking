"""The parking engine: gate decisions, tickets, bookings, passes, billing,
review queue and the live event feed. Camera workers, the CLI and the web
API all go through this one class."""
from __future__ import annotations

import json
import secrets
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from .config import Config
from . import notifications as notify
from .plates import edit_distance, get_validator, normalize
from .pricing import FeeBreakdown, calculate_fee
from .voting import VoteResult

LIST_TYPES = ("pass", "vip", "blacklist")


def _duration(minutes: float) -> str:
    return f"{int(minutes // 60)}h {int(minutes % 60)}m"


@dataclass
class Outcome:
    status: str          # ticket_issued | already_parked | denied | exited | awaiting_payment | review
    gate_open: bool
    message: str = ""
    ticket: Optional[dict] = None
    review_id: Optional[int] = None
    fee: Optional[dict] = None
    extra: dict = field(default_factory=dict)


def now() -> datetime:
    return datetime.now().replace(microsecond=0)


def iso(ts: datetime) -> str:
    return ts.isoformat(timespec="seconds")


def manual_vote(plate: str) -> VoteResult:
    """A vote for a plate typed by an attendant or booking form (full confidence)."""
    p = normalize(plate)
    return VoteResult(plate=p or None, confidence=1.0, votes=1, total_reads=1,
                      candidates={p: 1.0} if p else {}, best_raw=p)


class ParkingService:
    def __init__(self, conn: sqlite3.Connection, config: Config, site_id: str = "main",
                 multi_site: bool = False):
        self.conn = conn
        self.cfg = config
        self.site_id = site_id
        self.multi_site = multi_site
        self.validator = get_validator(config.plates.format)

    # ------------------------------------------------------- notifications
    def money(self, amount: float) -> str:
        cur = self.cfg.pricing.currency
        return f"₹{amount:,.2f}" if cur == "INR" else f"{amount:,.2f} {cur}"

    def _notify(self, template: str, recipient: Optional[str], ts: datetime,
                send_after: Optional[datetime] = None, ref: Optional[str] = None, **ctx) -> None:
        ctx.setdefault("facility", self.cfg.facility.name)
        ctx.setdefault("time", ts.strftime("%H:%M"))
        notify.enqueue(self.conn, self.cfg.notifications, template, recipient, ts, send_after, ref, **ctx)

    def _account_for_plate(self, plate: str) -> Optional[dict]:
        return self._one("""SELECT a.* FROM accounts a JOIN account_vehicles v ON v.account_id = a.id
                            WHERE v.plate=? AND a.active=1""", (plate,))

    def _contact_for_ticket(self, ticket: dict) -> Optional[str]:
        acct = self._account_for_plate(ticket["plate"])
        if acct and acct["phone"]:
            return acct["phone"]
        if ticket.get("reservation_id"):
            r = self._one("SELECT contact FROM reservations WHERE id=?", (ticket["reservation_id"],))
            if r and r["contact"]:
                return r["contact"]
        return None

    def pay_url(self, token: str) -> str:
        url = f"{self.cfg.payment.public_url.rstrip('/')}/t/{token}"
        return f"{url}?site={self.site_id}" if self.multi_site else url

    # ------------------------------------------------------------------ utils
    def _one(self, sql: str, args=()) -> Optional[dict]:
        row = self.conn.execute(sql, args).fetchone()
        return dict(row) if row else None

    def _all(self, sql: str, args=()) -> list[dict]:
        return [dict(r) for r in self.conn.execute(sql, args)]

    def _token(self, prefix: str, table: str, column: str) -> str:
        while True:
            token = f"{prefix}-{secrets.token_hex(4).upper()}"
            if not self.conn.execute(f"SELECT 1 FROM {table} WHERE {column}=?", (token,)).fetchone():
                return token

    def _event(self, ts: datetime, kind: str, message: str, plate: Optional[str] = None,
               ticket_id: Optional[int] = None, severity: str = "info", lane: Optional[str] = None) -> None:
        self.conn.execute(
            "INSERT INTO events (ts, kind, plate, message, ticket_id, severity, lane) VALUES (?,?,?,?,?,?,?)",
            (iso(ts), kind, plate, message, ticket_id, severity, lane))

    def _review(self, ts: datetime, gate: str, reason: str, vote: VoteResult,
                image: Optional[str], ticket_id: Optional[int] = None) -> int:
        cur = self.conn.execute(
            """INSERT INTO review_queue (created_at, gate, reason, plate_read, raw_text, confidence,
                                         candidates, image_path, ticket_id)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (iso(ts), gate, reason, vote.plate, vote.best_raw, vote.confidence,
             json.dumps(vote.candidates), image, ticket_id))
        self._event(ts, "review", f"{gate} needs review: {reason.replace('_', ' ')} "
                                  f"({vote.plate or vote.best_raw or 'no read'})",
                    vote.plate, ticket_id, "warning")
        return cur.lastrowid

    def ticket(self, token: str) -> Optional[dict]:
        return self._one("SELECT * FROM tickets WHERE token=?", (token,))

    def ticket_by_id(self, ticket_id: int) -> dict:
        return self._one("SELECT * FROM tickets WHERE id=?", (ticket_id,))

    def open_ticket(self, plate: str) -> Optional[dict]:
        return self._one("SELECT * FROM tickets WHERE plate=? AND status='parked'", (plate,))

    def open_tickets(self) -> list[dict]:
        return self._all("SELECT * FROM tickets WHERE status='parked' ORDER BY entry_time")

    # ----------------------------------------------------- lists (pass / vip / blacklist)
    def add_to_list(self, plate: str, list_type: str, valid_from: Optional[datetime] = None,
                    valid_to: Optional[datetime] = None, note: str = "",
                    ts: Optional[datetime] = None) -> dict:
        if list_type not in LIST_TYPES:
            raise ValueError(f"list_type must be one of {LIST_TYPES}")
        plate = normalize(plate)
        if not plate:
            raise ValueError("plate is required")
        ts = ts or now()
        with self.conn:
            self.conn.execute(
                """INSERT INTO vehicle_lists (plate, list_type, valid_from, valid_to, note, created_at)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(plate, list_type) DO UPDATE SET
                     valid_from=excluded.valid_from, valid_to=excluded.valid_to, note=excluded.note""",
                (plate, list_type, iso(valid_from) if valid_from else None,
                 iso(valid_to) if valid_to else None, note, iso(ts)))
        return self._one("SELECT * FROM vehicle_lists WHERE plate=? AND list_type=?", (plate, list_type))

    def remove_from_list(self, plate: str, list_type: str) -> None:
        with self.conn:
            cur = self.conn.execute("DELETE FROM vehicle_lists WHERE plate=? AND list_type=?",
                                    (normalize(plate), list_type))
        if cur.rowcount == 0:
            raise ValueError(f"{plate} is not on the {list_type} list")

    def lists(self) -> list[dict]:
        return self._all("SELECT * FROM vehicle_lists ORDER BY list_type, plate")

    def list_memberships(self, plate: str, ts: datetime) -> set[str]:
        t = iso(ts)
        rows = self.conn.execute(
            """SELECT list_type FROM vehicle_lists WHERE plate=?
               AND (valid_from IS NULL OR valid_from <= ?) AND (valid_to IS NULL OR valid_to >= ?)""",
            (plate, t, t)).fetchall()
        return {r[0] for r in rows}

    # ------------------------------------------------------------ reservations
    def _expire_reservations(self, ts: datetime) -> None:
        cutoff = iso(ts - timedelta(minutes=self.cfg.reservations.late_grace_minutes))
        for r in self._all("SELECT * FROM reservations WHERE status='booked' AND start_time < ?", (cutoff,)):
            self.conn.execute("UPDATE reservations SET status='expired' WHERE id=?", (r["id"],))
            self._event(ts, "reservation", f"Booking {r['code']} for {r['plate']} expired (no-show)",
                        r["plate"], severity="warning")

    def _held_slots(self, ts: datetime) -> int:
        """Booked (not yet arrived) reservations whose arrival window covers `ts`."""
        g = self.cfg.reservations
        lo = iso(ts - timedelta(minutes=g.late_grace_minutes))
        hi = iso(ts + timedelta(minutes=g.early_grace_minutes))
        return self.conn.execute(
            "SELECT COUNT(*) FROM reservations WHERE status='booked' AND start_time BETWEEN ? AND ?",
            (lo, hi)).fetchone()[0]

    def quote(self, start: datetime, end: datetime, vehicle_type: Optional[str] = None,
              is_ev: bool = False) -> FeeBreakdown:
        return calculate_fee(self.cfg.pricing, start, end, vehicle_type, is_ev=is_ev)

    def create_reservation(self, plate: str, start: datetime, end: datetime,
                           vehicle_type: Optional[str] = None, contact: str = "",
                           ts: Optional[datetime] = None) -> dict:
        ts = ts or now()
        plate = normalize(plate)
        match = self.validator.validate(plate)
        if not match:
            raise ValueError(f"'{plate}' is not a valid plate")
        plate = match.plate
        if end <= start:
            raise ValueError("booking end must be after start")
        if end < ts:
            raise ValueError("booking is in the past")
        with self.conn:
            dup = self._one("""SELECT code FROM reservations WHERE plate=? AND status IN ('booked','checked_in')
                               AND start_time < ? AND end_time > ?""", (plate, iso(end), iso(start)))
            if dup:
                raise ValueError(f"{plate} already has booking {dup['code']} in that window")
            overlapping = self.conn.execute(
                """SELECT COUNT(*) FROM reservations WHERE status IN ('booked','checked_in')
                   AND start_time < ? AND end_time > ?""", (iso(end), iso(start))).fetchone()[0]
            if overlapping >= self.cfg.facility.capacity:
                raise ValueError("No slots available for that window")
            fee = self.quote(start, end, vehicle_type)
            code = self._token("BK", "reservations", "code")
            self.conn.execute(
                """INSERT INTO reservations (code, plate, vehicle_type, start_time, end_time,
                                             prepaid_amount, created_at, contact)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (code, plate, vehicle_type, iso(start), iso(end), fee.total, iso(ts), contact))
            self._event(ts, "reservation", f"Booking {code} for {plate} "
                        f"{start:%d %b %H:%M}-{end:%H:%M}, prepaid {fee.total:.2f}", plate)
            if contact:
                self._notify("booking_confirmed", contact, ts, ref=code, code=code, plate=plate,
                             start=f"{start:%d %b %H:%M}", end=f"{end:%H:%M}", amount=self.money(fee.total))
                remind_at = start - timedelta(minutes=self.cfg.notifications.reminder_minutes_before)
                if remind_at > ts:
                    self._notify("booking_reminder", contact, ts, send_after=remind_at, ref=code,
                                 code=code, plate=plate, start=f"{start:%H:%M}")
        return self.reservation(code)

    def reservation(self, code: str) -> Optional[dict]:
        return self._one("SELECT * FROM reservations WHERE code=?", (code,))

    def reservations(self, status: Optional[str] = None) -> list[dict]:
        if status:
            return self._all("SELECT * FROM reservations WHERE status=? ORDER BY start_time", (status,))
        return self._all("SELECT * FROM reservations ORDER BY start_time DESC")

    def cancel_reservation(self, code: str, ts: Optional[datetime] = None) -> dict:
        ts = ts or now()
        with self.conn:
            cur = self.conn.execute(
                "UPDATE reservations SET status='cancelled' WHERE code=? AND status='booked'", (code,))
            if cur.rowcount == 0:
                raise ValueError(f"No active booking {code}")
            r = self.reservation(code)
            refund_status = "not needed"
            if r["prepaid_amount"] > 0:
                provider = "razorpay" if (r["payment_ref"] or "").startswith("pay_") else "manual"
                self.conn.execute(
                    """INSERT INTO payments (kind, reservation_id, provider, provider_ref, amount, status, created_at)
                       VALUES ('refund',?,?,?,?,'pending',?)""",
                    (r["id"], provider, f"REFUND-{code}", r["prepaid_amount"], iso(ts)))
                refund_status = "pending"
            self.conn.execute("UPDATE reservations SET refund_status=? WHERE id=?", (refund_status, r["id"]))
            notify.cancel(self.conn, code, "booking_reminder")
            self._event(ts, "reservation", f"Booking {code} cancelled; refund {r['prepaid_amount']:.2f} "
                                           f"{refund_status}", r["plate"])
            if r["contact"]:
                self._notify("booking_cancelled", r["contact"], ts, ref=code, code=code,
                             amount=self.money(r["prepaid_amount"]), refund_status=refund_status)
            r = self.reservation(code)
        return r

    def _active_reservation(self, plate: str, ts: datetime) -> Optional[dict]:
        g = self.cfg.reservations
        return self._one(
            """SELECT * FROM reservations WHERE plate=? AND status='booked'
               AND start_time BETWEEN ? AND ? ORDER BY start_time LIMIT 1""",
            (plate, iso(ts - timedelta(minutes=g.late_grace_minutes)),
             iso(ts + timedelta(minutes=g.early_grace_minutes))))

    # -------------------------------------------------------------- occupancy
    def occupancy(self, ts: Optional[datetime] = None) -> dict:
        ts = ts or now()
        parked = self.conn.execute("SELECT COUNT(*) FROM tickets WHERE status='parked'").fetchone()[0]
        held = self._held_slots(ts)
        cap = self.cfg.facility.capacity
        return {"capacity": cap, "parked": parked, "held_for_bookings": held,
                "available": max(cap - parked - held, 0)}

    # ------------------------------------------------------------------ entry
    def record_entry(self, vote: VoteResult, ts: Optional[datetime] = None,
                     image: Optional[str] = None, vehicle_type: Optional[str] = None,
                     plate_category: Optional[str] = None, lane: Optional[str] = None) -> Outcome:
        ts = ts or now()
        with self.conn:
            self._expire_reservations(ts)
            if vote.plate is None:
                rid = self._review(ts, "entry", "unreadable_plate", vote, image)
                return Outcome("review", False, "Plate unreadable; attendant notified", review_id=rid)

            plate = vote.plate
            lists = self.list_memberships(plate, ts)
            if "blacklist" in lists:
                rid = self._review(ts, "entry", "blacklisted", vote, image)
                self._event(ts, "alert", f"Blacklisted vehicle {plate} at entry", plate, severity="alert")
                if self.cfg.notifications.operator_phone:
                    self._notify("alert_blacklist", self.cfg.notifications.operator_phone, ts, plate=plate)
                return Outcome("denied", False, f"{plate} is blacklisted; entry refused", review_id=rid)

            existing = self.open_ticket(plate)
            if existing:
                return Outcome("already_parked", True, f"{plate} already parked on {existing['token']}",
                               ticket=existing)

            reservation = self._active_reservation(plate, ts)
            access = ("vip" if "vip" in lists else "pass" if "pass" in lists
                      else "reservation" if reservation else "visitor")
            if access == "visitor" and self.occupancy(ts)["available"] <= 0:
                self._event(ts, "denied", f"Facility full; {plate} turned away", plate, severity="warning")
                recent = self.conn.execute(
                    "SELECT 1 FROM notifications WHERE template='alert_full' AND created_at > ?",
                    (iso(ts - timedelta(minutes=30)),)).fetchone()
                if self.cfg.notifications.operator_phone and not recent:  # at most one alert per 30 min
                    self._notify("alert_full", self.cfg.notifications.operator_phone, ts)
                return Outcome("denied", False, "Facility full")

            cur = self.conn.execute(
                """INSERT INTO tickets (token, plate, vehicle_type, plate_category, entry_time,
                       entry_confidence, entry_image, access_type, reservation_id, currency, entry_lane)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (self._token("PK", "tickets", "token"), plate,
                 vehicle_type or self.cfg.pricing.default_vehicle_type, plate_category,
                 iso(ts), vote.confidence, image, access,
                 reservation["id"] if reservation else None, self.cfg.pricing.currency, lane))
            ticket = self.ticket_by_id(cur.lastrowid)
            if reservation:
                self.conn.execute("UPDATE reservations SET status='checked_in' WHERE id=?",
                                  (reservation["id"],))
            label = {"vip": " (VIP)", "pass": " (pass holder)",
                     "reservation": f" (booking {reservation['code']})" if reservation else ""}.get(access, "")
            where = f" via {lane}" if lane else ""
            self._event(ts, "entry", f"{plate} entered{where}{label}, ticket {ticket['token']}", plate,
                        ticket["id"], lane=lane)

            acct = self._account_for_plate(plate)
            if reservation and reservation["contact"]:
                self._notify("booking_checked_in", reservation["contact"], ts, plate=plate,
                             code=reservation["code"])
            elif acct and acct["phone"]:
                self._notify("entry_welcome", acct["phone"], ts, plate=plate, token=ticket["token"])

            rid = None
            if vote.confidence < self.cfg.plates.min_confidence:
                # never block the lane on a shaky read: issue the ticket, ask a human to confirm
                rid = self._review(ts, "entry", "low_confidence", vote, image, ticket["id"])
            return Outcome("ticket_issued", True, f"Ticket {ticket['token']} issued for {plate}{label}",
                           ticket=ticket, review_id=rid)

    # ------------------------------------------------------------------- exit
    def _match_exit(self, plate: str) -> tuple[Optional[dict], Optional[str]]:
        exact = self.open_ticket(plate)
        if exact:
            return exact, "exact"
        if self.cfg.matching.allow_fuzzy_exit:
            near = [t for t in self.open_tickets() if edit_distance(t["plate"], plate) <= 1]
            if len(near) == 1:
                return near[0], "fuzzy"
        return None, None

    def _close(self, ticket: dict, ts: datetime, match_type: str, plate_read: Optional[str],
               confidence: Optional[float], image: Optional[str],
               lane: Optional[str] = None) -> tuple[dict, FeeBreakdown]:
        prepaid = 0.0
        if ticket["reservation_id"]:
            res = self._one("SELECT * FROM reservations WHERE id=?", (ticket["reservation_id"],))
            prepaid = res["prepaid_amount"]
            self.conn.execute("UPDATE reservations SET status='completed' WHERE id=?", (res["id"],))
        fee = calculate_fee(
            self.cfg.pricing, datetime.fromisoformat(ticket["entry_time"]), ts,
            ticket["vehicle_type"], is_ev=ticket["plate_category"] == "ev", prepaid=prepaid,
            pass_holder=ticket["access_type"] in ("pass", "vip"))
        self.conn.execute(
            """UPDATE tickets SET exit_time=?, exit_plate_read=?, exit_confidence=?, exit_image=?,
                   match_type=?, duration_minutes=?, fee=?, fee_breakdown=?, status='exited',
                   payment_status=?, exit_lane=?
               WHERE id=?""",
            (iso(ts), plate_read, confidence, image, match_type, round(fee.minutes, 2), fee.total,
             json.dumps(fee.to_dict()), "free" if fee.total == 0 else "unpaid", lane, ticket["id"]))
        return self.ticket_by_id(ticket["id"]), fee

    def _exit_outcome(self, closed: dict, fee: FeeBreakdown, match_type: str, ts: datetime,
                      review_id: Optional[int] = None, lane: Optional[str] = None) -> Outcome:
        mins = closed["duration_minutes"]
        stay = f"{int(mins // 60)}h {int(mins % 60)}m"
        where = f" via {lane}" if lane else ""
        if fee.total == 0:
            self._event(ts, "exit", f"{closed['plate']} exited{where} after {stay}, no charge",
                        closed["plate"], closed["id"], lane=lane)
            return Outcome("exited", True, f"{closed['plate']} exited ({stay}), no charge",
                           ticket=closed, fee=fee.to_dict(), review_id=review_id)
        paid = self._try_wallet(closed, ts)
        if paid:
            self._event(ts, "exit", f"{closed['plate']} exited{where} after {stay}: "
                                    f"{self.money(fee.total)} paid from wallet", closed["plate"], closed["id"],
                        lane=lane)
            return Outcome("exited", True, f"{closed['plate']} ({stay}): {self.money(fee.total)} paid from wallet",
                           ticket=paid, fee=fee.to_dict(), review_id=review_id)
        self._event(ts, "exit", f"{closed['plate']} at exit{where} after {stay}: "
                                f"{fee.total:.2f} {closed['currency']} due", closed["plate"], closed["id"],
                    lane=lane)
        contact = self._contact_for_ticket(closed)
        if contact:
            self._notify("payment_due", contact, ts, plate=closed["plate"], duration=stay,
                         amount=self.money(fee.total), pay_url=self.pay_url(closed["token"]))
        return Outcome("awaiting_payment", False,
                       f"{closed['plate']}: {stay}, {fee.total:.2f} {closed['currency']} due ({match_type} match)",
                       ticket=closed, fee=fee.to_dict(), review_id=review_id)

    def record_exit(self, vote: VoteResult, ts: Optional[datetime] = None,
                    image: Optional[str] = None, lane: Optional[str] = None) -> Outcome:
        ts = ts or now()
        with self.conn:
            if vote.plate is None:
                rid = self._review(ts, "exit", "unreadable_plate", vote, image)
                return Outcome("review", False, "Plate unreadable; attendant notified", review_id=rid)
            ticket, match_type = self._match_exit(vote.plate)
            if ticket is None:
                rid = self._review(ts, "exit", "no_matching_entry", vote, image)
                return Outcome("review", False, f"No open ticket for {vote.plate}; attendant notified",
                               review_id=rid)
            closed, fee = self._close(ticket, ts, match_type, vote.plate, vote.confidence, image, lane)
            rid = None
            if match_type == "fuzzy":
                rid = self._review(ts, "exit", "fuzzy_match", vote, image, closed["id"])
            return self._exit_outcome(closed, fee, match_type, ts, rid, lane)

    def manual_exit(self, token: str, ts: Optional[datetime] = None) -> Outcome:
        ts = ts or now()
        with self.conn:
            t = self._one("SELECT * FROM tickets WHERE token=? AND status='parked'", (token,))
            if not t:
                raise ValueError(f"No open ticket {token}")
            closed, fee = self._close(t, ts, "manual", None, None, None)
            return self._exit_outcome(closed, fee, "manual", ts)

    # ---------------------------------------------------------------- payment
    def mark_paid(self, token: str, payment_ref: str = "", ts: Optional[datetime] = None,
                  provider: str = "counter") -> dict:
        ts = ts or now()
        with self.conn:
            t = self._mark_paid(token, payment_ref, ts, provider)
        return t

    def _mark_paid(self, token: str, payment_ref: str, ts: datetime, provider: str,
                   amount: Optional[float] = None, raw: Optional[str] = None) -> dict:
        """Mark paid inside the caller's transaction."""
        cur = self.conn.execute(
            """UPDATE tickets SET payment_status='paid', paid_at=?, payment_ref=?
               WHERE token=? AND status='exited' AND payment_status='unpaid'""",
            (iso(ts), payment_ref, token))
        if cur.rowcount == 0:
            raise ValueError(f"No exited, unpaid ticket {token}")
        t = self.ticket(token)
        self.conn.execute(
            """INSERT OR IGNORE INTO payments (kind, ticket_id, provider, provider_ref, amount, status, created_at, raw)
               VALUES ('payment',?,?,?,?,'captured',?,?)""",
            (t["id"], provider, payment_ref or f"{token}-{iso(ts)}", amount if amount is not None else t["fee"],
             iso(ts), raw))
        self._event(ts, "payment", f"{t['plate']} paid {t['fee']:.2f} {t['currency']} ({provider}); gate opened",
                    t["plate"], t["id"])
        contact = self._contact_for_ticket(t)
        if contact and provider != "wallet":
            self._notify("payment_receipt", contact, ts, plate=t["plate"], token=token, amount=self.money(t["fee"]))
        return t

    # ------------------------------------------------------- online payments
    def record_payment(self, reference: str, provider: str, provider_ref: str, amount: float,
                       raw: str = "", ts: Optional[datetime] = None) -> dict:
        """Apply a gateway-confirmed payment. Safe to call twice for the same payment."""
        ts = ts or now()
        with self.conn:
            dup = self._one("SELECT * FROM payments WHERE provider=? AND provider_ref=?", (provider, provider_ref))
            if dup:
                return {"status": "duplicate", "payment_id": dup["id"]}
            if reference.startswith("TOPUP-"):
                acct_id = int(reference.split("-", 1)[1])
                acct = self._topup(acct_id, amount, provider, provider_ref, ts, raw)
                return {"status": "topped_up", "account": acct}
            if reference.startswith("BK-"):
                r = self.reservation(reference)
                if not r:
                    raise ValueError(f"Unknown booking {reference}")
                self.conn.execute("UPDATE reservations SET payment_ref=? WHERE id=?", (provider_ref, r["id"]))
                self.conn.execute(
                    """INSERT INTO payments (kind, reservation_id, provider, provider_ref, amount, status, created_at, raw)
                       VALUES ('payment',?,?,?,?,'captured',?,?)""",
                    (r["id"], provider, provider_ref, amount, iso(ts), raw))
                self._event(ts, "payment", f"Booking {reference} prepaid {self.money(amount)} ({provider})", r["plate"])
                return {"status": "booking_paid", "reservation": self.reservation(reference)}
            t = self.ticket(reference)
            if not t:
                raise ValueError(f"Unknown payment reference {reference}")
            if t["payment_status"] != "unpaid" or t["status"] != "exited":
                # paid twice (e.g. counter + online): keep the money on record for a refund
                self.conn.execute(
                    """INSERT INTO payments (kind, ticket_id, provider, provider_ref, amount, status, created_at, raw)
                       VALUES ('payment',?,?,?,?,'excess',?,?)""",
                    (t["id"], provider, provider_ref, amount, iso(ts), raw))
                self._event(ts, "alert", f"Extra payment {self.money(amount)} for {t['plate']} ({reference}); "
                                         "refund needed", t["plate"], t["id"], "warning")
                return {"status": "excess"}
            if amount + 0.01 < t["fee"]:
                self.conn.execute(
                    """INSERT INTO payments (kind, ticket_id, provider, provider_ref, amount, status, created_at, raw)
                       VALUES ('payment',?,?,?,?,'partial',?,?)""",
                    (t["id"], provider, provider_ref, amount, iso(ts), raw))
                self._event(ts, "alert", f"Partial payment {self.money(amount)} of {self.money(t['fee'])} "
                                         f"for {t['plate']}", t["plate"], t["id"], "warning")
                return {"status": "partial"}
            t = self._mark_paid(reference, provider_ref, ts, provider, amount, raw)
            return {"status": "paid", "ticket": t}

    def payments(self, limit: int = 100) -> list[dict]:
        return self._all("""SELECT p.*, t.token, t.plate FROM payments p LEFT JOIN tickets t ON t.id = p.ticket_id
                            ORDER BY p.id DESC LIMIT ?""", (limit,))

    # ------------------------------------------------------- wallet accounts
    def create_account(self, name: str, phone: str = "", plates: Optional[list[str]] = None,
                       credit_limit: float = 0.0, ts: Optional[datetime] = None) -> dict:
        ts = ts or now()
        if not name.strip():
            raise ValueError("name is required")
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO accounts (name, phone, credit_limit, created_at) VALUES (?,?,?,?)",
                (name.strip(), phone.strip(), max(credit_limit, 0.0), iso(ts)))
            for p in plates or []:
                self._link(cur.lastrowid, p)
        return self.account(cur.lastrowid)

    def _link(self, account_id: int, plate: str) -> None:
        m = self.validator.validate(plate)
        if not m:
            raise ValueError(f"'{plate}' is not a valid plate")
        owner = self._one("SELECT account_id FROM account_vehicles WHERE plate=?", (m.plate,))
        if owner and owner["account_id"] != account_id:
            raise ValueError(f"{m.plate} is already linked to another account")
        self.conn.execute("INSERT OR IGNORE INTO account_vehicles (plate, account_id) VALUES (?,?)",
                          (m.plate, account_id))

    def link_vehicle(self, account_id: int, plate: str) -> dict:
        with self.conn:
            if not self._one("SELECT id FROM accounts WHERE id=?", (account_id,)):
                raise ValueError(f"No account {account_id}")
            self._link(account_id, plate)
        return self.account(account_id)

    def unlink_vehicle(self, account_id: int, plate: str) -> dict:
        with self.conn:
            cur = self.conn.execute("DELETE FROM account_vehicles WHERE account_id=? AND plate=?",
                                    (account_id, normalize(plate)))
            if cur.rowcount == 0:
                raise ValueError(f"{plate} is not linked to account {account_id}")
        return self.account(account_id)

    def account(self, account_id: int) -> dict:
        a = self._one("SELECT * FROM accounts WHERE id=?", (account_id,))
        if not a:
            raise ValueError(f"No account {account_id}")
        a["plates"] = [r[0] for r in self.conn.execute(
            "SELECT plate FROM account_vehicles WHERE account_id=? ORDER BY plate", (account_id,))]
        a["transactions"] = self._all(
            "SELECT * FROM wallet_transactions WHERE account_id=? ORDER BY id DESC LIMIT 20", (account_id,))
        return a

    def accounts(self) -> list[dict]:
        rows = self._all("SELECT * FROM accounts ORDER BY id DESC")
        for a in rows:
            a["plates"] = [r[0] for r in self.conn.execute(
                "SELECT plate FROM account_vehicles WHERE account_id=? ORDER BY plate", (a["id"],))]
        return rows

    def topup(self, account_id: int, amount: float, provider: str = "counter", provider_ref: str = "",
              ts: Optional[datetime] = None) -> dict:
        ts = ts or now()
        with self.conn:
            return self._topup(account_id, amount, provider, provider_ref or f"TOPUP-{account_id}-{iso(ts)}", ts)

    def _topup(self, account_id: int, amount: float, provider: str, provider_ref: str, ts: datetime,
               raw: Optional[str] = None) -> dict:
        if amount <= 0:
            raise ValueError("top-up amount must be positive")
        a = self._one("SELECT * FROM accounts WHERE id=?", (account_id,))
        if not a:
            raise ValueError(f"No account {account_id}")
        bal = round(a["balance"] + amount, 2)
        self.conn.execute("UPDATE accounts SET balance=? WHERE id=?", (bal, account_id))
        self.conn.execute(
            """INSERT INTO wallet_transactions (account_id, ts, amount, kind, ref, balance_after)
               VALUES (?,?,?,'topup',?,?)""", (account_id, iso(ts), amount, provider_ref, bal))
        self.conn.execute(
            """INSERT INTO payments (kind, account_id, provider, provider_ref, amount, status, created_at, raw)
               VALUES ('topup',?,?,?,?,'captured',?,?)""", (account_id, provider, provider_ref, amount, iso(ts), raw))
        self._event(ts, "payment", f"Wallet top-up {self.money(amount)} for {a['name']}")
        if a["phone"]:
            self._notify("topup_receipt", a["phone"], ts, amount=self.money(amount), balance=self.money(bal))
        return self.account(account_id)

    def _try_wallet(self, ticket: dict, ts: datetime) -> Optional[dict]:
        """FASTag-style auto-pay: debit the plate's wallet if it can cover the fee."""
        acct = self._account_for_plate(ticket["plate"])
        fee = ticket["fee"] or 0
        if not acct or not acct["auto_pay"] or acct["balance"] + acct["credit_limit"] < fee:
            return None
        bal = round(acct["balance"] - fee, 2)
        self.conn.execute("UPDATE accounts SET balance=? WHERE id=?", (bal, acct["id"]))
        cur = self.conn.execute(
            """INSERT INTO wallet_transactions (account_id, ts, amount, kind, ticket_id, ref, balance_after)
               VALUES (?,?,?,'debit',?,?,?)""", (acct["id"], iso(ts), -fee, ticket["id"], ticket["token"], bal))
        paid = self._mark_paid(ticket["token"], f"WALLET-{cur.lastrowid}", ts, "wallet", fee)
        if acct["phone"]:
            self._notify("wallet_debit", acct["phone"], ts, plate=ticket["plate"],
                         amount=self.money(fee), duration=_duration(ticket["duration_minutes"]),
                         balance=self.money(bal))
            if bal < self.cfg.payment.low_balance_alert <= acct["balance"]:
                self._notify("low_balance", acct["phone"], ts, balance=self.money(bal))
        return paid

    # ------------------------------------------------------------- refunds
    def refunds(self) -> list[dict]:
        return self._all("""SELECT p.*, r.code, r.plate FROM payments p LEFT JOIN reservations r
                            ON r.id = p.reservation_id WHERE p.kind='refund' ORDER BY p.id DESC""")

    def complete_refund(self, refund_id: int, provider_ref: str = "", ts: Optional[datetime] = None) -> dict:
        ts = ts or now()
        with self.conn:
            cur = self.conn.execute(
                "UPDATE payments SET status='processed', provider_ref=COALESCE(NULLIF(?, ''), provider_ref) "
                "WHERE id=? AND kind='refund' AND status='pending'", (provider_ref, refund_id))
            if cur.rowcount == 0:
                raise ValueError(f"No pending refund {refund_id}")
            r = self._one("SELECT * FROM payments WHERE id=?", (refund_id,))
            if r["reservation_id"]:
                self.conn.execute("UPDATE reservations SET refund_status='processed' WHERE id=?",
                                  (r["reservation_id"],))
            self._event(ts, "payment", f"Refund {self.money(r['amount'])} processed")
        return r

    # ----------------------------------------------------------------- review
    def pending_reviews(self) -> list[dict]:
        rows = self._all("SELECT * FROM review_queue WHERE resolved=0 ORDER BY created_at")
        for r in rows:  # attach the matching ticket's other photo for side-by-side review
            r["ticket"] = self.ticket_by_id(r["ticket_id"]) if r["ticket_id"] else None
        return rows

    def resolve_review(self, review_id: int, action: str, plate: str = "", token: str = "",
                       note: str = "", ts: Optional[datetime] = None) -> dict:
        """Actions: confirm | dismiss | correct_plate (plate=) | match_ticket (token=)."""
        ts = ts or now()
        with self.conn:
            item = self._one("SELECT * FROM review_queue WHERE id=? AND resolved=0", (review_id,))
            if not item:
                raise ValueError(f"No open review item {review_id}")
            resolution = action
            if action == "correct_plate":
                if not item["ticket_id"]:
                    raise ValueError("This item has no ticket to correct")
                m = self.validator.validate(plate)
                if not m:
                    raise ValueError(f"'{plate}' is not a valid plate")
                t = self.ticket_by_id(item["ticket_id"])
                if t["status"] == "parked" and self.open_ticket(m.plate):
                    raise ValueError(f"{m.plate} already has an open ticket")
                self.conn.execute("UPDATE tickets SET plate=? WHERE id=?", (m.plate, t["id"]))
                resolution = f"plate corrected {t['plate']} -> {m.plate}"
            elif action == "match_ticket":
                t = self._one("SELECT * FROM tickets WHERE token=? AND status='parked'", (token,))
                if not t:
                    raise ValueError(f"No open ticket {token}")
                created = datetime.fromisoformat(item["created_at"])
                closed, _ = self._close(t, created, "manual", item["plate_read"],
                                        item["confidence"], item["image_path"])
                self.conn.execute("UPDATE review_queue SET ticket_id=? WHERE id=?", (closed["id"], review_id))
                resolution = f"matched to {token}, fee {closed['fee']:.2f}"
            elif action not in ("confirm", "dismiss"):
                raise ValueError("action must be confirm, dismiss, correct_plate or match_ticket")
            if note:
                resolution += f" ({note})"
            self.conn.execute("UPDATE review_queue SET resolved=1, resolution=?, resolved_at=? WHERE id=?",
                              (resolution, iso(ts), review_id))
            self._event(ts, "review", f"Review #{review_id} resolved: {resolution}", item["plate_read"])
        return self._one("SELECT * FROM review_queue WHERE id=?", (review_id,))

    # ------------------------------------------------------------- dashboard
    def events(self, after_id: int = 0, limit: int = 100) -> list[dict]:
        return self._all("SELECT * FROM events WHERE id > ? ORDER BY id DESC LIMIT ?", (after_id, limit))[::-1]

    def _lane_counts(self, d: str) -> list[dict]:
        rows = self.conn.execute(
            """SELECT entry_lane AS lane, 'entry' AS gate, COUNT(*) FROM tickets
               WHERE entry_lane IS NOT NULL AND substr(entry_time,1,10)=? GROUP BY entry_lane
               UNION ALL
               SELECT exit_lane, 'exit', COUNT(*) FROM tickets
               WHERE exit_lane IS NOT NULL AND substr(exit_time,1,10)=? GROUP BY exit_lane
               ORDER BY 1""", (d, d)).fetchall()
        return [{"lane": r[0], "gate": r[1], "vehicles": r[2]} for r in rows]

    def stats(self, day: Optional[datetime] = None) -> dict:
        day = day or now()
        d = day.strftime("%Y-%m-%d")
        q = lambda sql, *a: self.conn.execute(sql, a).fetchone()[0]
        hourly = {h: 0 for h in range(24)}
        for r in self.conn.execute(
                "SELECT CAST(substr(entry_time, 12, 2) AS INT) h, COUNT(*) FROM tickets "
                "WHERE substr(entry_time,1,10)=? GROUP BY h", (d,)):
            hourly[r[0]] = r[1]
        by_type = {r[0] or "unknown": r[1] for r in self.conn.execute(
            "SELECT vehicle_type, COUNT(*) FROM tickets WHERE status='parked' GROUP BY vehicle_type")}
        return {
            "facility": self.cfg.facility.name,
            "currency": self.cfg.pricing.currency,
            "occupancy": self.occupancy(day if day.date() == now().date() else now()),
            "parked_by_type": by_type,
            "ev_parked": q("SELECT COUNT(*) FROM tickets WHERE status='parked' AND plate_category='ev'"),
            "today": {
                "date": d,
                "entries": q("SELECT COUNT(*) FROM tickets WHERE substr(entry_time,1,10)=?", d),
                "exits": q("SELECT COUNT(*) FROM tickets WHERE substr(exit_time,1,10)=?", d),
                "revenue_billed": round(q("SELECT COALESCE(SUM(fee),0) FROM tickets WHERE substr(exit_time,1,10)=?", d), 2),
                "revenue_collected": round(q("SELECT COALESCE(SUM(fee),0) FROM tickets WHERE payment_status='paid' AND substr(paid_at,1,10)=?", d), 2),
                "avg_stay_minutes": round(q("SELECT COALESCE(AVG(duration_minutes),0) FROM tickets WHERE substr(exit_time,1,10)=?", d), 1),
                "entries_by_hour": [hourly[h] for h in range(24)],
            },
            "lanes_today": self._lane_counts(d),
            "unpaid_amount": round(q("SELECT COALESCE(SUM(fee),0) FROM tickets WHERE payment_status='unpaid' AND status='exited'"), 2),
            "pending_reviews": q("SELECT COUNT(*) FROM review_queue WHERE resolved=0"),
            "upcoming_bookings": q("SELECT COUNT(*) FROM reservations WHERE status='booked'"),
        }

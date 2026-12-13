"""REST API + live dashboard (FastAPI).

Run:  python -m smart_parking serve   then open http://localhost:8000
API docs are at /docs.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import contextvars
import json
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field

from . import __version__
from . import auth as authz
from . import health, insight_report, insights
from .config import Config, load_config, secret, site_configs
from .gateway import RazorpayGateway, parse_webhook, verify_signature
from .db import connect
from .parking import Outcome, ParkingService, manual_vote
from .payments import qr_svg, upi_uri
from .plates import get_validator
from .reports import QUERIES, csv_text
from .voting import PlateVoter

STATIC = Path(__file__).parent / "static"


# ----------------------------------------------------------------- schemas
class GateRead(BaseModel):
    plate: str = Field("", description="Plate typed by an attendant or sent by a camera")
    reads: list[tuple[str, float]] = Field(default_factory=list,
                                           description="Raw OCR reads (text, confidence) to vote on")
    vehicle_type: Optional[str] = None
    plate_category: Optional[str] = None
    time: Optional[datetime] = None
    image: Optional[str] = None
    confidence: Optional[float] = Field(None, ge=0, le=1, description="vote confidence from a camera worker")
    lane: Optional[str] = None
    event_id: Optional[str] = Field(None, pattern=r"^[A-Za-z0-9_-]{8,64}$",
                                    description="unique id from the camera; resending it is safe (no double count)")
    camera_id: Optional[str] = Field(None, max_length=64)
    image_jpeg: Optional[str] = Field(None, max_length=2_100_000, description="base64 JPEG of the best frame")
    offline_decision: Optional[str] = Field(None, description="open | hold: what the edge device did while offline")


class HeartbeatIn(BaseModel):
    camera_id: str = Field(..., pattern=r"^[A-Za-z0-9_.:-]{1,64}$")
    gate: Optional[str] = None
    lane: Optional[str] = None
    fps: Optional[float] = None
    frames: Optional[int] = None
    detections: Optional[int] = None
    plates_read: Optional[int] = None
    vehicles: Optional[int] = None
    backlog: Optional[int] = None
    oldest_queued: Optional[str] = None
    version: Optional[str] = None
    uptime_seconds: Optional[int] = None


class BookingIn(BaseModel):
    plate: str
    start: datetime
    end: datetime
    vehicle_type: Optional[str] = None
    contact: str = ""


class QuoteIn(BaseModel):
    start: datetime
    end: datetime
    vehicle_type: Optional[str] = None
    is_ev: bool = False


class ListIn(BaseModel):
    plate: str
    list_type: str
    valid_from: Optional[datetime] = None
    valid_to: Optional[datetime] = None
    note: str = ""


class ResolveIn(BaseModel):
    action: str = Field(..., description="confirm | dismiss | correct_plate | match_ticket")
    plate: str = ""
    token: str = ""
    note: str = ""


class PayIn(BaseModel):
    payment_ref: str = ""


class AccountIn(BaseModel):
    name: str
    phone: str = ""
    plates: list[str] = Field(default_factory=list)
    credit_limit: float = 0.0
    initial_balance: float = 0.0


class TopupIn(BaseModel):
    amount: float
    online: bool = Field(False, description="create a payment link instead of recording cash/counter top-up")


class PlateIn(BaseModel):
    plate: str


class RefundDoneIn(BaseModel):
    provider_ref: str = ""


class LoginIn(BaseModel):
    username: str
    password: str


class UserIn(BaseModel):
    username: str
    password: str
    role: str = "attendant"
    sites: str = "*"


class UserPatch(BaseModel):
    role: Optional[str] = None
    active: Optional[bool] = None
    password: Optional[str] = None
    sites: Optional[str] = None


class ApiKeyIn(BaseModel):
    name: str
    role: str = "camera"
    sites: str = "*"


COOKIE = "sp_session"


class SiteProxy:
    """Looks like a ParkingService; forwards to the site chosen for this request."""

    def __init__(self, services: dict, current: contextvars.ContextVar):
        object.__setattr__(self, "_services", services)
        object.__setattr__(self, "_current", current)

    def __getattr__(self, name):
        return getattr(self._services[self._current.get()], name)


def _outcome(o: Outcome) -> dict:
    d = {"status": o.status, "gate_open": o.gate_open, "message": o.message,
         "ticket": o.ticket, "review_id": o.review_id, "fee": o.fee}
    if o.status == "awaiting_payment" and o.ticket:
        d["pay_url"] = f"/t/{o.ticket['token']}"
    return d


def create_app(config: Config | str | Path = "config.yaml", conn=None, gateway=None,
               auth_store: Optional[authz.AuthStore] = None) -> FastAPI:
    cfg = config if isinstance(config, Config) else load_config(config)
    if conn is not None:  # tests / embedding: one site on the given connection
        services = {"main": ParkingService(conn, cfg)}
    else:
        cfgs = site_configs(cfg)
        multi = len(cfgs) > 1 or bool(cfg.sites)
        services = {sid: ParkingService(connect(c.database), c, sid, multi) for sid, c in cfgs.items()}
    default_site = next(iter(services))
    current_site: contextvars.ContextVar[str] = contextvars.ContextVar("site", default=default_site)
    svc = SiteProxy(services, current_site)
    conn = services[default_site].conn
    store = auth_store or authz.AuthStore(cfg.security.auth_database, cfg.security.session_hours)
    lock = threading.Lock()
    gw = gateway or (RazorpayGateway(cfg.payment) if cfg.payment.gateway == "razorpay" else None)
    app = FastAPI(title="Smart Parking API", version=__version__,
                  description="ANPR smart parking: gates, tickets, bookings, passes, payments, review.")
    app.state.service = svc
    app.state.lock = lock
    app.state.conn = conn
    app.state.services = services
    app.state.auth = store
    app.state.demo = False

    def principal_for(headers, cookies) -> Optional[authz.Principal]:
        if not cfg.security.auth_required:
            return authz.ANONYMOUS_ADMIN
        key = headers.get("x-api-key")
        if key:
            return store.from_api_key(key)
        bearer = headers.get("authorization", "")
        token = bearer[7:] if bearer.lower().startswith("bearer ") else cookies.get(COOKIE)
        return store.from_token(token) if token else None

    @app.middleware("http")
    async def site_and_auth(request: Request, call_next):
        site = request.query_params.get("site") or request.headers.get("x-site") or default_site
        if site not in services:
            return JSONResponse({"detail": f"unknown site '{site}'"}, status_code=404)
        current_site.set(site)
        path, method = request.url.path, request.method
        need = authz.required_role(method, path)
        who = await asyncio.to_thread(principal_for, request.headers, request.cookies)
        if need is not None:
            denied = None
            if who is None:
                denied = JSONResponse({"detail": "login required"}, status_code=401)
            elif not authz.allowed(who, need) or not who.can_access_site(site):
                denied = JSONResponse({"detail": f"{who.role} cannot do this"}, status_code=403)
            if denied is not None:
                if method in ("POST", "PUT", "PATCH", "DELETE"):  # record refused changes too
                    ip = request.client.host if request.client else ""
                    await asyncio.to_thread(store.audit, who or authz.Principal("anonymous", "", "anonymous"),
                                            f"{method} {path}", denied.status_code,
                                            site if len(services) > 1 else "", "denied", ip)
                return denied
        request.state.principal = who or authz.Principal("anonymous", "", "anonymous")
        response = await call_next(request)
        if method in ("POST", "PUT", "PATCH", "DELETE") and path.startswith("/api/") \
                and path != "/api/auth/login":
            ip = request.client.host if request.client else ""
            global_path = path.startswith(("/api/users", "/api/api-keys", "/api/auth"))
            await asyncio.to_thread(store.audit, request.state.principal, f"{method} {path}",
                                    response.status_code,
                                    site if len(services) > 1 and not global_path else "", "", ip)
        return response

    def run(fn, *args, **kwargs):
        with lock:
            try:
                return fn(*args, **kwargs)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))

    def vote_for(body: GateRead):
        if body.reads:
            voter = PlateVoter(get_validator(cfg.plates.format), cfg.ocr.min_votes)
            for text, conf in body.reads:
                voter.add(text, conf)
            return voter.result()
        if not body.plate:
            raise HTTPException(400, "plate or reads required")
        v = manual_vote(body.plate)
        if body.confidence is not None:
            v.confidence = body.confidence
        return v

    # ---------------------------------------------------------- pages
    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def dashboard():
        return (STATIC / "dashboard.html").read_text()

    @app.get("/t/{token}", response_class=HTMLResponse, include_in_schema=False)
    def ticket_page(token: str):
        return (STATIC / "ticket.html").read_text()

    @app.get("/frames/{name}", include_in_schema=False)
    def frame(name: str):
        base = Path(svc.cfg.frames_dir).resolve()
        path = (base / name).resolve()
        if base not in path.parents or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path)

    # ---------------------------------------------------------- gates
    def save_upload(body: GateRead, gate: str) -> Optional[str]:
        if not body.image_jpeg:
            return body.image
        try:
            data = base64.b64decode(body.image_jpeg, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(400, "image_jpeg is not valid base64")
        if not data.startswith(b"\xff\xd8"):
            raise HTTPException(400, "image_jpeg must be a JPEG")
        folder = Path(svc.cfg.frames_dir)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{gate}_{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:8]}.jpg"
        path.write_bytes(data)
        return str(path)

    def gate_event(gate: str, body: GateRead) -> dict:
        vote = vote_for(body)
        with lock:
            if body.event_id:
                row = svc.conn.execute("SELECT response FROM gate_events WHERE event_id=?",
                                       (body.event_id,)).fetchone()
                if row:  # a resend after a timeout or an outage: answer as before, change nothing
                    return {**json.loads(row[0]), "replayed": True}
            image = save_upload(body, gate)
            try:
                if gate == "entry":
                    o = svc.record_entry(vote, body.time, image, body.vehicle_type, body.plate_category, body.lane)
                else:
                    o = svc.record_exit(vote, body.time, image, body.lane)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))
            out = _outcome(o)
            received = datetime.now().replace(microsecond=0)
            delay = (received - body.time.replace(tzinfo=None)).total_seconds() if body.time else 0.0
            if body.offline_decision:
                out["offline_decision"] = body.offline_decision
                if body.offline_decision == "open" and not o.gate_open:
                    # the barrier opened during an outage for a car the server would have stopped
                    plate = vote.plate or vote.best_raw or "unreadable plate"
                    svc._event(received, "alert", f"Offline {gate}: {plate} was let through by the edge device, "
                               f"but the server says: {o.message}", plate=vote.plate, severity="alert",
                               lane=body.lane)
            if body.event_id:
                svc.conn.execute(
                    "INSERT INTO gate_events (event_id, gate, camera_id, event_time, received_at, delayed_seconds, "
                    "response) VALUES (?,?,?,?,?,?,?)",
                    (body.event_id, gate, body.camera_id, body.time.isoformat() if body.time else None,
                     received.isoformat(), round(delay, 1), json.dumps(out, default=str)))
            svc.conn.commit()
            return out

    @app.post("/api/gate/entry", tags=["gates"])
    def gate_entry(body: GateRead):
        return gate_event("entry", body)

    @app.post("/api/gate/exit", tags=["gates"])
    def gate_exit(body: GateRead):
        return gate_event("exit", body)

    # ---------------------------------------------------------- cameras
    @app.post("/api/cameras/heartbeat", tags=["cameras"])
    def heartbeat(body: HeartbeatIn, request: Request):
        with lock:
            cam = health.record_heartbeat(svc, body.model_dump(), address=request.client.host if request.client else "")
        return {"status": cam["status"], "server_time": datetime.now().isoformat(timespec="seconds")}

    @app.get("/api/cameras", tags=["cameras"])
    def cameras():
        with lock:
            cams = health.check_cameras(svc)
        late = svc.conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(delayed_seconds), 0) FROM gate_events "
            "WHERE delayed_seconds > 60 AND received_at >= ?",
            (datetime.now().strftime("%Y-%m-%d"),)).fetchone()
        return {"cameras": cams, "replayed_today": late[0], "max_delay_seconds": late[1]}

    @app.delete("/api/cameras/{camera_id}", tags=["cameras"])
    def forget_camera(camera_id: str):
        with lock:
            try:
                health.remove_camera(svc, camera_id)
            except ValueError as e:
                raise HTTPException(404, str(e))
        return {"removed": camera_id}

    @app.post("/api/tickets/{token}/manual-exit", tags=["gates"])
    def manual_exit(token: str):
        return _outcome(run(svc.manual_exit, token))

    # ---------------------------------------------------------- tickets
    @app.get("/api/tickets", tags=["tickets"])
    def tickets(status: Optional[str] = None, limit: int = Query(100, le=1000)):
        sql = "SELECT * FROM tickets" + (" WHERE status=?" if status else "") + " ORDER BY id DESC LIMIT ?"
        return run(svc._all, sql, (status, limit) if status else (limit,))

    @app.get("/api/tickets/{token}", tags=["tickets"])
    def ticket(token: str):
        t = run(svc.ticket, token)
        if not t:
            raise HTTPException(404, "ticket not found")
        t["fee_breakdown"] = json.loads(t["fee_breakdown"]) if t["fee_breakdown"] else None
        if t["status"] == "parked":  # live estimate
            entry = datetime.fromisoformat(t["entry_time"])
            t["estimate"] = run(lambda: svc.quote(
                entry, max(datetime.now(), entry), t["vehicle_type"], t["plate_category"] == "ev").to_dict())
        return t

    @app.get("/api/tickets/{token}/qr.svg", tags=["tickets"])
    def ticket_qr(token: str):
        if not run(svc.ticket, token):
            raise HTTPException(404)
        return Response(qr_svg(token), media_type="image/svg+xml")

    @app.get("/api/tickets/{token}/payment-qr.svg", tags=["payments"])
    def payment_qr(token: str):
        t = run(svc.ticket, token)
        if not t or t["payment_status"] != "unpaid" or not t["fee"]:
            raise HTTPException(404, "nothing to pay")
        uri = run(upi_uri, svc.cfg.payment, t["fee"], t["token"], f"Parking {t['plate']}")
        return Response(qr_svg(uri), media_type="image/svg+xml")

    @app.post("/api/tickets/{token}/payment-link", tags=["payments"])
    def payment_link(token: str):
        """Create an online payment link (Razorpay) for an unpaid ticket."""
        if gw is None:
            raise HTTPException(400, "No online payment gateway configured (payment.gateway)")
        t = run(svc.ticket, token)
        if not t or t["payment_status"] != "unpaid" or not t["fee"]:
            raise HTTPException(404, "nothing to pay")
        try:  # network call: keep it outside the DB lock
            return gw.create_payment_link(token, t["fee"], f"Parking {t['plate']} ({token})",
                                          svc._contact_for_ticket(t), svc.site_id if svc.multi_site else "")
        except ValueError as e:
            raise HTTPException(502, str(e))

    @app.post("/api/payments/webhook/razorpay", tags=["payments"])
    async def razorpay_webhook(request: Request):
        """Razorpay calls this when a payment is captured. Signature-verified and idempotent."""
        body = await request.body()
        if not verify_signature(body, request.headers.get("X-Razorpay-Signature", ""),
                                secret(cfg.payment.webhook_secret)):
            raise HTTPException(401, "invalid signature")
        try:
            payload = json.loads(body)
        except ValueError:
            raise HTTPException(400, "invalid JSON")
        wp = parse_webhook(payload)
        if wp is None:
            return {"status": "ignored"}
        target = services.get(wp.site) or services[default_site]
        result = await asyncio.to_thread(run, target.record_payment, wp.reference, "razorpay", wp.provider_ref,
                                         wp.amount, body.decode(errors="replace")[:4000])
        return {"status": result["status"]}

    @app.get("/api/payments", tags=["payments"])
    def payments(limit: int = Query(100, le=1000)):
        return run(svc.payments, limit)

    @app.get("/api/refunds", tags=["payments"])
    def refunds():
        return run(svc.refunds)

    @app.post("/api/refunds/{refund_id}/process", tags=["payments"])
    def process_refund(refund_id: int, body: RefundDoneIn = RefundDoneIn()):
        """Refund through the gateway when the booking was paid online, else record a manual refund."""
        r = run(svc._one, "SELECT p.*, res.payment_ref AS booking_payment FROM payments p "
                          "LEFT JOIN reservations res ON res.id = p.reservation_id WHERE p.id=?", (refund_id,))
        if not r or r["kind"] != "refund" or r["status"] != "pending":
            raise HTTPException(404, "no pending refund")
        ref = body.provider_ref
        if r["provider"] == "razorpay" and gw is not None and not ref:
            try:
                ref = gw.refund(r["booking_payment"], r["amount"])["id"]
            except ValueError as e:
                raise HTTPException(502, str(e))
        return run(svc.complete_refund, refund_id, ref)

    # ---------------------------------------------------------- wallet accounts
    @app.get("/api/accounts", tags=["accounts"])
    def accounts():
        return run(svc.accounts)

    @app.post("/api/accounts", tags=["accounts"])
    def create_account(body: AccountIn):
        a = run(svc.create_account, body.name, body.phone, body.plates, body.credit_limit)
        if body.initial_balance > 0:
            a = run(svc.topup, a["id"], body.initial_balance, "counter")
        return a

    @app.get("/api/accounts/{account_id}", tags=["accounts"])
    def account(account_id: int):
        return run(svc.account, account_id)

    @app.post("/api/accounts/{account_id}/topup", tags=["accounts"])
    def topup(account_id: int, body: TopupIn):
        if body.online:
            if gw is None:
                raise HTTPException(400, "No online payment gateway configured")
            a = run(svc.account, account_id)
            try:
                return gw.create_payment_link(f"TOPUP-{account_id}", body.amount, f"Wallet top-up for {a['name']}",
                                              a["phone"] or None, svc.site_id if svc.multi_site else "")
            except ValueError as e:
                raise HTTPException(502, str(e))
        return run(svc.topup, account_id, body.amount, "counter")

    @app.post("/api/accounts/{account_id}/vehicles", tags=["accounts"])
    def link(account_id: int, body: PlateIn):
        return run(svc.link_vehicle, account_id, body.plate)

    @app.delete("/api/accounts/{account_id}/vehicles/{plate}", tags=["accounts"])
    def unlink(account_id: int, plate: str):
        return run(svc.unlink_vehicle, account_id, plate)

    # ---------------------------------------------------------- notifications
    @app.get("/api/notifications", tags=["notifications"])
    def notifications(limit: int = Query(50, le=500)):
        return run(svc._all, "SELECT * FROM notifications ORDER BY id DESC LIMIT ?", (limit,))

    @app.get("/api/config/payment", tags=["payments"])
    def payment_config():
        return {"gateway": cfg.payment.gateway if gw is not None else "none",
                "upi": bool(svc.cfg.payment.upi_vpa), "demo": app.state.demo}

    @app.post("/api/tickets/{token}/pay", tags=["payments"])
    def pay(token: str, body: PayIn = PayIn()):
        return run(svc.mark_paid, token, body.payment_ref)

    # ---------------------------------------------------------- bookings
    @app.post("/api/quote", tags=["bookings"])
    def quote(body: QuoteIn):
        return run(svc.quote, body.start, body.end, body.vehicle_type, body.is_ev).to_dict()

    @app.get("/api/reservations", tags=["bookings"])
    def reservations(status: Optional[str] = None):
        return run(svc.reservations, status)

    @app.post("/api/reservations", tags=["bookings"])
    def book(body: BookingIn):
        return run(svc.create_reservation, body.plate, body.start, body.end, body.vehicle_type, body.contact)

    @app.delete("/api/reservations/{code}", tags=["bookings"])
    def cancel(code: str):
        return run(svc.cancel_reservation, code)

    # ---------------------------------------------------------- lists
    @app.get("/api/lists", tags=["passes"])
    def lists():
        return run(svc.lists)

    @app.post("/api/lists", tags=["passes"])
    def add_list(body: ListIn):
        return run(svc.add_to_list, body.plate, body.list_type, body.valid_from, body.valid_to, body.note)

    @app.delete("/api/lists/{list_type}/{plate}", tags=["passes"])
    def remove_list(list_type: str, plate: str):
        run(svc.remove_from_list, plate, list_type)
        return {"ok": True}

    # ---------------------------------------------------------- review
    @app.get("/api/reviews", tags=["review"])
    def reviews():
        return run(svc.pending_reviews)

    @app.post("/api/reviews/{review_id}/resolve", tags=["review"])
    def resolve(review_id: int, body: ResolveIn):
        return run(svc.resolve_review, review_id, body.action, body.plate, body.token, body.note)

    # ---------------------------------------------------------- dashboard data
    @app.get("/api/stats", tags=["dashboard"])
    def stats():
        return run(svc.stats)

    @app.get("/api/forecast", tags=["dashboard"])
    def occupancy_forecast():
        from .forecast import forecast
        return run(forecast, svc.conn, svc.cfg)

    @app.get("/api/events", tags=["dashboard"])
    def events(after: int = 0, limit: int = Query(50, le=500)):
        return run(svc.events, after, limit)

    @app.get("/api/config/pricing", tags=["dashboard"])
    def pricing():
        p = svc.cfg.pricing
        return {"currency": p.currency, "free_minutes": p.free_minutes,
                "billing_unit_minutes": p.billing_unit_minutes,
                "vehicle_types": {k: vars(v) for k, v in p.vehicle_types.items()},
                "peak_hours": [{"days": w.days, "start": w.start, "end": w.end, "multiplier": w.multiplier}
                               for w in p.peak_hours],
                "ev_discount_percent": p.ev_discount_percent}

    @app.get("/api/reports/{name}.csv", tags=["reports"])
    def report(name: str):
        if name not in QUERIES:
            raise HTTPException(404)
        return PlainTextResponse(run(csv_text, svc.conn, name), media_type="text/csv",
                                 headers={"Content-Disposition": f"attachment; filename={name}.csv"})

    # ---------------------------------------------------------- insights
    @app.get("/api/insights", tags=["insights"])
    def insights_view(days: int = Query(28, ge=1, le=366)):
        a = run(insights.analytics, svc.conn, svc.cfg, None, days)
        return {"analytics": a, "recommendations": insights.recommendations(svc.conn, svc.cfg, a=a)}

    @app.get("/api/reports/insights.html", tags=["reports"], response_class=HTMLResponse)
    def insights_html(days: int = Query(28, ge=1, le=366)):
        a = run(insights.analytics, svc.conn, svc.cfg, None, days)
        return insight_report.build_html(a, insights.recommendations(svc.conn, svc.cfg, a=a), svc.cfg.facility.name)

    @app.get("/api/reports/insights.pdf", tags=["reports"])
    def insights_pdf(days: int = Query(28, ge=1, le=366)):
        a = run(insights.analytics, svc.conn, svc.cfg, None, days)
        try:
            pdf = insight_report.build_pdf(a, insights.recommendations(svc.conn, svc.cfg, a=a), svc.cfg.facility.name)
        except RuntimeError as e:
            raise HTTPException(501, str(e))
        return Response(pdf, media_type="application/pdf",
                        headers={"Content-Disposition": "attachment; filename=parking-insights.pdf"})

    @app.post("/api/reports/insights/send", tags=["reports"])
    def insights_send():
        try:
            to = insight_report.send_report(svc.conn, svc.cfg)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except OSError as e:
            raise HTTPException(502, f"email failed: {e}")
        return {"sent_to": to}

    # ---------------------------------------------------------- auth & admin
    @app.post("/api/auth/login", tags=["auth"])
    def login(body: LoginIn, response: Response):
        try:
            token, who = store.login(body.username, body.password)
        except PermissionError as e:
            store.audit(authz.Principal(body.username[:64], "", "anonymous"), "LOGIN failed", 401)
            raise HTTPException(401, str(e))
        store.audit(who, "LOGIN", 200)
        response.set_cookie(COOKIE, token, httponly=True, samesite="strict",
                            max_age=cfg.security.session_hours * 3600)
        return {"token": token, "user": {"name": who.name, "role": who.role, "sites": who.sites}}

    @app.post("/api/auth/logout", tags=["auth"])
    def logout(request: Request, response: Response):
        token = request.cookies.get(COOKIE)
        if token:
            store.logout(token)
        response.delete_cookie(COOKIE)
        return {"ok": True}

    @app.get("/api/auth/me", tags=["auth"])
    def me(request: Request):
        who = request.state.principal
        return {"auth_required": cfg.security.auth_required, "name": who.name, "role": who.role,
                "kind": who.kind, "sites": who.sites}

    @app.get("/api/sites", tags=["sites"])
    def sites():
        return [{"id": sid, "name": s_.cfg.facility.name, "capacity": s_.cfg.facility.capacity}
                for sid, s_ in services.items()]

    @app.get("/api/users", tags=["admin"])
    def users():
        return store.users()

    @app.post("/api/users", tags=["admin"])
    def create_user(body: UserIn):
        try:
            return store.create_user(body.username, body.password, body.role, body.sites)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.patch("/api/users/{user_id}", tags=["admin"])
    def update_user(user_id: int, body: UserPatch):
        try:
            return store.update_user(user_id, body.role, body.active, body.password, body.sites)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/api-keys", tags=["admin"])
    def api_keys():
        return store.api_keys()

    @app.post("/api/api-keys", tags=["admin"])
    def create_api_key(body: ApiKeyIn):
        try:
            key, info = store.create_api_key(body.name, body.role, body.sites)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {**info, "key": key, "note": "Copy this key now; it will not be shown again."}

    @app.delete("/api/api-keys/{key_id}", tags=["admin"])
    def revoke_api_key(key_id: int):
        try:
            return store.revoke_api_key(key_id)
        except ValueError as e:
            raise HTTPException(404, str(e))

    @app.get("/api/audit", tags=["admin"])
    def audit(limit: int = Query(100, le=1000), actor: Optional[str] = None):
        return store.audit_log(limit, actor)

    @app.websocket("/ws/events")
    async def ws_events(ws: WebSocket):
        """Pushes new events as they happen (also covers events written by camera workers)."""
        site = ws.query_params.get("site") or default_site
        who = principal_for(ws.headers, ws.cookies)
        if site not in services or who is None or not authz.allowed(who, "viewer") or not who.can_access_site(site):
            await ws.close(code=4401)
            return
        current_site.set(site)
        await ws.accept()
        last = int(ws.query_params.get("after", 0))
        try:
            while True:
                new = await asyncio.to_thread(run, svc.events, last, 200)
                if new:
                    last = new[-1]["id"]
                    await ws.send_json({"events": new})
                await asyncio.sleep(1)
        except WebSocketDisconnect:
            pass

    return app

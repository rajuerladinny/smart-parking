"""REST API + live dashboard (FastAPI).

Run:  python -m smart_parking serve   then open http://localhost:8000
API docs are at /docs.
"""
from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field

from .config import Config, load_config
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


def _outcome(o: Outcome) -> dict:
    d = {"status": o.status, "gate_open": o.gate_open, "message": o.message,
         "ticket": o.ticket, "review_id": o.review_id, "fee": o.fee}
    if o.status == "awaiting_payment" and o.ticket:
        d["pay_url"] = f"/t/{o.ticket['token']}"
    return d


def create_app(config: Config | str | Path = "config.yaml", conn=None) -> FastAPI:
    cfg = config if isinstance(config, Config) else load_config(config)
    conn = conn or connect(cfg.database)
    svc = ParkingService(conn, cfg)
    lock = threading.Lock()
    app = FastAPI(title="Smart Parking API", version="0.2.0",
                  description="ANPR smart parking: gates, tickets, bookings, passes, payments, review.")
    app.state.service = svc
    app.state.lock = lock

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
        return manual_vote(body.plate)

    # ---------------------------------------------------------- pages
    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def dashboard():
        return (STATIC / "dashboard.html").read_text()

    @app.get("/t/{token}", response_class=HTMLResponse, include_in_schema=False)
    def ticket_page(token: str):
        return (STATIC / "ticket.html").read_text()

    @app.get("/frames/{name}", include_in_schema=False)
    def frame(name: str):
        base = Path(cfg.frames_dir).resolve()
        path = (base / name).resolve()
        if base not in path.parents or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path)

    # ---------------------------------------------------------- gates
    @app.post("/api/gate/entry", tags=["gates"])
    def gate_entry(body: GateRead):
        return _outcome(run(svc.record_entry, vote_for(body), body.time, body.image,
                            body.vehicle_type, body.plate_category))

    @app.post("/api/gate/exit", tags=["gates"])
    def gate_exit(body: GateRead):
        return _outcome(run(svc.record_exit, vote_for(body), body.time, body.image))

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
        uri = run(upi_uri, cfg.payment, t["fee"], t["token"], f"Parking {t['plate']}")
        return Response(qr_svg(uri), media_type="image/svg+xml")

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
        return run(forecast, conn, cfg)

    @app.get("/api/events", tags=["dashboard"])
    def events(after: int = 0, limit: int = Query(50, le=500)):
        return run(svc.events, after, limit)

    @app.get("/api/config/pricing", tags=["dashboard"])
    def pricing():
        p = cfg.pricing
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
        return PlainTextResponse(run(csv_text, conn, name), media_type="text/csv",
                                 headers={"Content-Disposition": f"attachment; filename={name}.csv"})

    @app.websocket("/ws/events")
    async def ws_events(ws: WebSocket):
        """Pushes new events as they happen (also covers events written by camera workers)."""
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

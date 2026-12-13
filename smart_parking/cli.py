"""Command-line interface: python -m smart_parking <command>."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime

from .config import load_config
from .db import connect
from .parking import Outcome, ParkingService, manual_vote
from .reports import export_csv


def _time(value):
    return datetime.fromisoformat(value) if value else None


def _print(o: Outcome) -> None:
    light = "OPEN " if o.gate_open else "CLOSED"
    print(f"[gate {light}] {o.status}: {o.message}")
    if o.fee and o.fee.get("total"):
        f = o.fee
        print(f"  fee {f['total']:.2f}  (base {f['base']:.2f}, peak +{f['peak_surcharge']:.2f}, "
              f"cap -{f['cap_savings']:.2f}, EV -{f['ev_discount']:.2f}, prepaid -{f['prepaid_credit']:.2f})")
    if o.review_id:
        print(f"  review item #{o.review_id} created")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="smart_parking", description="ANPR smart parking")
    p.add_argument("--config", default="config.yaml")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="start the web dashboard + API")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    s.add_argument("--demo", action="store_true", help="seed a simulated day and keep traffic flowing")

    s = sub.add_parser("demo", help="seed the database with simulated history + today")
    s.add_argument("--vehicles", type=int, default=260)
    s.add_argument("--history-days", type=int, default=21)
    sub.add_parser("forecast", help="print the occupancy forecast")

    s = sub.add_parser("process", help="run YOLO + OCR on a video file, camera index or RTSP URL")
    s.add_argument("source")
    s.add_argument("--gate", choices=["entry", "exit"],
                   help="gate for the whole frame (not needed when lanes are configured)")
    s.add_argument("--track", action="store_true",
                   help="track several vehicles at once (automatic when lanes are configured)")
    s.add_argument("--start-time", help="ISO time the recording started (files only)")

    for name in ("entry", "exit"):
        s = sub.add_parser(name, help=f"record a {name} by plate (attendant / testing)")
        s.add_argument("plate")
        s.add_argument("--time")
        if name == "entry":
            s.add_argument("--type", dest="vehicle_type")
            s.add_argument("--ev", action="store_true")

    s = sub.add_parser("pay", help="mark a ticket paid")
    s.add_argument("token")
    s = sub.add_parser("book", help="pre-book a slot")
    s.add_argument("plate")
    s.add_argument("start")
    s.add_argument("end")
    s.add_argument("--type", dest="vehicle_type")
    s = sub.add_parser("list", help="add a plate to pass / vip / blacklist")
    s.add_argument("list_type", choices=["pass", "vip", "blacklist"])
    s.add_argument("plate")
    s.add_argument("--until")
    s.add_argument("--note", default="")
    s = sub.add_parser("account", help="create a wallet account (auto-pay at exit)")
    s.add_argument("name")
    s.add_argument("--phone", default="")
    s.add_argument("--plate", action="append", default=[])
    s.add_argument("--topup", type=float, default=0)
    s.add_argument("--credit-limit", type=float, default=0)
    sub.add_parser("notifications", help="show recent notifications")
    sub.add_parser("notify-worker", help="send queued notifications (runs until stopped)")
    sub.add_parser("status", help="occupancy and parked vehicles")
    sub.add_parser("reviews", help="show the review queue")
    s = sub.add_parser("export", help="write CSV reports")
    s.add_argument("--out-dir")

    args = p.parse_args(argv)
    cfg = load_config(args.config)

    if args.cmd == "serve":
        import uvicorn

        from .api import create_app
        app = create_app(cfg)
        if args.demo:
            import threading
            from .demo import live_traffic, seed_day
            svc = app.state.service
            if not svc.conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]:
                from .demo import seed_history
                print("Seeding 21 days of history for the forecast…")
                seed_history(svc, cfg)
                print("Seeding demo day:", seed_day(svc, cfg))
            stop = threading.Event()
            threading.Thread(target=live_traffic, args=(svc, cfg, app.state.lock, stop), daemon=True).start()
        import threading as _t
        from .notifications import Dispatcher
        stop_n = _t.Event()
        dispatcher = Dispatcher(app.state.conn, cfg.notifications, app.state.lock)
        _t.Thread(target=dispatcher.run_forever, args=(stop_n,), daemon=True).start()
        print(f"Dashboard: http://{args.host}:{args.port}   API docs: http://{args.host}:{args.port}/docs")
        uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
        return 0

    conn = connect(cfg.database)
    svc = ParkingService(conn, cfg)
    try:
        if args.cmd == "demo":
            from .demo import seed_day, seed_history
            if args.history_days:
                print(f"history: {seed_history(svc, cfg, args.history_days, args.vehicles)} entries")
            print(json.dumps(seed_day(svc, cfg, vehicles=args.vehicles), indent=2))
        elif args.cmd == "forecast":
            from .forecast import forecast
            f = forecast(conn, cfg)
            print(f"now {f['current']}/{f['capacity']} parked (method: {f['method']}, "
                  f"{f['history_days']} days of history)")
            for pt in f["points"]:
                bar = "#" * int(pt["predicted"] / max(f["capacity"], 1) * 40)
                print(f"  {pt['time'][11:16]}  {pt['predicted']:6.1f}  [{pt['low']:.0f}-{pt['high']:.0f}]  {bar}")
            print(f"expected full at {f['full_at'][11:16]}" if f["full_at"] else "not expected to fill up")
        elif args.cmd == "process":
            if cfg.lanes or args.track:
                from .pipeline import process_video_tracked
                outs = process_video_tracked(args.source, svc, cfg, args.gate, _time(args.start_time), _print)
            else:
                if not args.gate:
                    p.error("--gate is required when no lanes are configured")
                from .pipeline import process_video
                outs = process_video(args.source, args.gate, svc, cfg, _time(args.start_time), on_outcome=_print)
            print(f"{len(outs)} vehicle pass(es) processed")
        elif args.cmd == "entry":
            _print(svc.record_entry(manual_vote(args.plate), _time(args.time), None,
                                    args.vehicle_type, "ev" if args.ev else None))
        elif args.cmd == "exit":
            _print(svc.record_exit(manual_vote(args.plate), _time(args.time)))
        elif args.cmd == "pay":
            t = svc.mark_paid(args.token, "counter")
            print(f"{t['token']} paid {t['fee']:.2f} {t['currency']}")
        elif args.cmd == "book":
            r = svc.create_reservation(args.plate, _time(args.start), _time(args.end), args.vehicle_type)
            print(f"Booked {r['code']} for {r['plate']}, prepaid {r['prepaid_amount']:.2f}")
        elif args.cmd == "list":
            r = svc.add_to_list(args.plate, args.list_type, valid_to=_time(args.until), note=args.note)
            print(f"{r['plate']} added to {r['list_type']}")
        elif args.cmd == "account":
            a = svc.create_account(args.name, args.phone, args.plate, args.credit_limit)
            if args.topup:
                a = svc.topup(a["id"], args.topup)
            print(f"Account #{a['id']} {a['name']}: balance {a['balance']:.2f}, plates {', '.join(a['plates']) or '-'}")
        elif args.cmd == "notifications":
            for n in svc._all("SELECT * FROM notifications ORDER BY id DESC LIMIT 30"):
                print(f"  #{n['id']} {n['created_at']} {n['channel']:<8} {n['status']:<9} "
                      f"{n['recipient'] or '-':<14} {n['message'][:80]}")
        elif args.cmd == "notify-worker":
            import threading as _t
            from .notifications import Dispatcher
            print("Sending notifications; Ctrl+C to stop")
            Dispatcher(conn, cfg.notifications).run_forever(_t.Event())
        elif args.cmd == "status":
            o = svc.occupancy()
            print(f"{o['parked']}/{o['capacity']} parked, {o['available']} available, "
                  f"{o['held_for_bookings']} held for bookings")
            for t in svc.open_tickets():
                print(f"  {t['token']}  {t['plate']:<12} {t['vehicle_type']:<6} {t['access_type']:<11} since {t['entry_time']}")
        elif args.cmd == "reviews":
            items = svc.pending_reviews()
            print(f"{len(items)} item(s) awaiting review")
            for r in items:
                print(f"  #{r['id']} {r['created_at']} {r['gate']:<5} {r['reason']:<18} "
                      f"read={r['plate_read'] or r['raw_text'] or '-'} conf={r['confidence']:.2f}")
        elif args.cmd == "export":
            for name, path in export_csv(conn, args.out_dir or cfg.reports.out_dir).items():
                print(f"{name}: {path}")
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

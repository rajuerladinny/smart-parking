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


def _edge(args, cfg, parser) -> int:
    import logging
    import threading

    from .edge import EdgeAgent
    from .health import CameraStats

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.server:
        cfg.edge.server_url = args.server
    if getattr(args, "camera_id", None):
        cfg.edge.camera_id = args.camera_id
    if args.outbox:
        cfg.edge.outbox = args.outbox
    if not cfg.edge.server_url:
        parser.error("set edge.server_url in config.yaml or pass --server")
    if args.site:
        cfg.edge.site = args.site
    if args.cmd == "edge-status":
        agent = EdgeAgent(cfg.edge)
        if args.flush:
            print(agent.flush())
        print(json.dumps(agent.status(), indent=2))
        return 0
    if not cfg.lanes and not args.gate:
        parser.error("--gate is required when no lanes are configured")
    stats = CameraStats()
    agent = EdgeAgent(cfg.edge, gate=args.gate, lane=args.lane, stats=stats)
    stop = threading.Event()
    agent.run_background(stop)
    print(f"Edge camera {agent.camera_id} -> {agent.base} ({agent.backlog()} event(s) waiting in the outbox)")
    try:
        if cfg.lanes or args.track:
            from .pipeline import process_video_tracked
            process_video_tracked(args.source, agent, cfg, args.gate, None, _print, stats=stats, stop=stop)
        else:
            from .pipeline import process_video
            process_video(args.source, args.gate, agent, cfg, None, on_outcome=_print, stats=stats, stop=stop)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        left = agent.flush()["queued"]
        if left:
            print(f"{left} event(s) still queued; they are sent the next time the agent runs")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="smart_parking", description="ANPR smart parking")
    p.add_argument("--config", default="config.yaml")
    p.add_argument("--site", help="site id for multi-site deployments (default: first site)")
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
    s.add_argument("--remote", help="send events to a central server URL instead of the local database")
    s.add_argument("--api-key", help="camera API key for --remote (or env SMART_PARKING_API_KEY)")

    s = sub.add_parser("edge", help="run a camera on an edge device: buffers events offline, sends heartbeats")
    s.add_argument("source", help="RTSP URL, camera index or video file")
    s.add_argument("--gate", choices=["entry", "exit"],
                   help="gate for the whole frame (not needed when lanes are configured)")
    s.add_argument("--lane", help="lane name reported with this camera's events")
    s.add_argument("--track", action="store_true", help="track several vehicles / lanes at once")
    s.add_argument("--server", help="central server URL (overrides edge.server_url)")
    s.add_argument("--camera-id", help="name shown on the dashboard (default: hostname)")
    s.add_argument("--outbox", help="offline buffer file (one per camera; overrides edge.outbox)")
    s = sub.add_parser("edge-status", help="show this device's offline outbox")
    s.add_argument("--flush", action="store_true", help="try to send queued events now")
    s.add_argument("--server")
    s.add_argument("--outbox")
    sub.add_parser("cameras", help="camera health as seen by the server")

    s = sub.add_parser("export-model", help="export YOLO weights to ONNX / TensorRT / OpenVINO / NCNN")
    s.add_argument("weights")
    s.add_argument("--format", default="onnx", help="onnx | engine | openvino | ncnn | tflite | coreml")
    s.add_argument("--imgsz", type=int, default=640)
    s.add_argument("--half", action="store_true", help="FP16 (TensorRT / GPU)")
    s.add_argument("--int8", action="store_true", help="INT8 quantisation (needs --data for calibration)")
    s.add_argument("--data", help="dataset yaml with sample plate images, for INT8 calibration")
    s.add_argument("--device", help="e.g. 0 for the first GPU, cpu")
    s = sub.add_parser("benchmark", help="time each pipeline stage on this device")
    s.add_argument("--frames", type=int, default=100)
    s.add_argument("--source", help="video file or camera to read frames from (default: synthetic)")
    s.add_argument("--weights", help="model to time (default: detector.weights)")
    s.add_argument("--target-fps", type=float, default=10.0, help="frames per second each lane needs")
    s.add_argument("--no-ocr", action="store_true")
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("insights", help="analytics and pricing recommendations; PDF/HTML/email report")
    s.add_argument("--days", type=int, help="period to analyse (default: reports.insights_days)")
    s.add_argument("--pdf", help="write the PDF report here")
    s.add_argument("--html", help="write the HTML report here")
    s.add_argument("--send", action="store_true", help="email the report now (reports.email_to)")
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("copy-db", help="copy all parking data to another database (e.g. SQLite -> PostgreSQL)")
    s.add_argument("target", help="postgresql://... URL or SQLite path; must be empty")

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
    s = sub.add_parser("user", help="manage operator logins")
    us = s.add_subparsers(dest="action", required=True)
    u = us.add_parser("add")
    u.add_argument("username")
    u.add_argument("--role", choices=["viewer", "attendant", "admin"], default="attendant")
    u.add_argument("--sites", default="*", help="comma-separated site ids, * for all")
    us.add_parser("list")
    s = sub.add_parser("apikey", help="create an API key for a camera worker")
    s.add_argument("name")
    s.add_argument("--role", default="camera", choices=["camera", "viewer", "attendant", "admin"])
    s.add_argument("--sites", default="*")
    s = sub.add_parser("audit", help="show the audit log")
    s.add_argument("--limit", type=int, default=30)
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
        import threading
        stop = threading.Event()
        if args.demo:
            from .demo import live_traffic, seed_day, seed_history
            app.state.demo = True
            for n, (sid, svc) in enumerate(app.state.services.items()):
                if not svc.conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]:
                    print(f"[{sid}] seeding 21 days of history for the forecast…")
                    seed_history(svc, svc.cfg)
                    print(f"[{sid}] demo day:", seed_day(svc, svc.cfg, seed=7 + n))
                threading.Thread(target=live_traffic, args=(svc, svc.cfg, app.state.lock, stop),
                                 kwargs={"seed": 99 + n}, daemon=True).start()
        if cfg.security.auth_required and not app.state.auth.has_users():
            if args.demo:
                import secrets as _s
                pw = _s.token_urlsafe(9)
                app.state.auth.create_user("admin", pw, "admin")
                print(f"Created demo admin user 'admin' with password: {pw}  (change it after logging in)")
            else:
                print("WARNING: auth_required is on but no users exist. Create one with:\n"
                      "  python -m smart_parking user add <name> --role admin")
        import threading as _t
        from .health import run_health_checks
        from .insight_report import scheduler_loop
        from .notifications import Dispatcher
        if cfg.reports.schedule != "off":
            _t.Thread(target=scheduler_loop, args=(app.state.services, app.state.lock, stop), daemon=True).start()
        _t.Thread(target=run_health_checks, args=(app.state.services, app.state.lock, stop,
                                                  cfg.health.check_interval_seconds), daemon=True).start()
        for svc in app.state.services.values():
            dispatcher = Dispatcher(svc.conn, svc.cfg.notifications, app.state.lock)
            _t.Thread(target=dispatcher.run_forever, args=(stop,), daemon=True).start()
        print(f"Dashboard: http://{args.host}:{args.port}   API docs: http://{args.host}:{args.port}/docs")
        uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
        return 0

    if args.cmd in ("user", "apikey", "audit"):
        from .auth import AuthStore
        store = AuthStore(cfg.security.auth_database)
        try:
            if args.cmd == "user" and args.action == "add":
                import getpass
                pw = getpass.getpass(f"Password for {args.username}: ")
                if pw != getpass.getpass("Repeat password: "):
                    print("error: passwords do not match", file=sys.stderr)
                    return 1
                u = store.create_user(args.username, pw, args.role, args.sites)
                print(f"User {u['username']} ({u['role']}) created")
            elif args.cmd == "user":
                for u in store.users():
                    print(f"  {u['username']:<20} {u['role']:<10} sites={u['sites']} "
                          f"{'active' if u['active'] else 'disabled'} last login {u['last_login'] or '-'}")
            elif args.cmd == "apikey":
                key, info = store.create_api_key(args.name, args.role, args.sites)
                print(f"API key for {info['name']} ({info['role']}). Shown once, store it safely:\n{key}")
            else:
                for a in store.audit_log(args.limit):
                    print(f"  {a['ts']} {a['actor']:<16} {a['action']:<45} {a['status']} {a['site'] or ''}")
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        return 0

    if args.cmd in ("edge", "edge-status"):
        return _edge(args, cfg, p)
    if args.cmd == "export-model":
        from .bench import FORMATS, export_model
        try:
            out = export_model(args.weights, args.format, args.imgsz, args.half, args.int8, args.device, args.data)
        except (ValueError, FileNotFoundError, RuntimeError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        print(f"Exported {FORMATS[args.format].split(':')[0]} model: {out}\n"
              f"Set detector.weights: {out} (and detector.imgsz: {args.imgsz}) in config.yaml")
        return 0
    if args.cmd == "benchmark":
        from .bench import benchmark, format_report
        r = benchmark(cfg, args.frames, args.source, args.weights, args.target_fps, ocr=not args.no_ocr)
        print(json.dumps(r, indent=2) if args.json else format_report(r))
        return 0

    from .config import site_configs
    if cfg.sites:
        # CLI commands act on one site: --site, else the first
        site = getattr(args, "site", None) or cfg.sites[0].id
        cfg = site_configs(cfg)[site]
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
            if args.remote:
                import os
                from .remote import RemoteGate
                key = args.api_key or os.environ.get("SMART_PARKING_API_KEY", "")
                if not key:
                    p.error("--remote needs --api-key or SMART_PARKING_API_KEY")
                svc = RemoteGate(args.remote, key, args.site)
            if cfg.lanes or args.track:
                from .pipeline import process_video_tracked
                outs = process_video_tracked(args.source, svc, cfg, args.gate, _time(args.start_time), _print)
            else:
                if not args.gate:
                    p.error("--gate is required when no lanes are configured")
                from .pipeline import process_video
                outs = process_video(args.source, args.gate, svc, cfg, _time(args.start_time), on_outcome=_print)
            print(f"{len(outs)} vehicle pass(es) processed")
        elif args.cmd == "cameras":
            from .health import check_cameras
            cams = check_cameras(svc)
            if not cams:
                print("no cameras have reported yet")
            for c in cams:
                rr = f"{c['read_rate']:.0%}" if c["read_rate"] is not None else "-"
                print(f"  {c['status']:<9} {c['camera_id']:<20} {c['gate'] or '-':<6} lane={c['lane'] or '-':<8} "
                      f"{c['fps'] or 0:5.1f} FPS  read {rr:>4}  backlog {c['backlog'] or 0:<4} "
                      f"seen {c['seconds_since_seen']}s ago")
        elif args.cmd == "insights":
            from . import insight_report
            from .insights import analytics, recommendations
            a = analytics(conn, cfg, None, args.days or cfg.reports.insights_days)
            recs = recommendations(conn, cfg, a=a)
            if args.json:
                print(json.dumps({"analytics": a, "recommendations": recs}, indent=2))
            else:
                print(f"{cfg.facility.name}: {a['period']['start'][:10]} to {a['period']['end'][:10]}")
                for k, v in insight_report.kpis(a):
                    print(f"  {k:<24} {v}")
                print(f"\n{len(recs)} recommendation(s)")
                for i, r in enumerate(recs, 1):
                    print(f"  {i}. [{r['priority']}] {r['title']}\n     {r['detail']}")
                    if r["change"]:
                        print(f"     change: {insight_report._change_text(r['change'])}")
            if args.html:
                with open(args.html, "w") as f:
                    f.write(insight_report.build_html(a, recs, cfg.facility.name))
                print(f"HTML report: {args.html}")
            if args.pdf:
                with open(args.pdf, "wb") as f:
                    f.write(insight_report.build_pdf(a, recs, cfg.facility.name))
                print(f"PDF report: {args.pdf}")
            if args.send:
                print("emailed to", ", ".join(insight_report.send_report(conn, cfg)))
        elif args.cmd == "copy-db":
            from .db import copy_database
            counts = copy_database(conn, connect(args.target))
            for table, n in counts.items():
                print(f"  {table:<22} {n}")
            print(f"copied {sum(counts.values())} rows")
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
    except (ValueError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

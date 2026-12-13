# Roadmap

Where the project is, and what comes next. Each milestone ships as its own PR
with tests and a working demo.

## ✅ Milestone 1: core ANPR engine (done)
- YOLO plate detection and PaddleOCR reading
- Multi-frame, confidence-weighted voting
- Indian plate validation with per-position OCR correction (O/0, B/8, I/1, S/5…)
- Entry/exit matching, with exact and 1-character fuzzy matches
- Review queue for unreadable, low-confidence and unmatched plates
- SQLite storage and CSV reports

## ✅ Milestone 2: smart operations (done, PR 1)
- Dynamic pricing: vehicle type, weekday peak hours, daily caps, minimum fee, itemised breakdown
- EV detection from plate colour, with an automatic EV discount
- Pre-booking with prepaid credit, held slots and no-show expiry
- Monthly passes, VIP and blacklist with alerts; capacity control
- UPI payment QR and a mobile digital ticket
- Live FastAPI dashboard with WebSocket feed, REST API and OpenAPI docs
- Demo traffic simulator, Docker, CI

## ✅ Milestone 3: multi-lane tracking and occupancy forecast (done, PR 2)
**Goal:** one camera can cover several lanes, and operators can see when the car park will fill up.

- **Multi-lane tracking.** ByteTrack gives each vehicle its own track ID, so several cars in view are voted on separately. Lanes are drawn as polygons in `config.yaml`, and each lane is marked `entry` or `exit`. A vehicle's plate is decided when its track leaves the frame or crosses the lane's trigger line.
- **Occupancy forecast.** The next 12 hours are predicted from a weekday-and-hour profile of past occupancy, blended with today's trend. Each prediction comes with a likely range.
- **"Full by" alert.** When the forecast shows the car park filling up, the dashboard warns ahead of time with the expected time.
- **Dashboard:** a forecast chart with the range shaded, and a per-lane activity view.
- **Done when:** tests cover track separation, lane assignment and forecast accuracy on simulated history, and the demo shows the forecast.

## ✅ Milestone 4: payments and notifications (done, PR 3)
- Razorpay payment links, and a signed, idempotent webhook that marks tickets paid and opens the gate
- Partial and extra payments are flagged for follow-up
- FASTag-style wallet accounts: auto-debit at exit, online or counter top-ups, credit limit for post-paid fleets
- Refunds for cancelled bookings, through the gateway when the booking was paid online
- Notification outbox with retry and backoff: SMS and WhatsApp (Twilio), webhook, log
- Messages: booking confirmation and reminder, exit receipt or payment link, wallet debit and low balance, operator alerts
- Dashboard panels for accounts, payments, refunds and messages
- **Still to do:** a real Razorpay sandbox run. The webhook path is covered by tests with signed sample payloads.

## ✅ Milestone 5: security and multi-site (done, PR 4)
- Operator logins with roles (admin, attendant, viewer), scrypt password hashing, HttpOnly SameSite session cookies or bearer tokens, staff limited to particular sites
- Camera API keys that can only call the gate endpoints, stored hashed and revocable. `process --remote` sends a camera machine's events to a central server.
- Audit log of every change and every refused attempt: who, when, which site and IP. Failed logins are logged too.
- Several car parks in one deployment, each with its own database, capacity and UPI ID; a dashboard site switcher; site-aware payment links and webhooks
- Dashboard login screen, role-aware controls, and admin panels for users, API keys and the audit log
- **Moved to milestone 6:** an optional PostgreSQL backend. SQLite in WAL mode is fine for one server per site; Postgres matters once several servers share data.

## ✅ Milestone 6: edge deployment and scale-out (done, PR 5)
- `edge` command for a device beside the barrier: every event gets an id and its real time, goes into a local SQLite outbox and is sent in order. When the server can't be reached, events wait (across reboots too) and replay when it comes back. The server remembers event ids, so a resend never counts a car twice.
- Offline barrier policy (`offline_entry: open`, `offline_exit: hold` by default). If the server later disagrees with a car let in during an outage (a blacklisted plate, say), it raises an alert.
- The best frame is uploaded with each event, so the review queue still shows photos from remote cameras
- Camera health: heartbeats with FPS, read rate, vehicles and outbox backlog; online / degraded / dark status; "camera dark" alert on the feed plus an operator SMS; a Cameras panel on the dashboard
- `export-model` for ONNX, TensorRT, OpenVINO, NCNN, TFLite and Core ML, `detector.device` / `detector.imgsz`, and a `benchmark` command with per-stage p50/p95 latency and how many lanes the device can serve
- Optional PostgreSQL backend (`database: postgresql://...`) for several servers sharing data, plus `copy-db` to move SQLite data across. CI runs the whole test suite on SQLite and on Postgres.
- `Dockerfile.edge` (Raspberry Pi / x86, or Jetson with `BASE=ultralytics/ultralytics:latest-jetson-jetpack6`), `docker-compose.edge.yml` for two lanes on one device, `docker-compose.postgres.yml`
- **Tested:** a 3-event outage against a real server process that was stopped and restarted (all replayed, none lost or doubled); two API servers sharing one Postgres database.
- **Still to measure on hardware:** real FPS on a Jetson Orin Nano and a Raspberry Pi 5 + Hailo, and the 10-minute drop with two live lanes. Run `benchmark` and `edge` on the device; the numbers go here.

## ✅ Milestone 7: insights (done, PR 6)
- Analytics for any period (`insights` command, `GET /api/insights`, Insights panel on the dashboard): revenue per slot-hour, utilisation, collection rate, a day x hour occupancy heatmap, when the car park filled each day, dwell-time distribution with median and 90th percentile, revenue by vehicle type, no-show rate, cars turned away, share of gate events that needed review
- Pricing and policy recommendations, each with its evidence and the exact config change: raise the price on days that keep filling up (from an hour before they usually fill), drop a peak surcharge that demand doesn't justify, an off-peak rate for empty daytime hours, a shorter booking grace period when no-shows are high, the daily cap, and camera checks when too many reads need review. Nothing is applied automatically.
- Insights report as PDF and HTML (`/api/reports/insights.pdf`, `insights --pdf/--html`), emailed daily or weekly over SMTP by `serve`. Each period goes out once, even across restarts or several servers.

## Ideas for later
- Fine-tune the plate model on footage from each site and track read rate per camera over time
- Elasticity estimates once prices have changed a few times, so recommendations can predict revenue impact
- Mobile app for regulars: bookings, wallet and passes

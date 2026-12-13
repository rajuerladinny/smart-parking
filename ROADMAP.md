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

## Milestone 5: security and multi-site
- Operator login with roles: admin, attendant, viewer. Every review decision and manual exit goes into an audit log.
- API keys for camera workers
- Several facilities in one deployment, with a site switcher on the dashboard
- Optional PostgreSQL backend for larger deployments
- **Done when:** an attendant can resolve reviews but can't change prices, and every action is traceable.

## Milestone 6: edge deployment
- Export the models to ONNX or TensorRT, with benchmarks on Jetson Orin Nano and on a Raspberry Pi 5 with a Hailo accelerator
- Camera worker runs headless on the device and syncs to a central server, with offline buffering
- Health monitoring for each camera: FPS, read rate and a warning when a camera goes dark
- **Done when:** one edge device runs two lanes in real time and survives a 10-minute network drop with no lost events.

## Milestone 7: insights
- Analytics for revenue per slot-hour, dwell-time distribution, peak demand and no-show rate
- Pricing recommendations from the forecast, such as raising the peak multiplier on days that fill early
- Scheduled PDF or email reports

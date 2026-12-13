# Smart Parking: ANPR gates, bookings and live operations

Ticketless parking built around automatic number plate recognition (ANPR).
Cars are recognised at the entry and exit gates, matched, billed and let out.
That covers drive-up visitors, pre-booked customers and monthly pass holders.
Operators see everything on a live dashboard. Unclear plate reads go to a
review queue instead of holding up the lane.

![Live dashboard](docs/dashboard.png)

## What it does

| | |
|---|---|
| **Plate recognition** | YOLO finds the plate and PaddleOCR reads it over many frames. Reads are **voted on** and weighted by confidence. |
| **Format-aware correction** | Each slot of an Indian plate is known to be a letter or a digit, so look-alike OCR errors are fixed per position (`MH12A81234` → `MH12AB1234`, `MHI2…` → `MH12…`). Bharat-series plates are supported too. On simulated noisy OCR, voting plus correction gets **99.8 %** of plates right. |
| **EV detection** | The plate's background colour gives its category (green = EV, yellow = commercial, black = rental…). EVs get an automatic discount. |
| **Vehicle type** | An optional COCO YOLO model tells car, bike, bus and truck apart, and each is billed at its own rate. |
| **Dynamic pricing** | Free period, per-unit billing, peak-hour multipliers by weekday, daily caps, a minimum fee and an EV discount. Each fee comes with an itemised breakdown. |
| **Pre-booking** | Customers book a slot and prepay. The slot is held during their arrival window, and the gate recognises the plate with no code needed. On exit only the overstay is charged. Unused bookings expire as no-shows. |
| **Passes, VIP and blacklist** | Monthly passes and VIPs exit free and still get in when the car park is full. Blacklisted plates are refused and raise an alert. |
| **UPI payment** | The exit ticket shows a UPI QR code that works with GPay, PhonePe, Paytm and BHIM. The barrier opens once the ticket is paid. |
| **Wallet accounts** | Accounts work like FASTag: regular visitors and fleets link their plates and the exit fee is taken from their wallet automatically, so the barrier just opens. Top-ups can be paid online, and an optional credit limit allows post-paid corporate accounts. |
| **Online payments** | Razorpay payment links take UPI, cards and netbanking. A signed webhook marks the ticket paid and opens the gate. Duplicate deliveries are ignored, and partial or extra payments are flagged. Refunds for cancelled bookings go back through the gateway. |
| **Notifications** | Sends SMS and WhatsApp messages through Twilio, posts to a webhook (e.g. a Slack or CRM bridge), or writes to the log. Covers booking confirmations, reminders 30 minutes before a booking, exit receipts and payment links, wallet debits and low-balance warnings, and operator alerts for blacklisted cars or a full car park. Messages go through an outbox with retries, so a slow SMS provider never holds up the barrier. |
| **Operator logins and roles** | Three roles: **viewer** can see the dashboard, **attendant** can also run the gates, take payments, handle reviews and bookings, and **admin** can do everything, including prices, lists, accounts, refunds and users. Passwords are hashed with scrypt, sessions use HttpOnly SameSite cookies, and staff can be limited to particular sites. |
| **Camera API keys** | Each camera worker gets its own key that can only open gates. Keys are stored hashed and can be revoked. `process --remote URL --api-key …` sends events from a camera machine to a central server. |
| **Audit log** | Every change records who made it, when, from which IP and for which site, including refused attempts and failed logins. |
| **Multi-site** | One deployment runs several car parks, each with its own database, capacity and UPI ID. The dashboard has a site switcher, and the API takes `?site=` or an `X-Site` header. |
| **Review queue** | Low-confidence reads, unreadable plates, fuzzy exit matches and exits with no matching entry all land here. Entry and exit photos show side by side. One click confirms, fixes the plate, or matches the car to a ticket. |
| **Multi-lane tracking** | ByteTrack keeps an ID on every plate, so one camera can read several cars at once. Lanes are drawn as polygons and marked entry or exit, so a single camera can cover an in lane and an out lane. |
| **Occupancy forecast** | Predicts the next 12 hours from weekday/hour patterns plus today's trend, with an 80 % range. Warns *"expected full around 14:00"* ahead of time. On simulated history the average error is about 5 cars. |
| **Capacity control** | Visitors are refused when the car park is full. Booked slots are kept free for their owners. |
| **Live dashboard** | Shows occupancy, revenue, flow by hour, an activity feed pushed over WebSocket, parked vehicles, reviews, bookings and lists. |
| **REST API** | Covers every action, with OpenAPI docs at `/docs`. |
| **Reports** | CSV exports of tickets, reviews, bookings and a daily summary. |

<img src="docs/ticket.png" width="260" alt="Digital ticket with UPI QR">

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m smart_parking serve --demo        # http://127.0.0.1:8000
```

`--demo` fills the database with a simulated day of traffic. That includes noisy OCR, bookings, passes, a blacklisted car and unreadable plates. It then keeps cars arriving and leaving so the dashboard moves. No cameras or model weights are needed.

With Docker: `docker compose up`.

## Running with real cameras

```bash
pip install -r requirements-vision.txt
# put a licence-plate YOLO model at models/plate_yolo.pt (see config.yaml)
python -m smart_parking process entry_cam.mp4 --gate entry
python -m smart_parking process rtsp://10.0.0.5/stream --gate exit   # live camera
python -m smart_parking process gate_cam.mp4                         # multi-lane, uses `lanes:` from config.yaml
```

Draw your lanes in `config.yaml` as polygons in image pixels:

```yaml
lanes:
  - {name: "Lane 1 (in)",  gate: entry, polygon: [[0, 300], [640, 300], [640, 1080], [0, 1080]]}
  - {name: "Lane 2 (out)", gate: exit,  polygon: [[640, 300], [1280, 300], [1280, 1080], [640, 1080]]}
```

Camera workers and the dashboard share one SQLite database in WAL mode. Run one worker per gate next to `serve`.

## Payments and notifications setup

```yaml
payment:
  gateway: razorpay
  razorpay_key_id: env:RAZORPAY_KEY_ID          # values starting with env: are read from the environment
  razorpay_key_secret: env:RAZORPAY_KEY_SECRET
  webhook_secret: env:PAYMENT_WEBHOOK_SECRET
  public_url: https://parking.example.com
notifications:
  channels: [sms, whatsapp, webhook]
  operator_phone: "+91XXXXXXXXXX"
```

In the Razorpay dashboard, add a webhook pointing at `https://<your host>/api/payments/webhook/razorpay` for the `payment_link.paid` and `payment.captured` events, using the same secret. Keys never go in the repo.

## Security and multiple sites

```yaml
security:
  auth_required: true
sites:
  - {id: mall,     name: "Phoenix Mall Parking",  database: data/mall.db,     capacity: 400}
  - {id: hospital, name: "City Hospital Parking", database: data/hospital.db, capacity: 150}
```

```bash
python -m smart_parking user add admin --role admin          # prompts for a password
python -m smart_parking user add gate1 --role attendant --sites mall
python -m smart_parking apikey "Mall entry camera"            # prints the key once
python -m smart_parking process rtsp://cam1 --gate entry --site mall \
    --remote https://parking.example.com --api-key spk_...
```

With `serve --demo` and auth on, a demo admin is created with a random password, which is printed in the server console.

## Insights and pricing recommendations

The **Insights** panel (and `python -m smart_parking insights`) covers the last 7, 28 or 90 days:
revenue per slot-hour, utilisation, a day x hour occupancy heatmap, when the car park filled up,
how long people stay, no-shows and cars turned away. It then suggests changes with the evidence
for each, for example *"Fridays fill up: raise the price from 16:00"* with the `peak_hours`
entry to add. Nothing changes until you edit `config.yaml`.

```bash
python -m smart_parking insights --pdf insights.pdf --html insights.html
python -m smart_parking insights --send        # email it now (reports.smtp_* and email_to)
```

Set `reports.schedule: weekly` (or `daily`) and `serve` emails the PDF + HTML report at
`reports.send_at`. PDF needs `pip install -r requirements-reports.txt`.

![Insights panel](docs/insights.png)

## Edge devices and scale-out

Run each gate camera on a small device beside the barrier (Raspberry Pi 5, Jetson Orin, mini PC).
It keeps working when the network drops: events are buffered locally and replayed in order,
and the server ignores duplicates, so nothing is lost or counted twice.

```bash
# on the server: a key the device can use only for gate events and heartbeats
python -m smart_parking apikey gate-a-in
# on the device
export SMART_PARKING_API_KEY=spk_...
python -m smart_parking edge rtsp://192.168.1.21/stream1 --gate entry --lane "Lane 1 (in)" \
    --server https://parking.example.com --camera-id gate-a-in
python -m smart_parking edge-status            # what is waiting in the offline buffer
```

While offline the barrier follows `edge.offline_entry` (default `open`) and `edge.offline_exit`
(default `hold`, the attendant lets the car out and the fee is settled later). The dashboard's
**Cameras** panel shows FPS, read rate and buffer size for every device, and a camera that stops
reporting raises a "camera dark" alert. Docker: `Dockerfile.edge` and `docker-compose.edge.yml`
(two lanes on one device).

![Cameras panel](docs/cameras.png)

Make the model fast on the device, then measure it:

```bash
python -m smart_parking export-model models/plate_yolo.pt --format engine --half   # Jetson (TensorRT)
python -m smart_parking export-model models/plate_yolo.pt --format ncnn            # Raspberry Pi CPU
python -m smart_parking benchmark --weights models/plate_yolo.engine --source gate.mp4
```

For a Hailo-8/8L, export `--format onnx` and compile it with Hailo's Dataflow Compiler.

**PostgreSQL.** One server per site is fine on SQLite. To run several API servers on shared
data, set `database: env:DATABASE_URL` (and `security.auth_database` the same) with a
`postgresql://` URL, `pip install -r requirements-postgres.txt`, and copy existing data once
with `python -m smart_parking copy-db postgresql://...`. See `docker-compose.postgres.yml`.

## CLI

```
serve [--demo]            web dashboard + API
process SOURCE --gate     detection + OCR on a video, webcam index or RTSP URL
entry / exit PLATE        attendant or testing entry/exit
book PLATE START END      pre-book a slot
list pass|vip|blacklist   manage plate lists
pay TOKEN                 mark paid
forecast                  occupancy forecast for the next 12 hours
account NAME --plate --topup   wallet account with auto-pay
notifications | notify-worker  outbox status / send queued messages
user add|list / apikey / audit operator logins, camera keys, audit log
edge SOURCE --gate        edge device: offline buffer + heartbeats to a central server
edge-status [--flush]     what the device has buffered
cameras                   camera health (online / degraded / dark)
export-model WEIGHTS      ONNX / TensorRT / OpenVINO / NCNN export
benchmark                 per-stage latency and lanes per device
copy-db URL               copy data to another database (e.g. PostgreSQL)
insights [--pdf --send]   analytics, pricing recommendations, PDF/email report
status | reviews | export
```

## Configuration

All rates, peak windows, capacity, grace periods, OCR voting thresholds and the UPI ID live in [`config.yaml`](config.yaml). Plate validation is pluggable (`plates.format: india | generic`).

## Project layout

```
smart_parking/
  plates.py        plate formats + per-position OCR correction
  voting.py        multi-frame confidence-weighted voting
  plate_color.py   plate colour → EV / commercial / rental …
  vision.py        YOLO plate detector, vehicle classifier, PaddleOCR reader
  pipeline.py      frames → vehicle passes → gate events
  tracking.py      multi-vehicle, multi-lane tracking
  forecast.py      occupancy forecast + backtesting
  pricing.py       fee engine with itemised breakdown
  parking.py       gate decisions, tickets, bookings, lists, review, stats
  payments.py      UPI deep links + QR codes
  gateway.py       Razorpay payment links, webhook verification, refunds
  notifications.py outbox, SMS/WhatsApp (Twilio), webhook, retries
  auth.py          users, roles, sessions, API keys, audit log, permissions
  remote.py        camera worker → central server over HTTPS
  edge.py          edge agent: offline outbox, replay, heartbeats
  health.py        camera heartbeats and "camera dark" alerts
  bench.py         model export + device benchmark
  insights.py      analytics + pricing recommendations
  insight_report.py PDF / HTML insights report, scheduled email
  db.py / pg.py    SQLite storage, optional PostgreSQL adapter
  api.py           FastAPI REST + WebSocket
  static/          dashboard + mobile ticket page
  demo.py          traffic simulator
tests/             pytest suite (engine, pricing, voting, API, pipeline)
```

## Tests

```bash
pip install -r requirements-dev.txt && pytest
# the same suite on PostgreSQL (each test gets its own schema)
SMART_PARKING_TEST_POSTGRES=postgresql://user:pass@localhost/sp_test pytest
```

## Roadmap

See [ROADMAP.md](ROADMAP.md). Coming next: edge deployment (ONNX/TensorRT on Jetson or Raspberry Pi, offline buffering, camera health), then insights and pricing recommendations.

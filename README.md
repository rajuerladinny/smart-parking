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
| **Review queue** | Low-confidence reads, unreadable plates, fuzzy exit matches and exits with no matching entry all land here. Entry and exit photos show side by side. One click confirms, fixes the plate, or matches the car to a ticket. |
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
```

Camera workers and the dashboard share one SQLite database in WAL mode. Run one worker per gate next to `serve`.

## CLI

```
serve [--demo]            web dashboard + API
process SOURCE --gate     detection + OCR on a video, webcam index or RTSP URL
entry / exit PLATE        attendant or testing entry/exit
book PLATE START END      pre-book a slot
list pass|vip|blacklist   manage plate lists
pay TOKEN                 mark paid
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
  pricing.py       fee engine with itemised breakdown
  parking.py       gate decisions, tickets, bookings, lists, review, stats
  payments.py      UPI deep links + QR codes
  api.py           FastAPI REST + WebSocket
  static/          dashboard + mobile ticket page
  demo.py          traffic simulator
tests/             pytest suite (engine, pricing, voting, API, pipeline)
```

## Tests

```bash
pip install -r requirements-dev.txt && pytest
```

## Roadmap

- Multi-lane tracking (ByteTrack) so one camera can watch several lanes
- Occupancy forecasting from historical flow, shown on the dashboard
- Payment gateway webhook (Razorpay / PhonePe) to replace manual "mark paid"
- ONNX / TensorRT export for edge devices (Jetson, Raspberry Pi + accelerator)

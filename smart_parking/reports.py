"""CSV reporting."""
from __future__ import annotations

import csv
import io
import sqlite3
from pathlib import Path

TICKET_COLUMNS = ["token", "plate", "vehicle_type", "plate_category", "access_type",
                  "entry_time", "exit_time", "duration_minutes", "fee", "currency", "status",
                  "payment_status", "paid_at", "match_type", "entry_confidence", "exit_confidence"]
REVIEW_COLUMNS = ["id", "created_at", "gate", "reason", "plate_read", "raw_text", "confidence",
                  "image_path", "ticket_id", "resolved", "resolution", "resolved_at"]
RESERVATION_COLUMNS = ["code", "plate", "vehicle_type", "start_time", "end_time",
                       "prepaid_amount", "status", "created_at"]
SUMMARY_COLUMNS = ["date", "entries", "exits", "revenue_billed", "revenue_paid", "unpaid_exits",
                   "ev_entries", "booked_entries", "pass_entries"]

QUERIES = {
    "tickets": (f"SELECT {', '.join(TICKET_COLUMNS)} FROM tickets ORDER BY entry_time", TICKET_COLUMNS),
    "review_queue": (f"SELECT {', '.join(REVIEW_COLUMNS)} FROM review_queue ORDER BY created_at", REVIEW_COLUMNS),
    "reservations": (f"SELECT {', '.join(RESERVATION_COLUMNS)} FROM reservations ORDER BY start_time",
                     RESERVATION_COLUMNS),
    "daily_summary": ("""
        SELECT substr(entry_time, 1, 10) AS date,
               COUNT(*) AS entries,
               SUM(status = 'exited') AS exits,
               ROUND(COALESCE(SUM(fee), 0), 2) AS revenue_billed,
               ROUND(COALESCE(SUM(CASE WHEN payment_status = 'paid' THEN fee END), 0), 2) AS revenue_paid,
               SUM(payment_status = 'unpaid' AND status = 'exited') AS unpaid_exits,
               SUM(plate_category = 'ev') AS ev_entries,
               SUM(access_type = 'reservation') AS booked_entries,
               SUM(access_type IN ('pass', 'vip')) AS pass_entries
        FROM tickets GROUP BY date ORDER BY date""", SUMMARY_COLUMNS),
}


def csv_text(conn: sqlite3.Connection, name: str) -> str:
    query, columns = QUERIES[name]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(columns)
    for row in conn.execute(query):
        writer.writerow([row[c] for c in columns])
    return buf.getvalue()


def export_csv(conn: sqlite3.Connection, out_dir: str | Path) -> dict[str, Path]:
    """Write one CSV per report to out_dir."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    paths = {}
    for name in QUERIES:
        path = out / f"{name}.csv"
        path.write_text(csv_text(conn, name), newline="")
        paths[name] = path
    return paths

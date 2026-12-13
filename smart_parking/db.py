"""Storage. SQLite by default (WAL mode lets camera workers write while the dashboard reads);
PostgreSQL when `database` is a postgresql:// URL, for several servers sharing one database."""
from __future__ import annotations

import os
import sqlite3
import uuid
from pathlib import Path
from typing import Optional

from .pg import PgConnection, is_postgres

# tables are created in dependency order (Postgres checks REFERENCES at creation)
SCHEMA = """
CREATE TABLE IF NOT EXISTS reservations (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    code           TEXT NOT NULL UNIQUE,
    plate          TEXT NOT NULL,
    vehicle_type   TEXT,
    start_time     TEXT NOT NULL,
    end_time       TEXT NOT NULL,
    prepaid_amount REAL NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'booked',  -- booked | checked_in | completed | cancelled | expired
    created_at     TEXT NOT NULL,
    contact        TEXT
);
CREATE INDEX IF NOT EXISTS reservations_plate ON reservations(plate, status);

CREATE TABLE IF NOT EXISTS tickets (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    token            TEXT NOT NULL UNIQUE,
    plate            TEXT NOT NULL,
    vehicle_type     TEXT,
    plate_category   TEXT,              -- private | commercial | ev | rental | ...
    entry_time       TEXT NOT NULL,
    entry_confidence REAL,
    entry_image      TEXT,
    exit_time        TEXT,
    exit_plate_read  TEXT,
    exit_confidence  REAL,
    exit_image       TEXT,
    match_type       TEXT,              -- exact | fuzzy | manual
    access_type      TEXT NOT NULL DEFAULT 'visitor',  -- visitor | reservation | pass | vip
    reservation_id   INTEGER REFERENCES reservations(id),
    duration_minutes REAL,
    fee              REAL,
    fee_breakdown    TEXT,              -- JSON
    currency         TEXT,
    status           TEXT NOT NULL DEFAULT 'parked',   -- parked | exited
    payment_status   TEXT NOT NULL DEFAULT 'unpaid',   -- unpaid | paid | free
    paid_at          TEXT,
    payment_ref      TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_ticket_per_plate
    ON tickets(plate) WHERE status = 'parked';
CREATE INDEX IF NOT EXISTS tickets_entry_time ON tickets(entry_time);

CREATE TABLE IF NOT EXISTS vehicle_lists (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    plate      TEXT NOT NULL,
    list_type  TEXT NOT NULL,           -- pass | vip | blacklist
    valid_from TEXT,
    valid_to   TEXT,
    note       TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(plate, list_type)
);

CREATE TABLE IF NOT EXISTS review_queue (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT NOT NULL,
    gate        TEXT NOT NULL,          -- entry | exit
    reason      TEXT NOT NULL,          -- unreadable_plate | low_confidence | fuzzy_match | no_matching_entry | blacklisted
    plate_read  TEXT,
    raw_text    TEXT,
    confidence  REAL,
    candidates  TEXT,                   -- JSON plate -> vote weight
    image_path  TEXT,
    ticket_id   INTEGER REFERENCES tickets(id),
    resolved    INTEGER NOT NULL DEFAULT 0,
    resolution  TEXT,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS accounts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    phone         TEXT,
    balance       REAL NOT NULL DEFAULT 0,
    credit_limit  REAL NOT NULL DEFAULT 0,   -- how far below zero auto-pay may go (post-paid)
    auto_pay      INTEGER NOT NULL DEFAULT 1,
    active        INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS payments (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    kind           TEXT NOT NULL,           -- payment | refund | topup
    ticket_id      INTEGER REFERENCES tickets(id),
    reservation_id INTEGER REFERENCES reservations(id),
    account_id     INTEGER REFERENCES accounts(id),
    provider       TEXT NOT NULL,           -- razorpay | upi | wallet | counter | manual
    provider_ref   TEXT,
    amount         REAL NOT NULL,
    status         TEXT NOT NULL,           -- captured | partial | pending | processed | failed
    created_at     TEXT NOT NULL,
    raw            TEXT,
    UNIQUE(provider, provider_ref)
);

CREATE TABLE IF NOT EXISTS account_vehicles (
    plate       TEXT PRIMARY KEY,
    account_id  INTEGER NOT NULL REFERENCES accounts(id)
);

CREATE TABLE IF NOT EXISTS wallet_transactions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id    INTEGER NOT NULL REFERENCES accounts(id),
    ts            TEXT NOT NULL,
    amount        REAL NOT NULL,             -- + top-up / refund, - parking debit
    kind          TEXT NOT NULL,             -- topup | debit | refund
    ticket_id     INTEGER,
    ref           TEXT,
    balance_after REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS notifications (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT NOT NULL,
    send_after  TEXT NOT NULL,
    channel     TEXT NOT NULL,              -- log | webhook | sms | whatsapp
    recipient   TEXT,
    template    TEXT NOT NULL,
    message     TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'queued',  -- queued | sent | failed | cancelled
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT,
    sent_at     TEXT,
    ref         TEXT                        -- e.g. booking code, to cancel reminders
);
CREATE INDEX IF NOT EXISTS notifications_queue ON notifications(status, send_after);

CREATE TABLE IF NOT EXISTS events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL,
    kind      TEXT NOT NULL,            -- entry | exit | denied | review | payment | reservation | alert
    plate     TEXT,
    message   TEXT NOT NULL,
    ticket_id INTEGER,
    severity  TEXT NOT NULL DEFAULT 'info'   -- info | warning | alert
);

-- gate events already applied, keyed by the id the camera gave them, so an
-- edge device can resend after a network drop without counting a car twice
CREATE TABLE IF NOT EXISTS gate_events (
    event_id    TEXT PRIMARY KEY,
    gate        TEXT NOT NULL,
    camera_id   TEXT,
    event_time  TEXT,
    received_at TEXT NOT NULL,
    delayed_seconds REAL,
    response    TEXT NOT NULL            -- JSON returned the first time
);

CREATE TABLE IF NOT EXISTS report_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    period_key  TEXT NOT NULL UNIQUE,    -- e.g. weekly:2026-12-14, so each report goes out once
    created_at  TEXT NOT NULL,
    status      TEXT NOT NULL,           -- sending | sent | failed
    recipients  TEXT,
    error       TEXT
);

CREATE TABLE IF NOT EXISTS cameras (
    camera_id     TEXT PRIMARY KEY,
    gate          TEXT,
    lane          TEXT,
    last_seen     TEXT NOT NULL,
    started_at    TEXT,
    fps           REAL,
    frames        INTEGER,
    detections    INTEGER,
    plates_read   INTEGER,
    vehicles      INTEGER,
    backlog       INTEGER,               -- events waiting in the device's offline outbox
    version       TEXT,
    address       TEXT,
    status        TEXT NOT NULL DEFAULT 'online',   -- online | degraded | dark
    status_since  TEXT
);
"""


# columns added after the first release; added in place on older databases
MIGRATIONS = {
    "tickets": {"entry_lane": "TEXT", "exit_lane": "TEXT"},
    "events": {"lane": "TEXT"},
    "reservations": {"payment_ref": "TEXT", "refund_status": "TEXT"},
}


def _migrate(conn: sqlite3.Connection, migrations: dict) -> None:
    for table, cols in migrations.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, kind in cols.items():
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")
    conn.commit()


def open_db(path: str | Path, schema: str, migrations: Optional[dict] = None):
    """Open a database for `schema`: a SQLite file / ':memory:', or a postgresql:// URL.

    `path` may be written as env:NAME to read the URL (with its password) from the environment.
    """
    from .config import secret
    path = secret(str(path)) if str(path).startswith("env:") else str(path)
    if is_postgres(path):
        return PgConnection(path, schema, migrations)
    if path == ":memory:" and os.environ.get("SMART_PARKING_TEST_POSTGRES"):
        # test hook: run the whole suite against PostgreSQL, one fresh schema per database
        return PgConnection(os.environ["SMART_PARKING_TEST_POSTGRES"], schema, migrations,
                            namespace=f"t_{uuid.uuid4().hex[:12]}")
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if path != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(schema)
    _migrate(conn, migrations or {})
    return conn


def connect(path: str | Path):
    """Open (and create if needed) the parking database."""
    return open_db(path, SCHEMA, MIGRATIONS)


def table_order(schema: str = SCHEMA) -> list[str]:
    import re
    return re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", schema)


def copy_database(src, dst, schema: str = SCHEMA) -> dict[str, int]:
    """Copy every row (ids included) from one parking database to another, e.g. SQLite to PostgreSQL."""
    counts = {}
    for table in table_order(schema):
        if dst.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]:
            raise ValueError(f"target table '{table}' is not empty")
    for table in table_order(schema):
        rows = src.execute(f"SELECT * FROM {table}").fetchall()
        counts[table] = len(rows)
        if not rows:
            continue
        cols = list(rows[0].keys())
        sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
        for r in rows:
            dst.execute(sql, tuple(r))
        if isinstance(dst, PgConnection) and "id" in cols:  # move the id sequence past the copied rows
            dst.execute(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
                        f"(SELECT MAX(id) FROM {table}))")
    dst.commit()
    return counts

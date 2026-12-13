"""SQLite storage. WAL mode lets the camera workers write while the dashboard reads."""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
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

CREATE TABLE IF NOT EXISTS events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL,
    kind      TEXT NOT NULL,            -- entry | exit | denied | review | payment | reservation | alert
    plate     TEXT,
    message   TEXT NOT NULL,
    ticket_id INTEGER,
    severity  TEXT NOT NULL DEFAULT 'info'   -- info | warning | alert
);
"""


# columns added after the first release; added in place on older databases
MIGRATIONS = {
    "tickets": {"entry_lane": "TEXT", "exit_lane": "TEXT"},
    "events": {"lane": "TEXT"},
}


def _migrate(conn: sqlite3.Connection) -> None:
    for table, cols in MIGRATIONS.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, kind in cols.items():
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")
    conn.commit()


def connect(path: str | Path) -> sqlite3.Connection:
    """Open (and create if needed) the parking database."""
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn

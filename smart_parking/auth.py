"""Operator accounts, roles, sessions, camera API keys and the audit log.

Roles
  viewer     read-only dashboard
  attendant  viewer + gates, payments, review queue, bookings, wallet top-ups
  admin      everything: prices/lists, accounts, refunds, users, API keys, audit log
  camera     API keys for camera workers: gate entry/exit only

Passwords are hashed with scrypt; session tokens and API keys are stored as
SHA-256 hashes, so a leaked database does not leak working credentials.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

ROLES = ("viewer", "attendant", "admin")
RANK = {"viewer": 1, "attendant": 2, "admin": 3}

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL,
    sites         TEXT NOT NULL DEFAULT '*',   -- '*' or comma-separated site ids
    active        INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    last_login    TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS api_keys (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    key_hash   TEXT NOT NULL UNIQUE,
    prefix     TEXT NOT NULL,                -- first characters, to recognise a key in lists
    role       TEXT NOT NULL DEFAULT 'camera',
    sites      TEXT NOT NULL DEFAULT '*',
    active     INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    last_used  TEXT
);
CREATE TABLE IF NOT EXISTS audit_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL,
    actor     TEXT NOT NULL,                 -- username, key:<name>, or anonymous
    role      TEXT,
    site      TEXT,
    action    TEXT NOT NULL,                 -- e.g. "POST /api/reviews/4/resolve"
    status    INTEGER,
    detail    TEXT,
    ip        TEXT
);
CREATE INDEX IF NOT EXISTS audit_ts ON audit_log(ts);
"""


@dataclass
class Principal:
    name: str
    role: str                   # viewer | attendant | admin | camera
    kind: str                   # user | key | anonymous
    sites: str = "*"
    user_id: Optional[int] = None

    def can_access_site(self, site: str) -> bool:
        return self.sites == "*" or site in self.sites.split(",")


ANONYMOUS_ADMIN = Principal("anonymous", "admin", "anonymous")  # used when auth is turned off


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt, digest = stored.split("$")
    except ValueError:
        return False
    return hmac.compare_digest(hash_password(password, bytes.fromhex(salt)).split("$")[2], digest)


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class AuthStore:
    def __init__(self, path: str | Path, session_hours: int = 12):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.session_hours = session_hours
        self.lock = threading.Lock()

    # ------------------------------------------------------------ users
    def create_user(self, username: str, password: str, role: str, sites: str = "*") -> dict:
        if role not in ROLES:
            raise ValueError(f"role must be one of {ROLES}")
        if not re.fullmatch(r"[A-Za-z0-9_.@-]{3,64}", username or ""):
            raise ValueError("username: 3-64 letters, digits, _ . @ -")
        if len(password or "") < 8:
            raise ValueError("password must be at least 8 characters")
        with self.lock, self.conn:
            try:
                cur = self.conn.execute(
                    "INSERT INTO users (username, password_hash, role, sites, created_at) VALUES (?,?,?,?,?)",
                    (username, hash_password(password), role, sites or "*", _now().isoformat()))
            except sqlite3.IntegrityError:
                raise ValueError(f"user '{username}' already exists") from None
        return self.user(cur.lastrowid)

    def user(self, user_id: int) -> dict:
        row = self.conn.execute("SELECT id, username, role, sites, active, created_at, last_login FROM users "
                                "WHERE id=?", (user_id,)).fetchone()
        if not row:
            raise ValueError(f"No user {user_id}")
        return dict(row)

    def users(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT id, username, role, sites, active, created_at, last_login FROM users ORDER BY username")]

    def update_user(self, user_id: int, role: Optional[str] = None, active: Optional[bool] = None,
                    password: Optional[str] = None, sites: Optional[str] = None) -> dict:
        self.user(user_id)
        with self.lock, self.conn:
            if role is not None:
                if role not in ROLES:
                    raise ValueError(f"role must be one of {ROLES}")
                self.conn.execute("UPDATE users SET role=? WHERE id=?", (role, user_id))
            if active is not None:
                self.conn.execute("UPDATE users SET active=? WHERE id=?", (int(active), user_id))
                if not active:
                    self.conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
            if password is not None:
                if len(password) < 8:
                    raise ValueError("password must be at least 8 characters")
                self.conn.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(password), user_id))
                self.conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
            if sites is not None:
                self.conn.execute("UPDATE users SET sites=? WHERE id=?", (sites or "*", user_id))
            admins = self.conn.execute("SELECT COUNT(*) FROM users WHERE role='admin' AND active=1").fetchone()[0]
            if admins == 0:
                raise ValueError("at least one active admin is required")  # rolls back
        return self.user(user_id)

    def has_users(self) -> bool:
        return self.conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None

    # ------------------------------------------------------------ sessions
    def login(self, username: str, password: str) -> tuple[str, Principal]:
        row = self.conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        # verify even for unknown users so response time doesn't reveal which usernames exist
        ok = verify_password(password, row["password_hash"] if row else hash_password("x"))
        if not row or not ok or not row["active"]:
            raise PermissionError("invalid username or password")
        token = secrets.token_urlsafe(32)
        now = _now()
        with self.lock, self.conn:
            self.conn.execute("INSERT INTO sessions VALUES (?,?,?,?)",
                              (_sha(token), row["id"], now.isoformat(),
                               (now + timedelta(hours=self.session_hours)).isoformat()))
            self.conn.execute("UPDATE users SET last_login=? WHERE id=?", (now.isoformat(), row["id"]))
            self.conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now.isoformat(),))
        return token, Principal(row["username"], row["role"], "user", row["sites"], row["id"])

    def logout(self, token: str) -> None:
        with self.lock, self.conn:
            self.conn.execute("DELETE FROM sessions WHERE token_hash=?", (_sha(token),))

    def from_token(self, token: str) -> Optional[Principal]:
        row = self.conn.execute(
            """SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id
               WHERE s.token_hash=? AND s.expires_at > ? AND u.active=1""",
            (_sha(token), _now().isoformat())).fetchone()
        return Principal(row["username"], row["role"], "user", row["sites"], row["id"]) if row else None

    # ------------------------------------------------------------ API keys
    def create_api_key(self, name: str, role: str = "camera", sites: str = "*") -> tuple[str, dict]:
        """Returns the plaintext key once; only its hash is stored."""
        if role not in ("camera",) + ROLES:
            raise ValueError("role must be camera, viewer, attendant or admin")
        key = "spk_" + secrets.token_urlsafe(32)
        with self.lock, self.conn:
            cur = self.conn.execute(
                "INSERT INTO api_keys (name, key_hash, prefix, role, sites, created_at) VALUES (?,?,?,?,?,?)",
                (name, _sha(key), key[:10], role, sites or "*", _now().isoformat()))
        return key, self.api_key(cur.lastrowid)

    def api_key(self, key_id: int) -> dict:
        row = self.conn.execute("SELECT id, name, prefix, role, sites, active, created_at, last_used "
                                "FROM api_keys WHERE id=?", (key_id,)).fetchone()
        if not row:
            raise ValueError(f"No API key {key_id}")
        return dict(row)

    def api_keys(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT id, name, prefix, role, sites, active, created_at, last_used FROM api_keys ORDER BY id")]

    def revoke_api_key(self, key_id: int) -> dict:
        with self.lock, self.conn:
            self.conn.execute("UPDATE api_keys SET active=0 WHERE id=?", (key_id,))
        return self.api_key(key_id)

    def from_api_key(self, key: str) -> Optional[Principal]:
        row = self.conn.execute("SELECT * FROM api_keys WHERE key_hash=? AND active=1", (_sha(key),)).fetchone()
        if not row:
            return None
        with self.lock, self.conn:
            self.conn.execute("UPDATE api_keys SET last_used=? WHERE id=?", (_now().isoformat(), row["id"]))
        return Principal(f"key:{row['name']}", row["role"], "key", row["sites"])

    # ------------------------------------------------------------ audit
    def audit(self, actor: Principal, action: str, status: int, site: str = "", detail: str = "",
              ip: str = "") -> None:
        with self.lock, self.conn:
            self.conn.execute(
                "INSERT INTO audit_log (ts, actor, role, site, action, status, detail, ip) VALUES (?,?,?,?,?,?,?,?)",
                (_now().isoformat(), actor.name, actor.role, site, action, status, detail[:500], ip))

    def audit_log(self, limit: int = 100, actor: Optional[str] = None) -> list[dict]:
        if actor:
            return [dict(r) for r in self.conn.execute(
                "SELECT * FROM audit_log WHERE actor=? ORDER BY id DESC LIMIT ?", (actor, limit))]
        return [dict(r) for r in self.conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))]


# ---------------------------------------------------------------- permissions
PUBLIC = [
    ("GET", r"/"), ("GET", r"/login"), ("GET", r"/t/[^/]+"), ("GET", r"/docs.*"), ("GET", r"/openapi.json"),
    ("GET", r"/api/tickets/[^/]+"), ("GET", r"/api/tickets/[^/]+/(qr|payment-qr)\.svg"),
    ("POST", r"/api/tickets/[^/]+/payment-link"), ("GET", r"/api/config/payment"),
    ("POST", r"/api/payments/webhook/.+"),       # protected by the gateway's signature
    ("POST", r"/api/auth/(login|logout)"), ("GET", r"/api/auth/me"), ("GET", r"/api/sites"),
]
CAMERA = [("POST", r"/api/gate/(entry|exit)")]
ATTENDANT = [
    ("POST", r"/api/gate/(entry|exit)"), ("POST", r"/api/tickets/[^/]+/(manual-exit|pay)"),
    ("POST", r"/api/reviews/\d+/resolve"), ("POST", r"/api/reservations"), ("DELETE", r"/api/reservations/[^/]+"),
    ("POST", r"/api/quote"), ("POST", r"/api/accounts/\d+/topup"),
]


def _match(rules, method: str, path: str) -> bool:
    return any(m == method and re.fullmatch(p, path) for m, p in rules)


def required_role(method: str, path: str) -> Optional[str]:
    """None = public. Otherwise the minimum role; 'camera' marks gate calls cameras may make."""
    if method in ("HEAD", "OPTIONS"):
        return None
    if _match(PUBLIC, method, path):
        return None
    if _match(CAMERA, method, path):
        return "camera"
    if method == "GET" and not path.startswith(("/api/users", "/api/api-keys", "/api/audit")):
        return "viewer"
    if _match(ATTENDANT, method, path):
        return "attendant"
    return "admin"


def allowed(principal: Principal, need: Optional[str]) -> bool:
    if need is None:
        return True
    if principal.role == "camera":
        return need == "camera"
    if need == "camera":
        need = "attendant"
    return RANK.get(principal.role, 0) >= RANK[need]

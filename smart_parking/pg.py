"""PostgreSQL backend for deployments where several servers share one database.

The rest of the code is written against the sqlite3 API (``?`` placeholders,
``cursor.lastrowid``, ``sqlite3.Row``, ``with conn:``). ``PgConnection`` speaks
that same API on top of psycopg 3, so no query needs two versions:

* ``?`` becomes ``%s``, ``INSERT OR IGNORE`` becomes ``ON CONFLICT DO NOTHING``
* inserts into tables with an ``id`` column get ``RETURNING id`` for ``lastrowid``
* NUMERIC results come back as ``float``, rows can be read by name or position
* unique-constraint errors are raised as ``sqlite3.IntegrityError``

Use it by setting ``database: postgresql://user:pass@host/dbname`` (or
``env:DATABASE_URL``) in config.yaml. Needs ``pip install "psycopg[binary]"``.
"""
from __future__ import annotations

import re
import sqlite3
import threading
from functools import lru_cache
from typing import Any, Iterable, Optional

URL_PREFIXES = ("postgresql://", "postgres://")


def is_postgres(path: Any) -> bool:
    return str(path).startswith(URL_PREFIXES)


def schema_for_postgres(schema: str) -> str:
    s = re.sub(r"INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY", schema)
    s = re.sub(r"\bREAL\b", "DOUBLE PRECISION", s)
    return s


def _tables_with_id(schema: str) -> frozenset[str]:
    out = set()
    for m in re.finditer(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\);", schema, re.S):
        if re.search(r"^\s*id\s+INTEGER PRIMARY KEY", m.group(2), re.M):
            out.add(m.group(1))
    return frozenset(out)


@lru_cache(maxsize=1024)
def translate(sql: str, has_params: bool, id_tables: frozenset[str]) -> tuple[str, bool]:
    """sqlite SQL -> (postgres SQL, returns_id)."""
    out, quote = [], None
    for ch in sql:
        if quote:
            if ch == quote:
                quote = None
            out.append("%%" if ch == "%" and has_params else ch)
        elif ch in "'\"":
            quote = ch
            out.append(ch)
        elif ch == "?":
            out.append("%s")
        elif ch == "%" and has_params:
            out.append("%%")
        else:
            out.append(ch)
    q = "".join(out).strip().rstrip(";")
    ignore = re.match(r"INSERT\s+OR\s+IGNORE\s+INTO", q, re.I)
    if ignore:
        q = "INSERT INTO" + q[ignore.end():] + " ON CONFLICT DO NOTHING"
    returns_id = False
    m = re.match(r"INSERT\s+INTO\s+(\w+)", q, re.I)
    if m and m.group(1).lower() in id_tables and not re.search(r"\bRETURNING\b", q, re.I):
        q += " RETURNING id"
        returns_id = True
    return q, returns_id


class Row(tuple):
    """Like sqlite3.Row: index by position or column name, and dict(row) works."""

    def __new__(cls, values: Iterable, names: list[str]):
        row = super().__new__(cls, values)
        row._names = names
        return row

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                key = self._names.index(key)
            except ValueError:
                raise IndexError(f"No item with that key: {key}") from None
        return super().__getitem__(key)

    def keys(self) -> list[str]:
        return list(self._names)


class Cursor:
    def __init__(self, rows: list, rowcount: int, lastrowid: Optional[int]):
        self._rows, self.rowcount, self.lastrowid = rows, rowcount, lastrowid

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def fetchall(self):
        rows, self._rows = self._rows, []
        return rows

    def __iter__(self):
        return iter(self.fetchall())


def _row_factory(cursor):
    names = [c.name for c in cursor.description] if cursor.description else []
    return lambda values: Row(values, names)


class PgConnection:
    """The subset of sqlite3.Connection this project uses, over psycopg 3."""

    def __init__(self, url: str, schema: str, migrations: Optional[dict] = None,
                 namespace: Optional[str] = None):
        try:
            import psycopg
            from psycopg.adapt import Loader
        except ImportError as e:  # pragma: no cover
            raise RuntimeError('PostgreSQL needs psycopg: pip install "psycopg[binary]"') from e

        class FloatLoader(Loader):
            def load(self, data):
                return float(bytes(data).decode())

        self._psycopg = psycopg
        self._conn = psycopg.connect(url, row_factory=_row_factory)
        self._conn.adapters.register_loader("numeric", FloatLoader)
        self._lock = threading.RLock()
        self._dirty = False
        self._id_tables = _tables_with_id(schema)
        if namespace:  # a private Postgres schema, e.g. one per test
            self._conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{namespace}"')
            self._conn.execute(f'SET search_path TO "{namespace}"')
            self._conn.commit()
        with self._lock:
            # several servers may start at once: one creates the schema, the others wait
            self._conn.execute("SELECT pg_advisory_xact_lock(727274)")
            self._conn.execute(schema_for_postgres(schema))
            for table, cols in (migrations or {}).items():
                for col, kind in cols.items():
                    kind = "DOUBLE PRECISION" if kind == "REAL" else kind
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {kind}")
            self._conn.commit()

    # -- sqlite3.Connection API ------------------------------------------------
    def execute(self, sql: str, params: Iterable = ()) -> Cursor:
        params = tuple(params) if params else None
        q, returns_id = translate(sql, params is not None, self._id_tables)
        with self._lock:
            try:
                cur = self._conn.execute(q, params)
            except self._psycopg.Error as e:
                self._conn.rollback()
                self._dirty = False
                if isinstance(e, self._psycopg.IntegrityError):
                    raise sqlite3.IntegrityError(str(e).splitlines()[0]) from e
                raise
            rows = cur.fetchall() if cur.description else []
            lastrowid = rows[0][0] if returns_id and rows else None
            if returns_id:
                rows = []
            if cur.description and not re.match(r"\s*(INSERT|UPDATE|DELETE)", q, re.I):
                if not self._dirty:
                    self._conn.commit()  # end read-only transactions so they never sit idle
            else:
                self._dirty = True
            return Cursor(rows, cur.rowcount, lastrowid)

    def executescript(self, script: str) -> None:
        with self._lock:
            self._conn.execute(schema_for_postgres(script))
            self._conn.commit()

    def commit(self) -> None:
        with self._lock:
            self._conn.commit()
            self._dirty = False

    def rollback(self) -> None:
        with self._lock:
            self._conn.rollback()
            self._dirty = False

    def close(self) -> None:
        self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False

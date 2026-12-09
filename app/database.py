"""SQLite connection management and the transaction primitive.

Concurrency model
-----------------
SQLite has a single writer. Every mutating operation runs inside ``write_tx()``,
which issues ``BEGIN IMMEDIATE`` so the write lock is taken *before* any read.
The read-check-write sequence therefore cannot interleave with another writer.
Readers use WAL snapshots and never block writers.
"""
import os
import random
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from . import models

BUSY_TIMEOUT_MS = 5000
BEGIN_RETRIES = 2  # extra attempts to take the write lock after busy_timeout expires


class LockTimeout(Exception):
    """The write lock could not be acquired within the busy timeout."""


def get_db_path() -> str:
    return os.environ.get("DB_PATH", "stocksense.db")


def utcnow(offset_seconds: int = 0) -> str:
    """UTC timestamp as fixed-width ISO-8601, so string comparison orders correctly."""
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)).isoformat(timespec="milliseconds")


def connect(path: str | None = None) -> sqlite3.Connection:
    """Open a connection with the mandatory PRAGMAs applied.

    ``isolation_level=None`` disables the driver's implicit transactions so we
    control BEGIN/COMMIT explicitly.
    """
    conn = sqlite3.connect(
        path or get_db_path(),
        timeout=BUSY_TIMEOUT_MS / 1000,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


@contextmanager
def write_tx():
    """Atomic write transaction holding the database write lock.

    Commits on success, rolls back on any exception. Retrying applies only to
    acquiring the lock; the body is never re-run.
    """
    conn = connect()
    try:
        attempt = 0
        while True:
            try:
                conn.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                    raise
                if attempt >= BEGIN_RETRIES:
                    raise LockTimeout("database is busy, retry shortly") from exc
                attempt += 1
                time.sleep(random.uniform(0.01, 0.05) * attempt)
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


@contextmanager
def read_conn():
    """Read-only snapshot (WAL): consistent view across several SELECTs."""
    conn = connect()
    try:
        conn.execute("BEGIN")
        yield conn
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()


def init_db() -> None:
    conn = connect()
    try:
        conn.executescript(models.SCHEMA)
        for table, column, ddl in models.MIGRATIONS:
            cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
        conn.executescript(models.POST_MIGRATION_SCHEMA)
    finally:
        conn.close()


def seed_db() -> bool:
    """Populate sample data when the database is empty. Returns True if seeded."""
    from . import services  # local import: services depends on this module

    with write_tx() as conn:
        if conn.execute("SELECT 1 FROM products LIMIT 1").fetchone():
            return False
        now = utcnow()
        wh_ids = {}
        for code, name, location in models.SEED_WAREHOUSES:
            cur = conn.execute(
                "INSERT INTO warehouses(code, name, location, created_at) VALUES (?,?,?,?)",
                (code, name, location, now),
            )
            wh_ids[code] = cur.lastrowid
        for sku, name, desc, unit, levels in models.SEED_PRODUCTS:
            cur = conn.execute(
                "INSERT INTO products(sku, name, description, unit, created_at) VALUES (?,?,?,?,?)",
                (sku, name, desc, unit, now),
            )
            pid = cur.lastrowid
            for code, qty, threshold in levels:
                wid = wh_ids[code]
                services._set_threshold(conn, pid, wid, threshold)
                if qty > 0:
                    services._apply_delta(
                        conn, pid, wid, "INBOUND", qty, 0, "Initial stock (seed)", None, None
                    )
        return True

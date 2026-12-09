"""Schema DDL, enums and seed fixtures."""
from enum import Enum


class MovementType(str, Enum):
    INBOUND = "INBOUND"
    OUTBOUND = "OUTBOUND"
    ADJUSTMENT = "ADJUSTMENT"
    RESERVE = "RESERVE"
    RELEASE = "RELEASE"
    FULFIL = "FULFIL"
    TRANSFER_OUT = "TRANSFER_OUT"
    TRANSFER_IN = "TRANSFER_IN"


class OrderStatus(str, Enum):
    RESERVED = "RESERVED"
    CONFIRMED = "CONFIRMED"
    CANCELLED = "CANCELLED"


MOVEMENT_TYPES = ", ".join(f"'{t.value}'" for t in MovementType)
ORDER_STATUSES = ", ".join(f"'{s.value}'" for s in OrderStatus)

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS products (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    sku         TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    description TEXT,
    unit        TEXT NOT NULL DEFAULT 'unit',
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS warehouses (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    code       TEXT NOT NULL UNIQUE,
    name       TEXT NOT NULL,
    location   TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stock_levels (
    product_id        INTEGER NOT NULL REFERENCES products(id),
    warehouse_id      INTEGER NOT NULL REFERENCES warehouses(id),
    available_qty     INTEGER NOT NULL DEFAULT 0 CHECK (available_qty >= 0),
    reserved_qty      INTEGER NOT NULL DEFAULT 0 CHECK (reserved_qty >= 0),
    reorder_threshold INTEGER NOT NULL DEFAULT 0 CHECK (reorder_threshold >= 0),
    updated_at        TEXT NOT NULL,
    version           INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (product_id, warehouse_id)
);
CREATE INDEX IF NOT EXISTS idx_stock_alert ON stock_levels(available_qty, reorder_threshold);

CREATE TABLE IF NOT EXISTS stock_movements (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id      INTEGER NOT NULL REFERENCES products(id),
    warehouse_id    INTEGER NOT NULL REFERENCES warehouses(id),
    type            TEXT NOT NULL CHECK (type IN ({MOVEMENT_TYPES})),
    available_delta INTEGER NOT NULL,
    reserved_delta  INTEGER NOT NULL,
    available_after INTEGER NOT NULL,
    reserved_after  INTEGER NOT NULL,
    reason          TEXT,
    ref_type        TEXT,
    ref_id          INTEGER,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mov_level ON stock_movements(product_id, warehouse_id, created_at);
CREATE INDEX IF NOT EXISTS idx_mov_ref ON stock_movements(ref_type, ref_id);

CREATE TRIGGER IF NOT EXISTS trg_movements_no_update
BEFORE UPDATE ON stock_movements
BEGIN SELECT RAISE(ABORT, 'stock_movements is immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_movements_no_delete
BEFORE DELETE ON stock_movements
BEGIN SELECT RAISE(ABORT, 'stock_movements is immutable'); END;

CREATE TABLE IF NOT EXISTS orders (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    status       TEXT NOT NULL CHECK (status IN ({ORDER_STATUSES})),
    customer_ref TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    expires_at   TEXT
);

CREATE TABLE IF NOT EXISTS order_lines (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id   INTEGER NOT NULL REFERENCES orders(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    qty        INTEGER NOT NULL CHECK (qty > 0),
    UNIQUE (order_id, product_id)
);

CREATE TABLE IF NOT EXISTS reservations (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    order_line_id INTEGER NOT NULL REFERENCES order_lines(id),
    warehouse_id  INTEGER NOT NULL REFERENCES warehouses(id),
    qty           INTEGER NOT NULL CHECK (qty > 0)
);

CREATE TABLE IF NOT EXISTS transfers (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id        INTEGER NOT NULL REFERENCES products(id),
    from_warehouse_id INTEGER NOT NULL REFERENCES warehouses(id),
    to_warehouse_id   INTEGER NOT NULL REFERENCES warehouses(id),
    qty               INTEGER NOT NULL CHECK (qty > 0),
    note              TEXT,
    created_at        TEXT NOT NULL,
    CHECK (from_warehouse_id <> to_warehouse_id)
);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    key           TEXT PRIMARY KEY,
    request_hash  TEXT NOT NULL,
    status_code   INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    order_id      INTEGER REFERENCES orders(id),
    created_at    TEXT NOT NULL
);
"""

# Columns added after v1. init_db() adds them to databases created earlier.
MIGRATIONS = [
    ("stock_levels", "version", "INTEGER NOT NULL DEFAULT 0"),
    ("orders", "expires_at", "TEXT"),
]

POST_MIGRATION_SCHEMA = """
CREATE INDEX IF NOT EXISTS idx_orders_expiry ON orders(status, expires_at);
"""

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

# ---------------------------------------------------------------- seed data
SEED_WAREHOUSES = [
    ("MUM", "Mumbai Central Hub", "Mumbai, Maharashtra"),
    ("DEL", "Delhi North Depot", "Delhi, NCR"),
    ("BLR", "Bengaluru Tech Park DC", "Bengaluru, Karnataka"),
]

# (sku, name, description, unit, [(warehouse_code, qty, reorder_threshold)])
SEED_PRODUCTS = [
    ("LAP-PRO-14", "ProBook 14 Laptop", "14-inch professional laptop", "unit",
     [("MUM", 25, 10), ("DEL", 18, 8), ("BLR", 12, 8)]),
    ("LAP-AIR-13", "AirBook 13 Ultrabook", "Lightweight 13-inch ultrabook", "unit",
     [("MUM", 15, 5), ("DEL", 9, 5), ("BLR", 20, 5)]),
    ("PHN-NOVA-X1", "Nova X1 Smartphone", "Flagship smartphone 256GB", "unit",
     [("MUM", 120, 30), ("DEL", 80, 30), ("BLR", 60, 30)]),
    ("PHN-NOVA-LT", "Nova Lite Smartphone", "Budget smartphone 128GB (out of stock in BLR)", "unit",
     [("MUM", 200, 50), ("DEL", 150, 50), ("BLR", 0, 40)]),
    ("MON-27-4K", "27in 4K Monitor", "27-inch IPS 4K display (low in DEL)", "unit",
     [("MUM", 14, 8), ("DEL", 6, 8), ("BLR", 10, 8)]),
    ("KEY-MECH-01", "Mechanical Keyboard", "Hot-swappable mechanical keyboard", "unit",
     [("MUM", 60, 20), ("DEL", 45, 20), ("BLR", 50, 20)]),
    ("MOU-WL-02", "Wireless Mouse", "Ergonomic wireless mouse (stock split across hubs)", "unit",
     [("MUM", 40, 15), ("DEL", 30, 15), ("BLR", 25, 15)]),
    ("CAB-USBC-1M", "USB-C Cable 1m", "Braided USB-C cable", "unit",
     [("MUM", 500, 100), ("DEL", 400, 100), ("BLR", 350, 100)]),
    ("HDS-GAME-03", "Gaming Headset", "7.1 surround gaming headset (out of stock in BLR)", "unit",
     [("MUM", 22, 10), ("DEL", 18, 10), ("BLR", 0, 10)]),
    ("WEB-HD-04", "HD Webcam", "1080p webcam (low in MUM and BLR)", "unit",
     [("MUM", 3, 10), ("DEL", 11, 10), ("BLR", 9, 10)]),
    ("SSD-NVME-1TB", "1TB NVMe SSD", "PCIe 4.0 NVMe SSD (low in DEL)", "unit",
     [("MUM", 80, 15), ("DEL", 5, 15), ("BLR", 40, 15)]),
    ("RTR-WIFI6-AX", "WiFi 6 Router", "AX3000 dual-band router (exactly at threshold in BLR)", "unit",
     [("MUM", 30, 10), ("DEL", 25, 10), ("BLR", 10, 10)]),
]

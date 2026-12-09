"""Sample data so judges can test immediately.

Runs automatically on application startup (see ``main.py``) when the database has no products.
Can also be run by hand::

    python -m app.seed            # seed if empty
    python -m app.seed --reset    # delete the database file(s), recreate, reseed

Stock is written through the normal ledger path (INBOUND movements), so ``GET /stock/reconcile``
is consistent from the very first request. Ids are deterministic on an empty database:
warehouses 1-3 (MUM, DEL, BLR) and products 1-12, which the OpenAPI examples rely on.
"""
import argparse
import os

from . import database, services
from .database import utcnow, write_tx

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


def seed_db() -> bool:
    """Populate sample warehouses, products and stock. Returns True if data was inserted.

    Idempotent: does nothing when any product already exists. The whole seed is one transaction.
    """
    with write_tx() as conn:
        if conn.execute("SELECT 1 FROM products LIMIT 1").fetchone():
            return False
        now = utcnow()
        wh_ids = {}
        for code, name, location in SEED_WAREHOUSES:
            cur = conn.execute(
                "INSERT INTO warehouses(code, name, location, created_at) VALUES (?,?,?,?)",
                (code, name, location, now),
            )
            wh_ids[code] = cur.lastrowid
        for sku, name, desc, unit, levels in SEED_PRODUCTS:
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


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="Seed the STOCKSENSE database with sample data.")
    parser.add_argument("--reset", action="store_true", help="delete the database file(s) first")
    args = parser.parse_args(argv)
    path = database.get_db_path()
    if args.reset:
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(path + suffix):
                os.remove(path + suffix)
    database.init_db()
    if seed_db():
        print(f"Seeded {path}: {services.list_warehouses()['total']} warehouses, "
              f"{services.list_products()['total']} products, {services.list_stock()['total']} stock levels")
    else:
        print(f"{path} already contains data, nothing seeded (use --reset to start over)")


if __name__ == "__main__":
    main()

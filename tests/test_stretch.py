"""Stretch features: reservation expiry, optimistic versioning, CSV bulk inbound."""
import sqlite3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import database, services
from app.services import DomainError, InvalidState, ValidationFailure, VersionConflict
from conftest import stock


# ------------------------------------------------------------ reservation expiry
def _expire_now(order_id):
    conn = database.connect()
    conn.execute("UPDATE orders SET expires_at=? WHERE id=?", (database.utcnow(-1), order_id))
    conn.close()


def test_expired_reservation_is_released_by_sweep(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 10)
    o, _ = services.reserve_order([{"product_id": p, "qty": 4}], ttl_seconds=60)
    assert o["expires_at"] is not None and stock(p, w) == (6, 4)
    assert services.release_expired_orders()["count"] == 0          # not yet expired
    _expire_now(o["id"])
    assert services.release_expired_orders() == {"count": 1, "released_order_ids": [o["id"]]}
    assert services.get_order(o["id"])["status"] == "CANCELLED"
    assert stock(p, w) == (10, 0)
    assert services.release_expired_orders()["count"] == 0          # sweep is idempotent


def test_no_ttl_never_expires_and_confirmed_not_swept(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 10)
    forever, _ = services.reserve_order([{"product_id": p, "qty": 1}])
    ttl, _ = services.reserve_order([{"product_id": p, "qty": 1}], ttl_seconds=60)
    services.confirm_order(ttl["id"])
    _expire_now(ttl["id"])
    assert services.release_expired_orders()["count"] == 0
    assert services.get_order(forever["id"])["status"] == "RESERVED"
    assert services.get_order(ttl["id"])["status"] == "CONFIRMED"


def test_cannot_confirm_an_expired_reservation(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 10)
    o, _ = services.reserve_order([{"product_id": p, "qty": 3}], ttl_seconds=60)
    _expire_now(o["id"])
    with pytest.raises(InvalidState, match="expired"):
        services.confirm_order(o["id"])
    services.release_expired_orders()
    assert stock(p, w) == (10, 0)


def test_ttl_validation_and_idempotency_hash(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 10)
    for bad in (0, -5, 10**9, 1.5, True):
        with pytest.raises(ValidationFailure):
            services.reserve_order([{"product_id": p, "qty": 1}], ttl_seconds=bad)
    services.reserve_order([{"product_id": p, "qty": 1}], idempotency_key="k", ttl_seconds=60)
    with pytest.raises(DomainError) as ei:
        services.reserve_order([{"product_id": p, "qty": 1}], idempotency_key="k", ttl_seconds=120)
    assert ei.value.code == "IDEMPOTENCY_KEY_REUSED"


def test_sweep_racing_with_cancel_releases_exactly_once(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 10)
    o, _ = services.reserve_order([{"product_id": p, "qty": 5}], ttl_seconds=60)
    _expire_now(o["id"])

    def sweep(_):
        return services.release_expired_orders()["count"]

    def cancel(_):
        try:
            return services.cancel_order(o["id"])["status"]
        except InvalidState:                                          # lost the race to the sweeper/another cancel
            return "lost"

    with ThreadPoolExecutor(8) as pool:
        futs = [pool.submit(sweep, i) for i in range(4)] + [pool.submit(cancel, i) for i in range(4)]
        outcomes = [f.result() for f in futs]
    assert outcomes[4:].count("CANCELLED") + sum(outcomes[:4]) == 1   # exactly one release happened
    assert stock(p, w) == (10, 0)                                    # released once, not eight times


# -------------------------------------------------------- optimistic versioning
def test_version_increments_and_if_match_semantics(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 10)
    v0 = services.list_stock(product_id=p)["items"][0]["version"]
    r = services.set_threshold(p, w, 5, expected_version=v0)
    assert r["version"] == v0 + 1 and r["reorder_threshold"] == 5
    with pytest.raises(VersionConflict) as ei:                       # stale writer loses
        services.set_threshold(p, w, 9, expected_version=v0)
    assert ei.value.details == {"expected_version": v0, "current_version": v0 + 1}
    services.record_movement("OUTBOUND", p, w, 1)                    # any quantity change bumps version
    assert services.list_stock(product_id=p)["items"][0]["version"] == v0 + 2
    assert services.set_threshold(p, w, 7)["reorder_threshold"] == 7  # unconditional still works
    with pytest.raises(ValidationFailure):
        services.set_threshold(p, w, 7, expected_version=-1)


def test_concurrent_conditional_updates_only_one_wins(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 10)
    v = services.list_stock(product_id=p)["items"][0]["version"]

    def attempt(i):
        try:
            services.set_threshold(p, w, i + 1, expected_version=v)
            return "ok"
        except VersionConflict:
            return "conflict"

    with ThreadPoolExecutor(16) as pool:
        results = list(pool.map(attempt, range(16)))
    assert Counter(results) == {"ok": 1, "conflict": 15}


def test_old_database_is_migrated(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE stock_levels(product_id INTEGER, warehouse_id INTEGER, available_qty INTEGER,"
        " reserved_qty INTEGER, reorder_threshold INTEGER, updated_at TEXT);"
        "CREATE TABLE orders(id INTEGER PRIMARY KEY, status TEXT, customer_ref TEXT, created_at TEXT,"
        " updated_at TEXT);")
    conn.close()
    monkeypatch.setenv("DB_PATH", str(path))
    database.init_db()
    conn = database.connect()
    assert "version" in {r["name"] for r in conn.execute("PRAGMA table_info(stock_levels)")}
    assert "expires_at" in {r["name"] for r in conn.execute("PRAGMA table_info(orders)")}
    conn.close()
    database.init_db()                                                # re-running is harmless


# ------------------------------------------------------------- CSV bulk inbound
def test_bulk_inbound_success(world):
    csv_text = "SKU, Warehouse_Code ,quantity,reason\nSKU-1,W1,10,PO-1\nSKU-2,W2,5,\nSKU-1,W1,3,PO-2\n"
    assert services.bulk_inbound(csv_text) == {"rows_applied": 3, "units_added": 18}
    assert stock(world["p1"], world["w1"]) == (13, 0)
    assert stock(world["p2"], world["w2"]) == (5, 0)
    reasons = {m["reason"] for m in services.list_movements(product_id=world["p2"])["items"]}
    assert reasons == {"Bulk CSV inbound"}


def test_bulk_inbound_is_all_or_nothing_and_reports_every_bad_line(world):
    csv_text = ("sku,warehouse_code,quantity\n"
                "SKU-1,W1,10\n"        # valid
                "NOPE,W1,5\n"          # unknown sku
                "SKU-1,ZZ,5\n"         # unknown warehouse
                "SKU-1,W1,abc\n"       # not an int
                "SKU-1,W1,0\n")        # out of range
    with pytest.raises(ValidationFailure) as ei:
        services.bulk_inbound(csv_text)
    assert ei.value.details["error_count"] == 4
    assert [e["line"] for e in ei.value.details["errors"]] == [3, 4, 5, 6]
    assert stock(world["p1"], world["w1"]) == (0, 0)                  # the valid row was NOT applied
    assert services.list_movements()["total"] == 0


@pytest.mark.parametrize("bad", ["", "sku,warehouse_code,quantity\n", "sku,qty\nA,1\n", "a,b\n1,2\n"])
def test_bulk_inbound_rejects_malformed_files(world, bad):
    with pytest.raises(ValidationFailure):
        services.bulk_inbound(bad)

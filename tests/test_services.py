import sqlite3

import pytest

from app import database, services
from app.services import (Conflict, IdempotencyMismatch, InsufficientStock, InvalidState,
                          NotFound, ValidationFailure)
from conftest import stock


# ------------------------------------------------------------------ setup
def test_wal_and_pragmas(db):
    conn = database.connect()
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    conn.close()


def test_duplicate_sku_and_code(db):
    services.create_product("A", "a")
    with pytest.raises(Conflict):
        services.create_product("A", "again")
    services.create_warehouse("X", "x")
    with pytest.raises(Conflict):
        services.create_warehouse("X", "again")


def test_check_constraint_blocks_negative_stock(world):
    conn = database.connect()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO stock_levels(product_id, warehouse_id, available_qty, updated_at)"
                     " VALUES (?,?,-1,'x')", (world["p1"], world["w1"]))
    conn.close()


# -------------------------------------------------------------- movements
def test_inbound_outbound_adjustment(world):
    p, w = world["p1"], world["w1"]
    m = services.record_movement("INBOUND", p, w, 50, "PO-1")
    assert (m["available_delta"], m["available_after"]) == (50, 50)
    m = services.record_movement("OUTBOUND", p, w, 20)
    assert m["available_after"] == 30
    m = services.record_movement("ADJUSTMENT", p, w, -5, "cycle count")
    assert m["available_after"] == 25
    assert services.list_movements(product_id=p)["total"] == 3
    assert stock(p, w) == (25, 0)


def test_outbound_beyond_stock_rejected_without_side_effects(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 5)
    with pytest.raises(InsufficientStock):
        services.record_movement("OUTBOUND", p, w, 6)
    assert stock(p, w) == (5, 0)
    assert services.list_movements(product_id=p)["total"] == 1


def test_adjustment_validation(world):
    p, w = world["p1"], world["w1"]
    with pytest.raises(ValidationFailure):
        services.record_movement("ADJUSTMENT", p, w, 5)  # no reason
    with pytest.raises(ValidationFailure):
        services.record_movement("ADJUSTMENT", p, w, 0, "x")
    with pytest.raises(InsufficientStock):
        services.record_movement("ADJUSTMENT", p, w, -1, "no stock at all")
    for bad in (0, -3, 1.5, True, None):
        with pytest.raises(ValidationFailure):
            services.record_movement("INBOUND", p, w, bad)
    with pytest.raises(NotFound):
        services.record_movement("INBOUND", 999, w, 1)
    with pytest.raises(NotFound):
        services.record_movement("INBOUND", p, 999, 1)


def test_movements_are_immutable(world):
    services.record_movement("INBOUND", world["p1"], world["w1"], 5)
    conn = database.connect()
    with pytest.raises(sqlite3.DatabaseError, match="immutable"):
        conn.execute("UPDATE stock_movements SET available_delta=99")
    with pytest.raises(sqlite3.DatabaseError, match="immutable"):
        conn.execute("DELETE FROM stock_movements")
    conn.close()


# -------------------------------------------------------------- allocation
def test_allocate_strategies():
    a = services.allocate
    assert a([(1, 10), (2, 50)], 5, preferred=2) == [(2, 5)]          # preferred
    assert a([(1, 10), (2, 50), (3, 7)], 6) == [(3, 6)]               # best fit
    assert a([(1, 10), (2, 10)], 10) == [(1, 10)]                     # tie -> lowest id
    assert a([(1, 10), (2, 30), (3, 20)], 45) == [(2, 30), (3, 15)]   # largest first split
    assert a([(1, 10), (2, 10)], 21) is None                          # short
    assert a([(1, 3)], 5, preferred=1) is None
    assert a([(1, 3), (2, 10)], 5, preferred=1) == [(2, 5)]           # preferred too small -> best fit


# ------------------------------------------------------------------ orders
def test_reserve_cancel_roundtrip(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 10)
    order, replay = services.reserve_order([{"product_id": p, "qty": 4}])
    assert not replay and order["status"] == "RESERVED"
    assert order["lines"][0]["allocations"] == [{"warehouse_id": w, "qty": 4}]
    assert stock(p, w) == (6, 4)
    out = services.cancel_order(order["id"])
    assert out["status"] == "CANCELLED"
    assert stock(p, w) == (10, 0)


def test_confirm_consumes_stock(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 10)
    order, _ = services.reserve_order([{"product_id": p, "qty": 4}])
    services.confirm_order(order["id"])
    assert stock(p, w) == (6, 0)
    types = [m["type"] for m in services.list_movements(product_id=p)["items"]]
    assert "FULFIL" in types


def test_state_machine(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 10)
    o, _ = services.reserve_order([{"product_id": p, "qty": 2}])
    services.confirm_order(o["id"])
    with pytest.raises(InvalidState):                                 # repeat confirm is a 409
        services.confirm_order(o["id"])
    with pytest.raises(InvalidState):
        services.cancel_order(o["id"])
    o2, _ = services.reserve_order([{"product_id": p, "qty": 2}])
    services.cancel_order(o2["id"])
    with pytest.raises(InvalidState):                                 # repeat cancel is a 409
        services.cancel_order(o2["id"])
    assert stock(p, w) == (8, 0)                                      # repeat did not double-release
    with pytest.raises(InvalidState):
        services.confirm_order(o2["id"])
    with pytest.raises(NotFound):
        services.cancel_order(12345)


def test_all_or_nothing(world):
    p1, p2, w = world["p1"], world["p2"], world["w1"]
    services.record_movement("INBOUND", p1, w, 10)
    services.record_movement("INBOUND", p2, w, 2)
    with pytest.raises(InsufficientStock) as ei:
        services.reserve_order([{"product_id": p1, "qty": 5}, {"product_id": p2, "qty": 3}])
    assert ei.value.details["shortfalls"] == [{"product_id": p2, "requested": 3, "available": 2}]
    assert stock(p1, w) == (10, 0) and stock(p2, w) == (2, 0)
    assert services.list_orders()["total"] == 0


def test_shortfall_report_lists_every_short_line(world):
    p1, p2 = world["p1"], world["p2"]
    with pytest.raises(InsufficientStock) as ei:
        services.reserve_order([{"product_id": p1, "qty": 1}, {"product_id": p2, "qty": 1}])
    assert len(ei.value.details["shortfalls"]) == 2


def test_split_across_warehouses_and_release_restores(world):
    p = world["p1"]
    services.record_movement("INBOUND", p, world["w1"], 10)
    services.record_movement("INBOUND", p, world["w2"], 30)
    services.record_movement("INBOUND", p, world["w3"], 20)
    o, _ = services.reserve_order([{"product_id": p, "qty": 45}])
    allocs = {a["warehouse_id"]: a["qty"] for a in o["lines"][0]["allocations"]}
    assert allocs == {world["w2"]: 30, world["w3"]: 15}
    services.cancel_order(o["id"])
    assert stock(p, world["w1"]) == (10, 0)
    assert stock(p, world["w2"]) == (30, 0)
    assert stock(p, world["w3"]) == (20, 0)


def test_duplicate_lines_merge_and_cannot_double_count(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 5)
    with pytest.raises(InsufficientStock):
        services.reserve_order([{"product_id": p, "qty": 3}, {"product_id": p, "qty": 3}])
    o, _ = services.reserve_order([{"product_id": p, "qty": 2}, {"product_id": p, "qty": 3}])
    assert o["lines"] == [{"product_id": p, "qty": 5, "allocations": [{"warehouse_id": w, "qty": 5}]}]


def test_preferred_warehouse(world):
    p = world["p1"]
    services.record_movement("INBOUND", p, world["w1"], 5)
    services.record_movement("INBOUND", p, world["w2"], 50)
    o, _ = services.reserve_order([{"product_id": p, "qty": 3}], preferred_warehouse_id=world["w2"])
    assert o["lines"][0]["allocations"] == [{"warehouse_id": world["w2"], "qty": 3}]
    with pytest.raises(NotFound):
        services.reserve_order([{"product_id": p, "qty": 1}], preferred_warehouse_id=999)


def test_order_validation(world):
    p = world["p1"]
    for bad in ([], None, [{"product_id": p, "qty": 0}], [{"product_id": p, "qty": -1}],
                [{"product_id": p}], [{"qty": 1}], [{"product_id": p, "qty": 2_000_000}],
                [{"product_id": i, "qty": 1} for i in range(101)]):
        with pytest.raises(ValidationFailure):
            services.reserve_order(bad)
    with pytest.raises(NotFound):
        services.reserve_order([{"product_id": 999, "qty": 1}])


# ------------------------------------------------------------- idempotency
def test_idempotent_replay(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 10)
    lines = [{"product_id": p, "qty": 4}]
    o1, r1 = services.reserve_order(lines, idempotency_key="k1")
    o2, r2 = services.reserve_order(lines, idempotency_key="k1")
    assert (r1, r2) == (False, True)
    assert o1["id"] == o2["id"]
    assert services.list_orders()["total"] == 1
    assert stock(p, w) == (6, 4)


def test_idempotency_key_reuse_with_different_payload(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 10)
    services.reserve_order([{"product_id": p, "qty": 1}], idempotency_key="k")
    with pytest.raises(IdempotencyMismatch):
        services.reserve_order([{"product_id": p, "qty": 2}], idempotency_key="k")


def test_idempotent_failure_is_replayed_even_after_restock(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 1)
    lines = [{"product_id": p, "qty": 5}]
    with pytest.raises(InsufficientStock):
        services.reserve_order(lines, idempotency_key="fail")
    services.record_movement("INBOUND", p, w, 100)
    with pytest.raises(InsufficientStock) as ei:
        services.reserve_order(lines, idempotency_key="fail")
    assert ei.value.headers.get("Idempotent-Replay") == "true"
    # a fresh key succeeds
    o, _ = services.reserve_order(lines, idempotency_key="fresh")
    assert o["status"] == "RESERVED"


def test_line_order_does_not_change_request_hash(world):
    p1, p2, w = world["p1"], world["p2"], world["w1"]
    services.record_movement("INBOUND", p1, w, 5)
    services.record_movement("INBOUND", p2, w, 5)
    a = [{"product_id": p1, "qty": 1}, {"product_id": p2, "qty": 1}]
    o1, _ = services.reserve_order(a, idempotency_key="k")
    o2, replay = services.reserve_order(list(reversed(a)), idempotency_key="k")
    assert replay and o1["id"] == o2["id"]


# --------------------------------------------------------------- transfers
def test_transfer_moves_stock_with_linked_movements(world):
    p, a, b = world["p1"], world["w1"], world["w2"]
    services.record_movement("INBOUND", p, a, 10)
    t = services.transfer_stock(p, a, b, 4, "rebalance")
    assert stock(p, a) == (6, 0) and stock(p, b) == (4, 0)
    moves = services.list_movements(ref_type="TRANSFER", ref_id=t["id"])["items"]
    assert sorted(m["type"] for m in moves) == ["TRANSFER_IN", "TRANSFER_OUT"]
    assert services.get_transfer(t["id"])["qty"] == 4


def test_transfer_validation_and_atomicity(world):
    p, a, b = world["p1"], world["w1"], world["w2"]
    services.record_movement("INBOUND", p, a, 10)
    with pytest.raises(services.BadRequest):
        services.transfer_stock(p, a, a, 1)
    with pytest.raises(InsufficientStock):
        services.transfer_stock(p, a, b, 11)
    with pytest.raises(InsufficientStock):
        services.transfer_stock(p, b, a, 1)  # source has no row
    with pytest.raises(NotFound):
        services.transfer_stock(p, a, 999, 1)
    assert stock(p, a) == (10, 0) and stock(p, b) == (0, 0)
    assert services.list_transfers()["total"] == 0


def test_reserved_stock_cannot_be_transferred(world):
    p, a, b = world["p1"], world["w1"], world["w2"]
    services.record_movement("INBOUND", p, a, 10)
    services.reserve_order([{"product_id": p, "qty": 8}])
    with pytest.raises(InsufficientStock):
        services.transfer_stock(p, a, b, 5)
    services.transfer_stock(p, a, b, 2)
    assert stock(p, a) == (0, 8)


# ------------------------------------------------------------ alerts / stock
def test_low_stock_alerts(world):
    p1, p2, w1, w2 = world["p1"], world["p2"], world["w1"], world["w2"]
    services.record_movement("INBOUND", p1, w1, 3)
    services.set_threshold(p1, w1, 10)
    services.record_movement("INBOUND", p2, w1, 50)
    services.set_threshold(p2, w1, 10)
    alerts = services.low_stock_alerts()
    assert [(a["product_id"], a["warehouse_id"], a["deficit"], a["severity"]) for a in alerts["items"]] \
        == [(p1, w1, 7, "LOW")]
    assert services.list_stock(product_id=p1)["items"][0]["low_stock"] is True
    assert services.list_stock(product_id=p2)["items"][0]["low_stock"] is False
    # reserving reduces available and can trigger the alert
    services.set_threshold(p2, w1, 45)
    services.reserve_order([{"product_id": p2, "qty": 10}])
    assert {a["product_id"] for a in services.low_stock_alerts()["items"]} == {p1, p2}
    # restocking clears it
    services.record_movement("INBOUND", p1, w1, 20)
    assert {a["product_id"] for a in services.low_stock_alerts()["items"]} == {p2}
    assert services.low_stock_alerts(warehouse_id=w2)["count"] == 0


def test_low_stock_aggregate_and_out_of_stock(world):
    p, w1, w2 = world["p1"], world["w1"], world["w2"]
    services.set_threshold(p, w1, 5)
    services.set_threshold(p, w2, 5)
    services.record_movement("INBOUND", p, w1, 8)
    agg = services.low_stock_alerts(aggregate=True)
    assert agg["count"] == 1 and agg["items"][0]["deficit"] == 2
    assert services.low_stock_alerts()["items"][0]["severity"] == "OUT_OF_STOCK"
    services.record_movement("INBOUND", p, w2, 8)
    assert services.low_stock_alerts(aggregate=True)["count"] == 0


def test_product_stock_breakdown(world):
    p = world["p1"]
    services.record_movement("INBOUND", p, world["w1"], 10)
    services.record_movement("INBOUND", p, world["w2"], 5)
    services.reserve_order([{"product_id": p, "qty": 3}])
    s = services.get_product_stock(p)
    assert s["totals"]["available_qty"] == 12 and s["totals"]["reserved_qty"] == 3
    assert s["totals"]["on_hand_qty"] == 15 and len(s["warehouses"]) == 2
    with pytest.raises(NotFound):
        services.get_product_stock(999)


def test_reconcile_detects_drift(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 10)
    assert services.reconcile()["consistent"]
    conn = database.connect()
    conn.execute("UPDATE stock_levels SET available_qty = 99")   # tamper outside the ledger
    conn.close()
    report = services.reconcile()
    assert not report["consistent"] and report["drift"][0]["ledger_available"] == 10
    conn = database.connect()
    conn.execute("UPDATE stock_levels SET available_qty = 10")   # restore for teardown check
    conn.close()


# ---------------------------------------------------------------- seeding
def test_seed_is_idempotent_and_consistent(db):
    assert database.seed_db() is True
    assert database.seed_db() is False
    assert services.list_products()["total"] == 12
    assert services.list_warehouses()["total"] == 3
    assert services.low_stock_alerts()["count"] >= 4
    assert services.reconcile()["consistent"]
    # the seeded wireless mouse needs a multi-warehouse split for 60 units
    mouse = next(p for p in services.list_products()["items"] if p["sku"] == "MOU-WL-02")
    o, _ = services.reserve_order([{"product_id": mouse["id"], "qty": 60}])
    assert len(o["lines"][0]["allocations"]) == 2

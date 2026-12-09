"""STOCKSENSE hostile-QA suite: happy paths plus the 10 hidden edge cases.

Service-level tests run everywhere. Each raises a DomainError whose ``status_code`` is exactly what
the HTTP layer returns, so the 400/404/409/422 contract is asserted without a web server. HTTP and
Pydantic tests at the bottom run automatically when FastAPI is installed and skip otherwise.

The ``db`` fixture asserts ledger consistency (sum of movements == quantities) after EVERY test.
"""
import sqlite3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import database, seed, services
from app.services import DomainError
from conftest import stock


def expect(status, code, fn, *args, **kwargs):
    """Assert fn raises a DomainError with this HTTP status and error code. Returns the error."""
    with pytest.raises(DomainError) as ei:
        fn(*args, **kwargs)
    assert (ei.value.status_code, ei.value.code) == (status, code), ei.value.message
    return ei.value


def physical(pid, wids):
    """Total physical units = available + reserved across warehouses."""
    return sum(sum(stock(pid, w)) for w in wids)


@pytest.fixture()
def stocked(world):
    """Product 1 with 100 units in W1 and 50 in W2."""
    services.record_movement("INBOUND", world["p1"], world["w1"], 100, "seed")
    services.record_movement("INBOUND", world["p1"], world["w2"], 50, "seed")
    return world


# =====================================================================================
# HAPPY PATHS
# =====================================================================================
def test_happy_product_warehouse_setup(db):
    p = services.create_product("HP-1", "Happy", "desc", "box")
    w = services.create_warehouse("HW", "Happy WH", "Pune")
    assert services.get_product(p["id"])["sku"] == "HP-1"
    assert services.get_warehouse(w["id"])["location"] == "Pune"
    assert services.list_products()["total"] == 1 and services.list_warehouses()["total"] == 1


def test_happy_inbound_outbound_adjustment_with_audit_trail(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 40, "PO-1")
    services.record_movement("OUTBOUND", p, w, 10, "sale")
    services.record_movement("ADJUSTMENT", p, w, -3, "damaged")
    assert stock(p, w) == (27, 0)
    history = services.list_movements(product_id=p, warehouse_id=w)["items"]
    assert [m["type"] for m in history] == ["ADJUSTMENT", "OUTBOUND", "INBOUND"]  # newest first
    assert [m["available_after"] for m in reversed(history)] == [40, 30, 27]


def test_happy_reserve_confirm_cancel_cycle(stocked):
    p, w1 = stocked["p1"], stocked["w1"]
    a, _ = services.reserve_order([{"product_id": p, "qty": 10}], preferred_warehouse_id=w1)
    b, _ = services.reserve_order([{"product_id": p, "qty": 5}], preferred_warehouse_id=w1)
    assert stock(p, w1) == (85, 15)
    assert services.confirm_order(a["id"])["status"] == "CONFIRMED"
    assert services.cancel_order(b["id"])["status"] == "CANCELLED"
    assert stock(p, w1) == (90, 0)


def test_happy_transfer(stocked):
    p, w1, w2 = stocked["p1"], stocked["w1"], stocked["w2"]
    t = services.transfer_stock(p, w1, w2, 30, "rebalance")
    assert stock(p, w1) == (70, 0) and stock(p, w2) == (80, 0)
    assert services.get_transfer(t["id"])["qty"] == 30


def test_happy_low_stock_alert_and_reconcile(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 4)
    services.set_threshold(p, w, 5)
    assert services.low_stock_alerts()["count"] == 1
    assert services.list_stock(product_id=p)["items"][0]["low_stock"] is True
    assert services.reconcile()["consistent"] is True


def test_happy_seeded_database(db):
    assert seed.seed_db() is True
    assert services.list_products()["total"] == 12 and services.list_warehouses()["total"] == 3
    assert services.reconcile()["consistent"] is True


# =====================================================================================
# EDGE CASE 1: simultaneous reservations must never exceed available_qty
# =====================================================================================
def test_edge01_overselling_race_50_threads_stock_10(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 10)

    def attempt(_):
        try:
            services.reserve_order([{"product_id": p, "qty": 1}])
            return "ok"
        except DomainError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=32) as pool:
        results = Counter(pool.map(attempt, range(50)))
    assert results == {"ok": 10, "INSUFFICIENT_STOCK": 40}
    assert stock(p, w) == (0, 10)
    assert services.list_orders()["total"] == 10


def test_edge01_overselling_race_big_orders_never_exceed_stock(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 25)

    def attempt(_):
        try:
            return services.reserve_order([{"product_id": p, "qty": 4}])[0]["id"]
        except DomainError:
            return None

    with ThreadPoolExecutor(max_workers=16) as pool:
        wins = [r for r in pool.map(attempt, range(20)) if r]
    assert len(wins) == 6                                  # 6 x 4 = 24 <= 25, a 7th would need 28
    assert stock(p, w) == (1, 24)


# =====================================================================================
# EDGE CASE 2: cancelling an already cancelled / already fulfilled reservation -> 409
# =====================================================================================
def test_edge02_cancel_twice_is_409_and_releases_once(stocked):
    p, w1 = stocked["p1"], stocked["w1"]
    o, _ = services.reserve_order([{"product_id": p, "qty": 20}], preferred_warehouse_id=w1)
    services.cancel_order(o["id"])
    err = expect(409, "INVALID_STATE", services.cancel_order, o["id"])
    assert err.details["current_status"] == "CANCELLED"
    assert stock(p, w1) == (100, 0)                        # not 120: no double release


def test_edge02_cancel_after_fulfil_is_409(stocked):
    p, w1 = stocked["p1"], stocked["w1"]
    o, _ = services.reserve_order([{"product_id": p, "qty": 20}], preferred_warehouse_id=w1)
    services.confirm_order(o["id"])
    expect(409, "INVALID_STATE", services.cancel_order, o["id"])
    assert stock(p, w1) == (80, 0)                         # fulfilled stock is not resurrected


def test_edge02_confirm_twice_is_409_and_consumes_once(stocked):
    p, w1 = stocked["p1"], stocked["w1"]
    o, _ = services.reserve_order([{"product_id": p, "qty": 20}], preferred_warehouse_id=w1)
    services.confirm_order(o["id"])
    expect(409, "INVALID_STATE", services.confirm_order, o["id"])
    assert stock(p, w1) == (80, 0)


def test_edge02_concurrent_cancel_and_confirm_exactly_one_wins(stocked):
    p, w1 = stocked["p1"], stocked["w1"]
    o, _ = services.reserve_order([{"product_id": p, "qty": 20}], preferred_warehouse_id=w1)

    def act(i):
        fn = services.cancel_order if i % 2 else services.confirm_order
        try:
            return fn(o["id"])["status"]
        except DomainError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(act, range(40)))
    winners = [r for r in results if r in ("CANCELLED", "CONFIRMED")]
    assert len(winners) == 1 and results.count("INVALID_STATE") == 39
    assert stock(p, w1) == ((80, 0) if winners[0] == "CONFIRMED" else (100, 0))


# =====================================================================================
# EDGE CASE 3: fulfilling a cancelled or non-existent reservation
# =====================================================================================
def test_edge03_fulfil_cancelled_is_409(stocked):
    o, _ = services.reserve_order([{"product_id": stocked["p1"], "qty": 5}])
    services.cancel_order(o["id"])
    expect(409, "INVALID_STATE", services.confirm_order, o["id"])


@pytest.mark.parametrize("bad_id", [0, -1, 999_999, 2**63, 2**70])
def test_edge03_fulfil_or_cancel_nonexistent_is_404_never_500(db, bad_id):
    expect(404, "NOT_FOUND", services.confirm_order, bad_id)
    expect(404, "NOT_FOUND", services.cancel_order, bad_id)
    expect(404, "NOT_FOUND", services.get_order, bad_id)


# =====================================================================================
# EDGE CASE 4: transfer with source == destination -> 400
# =====================================================================================
def test_edge04_same_warehouse_transfer_is_400(stocked):
    p, w1 = stocked["p1"], stocked["w1"]
    expect(400, "BAD_REQUEST", services.transfer_stock, p, w1, w1, 10)
    assert stock(p, w1) == (100, 0)
    assert services.list_transfers()["total"] == 0
    assert services.list_movements(ref_type="TRANSFER")["total"] == 0


def test_edge04_same_warehouse_checked_before_existence_leaks_nothing(db):
    # even for unknown ids the answer is a clean 4xx, never a crash
    err = expect(400, "BAD_REQUEST", services.transfer_stock, 1, 5, 5, 1)
    assert err.status_code == 400


# =====================================================================================
# EDGE CASE 5: transfers are 100% atomic
# =====================================================================================
def test_edge05_insufficient_source_stock_changes_nothing(stocked):
    p, w1, w2 = stocked["p1"], stocked["w1"], stocked["w2"]
    moves_before = services.list_movements()["total"]
    err = expect(409, "INSUFFICIENT_STOCK", services.transfer_stock, p, w1, w2, 101)
    assert err.details["available_qty"] == 100 and err.details["requested"] == 101
    assert stock(p, w1) == (100, 0) and stock(p, w2) == (50, 0)
    assert services.list_transfers()["total"] == 0
    assert services.list_movements()["total"] == moves_before


def test_edge05_destination_failure_rolls_back_the_source_deduction(stocked, monkeypatch):
    """Force the destination leg to blow up AFTER the source was already debited."""
    p, w1, w2 = stocked["p1"], stocked["w1"], stocked["w2"]
    moves_before = services.list_movements()["total"]
    real = services._apply_delta

    def failing(conn, pid, wid, mtype, *args, **kwargs):
        if mtype == "TRANSFER_IN":
            raise RuntimeError("destination write failed")
        return real(conn, pid, wid, mtype, *args, **kwargs)

    with monkeypatch.context() as m:        # scoped: must not undo the fixture's DB_PATH
        m.setattr(services, "_apply_delta", failing)
        with pytest.raises(RuntimeError):
            services.transfer_stock(p, w1, w2, 40)
    assert stock(p, w1) == (100, 0), "source must not stay debited"
    assert stock(p, w2) == (50, 0)
    assert services.list_transfers()["total"] == 0
    assert services.list_movements()["total"] == moves_before   # not even the TRANSFER_OUT row survives


def test_edge05_reserved_stock_cannot_be_transferred(stocked):
    p, w1, w2 = stocked["p1"], stocked["w1"], stocked["w2"]
    services.reserve_order([{"product_id": p, "qty": 90}], preferred_warehouse_id=w1)
    expect(409, "INSUFFICIENT_STOCK", services.transfer_stock, p, w1, w2, 11)
    services.transfer_stock(p, w1, w2, 10)
    assert stock(p, w1) == (0, 90)


def test_edge05_concurrent_transfers_cannot_overdraw_and_conserve_total(stocked):
    p, w1, w2 = stocked["p1"], stocked["w1"], stocked["w2"]

    def move(_):
        try:
            services.transfer_stock(p, w1, w2, 7)
            return "ok"
        except DomainError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = Counter(pool.map(move, range(30)))
    assert results == {"ok": 14, "INSUFFICIENT_STOCK": 16}   # 14 x 7 = 98 of 100
    assert stock(p, w1) == (2, 0) and stock(p, w2) == (148, 0)
    assert physical(p, (w1, w2)) == 150


# =====================================================================================
# EDGE CASE 6: zero / negative / non-integer quantities everywhere -> rejected
# =====================================================================================
BAD_QTYS = [0, -1, -100, 1.5, "5", True, None, 1_000_001]


@pytest.mark.parametrize("q", BAD_QTYS)
def test_edge06_inbound_outbound_reject_bad_quantity(stocked, q):
    p, w1 = stocked["p1"], stocked["w1"]
    expect(422, "VALIDATION_ERROR", services.record_movement, "INBOUND", p, w1, q)
    expect(422, "VALIDATION_ERROR", services.record_movement, "OUTBOUND", p, w1, q)
    assert stock(p, w1) == (100, 0)


@pytest.mark.parametrize("q", [0, 1.5, "5", True, None, 1_000_001, -1_000_001])
def test_edge06_adjustment_rejects_bad_quantity(stocked, q):
    expect(422, "VALIDATION_ERROR", services.record_movement, "ADJUSTMENT", stocked["p1"], stocked["w1"], q, "why")


@pytest.mark.parametrize("q", BAD_QTYS)
def test_edge06_reservation_rejects_bad_quantity(stocked, q):
    expect(422, "VALIDATION_ERROR", services.reserve_order, [{"product_id": stocked["p1"], "qty": q}])
    assert services.list_orders()["total"] == 0


@pytest.mark.parametrize("q", BAD_QTYS)
def test_edge06_transfer_rejects_bad_quantity(stocked, q):
    expect(422, "VALIDATION_ERROR", services.transfer_stock, stocked["p1"], stocked["w1"], stocked["w2"], q)
    assert services.list_transfers()["total"] == 0


def test_edge06_structural_order_errors(stocked):
    p = stocked["p1"]
    for bad in ([], None, "x", [{"qty": 1}], [{"product_id": p}], [{"product_id": "1", "qty": 1}], ["junk"]):
        with pytest.raises(DomainError) as ei:
            services.reserve_order(bad)
        assert ei.value.status_code == 422
    expect(422, "VALIDATION_ERROR", services.record_movement, "BOGUS", p, stocked["w1"], 1)
    expect(422, "VALIDATION_ERROR", services.record_movement, "inbound", p, stocked["w1"], 1)


# =====================================================================================
# EDGE CASE 7: adjustment that would push available_qty below 0
# =====================================================================================
def test_edge07_adjustment_below_zero_is_rejected_cleanly(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 5)
    moves = services.list_movements()["total"]
    err = expect(409, "INSUFFICIENT_STOCK", services.record_movement, "ADJUSTMENT", p, w, -6, "audit")
    assert err.details["available_qty"] == 5 and err.details["available_delta"] == -6
    assert stock(p, w) == (5, 0)
    assert services.list_movements()["total"] == moves           # no ledger row for the failed attempt
    services.record_movement("ADJUSTMENT", p, w, -5, "exactly to zero is fine")
    assert stock(p, w) == (0, 0)


def test_edge07_adjustment_cannot_dip_into_reserved_stock(stocked):
    p, w1 = stocked["p1"], stocked["w1"]
    services.reserve_order([{"product_id": p, "qty": 95}], preferred_warehouse_id=w1)
    expect(409, "INSUFFICIENT_STOCK", services.record_movement, "ADJUSTMENT", p, w1, -6, "x")
    services.record_movement("ADJUSTMENT", p, w1, -5, "x")
    assert stock(p, w1) == (0, 95)


def test_edge07_adjustment_requires_reason(world):
    expect(422, "VALIDATION_ERROR", services.record_movement, "ADJUSTMENT", world["p1"], world["w1"], 5)
    expect(422, "VALIDATION_ERROR", services.record_movement, "ADJUSTMENT", world["p1"], world["w1"], 5, "   ")


def test_edge07_outbound_beyond_available_is_rejected(world):
    services.record_movement("INBOUND", world["p1"], world["w1"], 3)
    expect(409, "INSUFFICIENT_STOCK", services.record_movement, "OUTBOUND", world["p1"], world["w1"], 4)


# =====================================================================================
# EDGE CASE 8: duplicate idempotency_key returns the original, never deducts twice
# =====================================================================================
def test_edge08_duplicate_key_returns_original_without_second_deduction(stocked):
    p, w1 = stocked["p1"], stocked["w1"]
    lines = [{"product_id": p, "qty": 30}]
    first, replay1 = services.reserve_order(lines, "cust", w1, "idem-1")
    second, replay2 = services.reserve_order(lines, "cust", w1, "idem-1")
    third, _ = services.reserve_order(lines, "cust", w1, "  idem-1  ")   # whitespace-insensitive
    assert (replay1, replay2) == (False, True)
    assert first == second == third                                         # exact same reservation
    assert stock(p, w1) == (70, 30)                                         # deducted once
    assert services.list_orders()["total"] == 1
    assert services.list_movements(ref_type="ORDER")["total"] == 1


def test_edge08_same_key_different_payload_is_422(stocked):
    p, w1 = stocked["p1"], stocked["w1"]
    services.reserve_order([{"product_id": p, "qty": 5}], idempotency_key="k")
    expect(422, "IDEMPOTENCY_KEY_REUSED", services.reserve_order, [{"product_id": p, "qty": 6}], idempotency_key="k")
    expect(422, "IDEMPOTENCY_KEY_REUSED", services.reserve_order, [{"product_id": p, "qty": 5}],
           customer_ref="other", idempotency_key="k")
    expect(422, "IDEMPOTENCY_KEY_REUSED", services.reserve_order, [{"product_id": p, "qty": 5}],
           preferred_warehouse_id=w1, idempotency_key="k")
    assert services.list_orders()["total"] == 1


def test_edge08_replay_after_cancel_does_not_reserve_again(stocked):
    p, w1 = stocked["p1"], stocked["w1"]
    lines = [{"product_id": p, "qty": 10}]
    first, _ = services.reserve_order(lines, idempotency_key="k", preferred_warehouse_id=w1)
    services.cancel_order(first["id"])
    again, replayed = services.reserve_order(lines, idempotency_key="k", preferred_warehouse_id=w1)
    assert replayed and again["id"] == first["id"] and again["status"] == "CANCELLED"
    assert stock(p, w1) == (100, 0)                                         # nothing re-reserved


def test_edge08_key_race_20_threads_one_order(stocked):
    p, w1 = stocked["p1"], stocked["w1"]

    def go(_):
        return services.reserve_order([{"product_id": p, "qty": 4}], None, w1, "race")

    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(go, range(20)))
    assert len({o["id"] for o, _ in results}) == 1
    assert sum(1 for _, replayed in results if not replayed) == 1
    assert stock(p, w1) == (96, 4)


def test_edge08_failed_reservation_is_replayed_not_retried(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 1)
    err1 = expect(409, "INSUFFICIENT_STOCK", services.reserve_order, [{"product_id": p, "qty": 5}],
                  idempotency_key="f")
    err2 = expect(409, "INSUFFICIENT_STOCK", services.reserve_order, [{"product_id": p, "qty": 5}],
                  idempotency_key="f")
    assert err1.details == err2.details and err2.headers == {"Idempotent-Replay": "true"}
    assert stock(p, w) == (1, 0)


@pytest.mark.parametrize("key", ["", "   ", "x" * 256])
def test_edge08_invalid_keys_rejected(stocked, key):
    expect(422, "VALIDATION_ERROR", services.reserve_order, [{"product_id": stocked["p1"], "qty": 1}],
           idempotency_key=key)


# =====================================================================================
# EDGE CASE 9: non-existent product_id / warehouse_id -> clean 404 (never empty 200, never 500)
# =====================================================================================
def test_edge09_stock_queries_for_unknown_ids_are_404(stocked):
    expect(404, "NOT_FOUND", services.get_product_stock, 999)
    expect(404, "NOT_FOUND", services.list_stock, product_id=999)
    expect(404, "NOT_FOUND", services.list_stock, warehouse_id=999)
    expect(404, "NOT_FOUND", services.low_stock_alerts, product_id=999)
    expect(404, "NOT_FOUND", services.low_stock_alerts, warehouse_id=999)
    expect(404, "NOT_FOUND", services.get_product, 999)
    expect(404, "NOT_FOUND", services.get_warehouse, 999)


def test_edge09_movement_queries_for_unknown_ids_are_404(stocked):
    expect(404, "NOT_FOUND", services.list_movements, product_id=999)
    expect(404, "NOT_FOUND", services.list_movements, warehouse_id=999)
    expect(404, "NOT_FOUND", services.list_transfers, product_id=999)


def test_edge09_known_but_empty_is_a_valid_200(world):
    assert services.list_stock(product_id=world["p1"])["items"] == []        # exists, just no stock yet
    assert services.list_movements(warehouse_id=world["w1"])["total"] == 0


@pytest.mark.parametrize("bad", [0, -5, 2**63, 2**64, 10**30])
def test_edge09_extreme_ids_never_crash(stocked, bad):
    for fn, kw in ((services.list_stock, {"product_id": bad}), (services.list_stock, {"warehouse_id": bad}),
                   (services.list_movements, {"product_id": bad}), (services.list_movements, {"warehouse_id": bad}),
                   (services.low_stock_alerts, {"product_id": bad})):
        expect(404, "NOT_FOUND", fn, **kw)
    expect(404, "NOT_FOUND", services.get_product_stock, bad)
    expect(404, "NOT_FOUND", services.get_transfer, bad)
    expect(404, "NOT_FOUND", services.record_movement, "INBOUND", bad, stocked["w1"], 1)
    expect(404, "NOT_FOUND", services.record_movement, "INBOUND", stocked["p1"], bad, 1)
    expect(404, "NOT_FOUND", services.reserve_order, [{"product_id": bad, "qty": 1}])
    expect(404, "NOT_FOUND", services.reserve_order, [{"product_id": stocked["p1"], "qty": 1}],
           preferred_warehouse_id=bad)
    expect(404, "NOT_FOUND", services.transfer_stock, stocked["p1"], bad, stocked["w2"], 1)
    expect(404, "NOT_FOUND", services.transfer_stock, stocked["p1"], stocked["w1"], bad, 1)
    expect(404, "NOT_FOUND", services.set_threshold, bad, stocked["w1"], 5)


def test_edge09_unknown_ids_do_not_create_ghost_rows(stocked):
    levels = services.list_stock()["total"]
    for fn in (lambda: services.set_threshold(999, stocked["w1"], 5),
               lambda: services.record_movement("INBOUND", 999, stocked["w1"], 5),
               lambda: services.transfer_stock(stocked["p1"], stocked["w1"], 999, 5)):
        with pytest.raises(DomainError):
            fn()
    assert services.list_stock()["total"] == levels


# =====================================================================================
# EDGE CASE 10: release moves reserved -> available, never exceeding physical stock
# =====================================================================================
def test_edge10_release_restores_exact_quantities_and_conserves_physical_stock(stocked):
    p, w1, w2 = stocked["p1"], stocked["w1"], stocked["w2"]
    total = physical(p, (w1, w2))
    assert total == 150
    o, _ = services.reserve_order([{"product_id": p, "qty": 120}])        # 100 from W1 + 20 from W2? best fit/split
    assert physical(p, (w1, w2)) == total                                 # reserving never changes physical stock
    reserved = sum(stock(p, w)[1] for w in (w1, w2))
    assert reserved == 120
    services.cancel_order(o["id"])
    assert stock(p, w1) == (100, 0) and stock(p, w2) == (50, 0)
    assert physical(p, (w1, w2)) == total                                 # and release never exceeds it


def test_edge10_every_movement_conserves_available_plus_reserved(stocked):
    p, w1 = stocked["p1"], stocked["w1"]
    o, _ = services.reserve_order([{"product_id": p, "qty": 30}], preferred_warehouse_id=w1)
    services.cancel_order(o["id"])
    for m in services.list_movements(ref_type="ORDER", ref_id=o["id"])["items"]:
        assert m["available_delta"] + m["reserved_delta"] == 0 or m["type"] == "FULFIL"
        assert m["available_after"] >= 0 and m["reserved_after"] >= 0
    assert {m["type"] for m in services.list_movements(ref_type="ORDER", ref_id=o["id"])["items"]} \
        == {"RESERVE", "RELEASE"}


def test_edge10_fulfil_is_the_only_operation_that_shrinks_physical_stock(stocked):
    p, w1, w2 = stocked["p1"], stocked["w1"], stocked["w2"]
    o, _ = services.reserve_order([{"product_id": p, "qty": 25}], preferred_warehouse_id=w1)
    assert physical(p, (w1, w2)) == 150
    services.confirm_order(o["id"])
    assert physical(p, (w1, w2)) == 125 and stock(p, w1) == (75, 0)


def test_edge10_release_cannot_exceed_reserved_even_if_state_is_forced(stocked):
    """Last line of defence: the guarded UPDATE refuses to drive reserved_qty negative."""
    p, w1 = stocked["p1"], stocked["w1"]
    conn = database.connect()
    conn.execute("BEGIN IMMEDIATE")
    with pytest.raises(DomainError) as ei:
        services._apply_delta(conn, p, w1, "RELEASE", 10, -10, "bogus release", None, None)
    assert ei.value.code == "INSUFFICIENT_STOCK"
    conn.execute("ROLLBACK")
    conn.close()
    assert stock(p, w1) == (100, 0)


def test_edge10_db_constraints_reject_negative_quantities_outright(stocked):
    conn = database.connect()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE stock_levels SET reserved_qty = -1")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE stock_levels SET available_qty = -1")
    conn.close()


def test_edge10_partial_release_for_split_order_hits_each_warehouse(stocked):
    p, w1, w2, w3 = stocked["p1"], stocked["w1"], stocked["w2"], stocked["w3"]
    services.record_movement("INBOUND", p, w3, 30)
    o, _ = services.reserve_order([{"product_id": p, "qty": 170}])        # needs all three warehouses
    assert len(o["lines"][0]["allocations"]) == 3
    assert sum(stock(p, w)[1] for w in (w1, w2, w3)) == 170
    services.cancel_order(o["id"])
    assert (stock(p, w1), stock(p, w2), stock(p, w3)) == ((100, 0), (50, 0), (30, 0))


# =====================================================================================
# Ledger and immutability (cross-cutting guarantees)
# =====================================================================================
def test_ledger_is_immutable(stocked):
    conn = database.connect()
    for sql in ("UPDATE stock_movements SET reason='tampered'", "DELETE FROM stock_movements"):
        with pytest.raises(sqlite3.DatabaseError, match="immutable"):
            conn.execute(sql)
    conn.close()


def test_failed_operations_leave_no_ledger_trace(stocked):
    p, w1, w2 = stocked["p1"], stocked["w1"], stocked["w2"]
    before = services.list_movements()["total"]
    for fn in (lambda: services.transfer_stock(p, w1, w1, 1),
               lambda: services.transfer_stock(p, w1, w2, 10**5),
               lambda: services.record_movement("OUTBOUND", p, w1, 10**5),
               lambda: services.reserve_order([{"product_id": p, "qty": 10**5}]),
               lambda: services.cancel_order(12345)):
        with pytest.raises(DomainError):
            fn()
    assert services.list_movements()["total"] == before


def test_pragmas_wal_busy_timeout_foreign_keys(db):
    conn = database.connect()
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    conn.close()


# =====================================================================================
# EXTRA HOSTILE PROBES: junk filters, unbounded text, injection strings
# =====================================================================================
@pytest.mark.parametrize("kwargs", [
    {"mtype": "DROP TABLE stock_movements"}, {"mtype": "inbound"}, {"ref_type": "bogus"},
    {"date_from": "garbage"}, {"date_to": "2026-13-45"}, {"date_from": "2026-12-31", "date_to": "2026-01-01"},
    {"limit": 0}, {"limit": -1}, {"offset": -1},
])
def test_extra_junk_movement_filters_are_422_not_silent_empty(stocked, kwargs):
    expect(422, "VALIDATION_ERROR", services.list_movements, **kwargs)


def test_extra_valid_filters_and_date_formats_work(stocked):
    p = stocked["p1"]
    assert services.list_movements(mtype="INBOUND", product_id=p)["total"] == 2
    assert services.list_movements(date_from="2000-01-01", date_to="2999-01-01")["total"] == 2
    assert services.list_movements(date_from="2000-01-01T00:00:00Z")["total"] == 2   # Z suffix accepted
    assert services.list_movements(date_from="2999-01-01")["total"] == 0
    assert services.list_movements(limit=10**9)["limit"] == 500                       # clamped, not unbounded


@pytest.mark.parametrize("fn", [
    lambda: services.create_product("S" * 65, "n"),
    lambda: services.create_product("S", "n" * 201),
    lambda: services.create_product("S", "n", "d" * 1001),
    lambda: services.create_product("S", "n", None, "u" * 33),
    lambda: services.create_product("   ", "n"),
    lambda: services.create_product(None, "n"),
    lambda: services.create_product("S", 123),
    lambda: services.create_warehouse("C" * 33, "n"),
    lambda: services.create_warehouse("C", "n", "l" * 201),
])
def test_extra_oversized_text_rejected_at_service_layer(db, fn):
    expect(422, "VALIDATION_ERROR", fn)
    assert services.list_products()["total"] == 0 and services.list_warehouses()["total"] == 0


def test_extra_oversized_reason_note_and_customer_ref_rejected(stocked):
    p, w1, w2 = stocked["p1"], stocked["w1"], stocked["w2"]
    expect(422, "VALIDATION_ERROR", services.record_movement, "INBOUND", p, w1, 1, "r" * 501)
    expect(422, "VALIDATION_ERROR", services.transfer_stock, p, w1, w2, 1, "n" * 501)
    expect(422, "VALIDATION_ERROR", services.reserve_order, [{"product_id": p, "qty": 1}],
           customer_ref="c" * 2_000_000)
    assert stock(p, w1) == (100, 0) and services.list_orders()["total"] == 0


def test_extra_sql_injection_strings_are_stored_as_data(stocked):
    nasty = "x'); DROP TABLE products;--"
    prod = services.create_product(nasty, nasty, nasty)
    assert services.get_product(prod["id"])["sku"] == nasty
    services.record_movement("INBOUND", stocked["p1"], stocked["w1"], 1, nasty)
    o, _ = services.reserve_order([{"product_id": stocked["p1"], "qty": 1}], customer_ref=nasty,
                                  idempotency_key=nasty)
    assert o["customer_ref"] == nasty
    assert services.list_products()["total"] == 3          # table intact
    assert services.list_stock()["total"] == 2             # stocked fixture: 1 product at 2 warehouses


# =====================================================================================
# HTTP + Pydantic layer (runs only where FastAPI/httpx are installed)
# =====================================================================================
@pytest.fixture()
def client(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    monkeypatch.setenv("DB_PATH", str(tmp_path / "http.db"))
    monkeypatch.setenv("SEED_ON_STARTUP", "true")
    from app.main import create_app

    with TestClient(create_app()) as c:
        yield c
        assert c.get("/stock/reconcile").json()["consistent"] is True


def test_http_status_codes_for_the_ten_edge_cases(client):
    # seeded: product 7 (mouse) has 40/30/25; product ids 1..12, warehouse ids 1..3
    o = client.post("/orders", json={"lines": [{"product_id": 7, "qty": 5}]}).json()["id"]
    assert client.post(f"/orders/{o}/cancel").status_code == 200
    assert client.post(f"/orders/{o}/cancel").status_code == 409                  # 2: cancel twice
    assert client.post(f"/orders/{o}/confirm").status_code == 409                 # 3: fulfil cancelled
    assert client.post("/orders/999999/confirm").status_code == 404               # 3: non-existent
    r = client.post("/transfers", json={"product_id": 7, "from_warehouse_id": 1, "to_warehouse_id": 1, "qty": 1})
    assert r.status_code == 400 and r.json()["error"]["code"] == "BAD_REQUEST"    # 4
    r = client.post("/transfers", json={"product_id": 7, "from_warehouse_id": 1, "to_warehouse_id": 2, "qty": 9999})
    assert r.status_code == 409                                                   # 5
    for q in (0, -1):                                                             # 6
        assert client.post("/movements", json={"type": "INBOUND", "product_id": 7, "warehouse_id": 1,
                                               "quantity": q}).status_code == 422
        assert client.post("/orders", json={"lines": [{"product_id": 7, "qty": q}]}).status_code == 422
        assert client.post("/transfers", json={"product_id": 7, "from_warehouse_id": 1, "to_warehouse_id": 2,
                                               "qty": q}).status_code == 422
    r = client.post("/movements", json={"type": "ADJUSTMENT", "product_id": 7, "warehouse_id": 1,
                                        "quantity": -99999, "reason": "audit"})
    assert r.status_code == 409                                                   # 7
    h = {"Idempotency-Key": "http-1"}
    body = {"lines": [{"product_id": 7, "qty": 3}]}
    a, b = client.post("/orders", json=body, headers=h), client.post("/orders", json=body, headers=h)
    assert (a.status_code, b.status_code) == (201, 200) and a.json()["id"] == b.json()["id"]   # 8
    assert client.get("/stock", params={"product_id": 999}).status_code == 404    # 9
    assert client.get("/movements", params={"warehouse_id": 999}).status_code == 404
    assert client.get("/stock/999").status_code == 404
    assert client.get(f"/orders/{2**70}").status_code == 404                      # huge id, not a 500


def test_http_strict_pydantic_rejects_string_float_and_bool_quantities(client):
    for bad in ("5", 5.5, True, None, 0, -3):
        assert client.post("/orders", json={"lines": [{"product_id": 7, "qty": bad}]}).status_code == 422
        assert client.post("/transfers", json={"product_id": 7, "from_warehouse_id": 1, "to_warehouse_id": 2,
                                               "qty": bad}).status_code == 422
    r = client.post("/movements", json={"type": "ADJUSTMENT", "product_id": 7, "warehouse_id": 1, "quantity": 0,
                                        "reason": "x"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"
    r = client.post("/movements", json={"type": "ADJUSTMENT", "product_id": 7, "warehouse_id": 1, "quantity": 5})
    assert r.status_code == 422                                                   # reason required
    assert client.post("/orders", json={"lines": []}).status_code == 422

"""Race-condition proofs. Real threads, real SQLite file, real WAL."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from app import services
from app.services import DomainError
from conftest import stock


def _run(fn, args_list, workers=32):
    def call(args):
        try:
            return ("ok", fn(*args))
        except DomainError as exc:
            return (exc.code, exc)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(call, args_list))


def test_no_overselling_50_threads_stock_10(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 10)
    results = _run(services.reserve_order, [([{"product_id": p, "qty": 1}],)] * 50)
    counts = Counter(r[0] for r in results)
    assert counts == {"ok": 10, "INSUFFICIENT_STOCK": 40}
    assert stock(p, w) == (0, 10)
    assert services.list_orders()["total"] == 10


def test_no_overselling_with_mixed_quantities(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 100)
    qtys = [3, 7, 11, 5, 13] * 10  # 50 requests, 195 units demanded
    results = _run(services.reserve_order, [([{"product_id": p, "qty": q}],) for q in qtys])
    reserved = sum(r[1][0]["lines"][0]["qty"] for r in results if r[0] == "ok")
    assert reserved <= 100
    avail, resv = stock(p, w)
    assert resv == reserved and avail == 100 - reserved
    assert avail >= 0


def test_no_overselling_across_warehouses(world):
    p = world["p1"]
    for w in (world["w1"], world["w2"], world["w3"]):
        services.record_movement("INBOUND", p, w, 4)  # 12 total
    results = _run(services.reserve_order, [([{"product_id": p, "qty": 2}],)] * 30)
    assert Counter(r[0] for r in results) == {"ok": 6, "INSUFFICIENT_STOCK": 24}
    assert sum(stock(p, w)[1] for w in (world["w1"], world["w2"], world["w3"])) == 12


def test_idempotency_key_under_race_creates_one_order(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 10)
    args = ([{"product_id": p, "qty": 3}], "cust", None, "race-key")
    results = _run(services.reserve_order, [args] * 20)
    assert all(r[0] == "ok" for r in results)
    assert len({r[1][0]["id"] for r in results}) == 1
    assert sum(1 for r in results if not r[1][1]) == 1      # exactly one non-replay
    assert services.list_orders()["total"] == 1
    assert stock(p, w) == (7, 3)


def test_concurrent_confirm_and_cancel_exactly_one_wins(world):
    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 10)
    o, _ = services.reserve_order([{"product_id": p, "qty": 4}])
    calls = [(o["id"],)] * 10
    with ThreadPoolExecutor(max_workers=20) as pool:
        futs = [pool.submit(_safe, services.confirm_order, c) for c in calls]
        futs += [pool.submit(_safe, services.cancel_order, c) for c in calls]
        results = [f.result() for f in futs]
    final = services.get_order(o["id"])["status"]
    assert final in ("CONFIRMED", "CANCELLED")
    wrong = "CANCELLED" if final == "CONFIRMED" else "CONFIRMED"
    assert sum(1 for r in results if r[0] == "ok") == 1                 # exactly one caller wins
    assert sum(1 for r in results if r[0] == "INVALID_STATE") == 19     # everyone else gets 409
    assert wrong not in {r[1]["status"] for r in results if r[0] == "ok"}
    # stock reflects exactly one outcome, never both
    assert stock(p, w) == ((6, 0) if final == "CONFIRMED" else (10, 0))


def _safe(fn, args):
    try:
        return ("ok", fn(*args))
    except DomainError as exc:
        return (exc.code, {"status": None})


def test_opposing_transfers_keep_totals_and_never_deadlock(world):
    p, a, b = world["p1"], world["w1"], world["w2"]
    services.record_movement("INBOUND", p, a, 50)
    services.record_movement("INBOUND", p, b, 50)
    jobs = [(p, a, b, 1) if i % 2 == 0 else (p, b, a, 1) for i in range(100)]
    results = _run(services.transfer_stock, jobs)
    assert all(r[0] == "ok" for r in results)
    assert sum(stock(p, w)[0] for w in (a, b)) == 100
    assert services.list_transfers()["total"] == 100


def test_transfers_cannot_overdraw_source(world):
    p, a, b = world["p1"], world["w1"], world["w2"]
    services.record_movement("INBOUND", p, a, 10)
    results = _run(services.transfer_stock, [(p, a, b, 1)] * 40)
    assert Counter(r[0] for r in results) == {"ok": 10, "INSUFFICIENT_STOCK": 30}
    assert stock(p, a) == (0, 0) and stock(p, b) == (10, 0)


def test_reservations_and_transfers_compete_for_same_stock(world):
    p, a, b = world["p1"], world["w1"], world["w2"]
    services.record_movement("INBOUND", p, a, 20)
    jobs = [("r",) if i % 2 == 0 else ("t",) for i in range(40)]

    def work(kind):
        if kind == "r":
            return services.reserve_order([{"product_id": p, "qty": 1}])
        return services.transfer_stock(p, a, b, 1)

    results = _run(work, jobs)
    # Transferred units land in B and may then be reserved there, so the
    # invariant is conservation: every unit is exactly available or reserved.
    (a_av, a_rs), (b_av, b_rs) = stock(p, a), stock(p, b)
    assert min(a_av, a_rs, b_av, b_rs) >= 0
    assert a_av + a_rs + b_av + b_rs == 20
    reserved_ok = sum(1 for r in results if r[0] == "ok" and isinstance(r[1], tuple))
    assert a_rs + b_rs == reserved_ok == services.list_orders()["total"]


# ------------------------------------------------------------------ multi-process (uvicorn --workers N)
def _mp_reserve(args):
    """Runs in a separate OS process: several threads, each reserving 1 unit."""
    import os
    from collections import Counter as _Counter
    from concurrent.futures import ThreadPoolExecutor as _Pool

    db_path, product_id, n_threads = args
    os.environ["DB_PATH"] = db_path
    from app import database as _db
    from app import services as _svc

    def one(_):
        try:
            _svc.reserve_order([{"product_id": product_id, "qty": 1}])
            return "ok"
        except _svc.DomainError as exc:
            return exc.code
        except _db.LockTimeout:
            return "LOCK_TIMEOUT"
        except Exception as exc:  # any sqlite 'database is locked' would land here
            return f"CRASH:{type(exc).__name__}:{exc}"

    with _Pool(n_threads) as pool:
        return dict(_Counter(pool.map(one, range(n_threads))))


def test_no_overselling_across_processes(world, tmp_path):
    """4 OS processes x 13 threads = 52 simultaneous reservations against stock 10.

    This is the deployment shape of `uvicorn --workers 4`: separate processes sharing one SQLite
    file, so only the database's own locking (BEGIN IMMEDIATE + WAL) can protect the stock.
    """
    import multiprocessing
    import os

    p, w = world["p1"], world["w1"]
    services.record_movement("INBOUND", p, w, 10)
    db_path = os.environ["DB_PATH"]
    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(4) as pool:
        per_process = pool.map(_mp_reserve, [(db_path, p, 13)] * 4)
    total = Counter()
    for c in per_process:
        total.update(c)
    assert total == {"ok": 10, "INSUFFICIENT_STOCK": 42}, total
    assert stock(p, w) == (0, 10)
    assert services.list_orders()["total"] == 10

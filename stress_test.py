#!/usr/bin/env python3
"""STOCKSENSE concurrency stress test (standalone, runs against a LIVE server).

Proves that simultaneous requests cannot oversell stock and cannot corrupt transfers.

  Phase 1  Overselling race
           A fresh product with available_qty = 10 in one warehouse. 50 reservation requests
           (qty = 1, unique idempotency keys) are released from a gate at the same instant.
           Expected: exactly 10 x 201 Created, exactly 40 x 409 INSUFFICIENT_STOCK,
           available_qty == 0, reserved_qty == 10, zero 'database is locked' failures.

  Phase 2  Transfer race
           A fresh product split 60 / 40 across two warehouses. 20 transfers in both directions
           are released at the same instant. Some must be refused (409) because the source runs dry.
           Expected: total physical stock stays exactly 100, nothing goes negative, final balances
           equal what the successful transfers imply, the transfer history matches, and the
           global ledger reconciliation reports zero drift.

Usage
  uvicorn main:app --port 8000                  # terminal 1 (add --workers 4 to stress cross-process locks)
  python stress_test.py                         # terminal 2
  python stress_test.py --base-url http://127.0.0.1:8000 --rounds 5

Exit code 0 = every check passed, 1 = at least one check failed, 2 = setup/connectivity problem.
Needs only: pip install httpx
"""
import argparse
import asyncio
import random
import statistics
import sys
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from typing import Any, List, Optional, Tuple

import httpx

WIDTH = 78


# ------------------------------------------------------------------------------ plumbing
@dataclass
class Result:
    status: int                 # 0 = transport failure (timeout, connection reset...)
    body: Any
    text: str
    ms: float


@dataclass
class Check:
    name: str
    passed: bool
    detail: str


class SetupError(Exception):
    pass


async def call(client: httpx.AsyncClient, method: str, path: str, gate: Optional[asyncio.Event] = None,
               **kwargs) -> Result:
    """One HTTP call. Waits on ``gate`` first so many calls can be released at the same instant."""
    if gate is not None:
        await gate.wait()
    t0 = time.perf_counter()
    try:
        resp = await (client.post if method == "POST" else client.get)(path, **kwargs)
    except httpx.HTTPError as exc:
        return Result(0, None, f"{type(exc).__name__}: {exc}", (time.perf_counter() - t0) * 1000)
    ms = (time.perf_counter() - t0) * 1000
    try:
        body = resp.json()
    except ValueError:
        body = None
    return Result(resp.status_code, body, resp.text, ms)


async def must(client: httpx.AsyncClient, method: str, path: str, expect: int, what: str, **kwargs) -> Any:
    res = await call(client, method, path, **kwargs)
    if res.status != expect:
        raise SetupError(f"setup step '{what}' expected HTTP {expect}, got {res.status}: {res.text[:300]}")
    return res.body


async def fire_simultaneously(client: httpx.AsyncClient, jobs: List[dict]) -> Tuple[List[Result], float]:
    """Create every request, park them on a gate, then open the gate once. Returns (results, wall_seconds).

    Connections are pre-warmed first so TCP setup does not stagger the burst.
    """
    n = len(jobs)
    await asyncio.gather(*[call(client, "GET", "/health") for _ in range(n)])
    gate = asyncio.Event()
    tasks = [asyncio.create_task(call(client, j["method"], j["path"], gate=gate, **j.get("kwargs", {})))
             for j in jobs]
    await asyncio.sleep(0.2)          # let every task reach the gate
    t0 = time.perf_counter()
    gate.set()
    results = await asyncio.gather(*tasks)
    return list(results), time.perf_counter() - t0


def is_lock_failure(res: Result) -> bool:
    """True for anything that looks like a SQLite lock crash: transport error, 5xx, or lock wording."""
    text = res.text.lower()
    return res.status == 0 or res.status >= 500 or "locked" in text or "database_busy" in text


def pct(values: List[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(q * (len(ordered) - 1))))]


def latency_line(results: List[Result], wall: float) -> str:
    ms = [r.ms for r in results]
    return (f"min {min(ms):.0f}  p50 {statistics.median(ms):.0f}  p95 {pct(ms, .95):.0f}  "
            f"max {max(ms):.0f}   wall {wall:.2f}s")


def error_code(res: Result) -> Optional[str]:
    try:
        return res.body["error"]["code"]
    except (TypeError, KeyError):
        return None


def breakdown(results: List[Result]) -> str:
    counts = Counter(r.status for r in results)
    return "   ".join(f"{code} x{n}" for code, n in sorted(counts.items()))


# ------------------------------------------------------------------------------ phase 1
async def phase_reservations(client, run: str, n_requests: int, stock_qty: int, report: List[str]) -> List[Check]:
    sku, code = f"STRESS-RES-{run}", f"SR{run}"
    product = await must(client, "POST", "/products", 201, "create product",
                         json={"sku": sku, "name": f"Stress product {run}"})
    wh = await must(client, "POST", "/warehouses", 201, "create warehouse",
                    json={"code": code, "name": f"Stress warehouse {run}"})
    pid, wid = product["id"], wh["id"]
    await must(client, "POST", "/movements", 201, "seed stock",
               json={"type": "INBOUND", "product_id": pid, "warehouse_id": wid, "quantity": stock_qty,
                     "reason": "stress test setup"})

    jobs = [{"method": "POST", "path": "/orders",
             "kwargs": {"headers": {"Idempotency-Key": f"stress-{run}-{i}"},
                        "json": {"customer_ref": f"stress-{i}", "preferred_warehouse_id": wid,
                                 "lines": [{"product_id": pid, "qty": 1}]}}}
            for i in range(n_requests)]
    results, wall = await fire_simultaneously(client, jobs)

    created = [r for r in results if r.status == 201]
    conflicts = [r for r in results if r.status == 409]
    expected_ok, expected_fail = stock_qty, n_requests - stock_qty
    lvl = (await must(client, "GET", f"/stock?product_id={pid}&warehouse_id={wid}", 200,
                      "read stock"))["items"][0]
    reserve_moves = (await must(client, "GET", f"/movements?product_id={pid}&type=RESERVE&limit=500", 200,
                                "read movements"))["total"]
    order_ids = {r.body["id"] for r in created if isinstance(r.body, dict)}
    locks = [r for r in results if is_lock_failure(r)]

    report.append(f"  product {pid} ({sku}), warehouse {wid} ({code}), stock {stock_qty}, "
                  f"{n_requests} simultaneous reservations of qty 1")
    report.append(f"  responses    {breakdown(results)}")
    report.append(f"  latency ms   {latency_line(results, wall)}")
    report.append(f"  final stock  available_qty={lvl['available_qty']}  reserved_qty={lvl['reserved_qty']}")

    return [
        Check(f"exactly {expected_ok} requests got 201 Created", len(created) == expected_ok,
              f"got {len(created)}"),
        Check(f"exactly {expected_fail} requests got 409 Conflict", len(conflicts) == expected_fail,
              f"got {len(conflicts)}"),
        Check("every 409 is INSUFFICIENT_STOCK", all(error_code(r) == "INSUFFICIENT_STOCK" for r in conflicts),
              f"codes: {dict(Counter(error_code(r) for r in conflicts))}"),
        Check("no other status codes appeared", len(created) + len(conflicts) == n_requests,
              f"unexpected: {dict(Counter(r.status for r in results if r.status not in (201, 409)))}"),
        Check(f"{expected_ok} distinct orders were created", len(order_ids) == expected_ok,
              f"{len(order_ids)} distinct order ids"),
        Check("available_qty == 0", lvl["available_qty"] == stock_qty - expected_ok,
              f"available_qty={lvl['available_qty']}"),
        Check(f"reserved_qty == {expected_ok}", lvl["reserved_qty"] == expected_ok,
              f"reserved_qty={lvl['reserved_qty']}"),
        Check("ledger has exactly one RESERVE movement per success", reserve_moves == expected_ok,
              f"{reserve_moves} RESERVE movements"),
        Check("zero 'database is locked' / 5xx / transport failures", not locks,
              f"{len(locks)} failures: {[(r.status, r.text[:80]) for r in locks[:3]]}"),
    ]


# ------------------------------------------------------------------------------ phase 2
async def phase_transfers(client, run: str, n_transfers: int, report: List[str]) -> List[Check]:
    a0, b0, qty_ab, qty_ba = 60, 40, 9, 4
    total = a0 + b0
    product = await must(client, "POST", "/products", 201, "create product",
                         json={"sku": f"STRESS-XFER-{run}", "name": f"Stress transfer product {run}"})
    wa = await must(client, "POST", "/warehouses", 201, "create warehouse A",
                    json={"code": f"TA{run}", "name": f"Stress A {run}"})
    wb = await must(client, "POST", "/warehouses", 201, "create warehouse B",
                    json={"code": f"TB{run}", "name": f"Stress B {run}"})
    pid, a_id, b_id = product["id"], wa["id"], wb["id"]
    for wid, qty in ((a_id, a0), (b_id, b0)):
        await must(client, "POST", "/movements", 201, "seed stock",
                   json={"type": "INBOUND", "product_id": pid, "warehouse_id": wid, "quantity": qty,
                         "reason": "stress test setup"})

    n_ab = round(n_transfers * 0.6)
    plan = [("AB", a_id, b_id, qty_ab)] * n_ab + [("BA", b_id, a_id, qty_ba)] * (n_transfers - n_ab)
    random.Random(run).shuffle(plan)          # interleave the two directions
    jobs = [{"method": "POST", "path": "/transfers",
             "kwargs": {"json": {"product_id": pid, "from_warehouse_id": src, "to_warehouse_id": dst,
                                 "qty": qty, "note": f"stress {i}"}}}
            for i, (_, src, dst, qty) in enumerate(plan)]
    results, wall = await fire_simultaneously(client, jobs)

    ok_ab = sum(1 for (d, *_), r in zip(plan, results) if d == "AB" and r.status == 201)
    ok_ba = sum(1 for (d, *_), r in zip(plan, results) if d == "BA" and r.status == 201)
    refused = [r for r in results if r.status == 409]
    levels = {l["warehouse_id"]: l for l in (await must(
        client, "GET", f"/stock?product_id={pid}", 200, "read stock"))["items"]}
    a_qty, b_qty = levels[a_id]["available_qty"], levels[b_id]["available_qty"]
    exp_a, exp_b = a0 - qty_ab * ok_ab + qty_ba * ok_ba, b0 + qty_ab * ok_ab - qty_ba * ok_ba
    history = (await must(client, "GET", f"/transfers?product_id={pid}&limit=500", 200,
                          "read transfers"))["total"]
    legs = (await must(client, "GET", f"/movements?product_id={pid}&ref_type=TRANSFER&limit=500", 200,
                       "read movements"))["total"]
    recon = await must(client, "GET", "/stock/reconcile", 200, "reconcile")
    locks = [r for r in results if is_lock_failure(r)]

    report.append(f"  product {pid}, warehouses A={a_id} (start {a0}) and B={b_id} (start {b0}), "
                  f"{n_transfers} simultaneous transfers")
    report.append(f"  plan         {n_ab} x A->B qty {qty_ab},  {n_transfers - n_ab} x B->A qty {qty_ba}")
    report.append(f"  responses    {breakdown(results)}   (A->B ok {ok_ab}, B->A ok {ok_ba})")
    report.append(f"  latency ms   {latency_line(results, wall)}")
    report.append(f"  final stock  A={a_qty}  B={b_qty}  total={a_qty + b_qty}  (expected total {total})")

    return [
        Check(f"total physical stock conserved at exactly {total}", a_qty + b_qty == total,
              f"A={a_qty} B={b_qty} sum={a_qty + b_qty}"),
        Check("no warehouse went negative", a_qty >= 0 and b_qty >= 0, f"A={a_qty} B={b_qty}"),
        Check("final balances match the successful transfers", (a_qty, b_qty) == (exp_a, exp_b),
              f"actual A={a_qty} B={b_qty}, expected A={exp_a} B={exp_b}"),
        Check("every response was 201 or a clean INSUFFICIENT_STOCK 409",
              all(r.status == 201 or (r.status == 409 and error_code(r) == "INSUFFICIENT_STOCK")
                  for r in results),
              f"{dict(Counter((r.status, error_code(r)) for r in results))}"),
        Check("at least one transfer was correctly refused (source ran dry)", len(refused) >= 1,
              f"{len(refused)} refused"),
        Check("transfer history matches successes", history == ok_ab + ok_ba,
              f"{history} transfers recorded vs {ok_ab + ok_ba} successes"),
        Check("two ledger movements per transfer (atomic pair)", legs == 2 * (ok_ab + ok_ba),
              f"{legs} movements vs {2 * (ok_ab + ok_ba)} expected"),
        Check("global ledger reconciliation shows zero drift", recon["consistent"] and not recon["drift"],
              f"drift: {recon['drift'][:2]}"),
        Check("zero 'database is locked' / 5xx / transport failures", not locks,
              f"{len(locks)} failures: {[(r.status, r.text[:80]) for r in locks[:3]]}"),
    ]


# ------------------------------------------------------------------------------ main
def render(title: str, lines: List[str], checks: List[Check]) -> None:
    print("-" * WIDTH)
    print(f" {title}")
    print("-" * WIDTH)
    for line in lines:
        print(line)
    print()
    for c in checks:
        mark = "PASS" if c.passed else "FAIL"
        print(f"  [{mark}] {c.name}" + ("" if c.passed else f"\n         -> {c.detail}"))
    print()


async def run(args) -> int:
    limits = httpx.Limits(max_connections=max(200, args.requests * 2), max_keepalive_connections=200)
    async with httpx.AsyncClient(base_url=args.base_url, timeout=httpx.Timeout(args.timeout),
                                 limits=limits) as client:
        health = await call(client, "GET", "/health")
        if health.status != 200:
            print(f"Cannot reach STOCKSENSE at {args.base_url} (status {health.status}: {health.text[:200]})")
            print("Start it with:  uvicorn main:app --port 8000")
            return 2
        print("=" * WIDTH)
        print(f" STOCKSENSE STRESS TEST   server {args.base_url}   journal_mode={health.body.get('journal_mode')}")
        print("=" * WIDTH)

        all_checks: List[Check] = []
        started = time.perf_counter()
        for rnd in range(1, args.rounds + 1):
            run_id = uuid.uuid4().hex[:8]
            suffix = f" (round {rnd}/{args.rounds})" if args.rounds > 1 else ""
            try:
                lines1: List[str] = []
                c1 = await phase_reservations(client, run_id, args.requests, args.stock, lines1)
                render(f"PHASE 1  Overselling race{suffix}", lines1, c1)
                lines2: List[str] = []
                c2 = await phase_transfers(client, run_id, args.transfers, lines2)
                render(f"PHASE 2  Transfer race{suffix}", lines2, c2)
            except SetupError as exc:
                print(f"SETUP FAILED: {exc}")
                return 2
            all_checks += c1 + c2

    passed = sum(c.passed for c in all_checks)
    ok = passed == len(all_checks)
    print("=" * WIDTH)
    print(f" SUMMARY  {passed}/{len(all_checks)} checks passed   rounds={args.rounds}   "
          f"elapsed {time.perf_counter() - started:.1f}s")
    print(f" RESULT   {'PASS: no overselling, no lost or invented stock, no lock crashes' if ok else 'FAIL'}")
    print("=" * WIDTH)
    return 0 if ok else 1


def main() -> None:
    p = argparse.ArgumentParser(description="STOCKSENSE concurrency stress test")
    p.add_argument("--base-url", default="http://127.0.0.1:8000")
    p.add_argument("--requests", type=int, default=50, help="simultaneous reservations (default 50)")
    p.add_argument("--stock", type=int, default=10, help="starting available_qty (default 10)")
    p.add_argument("--transfers", type=int, default=20, help="simultaneous transfers (default 20)")
    p.add_argument("--rounds", type=int, default=1, help="repeat both phases with fresh data (default 1)")
    p.add_argument("--timeout", type=float, default=30.0, help="per-request timeout seconds")
    args = p.parse_args()
    if args.requests <= args.stock:
        p.error("--requests must exceed --stock, otherwise nothing can fail")
    try:
        sys.exit(asyncio.run(run(args)))
    except httpx.HTTPError as exc:
        print(f"Connection problem: {exc}")
        sys.exit(2)


if __name__ == "__main__":
    main()

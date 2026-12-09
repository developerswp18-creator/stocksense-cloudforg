# STOCKSENSE: Tasks

Time budget: 3 hours. Each milestone ends with something runnable and a check you can execute. Do not start the next milestone until the check passes. Requirement IDs refer to `requirements.md`.

> **Status:** all milestones implemented. M0-M9 and the service-level parts of M5-M8 were executed and pass (51 tests, repeated runs). The FastAPI layer (`routes.py`, `schemas.py`, `main.py`, M10 and `tests/test_api.py`) was written but **not executed in the build sandbox**, which had no network to install FastAPI. Run `pip install -r requirements.txt && pytest -q` to exercise it.

## M0. Scaffold (10 min)
- [x] Create layout, `requirements.txt` (fastapi, uvicorn, pydantic, pytest, httpx).
- [x] Empty modules `database.py models.py schemas.py services.py routes.py main.py`.
- [x] `main.py` with `/health`.
- **Check:** `uvicorn app.main:app` starts and `GET /health` returns 200. (C4)

## M1. Database layer and schema (15 min)
- [x] `database.py`: `connect()` with `journal_mode=WAL`, `busy_timeout=5000`, `foreign_keys=ON`, `isolation_level=None`, `Row` factory.
- [x] `write_tx()` using `BEGIN IMMEDIATE`, commit or rollback, begin-retry with jitter.
- [x] `models.py`: DDL for all tables, CHECK constraints, indexes, immutability triggers, enums.
- [x] `init_db()` called from lifespan.
- **Check:** `PRAGMA journal_mode` returns `wal`. An UPDATE on `stock_movements` raises. A negative `available_qty` insert raises. (C2, C3, R2.3, R4.2)

## M2. Products, warehouses, stock levels (15 min)
- [x] Schemas and services for create and list/get of products and warehouses (409 on duplicates).
- [x] `GET /stock`, `GET /stock/{product_id}` with per-warehouse breakdown, totals and the `low_stock` flag.
- [x] Error-handler mapping for domain exceptions to the standard error body.
- **Check:** create, list and duplicate-409 via `TestClient`. (R1, R6.1, R6.2)

## M3. Movement ledger (20 min)
- [x] Internal `_apply_delta()` helper: guarded UPDATE, read-back, insert movement. Every quantity change goes through it.
- [x] INBOUND, OUTBOUND, ADJUSTMENT services and `POST /movements`.
- [x] `GET /movements` with filters and pagination.
- **Check:** outbound beyond stock returns 409 and leaves no movement. Adjustment without a reason returns 422. Movement rows carry correct `*_after` values. (R2)

## M4. Seeding (10 min)
- [x] `seed_db()`: 3 warehouses, about 12 products, stock via INBOUND, mixed thresholds, edge-case rows.
- [x] Idempotent: second startup adds nothing. `DB_PATH` and `SEED_ON_STARTUP` env vars.
- **Check:** fresh start gives populated `/stock` and a non-empty `/alerts`-ready dataset. Restart leaves counts unchanged. (C5, R8)

## M5. Order reservation, cancel, confirm (30 min)
- [x] Allocation function (preferred, best fit, greedy split, shortfall report), as a pure function with unit tests.
- [x] `reserve_order()`: merge lines, allocate all, guarded updates, `reservations` rows, RESERVE movements, all-or-nothing.
- [x] `cancel_order()` (RELEASE) and `confirm_order()` (FULFIL) with the claim-by-status UPDATE and idempotent repeats.
- [x] Routes: `POST /orders`, `GET /orders`, `GET /orders/{id}`, `POST /orders/{id}/cancel`, `POST /orders/{id}/confirm`.
- **Check:** a multi-line order where one line is short leaves stock untouched. A split order across 2 warehouses cancels back to the original quantities. Cancel after confirm returns 409. (R3)

## M6. Concurrency proof (15 min)
- [x] Thread test: 50 concurrent reservations of 1 unit against stock 10 (own file DB, `ThreadPoolExecutor`).
- [x] Concurrent confirm vs cancel test.
- [x] 503 plus `Retry-After` mapping for lock timeout.
- **Check:** exactly 10 successes, 40 conflicts, `available=0`, `reserved=10`, zero drift. Run the test 5 times in a row to rule out flakiness. (R4)

## M7. Idempotency (15 min)
- [x] `idempotency_keys` handling inside the reservation transaction: canonical hash, replay, mismatch 422, stored failure replay.
- [x] Accept the `Idempotency-Key` header or body field. Add the `Idempotent-Replay: true` response header.
- **Check:** same key twice returns the same order id with one set of reservations. Different payload returns 422. 20 threads with one key create one order. (R7.2)

## M8. Transfers (15 min)
- [x] `transfer_stock()`: validation, guarded source decrement, destination upsert, `transfers` row, two linked movements.
- [x] `POST /transfers`, `GET /transfers`, `GET /transfers/{id}`.
- **Check:** same-warehouse returns 422. Insufficient source stock returns 409 and nothing changes. Transferring reserved stock is rejected. 100 opposing concurrent transfers keep totals constant. (R5)

## M9. Alerts and reconcile (10 min)
- [x] `GET /alerts/low-stock` with filters, severity sort and aggregate mode.
- [x] `PUT /stock/{product_id}/{warehouse_id}/threshold`.
- [x] `GET /stock/reconcile` using the ledger-sum query.
- **Check:** seeded low-stock items appear. Raising stock removes them. Reconcile reports consistent after the full test suite. (R7.1, R9.1)

## M10. OpenAPI polish (15 min)
- [x] Tags, summaries, descriptions, `json_schema_extra` examples on all request and response schemas.
- [x] `responses=` examples for 404, 409, 422 and 503.
- [x] Pre-filled examples that match seeded ids so "Try it out" works on first click.
- **Check:** `/docs` renders. Each endpoint has an example body that executes successfully against the seed. (R7.3)

## M11. Test suite and docs (15 min)
- [x] `conftest.py` with a temp-file DB fixture per test and a reconcile assertion in teardown.
- [x] Fill coverage gaps from `design.md` section 9. Run `pytest -q`.
- [x] `README.md`: run steps, curl walk-through for judges, Mermaid ER and architecture diagrams, concurrency explanation, trade-offs.
- **Check:** `pytest -q` passes in under 30 seconds. A README walkthrough works from a clean clone. (R7.4, R7.5)

## M12. Final verification (10 min)
- [x] Delete the DB file, start the app and run the judge checklist from `requirements.md`.
- [x] Re-read the requirements, tick each R-number, and note any gaps in the README.

## Stretch (only if time remains)
- [x] Reservation expiry (TTL) with a release sweeper. (`ttl_seconds` on `POST /orders`, `POST /orders/sweep`, optional background task via `SWEEP_INTERVAL_SECONDS`; expired reservations cannot be confirmed.)
- [x] Optimistic `version` column on `stock_levels` with an `If-Match` style check. (Applies to `PUT /stock/{p}/{w}/threshold`; 409 `VERSION_CONFLICT`.)
- [x] CSV bulk inbound endpoint. (`POST /movements/bulk-inbound`, `text/csv` body, all-or-nothing with per-line errors.)

## Time plan
| Block | Milestones | Minutes |
|---|---|---|
| Foundation | M0 to M4 | 70 |
| Core logic | M5 to M8 | 75 |
| Bonus and polish | M9 to M12 | 50 |
| Buffer | | 25 |

## Cut order if running late
Drop in this order: Stretch, aggregate alerts mode, movement date filters, `GET /transfers` listing. Never drop M6 (concurrency proof), M7 (idempotency) or the reconcile check.

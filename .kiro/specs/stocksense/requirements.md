# STOCKSENSE: Requirements

Intelligent multi-warehouse inventory engine. Backend only. Scoring: problem solving (35%), working core logic (25%), algorithmic quality (25%), edge cases and concurrency (15%).

## Glossary
- **Stock level**: row per (product, warehouse) holding `available_qty` and `reserved_qty`.
- **Movement**: immutable ledger row describing one change to a stock level.
- **Reservation**: quantity moved from `available_qty` to `reserved_qty` on behalf of an order.
- **Fulfil (confirm)**: reserved stock leaves the warehouse (`reserved_qty` decreases, nothing returns to available).
- **Release**: reserved stock returns to `available_qty`.

## Technical constraints (mandatory)
- C1. Python 3.11+, FastAPI, SQLite (stdlib `sqlite3`).
- C2. On every connection: `PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000; PRAGMA foreign_keys=ON;`.
- C3. Every mutating operation runs in one atomic transaction that takes the write lock up front (`BEGIN IMMEDIATE`) and uses guarded conditional updates. Concurrent requests must never oversell.
- C4. Modules: `database.py`, `models.py`, `schemas.py`, `services.py`, `routes.py`, `seed.py`, `main.py`.
- C5. On startup the app creates the schema and seeds sample data if the database is empty. Seeding is idempotent.
- C6. No UI.

## Functional requirements

### R1. Products and warehouses
- R1.1 Create and list products (`sku` unique, `name`, optional `description`, `unit`).
- R1.2 Create and list warehouses (`code` unique, `name`, `location`).
- R1.3 Each (product, warehouse) pair has at most one stock level with `available_qty >= 0`, `reserved_qty >= 0` and `reorder_threshold >= 0`. A stock level is created on first use or by seeding.
- R1.4 Duplicate `sku` or `code` returns 409.

### R2. Stock movements and audit history
- R2.1 Record INBOUND (adds to available), OUTBOUND (removes from available), and ADJUSTMENT (signed delta with a mandatory reason).
- R2.2 Every change to any quantity, including reservations, releases, fulfilments and transfers, writes a movement row in the same transaction as the quantity change.
- R2.3 Movements are immutable. The database rejects UPDATE and DELETE on the movements table (triggers).
- R2.4 Each movement stores `available_delta`, `reserved_delta`, resulting `available_after` and `reserved_after`, `type`, `reason`, `reference` (order or transfer id) and `created_at`.
- R2.5 Operations that would make a quantity negative are rejected with 409 and change nothing.
- R2.6 Movement history is queryable by product, warehouse, type and date range, with pagination.

### R3. Order reservation
- R3.1 `POST /orders` with N lines (product, qty) reserves stock, optionally with a `preferred_warehouse_id`.
- R3.2 Reservation is all-or-nothing across lines. If any line cannot be satisfied, nothing is reserved and the response lists the shortfall per line.
- R3.3 A line may be allocated across several warehouses when no single warehouse can cover it. The allocation per warehouse is stored and returned.
- R3.4 Order states: `RESERVED -> CONFIRMED` (fulfil) or `RESERVED -> CANCELLED` (release). Every other transition returns 409, including repeating one (cancel a cancelled order, confirm a confirmed one, cancel a fulfilled one, confirm a cancelled one). Stock moves exactly once. An unknown order returns 404. Safe retries of order *creation* use the idempotency key (R7.2).
- R3.5 Cancel releases exactly the quantities and warehouses that were reserved. Confirm consumes them.
- R3.6 Validation: qty is an integer >= 1, at least one line, no more than 100 lines, duplicate products in one order are merged, unknown products return 404.

### R4. Overselling prevention
- R4.1 N simultaneous requests for the same stock never reserve more than `available_qty`.
- R4.2 Invariant at all times: `available_qty >= 0` and `reserved_qty >= 0`, enforced by CHECK constraints as the last line of defence.
- R4.3 A concurrency test (threads against one database file) proves R4.1.
- R4.4 Lock contention returns a retry or 503 with `Retry-After` after the busy timeout. It never returns partial state.

### R5. Warehouse transfers
- R5.1 `POST /transfers` moves qty of a product from warehouse A to B atomically.
- R5.2 Source and destination must differ (400 `BAD_REQUEST`). Source needs enough `available_qty`. Reserved stock cannot be transferred.
- R5.3 Two linked movements (TRANSFER_OUT, TRANSFER_IN) share a `transfer_id`. Total quantity across warehouses is unchanged.
- R5.4 Concurrent opposing transfers (A to B and B to A) cannot deadlock or corrupt quantities.

### R6. REST API
| Area | Endpoints |
|---|---|
| Products | `POST/GET /products`, `GET /products/{id}` |
| Warehouses | `POST/GET /warehouses`, `GET /warehouses/{id}` |
| Stock | `GET /stock` (filter by product, warehouse), `GET /stock/{product_id}` (per-warehouse breakdown plus totals), `PUT /stock/{product_id}/{warehouse_id}/threshold` |
| Movements | `POST /movements` (inbound, outbound, adjustment), `GET /movements` |
| Orders | `POST /orders` (reserve), `GET /orders/{id}`, `GET /orders`, `POST /orders/{id}/cancel`, `POST /orders/{id}/confirm` |
| Transfers | `POST /transfers`, `GET /transfers`, `GET /transfers/{id}` |
| Alerts | `GET /alerts/low-stock` |
| Ops | `GET /health`, `GET /stock/reconcile` |

- R6.1 Consistent error body: `{"error": {"code": "...", "message": "...", "details": {...}}}`.
- R6.2 Status codes: 201 created, 200 ok, 400 bad request (same-warehouse transfer), 404 not found, 409 conflict (insufficient stock, bad state, duplicate, version conflict), 422 validation (non-positive or non-integer quantities, missing reason), 503 lock contention.
- R6.4 Unrecognised filter values (`type`, `ref_type`, malformed or inverted `date_from`/`date_to`) return 422, never a silent empty list. Free-text fields are length-bounded in the service layer as well as the HTTP schema.
- R6.3 Filtering or querying by a product, warehouse, order or transfer id that does not exist returns 404, never an empty 200. Ids outside the 64-bit range are treated as not found (never a 500).

### R7. Bonus features (all required)
- R7.1 **Low-stock alerts**: a stock level is low when `available_qty <= reorder_threshold`. `GET /alerts/low-stock` lists them, with an optional per-product aggregate view. Stock responses carry a `low_stock` flag.
- R7.2 **Idempotent reservations**: `POST /orders` accepts an `Idempotency-Key` header or `idempotency_key` field.
  - Same key and same payload returns the original order (same id and allocations, current status) with 200 and the header `Idempotent-Replay: true`, and reserves nothing new.
  - Same key and different payload returns 422.
  - Concurrent duplicates with the same key produce exactly one order.
  - A failed (insufficient stock) result is also replayed, as a deterministic response.
- R7.3 **OpenAPI/Swagger** at `/docs` with request and response examples on every endpoint, tags, and descriptions.
- R7.4 **Unit and integration tests** (pytest): service logic, API, idempotency, concurrency, transfers and the movement-ledger invariant.
- R7.5 **ER and architecture diagrams** (Mermaid) in `design.md` and `README.md`.

### R8. Seed data
- R8.1 At least 3 warehouses (for example Mumbai, Delhi, Bengaluru), at least 12 realistic products, and varied stock including several items intentionally at or below threshold and one product with zero stock in one warehouse.
- R8.2 Seed stock is written through INBOUND movements, so the ledger reconciles from the first boot.
- R8.3 `SEED_ON_STARTUP=true` by default. A `--reset` option or `DB_PATH` env var points at another database.

### R9. Integrity and observability
- R9.1 `GET /stock/reconcile` verifies, for every stock level, that `SUM(movement deltas) == current quantities`, and reports any drift.
- R9.2 Structured log line per mutation with request id, operation and outcome.

## Out of scope
Authentication, UI, multi-currency or pricing, backorders, partial fulfilment of orders.

## Stretch features (implemented)
- S1. Reservation expiry: optional `ttl_seconds` on `POST /orders`. `POST /orders/sweep` (and an optional background task, `SWEEP_INTERVAL_SECONDS`) releases expired reservations. An expired reservation cannot be confirmed.
- S2. Optimistic locking: `stock_levels.version` increments on every change. `PUT .../threshold` honours `If-Match: <version>` and returns 409 `VERSION_CONFLICT` for stale writers.
- S3. `POST /movements/bulk-inbound` accepts CSV (`sku,warehouse_code,quantity,reason`), all-or-nothing, reporting every bad line.

## Acceptance checklist for judges
1. `uvicorn main:app` starts with seeded data and no manual steps.
2. `/docs` shows examples and every endpoint is runnable.
3. A 50-thread race against stock of 10 yields exactly 10 reserved units.
4. A repeated `Idempotency-Key` creates one order.
5. A transfer is all-or-nothing and `/stock/reconcile` reports zero drift after the whole test run.

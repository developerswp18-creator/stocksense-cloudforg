# STOCKSENSE: Multi-Warehouse Inventory Engine

FastAPI + SQLite (WAL). Oversell-proof reservations, immutable stock ledger, atomic transfers, idempotent orders, low-stock alerts.

Design docs: [`requirements.md`](.kiro/specs/stocksense/requirements.md), [`design.md`](.kiro/specs/stocksense/design.md), [`tasks.md`](.kiro/specs/stocksense/tasks.md).

## Run

```bash
pip install -r requirements.txt
uvicorn main:app            # or: uvicorn app.main:app
```

Open **http://localhost:8000/docs**. Sample data (3 warehouses, 12 products, 36 stock levels) is seeded automatically on first start. Every example body in Swagger works against it.

| Env var | Default | Meaning |
|---|---|---|
| `DB_PATH` | `stocksense.db` | SQLite file |
| `SEED_ON_STARTUP` | `true` | Seed only if the DB has no products |
| `SWEEP_INTERVAL_SECONDS` | off | If set, a background task releases expired reservations at this interval |

Delete `stocksense.db*` to reset, or run `python -m app.seed --reset`. Dependencies are pinned in `requirements.txt` (Python 3.11+).

## Tests

```bash
pytest -q          # service, concurrency and (if FastAPI is installed) API tests
```

## Stress test (live server)

`stress_test.py` fires real concurrent HTTP requests at a running server and prints a report.

```bash
uvicorn main:app --port 8000                 # terminal 1  (add --workers 4 to stress cross-process locking)
python stress_test.py                        # terminal 2  (needs: pip install httpx)
python stress_test.py --rounds 10            # repeat with fresh data to rule out flakiness
```

- **Phase 1**: fresh product with stock 10, 50 simultaneous reservations (qty 1, unique idempotency keys). Expects exactly 10 x `201`, 40 x `409 INSUFFICIENT_STOCK`, `available_qty=0`, `reserved_qty=10`, zero lock errors.
- **Phase 2**: 20 simultaneous two-way transfers on a 60/40 split. Expects total stock exactly 100, balances matching the successful transfers, matching history and ledger, zero drift.
- Exit code `0` pass, `1` check failed, `2` server unreachable or setup problem.

## 60-second judge walkthrough

```bash
# stock of product 7 (Wireless Mouse): MUM 40, DEL 30, BLR 25
curl localhost:8000/stock/7

# reserve 60: no single warehouse has 60, so it is split (largest first). Idempotent via header.
curl -X POST localhost:8000/orders -H 'Content-Type: application/json' -H 'Idempotency-Key: demo-1' \
  -d '{"customer_ref":"BULK-7","lines":[{"product_id":7,"qty":60}]}'
# repeat the exact command: HTTP 200 + header Idempotent-Replay: true, same order id, nothing reserved twice

# all-or-nothing: second line is impossible, so nothing is reserved; the 409 lists every shortfall
curl -X POST localhost:8000/orders -H 'Content-Type: application/json' \
  -d '{"lines":[{"product_id":1,"qty":1},{"product_id":10,"qty":500}]}'

curl -X POST localhost:8000/orders/1/cancel                 # releases exactly what was reserved
curl -X POST localhost:8000/transfers -H 'Content-Type: application/json' \
  -d '{"product_id":3,"from_warehouse_id":1,"to_warehouse_id":3,"qty":20}'
curl localhost:8000/alerts/low-stock
curl 'localhost:8000/movements?product_id=7'                # immutable audit trail
curl localhost:8000/stock/reconcile                         # {"consistent": true, ...}

# stretch features
curl -X POST localhost:8000/orders -H 'Content-Type: application/json' \
  -d '{"lines":[{"product_id":1,"qty":1}],"ttl_seconds":900}'  # reservation auto-expires; POST /orders/sweep releases it
printf 'sku,warehouse_code,quantity,reason\nLAP-PRO-14,MUM,10,PO-9001\n' | \
  curl -X POST localhost:8000/movements/bulk-inbound -H 'Content-Type: text/csv' --data-binary @-
curl -X PUT localhost:8000/stock/1/1/threshold -H 'If-Match: 1' -H 'Content-Type: application/json' \
  -d '{"reorder_threshold":12}'                              # 409 VERSION_CONFLICT if version moved on
```

## How overselling is prevented

1. Every write runs in `write_tx()`: `BEGIN IMMEDIATE` takes SQLite's write lock **before** the first read, so check-then-update cannot interleave with another writer. (A plain deferred `BEGIN` fails under load: two readers both try to upgrade and one gets `SQLITE_BUSY`.)
2. Each decrement is also `UPDATE ... WHERE available_qty + :delta >= 0`, and the row count is checked.
3. `CHECK (available_qty >= 0 AND reserved_qty >= 0)` is the last backstop.
4. WAL mode lets readers proceed during writes. `busy_timeout=5000` queues waiting writers. A timeout returns 503 + `Retry-After`.

`tests/test_concurrency.py` proves it with real threads against a file DB: 50 threads reserving 1 unit each from stock 10 produce exactly 10 orders and 40 `INSUFFICIENT_STOCK`. The same file covers idempotency-key races, confirm-vs-cancel races and opposing transfers. Replacing `BEGIN IMMEDIATE` with `BEGIN` makes all 8 fail.

## Architecture

```mermaid
flowchart LR
  Client --> R[routes.py<br/>HTTP + OpenAPI]
  R --> SC[schemas.py<br/>Pydantic]
  R --> S[services.py<br/>business rules]
  S --> D[database.py<br/>PRAGMAs, write_tx, seed]
  S --> M[models.py<br/>DDL, triggers]
  D --> DB[(SQLite WAL)]
  Seed[seed.py<br/>sample data via ledger] --> S
  Main[main.py<br/>lifespan: init + seed, error handlers] --> R
  Main --> Seed
```

## ER diagram

```mermaid
erDiagram
  PRODUCTS ||--o{ STOCK_LEVELS : "stocked as"
  WAREHOUSES ||--o{ STOCK_LEVELS : holds
  STOCK_LEVELS ||--o{ STOCK_MOVEMENTS : "audited by"
  ORDERS ||--|{ ORDER_LINES : contains
  ORDER_LINES ||--|{ RESERVATIONS : "allocated as"
  WAREHOUSES ||--o{ RESERVATIONS : "reserved at"
  PRODUCTS ||--o{ ORDER_LINES : "ordered in"
  TRANSFERS ||--|{ STOCK_MOVEMENTS : "produces 2"
  ORDERS ||--o| IDEMPOTENCY_KEYS : "deduplicated by"
  PRODUCTS { int id PK  text sku UK  text name }
  WAREHOUSES { int id PK  text code UK  text name }
  STOCK_LEVELS { int product_id PK,FK  int warehouse_id PK,FK  int available_qty  int reserved_qty  int reorder_threshold }
  STOCK_MOVEMENTS { int id PK  text type  int available_delta  int reserved_delta  int available_after  int reserved_after  text ref_type  int ref_id }
  ORDERS { int id PK  text status }
  ORDER_LINES { int id PK  int order_id FK  int product_id FK  int qty }
  RESERVATIONS { int id PK  int order_line_id FK  int warehouse_id FK  int qty }
  TRANSFERS { int id PK  int product_id FK  int from_warehouse_id FK  int to_warehouse_id FK  int qty }
  IDEMPOTENCY_KEYS { text key PK  text request_hash  int status_code  text response_json }
```

## Key algorithms

- **Allocation** (`services.allocate`): preferred warehouse if it covers the line, else best-fit single warehouse (smallest sufficient stock), else greedy split largest-first. Orders are all-or-nothing, and the 409 reports every short line.
- **Ledger invariant**: every movement stores `available_delta` and `reserved_delta`. `GET /stock/reconcile` checks `SUM(deltas) == current quantities` for every level. The test fixtures assert this after every test.
- **Order state machine**: `RESERVED -> CONFIRMED | CANCELLED`, claimed by `UPDATE ... WHERE status='RESERVED'`. Any repeat or opposite transition returns 409, so stock moves exactly once.
- **Idempotency**: key lookup, reservation and key insert share one transaction. Same key and same body replays the same order (current status) or the same failure. Same key and a different body returns 422.

## Trade-offs

- SQLite has one writer, so write throughput is bounded. For this domain, transactions are a few milliseconds and correctness comes first.
- A failed reservation replayed under the same idempotency key keeps returning 409 even after restocking. Use a new key to retry.
- Reservation expiry is lazy: an expired reservation keeps its stock reserved until the sweeper runs (it cannot be confirmed in the meantime). `If-Match` is supported on the threshold update only; quantity changes are already serialised by the write lock.

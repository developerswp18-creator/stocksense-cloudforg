# STOCKSENSE: Design

## 1. Approach in one paragraph
SQLite allows a single writer. We use that as the concurrency model instead of fighting it. Every mutating request opens a connection, runs `BEGIN IMMEDIATE` (taking the write lock before reading anything), performs its read-check-write sequence, and commits. Inside the lock, no other writer can interleave, so check-then-act races are impossible. As defence in depth, each decrement is also a guarded conditional `UPDATE ... WHERE available_qty >= :q` whose `rowcount` is verified, and CHECK constraints reject negative quantities. Readers use WAL snapshots and never block writers.

## 2. Stack and decisions
| Decision | Choice | Why | Alternative rejected |
|---|---|---|---|
| Framework | FastAPI | Free OpenAPI/Swagger with examples, Pydantic validation | Flask (manual docs) |
| DB access | stdlib `sqlite3`, hand-written SQL | Full control of `BEGIN IMMEDIATE`, no ORM transaction surprises, easy to reason about under time pressure | SQLAlchemy (implicit BEGIN is deferred, needs event-hook workarounds) |
| Locking | Pessimistic: `BEGIN IMMEDIATE` plus guarded UPDATE | Correct by construction, simple to test | Optimistic version column with retries (more retry code, same result on SQLite) |
| Sync endpoints | `def` routes (run in threadpool) | `sqlite3` is blocking. Threads give real contention for tests | async + aiosqlite |
| Connection | One per request, `isolation_level=None` (manual transactions) | Explicit `BEGIN IMMEDIATE`, no hidden transactions | Shared connection |

## 3. Architecture
```mermaid
flowchart LR
  Client --> R[routes.py<br/>HTTP, status codes, OpenAPI examples]
  R --> S[services.py<br/>business rules, transactions]
  S --> D[database.py<br/>connection, PRAGMAs, tx context, retry, seed]
  S --> M[models.py<br/>DDL, triggers, row mappers, enums]
  R --> SC[schemas.py<br/>Pydantic request/response]
  D --> DB[(SQLite WAL file)]
  Seed[seed.py<br/>sample data via ledger] --> S
  Main[main.py<br/>app factory, startup: init schema + seed, error handlers] --> R
  Main --> Seed
```
| Module | Responsibility |
|---|---|
| `database.py` | `connect()` applying PRAGMAs, `write_tx()` context manager (`BEGIN IMMEDIATE`, commit or rollback, bounded retry on `SQLITE_BUSY`), `read_conn()`, `init_db()` with column migrations |
| `models.py` | Schema DDL as strings, immutability triggers, enums (`MovementType`, `OrderStatus`), migration list |
| `seed.py` | Sample warehouses, products and stock (written through the ledger), `seed_db()`, CLI `python -m app.seed [--reset]` |
| `schemas.py` | Pydantic models with `json_schema_extra` examples |
| `services.py` | All business logic. Each public function takes a connection or opens `write_tx()`. No HTTP types |
| `routes.py` | One `APIRouter` per area, maps domain exceptions to HTTP |
| `main.py` | FastAPI app, lifespan hook (init, seed, optional expiry sweeper), exception handlers, `/health` |

Domain exceptions (in `services.py`): `NotFound`, `InsufficientStock(details)`, `InvalidState`, `Conflict`, `IdempotencyMismatch`.

## 4. ER diagram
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

  PRODUCTS { int id PK  text sku UK  text name  text description  text unit }
  WAREHOUSES { int id PK  text code UK  text name  text location }
  STOCK_LEVELS { int product_id PK,FK  int warehouse_id PK,FK  int available_qty  int reserved_qty  int reorder_threshold  text updated_at }
  STOCK_MOVEMENTS { int id PK  int product_id FK  int warehouse_id FK  text type  int available_delta  int reserved_delta  int available_after  int reserved_after  text reason  text ref_type  int ref_id  text created_at }
  ORDERS { int id PK  text status  text customer_ref  text created_at  text updated_at }
  ORDER_LINES { int id PK  int order_id FK  int product_id FK  int qty }
  RESERVATIONS { int id PK  int order_line_id FK  int warehouse_id FK  int qty }
  TRANSFERS { int id PK  int product_id FK  int from_warehouse_id FK  int to_warehouse_id FK  int qty  text note  text created_at }
  IDEMPOTENCY_KEYS { text key PK  text request_hash  int status_code  text response_json  int order_id  text created_at }
```

### Key constraints
- `stock_levels`: `PRIMARY KEY (product_id, warehouse_id)`, `CHECK (available_qty >= 0)`, `CHECK (reserved_qty >= 0)`, `CHECK (reorder_threshold >= 0)`.
- `stock_movements`: `CHECK (type IN ('INBOUND','OUTBOUND','ADJUSTMENT','RESERVE','RELEASE','FULFIL','TRANSFER_OUT','TRANSFER_IN'))`. Triggers `BEFORE UPDATE` and `BEFORE DELETE` call `RAISE(ABORT, 'stock_movements is immutable')`. Index on `(product_id, warehouse_id, created_at)` and on `(ref_type, ref_id)`.
- `orders.status CHECK IN ('RESERVED','CONFIRMED','CANCELLED')`.
- `reservations.qty > 0`, `transfers.qty > 0`, `transfers CHECK (from_warehouse_id <> to_warehouse_id)`.
- Partial index for alerts: `stock_levels(available_qty, reorder_threshold)`.

### Movement semantics (ledger deltas)
| Type | available_delta | reserved_delta |
|---|---|---|
| INBOUND | +q | 0 |
| OUTBOUND | -q | 0 |
| ADJUSTMENT | ±q | 0 |
| RESERVE | -q | +q |
| RELEASE | +q | -q |
| FULFIL | 0 | -q |
| TRANSFER_OUT | -q | 0 |
| TRANSFER_IN | +q | 0 |

Invariant (checked by `/stock/reconcile`): for each stock level, `SUM(available_delta) = available_qty` and `SUM(reserved_delta) = reserved_qty`. Any bug that changes quantity without a ledger row shows up as drift.

## 5. Concurrency design
```python
@contextmanager
def write_tx():
    conn = connect()                 # WAL, busy_timeout=5000, foreign_keys=ON
    try:
        conn.execute("BEGIN IMMEDIATE")   # blocks (up to 5s) until we own the write lock
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK"); raise
    finally:
        conn.close()
```
- `BEGIN IMMEDIATE` avoids the classic deferred-transaction failure where two readers both try to upgrade to a writer and one gets `SQLITE_BUSY` immediately (no busy_timeout applies to upgrade deadlocks).
- `busy_timeout=5000` makes waiting writers queue. If they still time out, `OperationalError: database is locked` is mapped to 503 plus `Retry-After: 1`. `write_tx` additionally retries the *begin* step up to 3 times with jitter, and never retries after the body has run.
- Because the lock is held for the whole read-check-write, there is no lost update and no deadlock (a single lock has no lock-order cycles). Opposing transfers serialise. Items are still processed in sorted `(product_id, warehouse_id)` order so the logic stays correct if the DB is ever swapped for a row-locking engine.
- Guarded decrement, always used even though the lock already protects us:
  ```sql
  UPDATE stock_levels
     SET available_qty = available_qty - :q, reserved_qty = reserved_qty + :q, updated_at = :now
   WHERE product_id = :p AND warehouse_id = :w AND available_qty >= :q;
  -- rowcount == 0  =>  InsufficientStock (rolls back the whole transaction)
  ```
- Transactions are short: no network calls and no sleeps inside them.

## 6. Core algorithms

### 6.1 Reservation allocation (per order line)
Goal: satisfy the line from the fewest warehouses, preferring the caller's warehouse, with deterministic output.
1. Read all stock levels for the product with `available_qty > 0` (inside the write transaction).
2. If `preferred_warehouse_id` is set and it alone covers qty, use it.
3. Else if any single warehouse covers qty, choose the *best fit* (smallest `available_qty >= qty`, tie-break by lowest warehouse id). This keeps large stocks intact for large orders and reduces fragmentation.
4. Else split greedily: sort warehouses by `available_qty` descending (tie by id), take `min(remaining, available)` from each until covered. Largest-first minimises the number of shipments.
5. If the total available across warehouses < qty, record a shortfall `{product_id, requested, available}`.

If any line has a shortfall, raise `InsufficientStock` with all shortfalls (a full report, not just the first) and roll back. Lines are merged by product first so two lines of one product cannot double-count stock. Complexity is O(L · W log W) for L lines and W warehouses.

For each allocation: guarded UPDATE, insert `reservations` row, insert RESERVE movement.

### 6.2 Order lifecycle
```mermaid
stateDiagram-v2
  [*] --> RESERVED: POST /orders
  RESERVED --> CONFIRMED: confirm (FULFIL: reserved -= q)
  RESERVED --> CANCELLED: cancel (RELEASE: available += q, reserved -= q)
  CONFIRMED --> [*]: any further confirm/cancel = 409
  CANCELLED --> [*]: any further confirm/cancel = 409
```
Transition is claimed with `UPDATE orders SET status=:new WHERE id=:id AND status='RESERVED'`. If `rowcount == 0`, the order is already terminal, so the call is a 409 `InvalidState` (a repeat of the same transition included). Of any number of concurrent confirm and cancel calls exactly one wins and stock moves once. Releasing and fulfilling iterate the stored `reservations`, so quantities always match what was reserved, with the reserved-side guarded by `reserved_qty >= :q`.

### 6.3 Idempotent reservation
Within the same `BEGIN IMMEDIATE` transaction as the reservation:
1. Compute `request_hash = sha256(canonical_json(lines sorted by product_id, preferred_warehouse_id, customer_ref))`.
2. `SELECT` the key. If found: hash equal means return the stored `response_json` and status (replay). Hash different means `IdempotencyMismatch` (422).
3. If not found: run the reservation, then insert the key row with the response. For an `InsufficientStock` failure, the order work is rolled back, but the key and the 409 response are stored in a second small write so the failure replays deterministically.
4. Because the check and insert happen under the write lock, concurrent duplicates serialise: the second sees the first's row. The `PRIMARY KEY` on `key` is a final backstop.

### 6.4 Transfer
One `write_tx`: validate `from != to`, both warehouses and the product exist. Guarded `UPDATE` on source (`available_qty >= q`). Upsert the destination row (`INSERT ... ON CONFLICT DO UPDATE`). Insert the `transfers` row, then TRANSFER_OUT and TRANSFER_IN movements with `ref_type='TRANSFER'`. Any failure rolls everything back, so there is never a half-moved state.

### 6.5 Movements
- INBOUND: upsert the stock level, `available += q`.
- OUTBOUND: guarded decrement of available.
- ADJUSTMENT: signed delta, `reason` required. A negative delta is guarded so available cannot go below zero.
- All three write the movement with `available_after` and `reserved_after` read back in the same transaction.

### 6.6 Low stock
`low_stock = available_qty <= reorder_threshold` (computed in SQL, not stored, so it cannot go stale). `GET /alerts/low-stock?warehouse_id=&product_id=&aggregate=true` returns items sorted by severity: `deficit = threshold - available`, descending. Aggregate mode sums across warehouses against the summed threshold.

### 6.7 Reconcile
```sql
SELECT s.product_id, s.warehouse_id, s.available_qty, s.reserved_qty,
       COALESCE(SUM(m.available_delta),0) AS led_a, COALESCE(SUM(m.reserved_delta),0) AS led_r
FROM stock_levels s LEFT JOIN stock_movements m USING (product_id, warehouse_id)
GROUP BY s.product_id, s.warehouse_id
HAVING s.available_qty <> led_a OR s.reserved_qty <> led_r;
```
An empty result means `{"consistent": true}`.

## 7. API contract summary
Error shape: `{"error":{"code":"INSUFFICIENT_STOCK","message":"...","details":{"shortfalls":[{"product_id":3,"requested":10,"available":4}]}}}`.

Example `POST /orders` (header `Idempotency-Key: ord-1001`):
```json
{ "customer_ref": "CUST-42", "preferred_warehouse_id": 1,
  "lines": [ {"product_id": 1, "qty": 5}, {"product_id": 4, "qty": 2} ] }
```
Response 201:
```json
{ "id": 17, "status": "RESERVED",
  "lines": [ {"product_id": 1, "qty": 5, "allocations": [{"warehouse_id": 1, "qty": 5}]},
             {"product_id": 4, "qty": 2, "allocations": [{"warehouse_id": 2, "qty": 2}]} ] }
```
Every schema carries an `examples` block, and every route lists `responses={404:..., 409:..., 422:...}`.

## 8. Seeding
`seed_db()` runs in the startup lifespan when `products` is empty, inside one write transaction.
- Warehouses: `MUM` Mumbai, `DEL` Delhi, `BLR` Bengaluru.
- About 12 products across categories (for example laptops, phones, monitors, keyboards, cables, headsets, webcams, SSDs, routers) with SKUs such as `LAP-PRO-14`.
- Stock goes in through the normal `record_movement(INBOUND)` path so the ledger is complete. Thresholds are set per level. Deliberately seeded cases: two items at or below threshold, one product with 0 in one warehouse, one product whose stock is split so a large order must span warehouses.

## 9. Testing strategy
| Layer | Tests |
|---|---|
| Unit (services, temp DB file per test) | allocation (preferred, best fit, split, shortfall), merge duplicate lines, state transitions, adjustments, thresholds |
| Integration (`TestClient`) | each endpoint's status codes and error shape |
| Concurrency | 50 threads reserve 1 unit each from stock 10: exactly 10 succeed, 40 get 409, `available=0`, `reserved=10`. Concurrent confirm vs cancel on one order: exactly one wins. Opposing transfers A↔B 100 times: totals unchanged |
| Idempotency | replay returns the same order, mismatched payload returns 422, 20 threads with one key create one order |
| Integrity | after every test, `/stock/reconcile` shows no drift. UPDATE or DELETE on movements fails |

File-based temp DBs are used (not `:memory:`) so multiple connections and WAL behave as in production.

## 10. Edge cases handled
Zero or negative qty, oversized qty, empty orders, unknown ids, duplicate lines, same-warehouse transfer, transfer of reserved stock, cancel after confirm, double cancel, concurrent confirm and cancel, duplicate sku or code, reuse of an idempotency key with a different payload, a failed reservation leaving no partial state, lock timeout (503), integer overflow bounds (`qty <= 1_000_000`), and a stale or missing stock-level row (auto-created on inbound and transfer-in).

## 11. Project layout
```
stocksense-cloudforg/
  app/
    database.py  models.py  schemas.py  services.py  routes.py  main.py
  tests/  conftest.py  test_*.py
  requirements.txt  README.md
  .kiro/specs/stocksense/{requirements,design,tasks}.md
```
Run with `uvicorn app.main:app`. A root-level `main.py` shim is optional if the judges expect `uvicorn main:app`.

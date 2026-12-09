# STOCKSENSE: Design and Concurrency Guarantees

How the engine keeps stock correct when many requests hit it at once, and why we believe it.
Every claim below is backed by a named test or a query you can run (see [How to verify](#9-how-to-verify-every-claim)).

**Contents**
1. [Name mapping](#1-name-mapping) · 2. [Architecture](#2-architecture) · 3. [ER diagram](#3-er-diagram) ·
4. [Atomic reservation sequence](#4-atomic-reservation-and-how-locking-prevents-overselling) ·
5. [Reservation lifecycle](#5-reservation-lifecycle) · 6. [Concurrency control strategy](#6-concurrency-control-strategy) ·
7. [Invariants](#7-invariant-guarantees) · 8. [Algorithms and complexity](#8-algorithms-and-complexity) ·
9. [How to verify](#9-how-to-verify-every-claim) · 10. [Trade-offs and limits](#10-trade-offs-and-known-limits)

## 1. Name mapping

The brief uses some generic names. The code uses these:

| Brief | In the code | Why |
|---|---|---|
| `inventory` | `stock_levels` table | one row per (product, warehouse) |
| `FULFILLED` | order status `CONFIRMED` | `POST /orders/{id}/confirm` fulfils the order |
| `reservations` | `orders` + `order_lines` + `reservations` | an order has lines, and each line is allocated to one or more warehouses in `reservations` |

## 2. Architecture

```mermaid
flowchart LR
  Client --> R["routes.py<br/>HTTP, status codes, OpenAPI examples"]
  UI["static/index.html<br/>Command-Center dashboard, served at GET /"] --> R
  R --> SC["schemas.py<br/>Pydantic validation"]
  R --> S["services.py<br/>business rules, one transaction per request"]
  S --> D["database.py<br/>PRAGMAs, write_tx, read_conn"]
  S --> M["models.py<br/>DDL, CHECKs, triggers"]
  Seed["seed.py<br/>sample data through the ledger"] --> S
  Main["main.py<br/>startup: schema + seed, error handlers"] --> R
  Main --> Seed
  D --> DB[("SQLite file<br/>WAL mode")]
```

`services.py` never imports a web framework, so all business logic and all concurrency tests run without a server.

## 3. ER diagram

```mermaid
erDiagram
  PRODUCTS ||--o{ STOCK_LEVELS : "stocked as"
  WAREHOUSES ||--o{ STOCK_LEVELS : holds
  STOCK_LEVELS ||--o{ STOCK_MOVEMENTS : "audited by"
  ORDERS ||--|{ ORDER_LINES : contains
  PRODUCTS ||--o{ ORDER_LINES : "ordered in"
  ORDER_LINES ||--|{ RESERVATIONS : "allocated as"
  WAREHOUSES ||--o{ RESERVATIONS : "reserved at"
  TRANSFERS ||--|{ STOCK_MOVEMENTS : "writes two"
  ORDERS ||--o{ STOCK_MOVEMENTS : "writes"
  ORDERS ||--o| IDEMPOTENCY_KEYS : "deduplicated by"
  PRODUCTS ||--o{ TRANSFERS : moved
  WAREHOUSES ||--o{ TRANSFERS : "source or destination"

  PRODUCTS {
    int id PK
    text sku UK
    text name
    text description
    text unit
    text created_at
  }
  WAREHOUSES {
    int id PK
    text code UK
    text name
    text location
    text created_at
  }
  STOCK_LEVELS {
    int product_id PK,FK
    int warehouse_id PK,FK
    int available_qty "CHECK non-negative"
    int reserved_qty "CHECK non-negative"
    int reorder_threshold "CHECK non-negative"
    int version "optimistic If-Match"
    text updated_at
  }
  STOCK_MOVEMENTS {
    int id PK
    int product_id FK
    int warehouse_id FK
    text type "INBOUND OUTBOUND ADJUSTMENT RESERVE RELEASE FULFIL TRANSFER_OUT TRANSFER_IN"
    int available_delta
    int reserved_delta
    int available_after
    int reserved_after
    text reason
    text ref_type "ORDER or TRANSFER"
    int ref_id
    text created_at "immutable: UPDATE and DELETE blocked by triggers"
  }
  ORDERS {
    int id PK
    text status "RESERVED CONFIRMED CANCELLED"
    text customer_ref
    text expires_at "optional TTL"
    text created_at
    text updated_at
  }
  ORDER_LINES {
    int id PK
    int order_id FK
    int product_id FK
    int qty "CHECK positive"
  }
  RESERVATIONS {
    int id PK
    int order_line_id FK
    int warehouse_id FK
    int qty "CHECK positive"
  }
  TRANSFERS {
    int id PK
    int product_id FK
    int from_warehouse_id FK
    int to_warehouse_id FK
    int qty "CHECK positive, from differs from to"
    text note
    text created_at
  }
  IDEMPOTENCY_KEYS {
    text key PK
    text request_hash
    int status_code
    text response_json
    int order_id FK
    text created_at
  }
```

Constraints that matter for correctness:

- `stock_levels`: primary key `(product_id, warehouse_id)`, and `CHECK (available_qty >= 0 AND reserved_qty >= 0)`. The database itself refuses negative stock.
- `stock_movements`: `BEFORE UPDATE` and `BEFORE DELETE` triggers abort, so history is append-only even for someone with direct SQL access through the application connection.
- `transfers`: `CHECK (from_warehouse_id <> to_warehouse_id)`.
- `stock_movements` point at their order or transfer logically through `(ref_type, ref_id)` with no foreign key, so the ledger is never blocked by, or cascaded from, another table.
- `idempotency_keys.key` is the primary key, the final backstop against double-processing.

## 4. Atomic reservation, and how locking prevents overselling

Two clients race for the last unit. The write lock turns "check then update" into one indivisible step.

```mermaid
sequenceDiagram
    autonumber
    participant A as Client A
    participant B as Client B
    participant S as services.reserve_order
    participant DB as SQLite (WAL, one writer at a time)

    Note over DB: Stock level has available_qty 1 and reserved_qty 0
    A->>S: POST /orders for 1 unit
    B->>S: POST /orders for 1 unit
    S->>DB: [A] BEGIN IMMEDIATE
    DB-->>S: [A] write lock granted
    S->>DB: [B] BEGIN IMMEDIATE
    Note over DB,S: B waits for the lock (busy_timeout 5000 ms). B has read nothing yet.
    S->>DB: [A] SELECT available stock per warehouse
    DB-->>S: [A] warehouse 1 has 1 available
    S->>DB: [A] guarded UPDATE, only applies if available stays at or above 0
    DB-->>S: [A] 1 row changed
    S->>DB: [A] INSERT order, reservation, RESERVE movement
    S->>DB: [A] COMMIT (lock released)
    S-->>A: 201 Created
    DB-->>S: [B] write lock granted
    S->>DB: [B] SELECT available stock per warehouse
    DB-->>S: [B] nothing available
    S->>DB: [B] ROLLBACK
    S-->>B: 409 INSUFFICIENT_STOCK with shortfall details
    Note over DB: available_qty 0, reserved_qty 1, exactly one RESERVE movement
```

The important detail is step 4. `BEGIN IMMEDIATE` takes the write lock **before the first read**. With SQLite's default deferred `BEGIN`, both clients would read `available = 1`, both would try to upgrade to a write lock, and one would crash with `SQLITE_BUSY` (or, in other databases, both would succeed). We tested that failure: swapping `BEGIN IMMEDIATE` for `BEGIN` made all 8 service-level concurrency tests fail and the stress script report 48 server errors.

## 5. Reservation lifecycle

```mermaid
stateDiagram-v2
    [*] --> RESERVED : POST /orders
    RESERVED --> CONFIRMED : POST confirm
    RESERVED --> CANCELLED : POST cancel
    RESERVED --> CANCELLED : TTL expiry sweep
    CONFIRMED --> [*]
    CANCELLED --> [*]
    CONFIRMED : CONFIRMED (fulfilled)
    RESERVED : RESERVED (stock held)
```

| Transition | Stock effect | Ledger movement |
|---|---|---|
| create (`[*]` to `RESERVED`) | `available -q`, `reserved +q` at the allocated warehouses | `RESERVE` |
| `RESERVED` to `CONFIRMED` (fulfilled) | `reserved -q`. The goods leave the building. | `FULFIL` |
| `RESERVED` to `CANCELLED` | `available +q`, `reserved -q` at the same warehouses | `RELEASE` |

`CONFIRMED` and `CANCELLED` are terminal. Any further `confirm` or `cancel` (including repeating the same one) returns **409 `INVALID_STATE`**, an unknown order returns **404**, and an expired reservation cannot be confirmed. The transition is claimed with one conditional statement, `UPDATE orders SET status = ? WHERE id = ? AND status = 'RESERVED'`, so under any number of simultaneous confirm and cancel calls exactly one wins and stock moves once.

## 6. Concurrency control strategy

**Strategy: pessimistic locking at the database level, with defence in depth.**
Every mutating request runs inside `write_tx()`, one SQLite transaction opened with `BEGIN IMMEDIATE`.

| Layer | Mechanism | Stops |
|---|---|---|
| 1. Serialisation | `BEGIN IMMEDIATE` takes the single write lock before any read | check-then-act races, lost updates |
| 2. Guarded write | `UPDATE stock_levels SET available_qty = available_qty + :a, reserved_qty = reserved_qty + :r WHERE ... AND available_qty + :a >= 0 AND reserved_qty + :r >= 0`, row count checked | going negative even if layer 1 were bypassed |
| 3. Constraint | `CHECK (available_qty >= 0 AND reserved_qty >= 0)` | any other code path writing a negative |
| 4. State claim | `UPDATE orders ... WHERE status = 'RESERVED'` | double cancel, double confirm, confirm vs cancel races |
| 5. Idempotency | key lookup, reservation and key insert in the same transaction, key is a primary key | duplicate orders from retries or races |
| 6. Atomic rollback | any exception rolls back the whole transaction, including the first half of a transfer | partial updates |

**Why pessimistic, not optimistic.** The contended resource is a handful of hot rows (the last units of a popular product), and SQLite's write lock is database-wide anyway. An optimistic scheme (version column, retry on mismatch) would add retry loops and wasted work without admitting any extra parallelism. We keep an optimistic `version` only where it is useful to clients: `PUT /stock/{product}/{warehouse}/threshold` honours `If-Match: <version>` and answers 409 `VERSION_CONFLICT` to a stale writer.

**Settings (mandatory and applied on every connection):** `PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000; PRAGMA foreign_keys=ON; PRAGMA synchronous=NORMAL`.
- WAL lets readers proceed on a consistent snapshot while a writer commits, so `GET` endpoints never block on reservations.
- `busy_timeout=5000` makes a waiting writer queue for up to 5 seconds instead of failing immediately.
- If the lock is still not available, `write_tx` retries acquiring it twice with jittered back-off, then raises `LockTimeout`, which the API maps to **503 + `Retry-After: 1`**. The request body is never re-executed after it started, and no partial state is ever left behind.

**Deadlocks:** impossible by construction. There is one lock, taken once, at the start of each transaction, and never nested or upgraded, so there is no lock ordering to get wrong. (On a row-locking database such as PostgreSQL you would need to lock rows in a fixed order, see section 10.)

**Multi-process:** the lock lives in the database file, not in Python, so `uvicorn --workers N` is protected equally. `test_no_overselling_across_processes` runs 4 OS processes x 13 threads (52 requests) against 10 units and gets exactly 10 successes.

**Transactions are short:** no network calls, sleeps or user code run inside the lock, so the queue drains quickly.

**Fairness caveat:** SQLite's busy handler polls rather than queueing strictly first-come-first-served, so under extreme sustained load an individual waiter can lose repeatedly. The bound is the 5-second timeout, after which the caller gets a clean 503 and can retry safely (reservations carry an idempotency key for exactly this reason).

## 7. Invariant guarantees

Definitions per (product, warehouse): `physical = available_qty + reserved_qty`, the units physically in the building. `available_qty` can be sold or moved, `reserved_qty` is held for open orders.

| # | Invariant | Enforced by | Checked by |
|---|---|---|---|
| I1 | `available_qty >= 0` and `reserved_qty >= 0` always | layer 2 guard and layer 3 `CHECK` | `test_edge10_db_constraints_reject_negative_quantities_outright` |
| I2 | **`available_qty + reserved_qty = physical stock`**: reserve and release never change `physical`. Only real events do (receipt, shipment, adjustment, fulfilment). | each operation's deltas, table below | `test_edge10_*`, the SQL query in section 9 |
| I3 | **Ledger equality**: for every level, the sum of `available_delta` equals `available_qty`, and the sum of `reserved_delta` equals `reserved_qty` | every quantity change goes through one function (`_apply_delta`) that writes the ledger row in the same transaction | `GET /stock/reconcile`; the test fixture asserts it after **every** test |
| I4 | `reserved_qty` at a level equals the sum of that level's reservations belonging to orders still `RESERVED` | reserve adds both, cancel and confirm remove both, in one transaction | SQL query in section 9 (holds on the database the README cookbook produces) |
| I5 | An order leaves `RESERVED` exactly once | claim-by-status update | `test_edge02_concurrent_cancel_and_confirm_exactly_one_wins` |
| I6 | Movements are never modified or deleted | database triggers | `test_ledger_is_immutable` |
| I7 | A transfer changes the total across warehouses by exactly zero | one transaction, two linked movements | `test_edge05_*`, and the live stress script |

Why I2 holds. Every change to a stock level is one of these, applied in a single transaction with its ledger row:

| Operation | Δ available | Δ reserved | Δ physical |
|---|---|---|---|
| `INBOUND` | +q | 0 | +q (goods arrived) |
| `OUTBOUND` | -q | 0 | -q (goods shipped) |
| `ADJUSTMENT` | ±q | 0 | ±q (count corrected) |
| `RESERVE` | -q | +q | **0** |
| `RELEASE` | +q | -q | **0** |
| `FULFIL` | 0 | -q | -q (reserved goods shipped) |
| `TRANSFER_OUT` + `TRANSFER_IN` | -q at source, +q at destination | 0 | **0** across the pair |

So `physical(product)` always equals `SUM(INBOUND) - SUM(OUTBOUND) + SUM(ADJUSTMENT) - SUM(FULFIL)`. No other path touches quantities.

## 8. Algorithms and complexity

Symbols: `L` = lines in an order (at most 100), `W` = warehouses, `A` = allocations in an order (at most `L x W`), `S` = stock levels, `M` = movements, `K` = idempotency keys, `P` = page size (at most 500), `R` = CSV rows (at most 5000). Primary-key lookups are `O(log n)` B-tree probes.

**Warehouse allocation (`services.allocate`).** For each line, in order:
1. if the preferred warehouse alone covers the quantity, use it;
2. else the single warehouse with the **smallest sufficient** stock (best fit, leaves large stocks intact for large orders; ties go to the lowest id);
3. else split **greedily, largest stock first** (fewest shipments);
4. if total stock across warehouses is too small, the line is short.

Lines for the same product are merged first so two lines cannot double-count the same units. Short lines are collected and reported together, and the order is **all-or-nothing**.

| Operation | Time | Space | Notes |
|---|---|---|---|
| `allocate` for one line | `O(W log W)` | `O(W)` | one sort for the split case |
| `reserve_order` | `O(L * W log W)` CPU, plus `O(A)` guarded writes at `O(log S)` each | `O(L * W)` | the whole thing holds the write lock |
| cancel / confirm | `O(A log S)` | `O(A)` | iterates the stored reservations |
| transfer | `O(1)` statements, `O(log S)` | `O(1)` | two guarded writes, two ledger rows |
| record movement | `O(log S)` | `O(1)` | |
| idempotency check | `O(log K)` lookup, `O(L log L)` hash | `O(L)` | canonical JSON of the sorted, merged lines |
| list endpoints | `O(log N + P)` for the page, `O(matching rows)` for `total` | `O(P)` | indexed on `(product_id, warehouse_id, created_at)` and `(ref_type, ref_id)` |
| low-stock alerts | `O(S)` | `O(low items)` | compares two columns, so it scans; fine at warehouse scale |
| `reconcile` | `O(S + M)` | `O(drift)` | one grouped join over the ledger |
| bulk CSV inbound | `O(R log R + R log S)` | `O(R)` | validated fully first, then written in sorted order |

**Throughput model.** Writes are serialised, so write throughput is roughly `1 / (time inside the lock)`. A reservation holds the lock for a few indexed statements, so the lock is held for milliseconds. Reads are unaffected thanks to WAL. We do not quote requests-per-second figures because we have not benchmarked on production hardware. `stress_test.py` measures the behaviour that matters here, correctness under a simultaneous burst.

## 9. How to verify every claim

```bash
pytest -q                                  # 159 tests incl. threaded races and a 4-process race
python stress_test.py --rounds 10          # live-server burst: 50 reservations on 10 units, 20 transfers
curl localhost:8000/stock/reconcile        # ledger equality (I3), should say "consistent": true
```

Invariants I2 and I4 as SQL, runnable against `stocksense.db` with any SQLite client (they return no mismatching rows / `true`):

```sql
-- I2: physical stock per product equals what real-world events imply
SELECT s.product_id
FROM stock_levels s
GROUP BY s.product_id
HAVING SUM(s.available_qty + s.reserved_qty) <>
  (SELECT COALESCE(SUM(m.available_delta + m.reserved_delta), 0) FROM stock_movements m
    WHERE m.product_id = s.product_id AND m.type IN ('INBOUND','OUTBOUND','ADJUSTMENT','FULFIL'));

-- I4: reserved_qty equals open reservations at every level
SELECT s.product_id, s.warehouse_id
FROM stock_levels s
LEFT JOIN (SELECT l.product_id, r.warehouse_id, SUM(r.qty) AS q
           FROM reservations r JOIN order_lines l ON l.id = r.order_line_id
           JOIN orders o ON o.id = l.order_id WHERE o.status = 'RESERVED'
           GROUP BY l.product_id, r.warehouse_id) x
  ON x.product_id = s.product_id AND x.warehouse_id = s.warehouse_id
WHERE s.reserved_qty <> COALESCE(x.q, 0);
```

Test map for the ten hardest cases (all in `tests/test_stocksense.py`): overselling race (`edge01`), double cancel or confirm (`edge02`), fulfil cancelled or missing (`edge03`), same-warehouse transfer returns 400 (`edge04`), atomic transfer including a forced mid-transfer failure (`edge05`), zero or negative or non-integer quantities (`edge06`), adjustment below zero (`edge07`), duplicate idempotency key (`edge08`), unknown ids return 404 (`edge09`), release conserves physical stock (`edge10`).

## 10. Trade-offs and known limits

- **Single writer.** Correctness first. SQLite serialises writes, which is what makes the reasoning simple. For multiple application servers, the same design moves to PostgreSQL with `SELECT ... FOR UPDATE` on the affected `stock_levels` rows (taken in a fixed `(product_id, warehouse_id)` order to avoid deadlocks) and the same guarded `UPDATE`; `services.py` would not change shape.
- **Database file must be local.** WAL needs shared memory between processes on one host, so do not put the file on a network filesystem.
- **Idempotent failures replay.** A reservation that failed with 409 under a key keeps failing under that key even after restocking, which is what idempotency means. Use a new key to retry.
- **Expiry is lazy.** An expired reservation holds its stock until the sweeper runs (`POST /orders/sweep`, or the background task when `SWEEP_INTERVAL_SECONDS` is set). It cannot be confirmed in the meantime.
- **Optimistic `If-Match`** is offered on the threshold update only. Quantity changes need no version because the write lock already serialises them.
- **Not built:** authentication, backorders, partial fulfilment of an order.

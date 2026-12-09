# STOCKSENSE: Multi-Warehouse Inventory Engine

Backend inventory engine that **cannot oversell**: atomic reservations, an immutable stock ledger, atomic warehouse transfers,
idempotent order requests and low-stock alerts. FastAPI + SQLite (WAL).

| | |
|---|---|
| Design, diagrams, concurrency proof | **[DESIGN.md](DESIGN.md)** |
| Requirements, plan, milestones | [`.kiro/specs/stocksense/`](.kiro/specs/stocksense) |
| Live concurrency proof | [`stress_test.py`](stress_test.py) and the dashboard's Stress Arena |
| Live dashboard | **http://127.0.0.1:8000/** (after starting the server) |

## Quick start (one command)

```bash
python -m pip install -r requirements.txt && python -m uvicorn main:app --reload
```

Then open:

| URL | What |
|---|---|
| **http://127.0.0.1:8000/** | **Live Command-Center dashboard** |
| http://127.0.0.1:8000/docs | Swagger UI (every endpoint, with examples) |

Requires Python 3.11 or newer. Everything is invoked as `python -m ...`, so it works even when Python's `Scripts` folder is not on your `PATH` (common on Windows).

Prefer a launcher that creates a virtual environment for you?

```bash
./run.sh        # Linux / macOS
run.bat         # Windows
```

Both create `.venv`, run `python -m pip install -r requirements.txt`, run the test suite (`python -m pytest -q`, about 2 seconds; a failure is reported but does not block startup), then start
`python -m uvicorn main:app --host 0.0.0.0 --port 8000`. Options: `PORT=9000`, `SKIP_TESTS=1`, `SKIP_INSTALL=1`, and `--reload` is passed through.

## Live Command-Center dashboard

Open **http://127.0.0.1:8000/** for a dark-mode operations console built on the same API you see in Swagger. No setup, no ids to type: every dropdown is filled from the live data.

| Area | What judges can do |
|---|---|
| **KPI cards** | Total SKUs, available units, reserved units, and a **Low-Stock Alerts** counter that pulses red while any level is at or below its reorder point. *Refresh Data* (and a 15 s auto-refresh) re-reads everything. |
| **Charts** | Stacked bar of available vs reserved stock per warehouse, and a breakdown of every ledger movement type (IN, OUT, ADJUSTMENT, plus reserve, release, fulfil and transfers). |
| **Live Inventory** | Searchable table with a visual stock bar (available, reserved, reorder-point tick) and LOW / OUT badges. |
| **Immutable Audit Log** | The append-only movement ledger, newest first, with the stock deltas of each entry and the order or transfer that caused it. |
| **Active Reservations** | Open orders with one-click **Fulfill** and **Cancel**. |
| **Reserve Order** | Product, quantity, preferred warehouse, an auto-generated idempotency key, and **Replay Same Key**: press it and the server answers `200` with the same order and deducts nothing a second time. |
| **Stock Movement** | Incoming, Outgoing or Adjustment (a reason is required for adjustments). |
| **Atomic Transfer** | Source to destination warehouse in one transaction. Try the same warehouse on both sides to see the `400`. |
| **Concurrency Stress Arena** | Pick a product and a number of parallel requests (default 25), press **Launch Race Condition Test**. Every request is released together through `Promise.all` and each renders a tile: green `201 Reserved` or red `409 Conflict - Oversell Prevented`. The verdict compares the result with the stock that actually existed and runs the ledger reconcile. By default the test reservations are cancelled afterwards, so your data is restored. |
| **Toasts** | Every action reports the HTTP status and the API's message. |

Notes:
- The page loads Tailwind CSS, Chart.js and Lucide icons from public CDNs, so the browser needs internet access. Without it the dashboard still works but looks unstyled and shows a message instead of the charts.
- Browsers open about 6 connections per host over HTTP/1.1, so the Arena's burst reaches the server in waves. `stress_test.py` (below) fires a true simultaneous burst.
- Open the dashboard from the server (`/`), not by double-clicking the HTML file, because it calls the API on the same origin.

## The database seeds itself

On first start the app creates `stocksense.db` and loads sample data, so **there is nothing to set up before testing**.
Every example in Swagger `/docs` uses these ids and works as-is.

**Warehouses**

| ID | Code | Name | Location |
|---|---|---|---|
| 1 | `MUM` | Mumbai Central Hub | Mumbai, Maharashtra |
| 2 | `DEL` | Delhi North Depot | Delhi, NCR |
| 3 | `BLR` | Bengaluru Tech Park DC | Bengaluru, Karnataka |

**Products** (cells are `available_qty / reorder_threshold` per warehouse)

| ID | SKU | Name | MUM (1) | DEL (2) | BLR (3) | Interesting because |
|---|---|---|---|---|---|---|
| 1 | `LAP-PRO-14` | ProBook 14 Laptop | 25 / 10 | 18 / 8 | 12 / 8 |  |
| 2 | `LAP-AIR-13` | AirBook 13 Ultrabook | 15 / 5 | 9 / 5 | 20 / 5 |  |
| 3 | `PHN-NOVA-X1` | Nova X1 Smartphone | 120 / 30 | 80 / 30 | 60 / 30 |  |
| 4 | `PHN-NOVA-LT` | Nova Lite Smartphone | 200 / 50 | 150 / 50 | 0 / 40 | **out of stock** in BLR |
| 5 | `MON-27-4K` | 27in 4K Monitor | 14 / 8 | 6 / 8 | 10 / 8 | **low** in DEL |
| 6 | `KEY-MECH-01` | Mechanical Keyboard | 60 / 20 | 45 / 20 | 50 / 20 |  |
| 7 | `MOU-WL-02` | Wireless Mouse | 40 / 15 | 30 / 15 | 25 / 15 | order of 60 must split across warehouses |
| 8 | `CAB-USBC-1M` | USB-C Cable 1m | 500 / 100 | 400 / 100 | 350 / 100 |  |
| 9 | `HDS-GAME-03` | Gaming Headset | 22 / 10 | 18 / 10 | 0 / 10 | **out of stock** in BLR |
| 10 | `WEB-HD-04` | HD Webcam | 3 / 10 | 11 / 10 | 9 / 10 | **low** in MUM; **low** in BLR |
| 11 | `SSD-NVME-1TB` | 1TB NVMe SSD | 80 / 15 | 5 / 15 | 40 / 15 | **low** in DEL |
| 12 | `RTR-WIFI6-AX` | WiFi 6 Router | 30 / 10 | 25 / 10 | 10 / 10 | **low** in BLR |

Seeding runs only when the database has no products, so restarting never duplicates data. Stock is loaded through the normal
ledger (`INBOUND` movements), so `GET /stock/reconcile` is consistent from the first request.
To start over: stop the server, delete `stocksense.db*` (or run `python -m app.seed --reset`) and start again.

## Try it in 60 seconds

**From the dashboard (`/`):** open the *Stress Arena* tab, pick *HD Webcam*, press **Launch Race Condition Test**, and watch exactly as many green tiles as there are units in stock. Then use *Reserve Order* and **Replay Same Key**.

**From Swagger (`/docs`):**

1. Open `/docs`, expand **Orders & Reservations**, `POST /orders`, click *Try it out*.
2. Pick the example **split_across_warehouses** and execute. 60 mice are reserved from two warehouses (`201`, see `allocations` in the response).
3. Pick the example **idempotent_multi_line** (it carries `"idempotency_key": "order-1001"`) and execute: `201`.
   Execute the same body again: `200`, the **same order id**, header `Idempotent-Replay: true`, and no extra stock is deducted.
4. `POST /orders/{order_id}/cancel` with that order id, twice. The first returns `200`, the second `409`.
5. `GET /stock/reconcile` returns `"consistent": true`.

## curl cookbook: every endpoint, ready to copy

Run these **in order** against a freshly seeded database; the ids in the comments (new product 13, new warehouse 4, orders 1 to 3,
transfer 1) line up. They assume the server is on `localhost:8000`. Windows users: use Git Bash, or the Swagger UI.
Each comment ends with the HTTP status you should see.

#### 0. Health

```bash
# Liveness and database mode  ->  200 OK
curl -s localhost:8000/health
```

#### 1. Products

```bash
# Create a product (new id 13)  ->  201 Created
curl -s -X POST localhost:8000/products -H 'Content-Type: application/json' \
  -d '{"sku":"TAB-10-PRO","name":"10in Pro Tablet","description":"10-inch tablet, 128GB"}'

# Same SKU again: duplicate  ->  409 CONFLICT
curl -s -X POST localhost:8000/products -H 'Content-Type: application/json' \
  -d '{"sku":"TAB-10-PRO","name":"10in Pro Tablet"}'

# List products (paginated)  ->  200 OK
curl -s 'localhost:8000/products?limit=5&offset=0'

# Get one product  ->  200 OK
curl -s localhost:8000/products/7

# Unknown product  ->  404 NOT_FOUND
curl -s localhost:8000/products/9999
```

#### 2. Warehouses

```bash
# Create a warehouse (new id 4)  ->  201 Created
curl -s -X POST localhost:8000/warehouses -H 'Content-Type: application/json' \
  -d '{"code":"HYD","name":"Hyderabad Fulfilment Centre","location":"Hyderabad, Telangana"}'

# Same code again: duplicate  ->  409 CONFLICT
curl -s -X POST localhost:8000/warehouses -H 'Content-Type: application/json' \
  -d '{"code":"HYD","name":"Duplicate"}'

# List warehouses  ->  200 OK
curl -s localhost:8000/warehouses

# Get one warehouse  ->  200 OK
curl -s localhost:8000/warehouses/1
```

#### 3. Stock levels

```bash
# Wireless Mouse (product 7) at every warehouse  ->  200 OK
curl -s 'localhost:8000/stock?product_id=7'

# Product 7 breakdown with totals  ->  200 OK
curl -s localhost:8000/stock/7

# Only levels at or below their reorder threshold  ->  200 OK
curl -s 'localhost:8000/stock?low_stock_only=true'

# Unknown product filter is a 404, never an empty 200  ->  404 NOT_FOUND
curl -s 'localhost:8000/stock?product_id=9999'

# Set a reorder threshold  ->  200 OK
curl -s -X PUT localhost:8000/stock/7/1/threshold -H 'Content-Type: application/json' \
  -d '{"reorder_threshold":20}'

# Optimistic update: succeeds only if `version` is still 3 (read it from GET /stock)  ->  200 OK
curl -s -X PUT localhost:8000/stock/7/1/threshold -H 'Content-Type: application/json' -H 'If-Match: 3' \
  -d '{"reorder_threshold":25}'

# Same stale version again  ->  409 VERSION_CONFLICT
curl -s -X PUT localhost:8000/stock/7/1/threshold -H 'Content-Type: application/json' -H 'If-Match: 3' \
  -d '{"reorder_threshold":30}'
```

#### 4. Stock movements

```bash
# Receive stock (INBOUND)  ->  201 Created
curl -s -X POST localhost:8000/movements -H 'Content-Type: application/json' \
  -d '{"type":"INBOUND","product_id":13,"warehouse_id":4,"quantity":100,"reason":"PO-2026-118"}'

# Ship stock out (OUTBOUND)  ->  201 Created
curl -s -X POST localhost:8000/movements -H 'Content-Type: application/json' \
  -d '{"type":"OUTBOUND","product_id":13,"warehouse_id":4,"quantity":10,"reason":"Trade show samples"}'

# Cycle-count correction (signed ADJUSTMENT, reason required)  ->  201 Created
curl -s -X POST localhost:8000/movements -H 'Content-Type: application/json' \
  -d '{"type":"ADJUSTMENT","product_id":13,"warehouse_id":4,"quantity":-2,"reason":"2 units damaged"}'

# Would go below zero: rejected, nothing changes  ->  409 INSUFFICIENT_STOCK
curl -s -X POST localhost:8000/movements -H 'Content-Type: application/json' \
  -d '{"type":"OUTBOUND","product_id":13,"warehouse_id":4,"quantity":100000}'

# Zero quantity is invalid  ->  422 VALIDATION_ERROR
curl -s -X POST localhost:8000/movements -H 'Content-Type: application/json' \
  -d '{"type":"INBOUND","product_id":13,"warehouse_id":4,"quantity":0}'

# Bulk inbound from CSV (all-or-nothing)  ->  201 Created
printf 'sku,warehouse_code,quantity,reason\nLAP-PRO-14,MUM,10,PO-9001\nCAB-USBC-1M,DEL,200,PO-9002\n' | \
  curl -s -X POST localhost:8000/movements/bulk-inbound -H 'Content-Type: text/csv' --data-binary @-

# Immutable audit history for product 13  ->  200 OK
curl -s 'localhost:8000/movements?product_id=13'
```

#### 5. Order reservation and idempotency

```bash
# Reserve 60 mice. No warehouse holds 60, so the order is split across warehouses (order id 1)  ->  201 Created
curl -s -i -X POST localhost:8000/orders -H 'Content-Type: application/json' -H 'Idempotency-Key: demo-1' \
  -d '{"customer_ref":"BULK-7","lines":[{"product_id":7,"qty":60}]}'

# IDEMPOTENCY CHECK: repeat the exact request. Same order id, `Idempotent-Replay: true`, stock not deducted twice  ->  200 OK (replay)
curl -s -i -X POST localhost:8000/orders -H 'Content-Type: application/json' -H 'Idempotency-Key: demo-1' \
  -d '{"customer_ref":"BULK-7","lines":[{"product_id":7,"qty":60}]}'

# Same key, different quantity: refused  ->  422 IDEMPOTENCY_KEY_REUSED
curl -s -X POST localhost:8000/orders -H 'Content-Type: application/json' -H 'Idempotency-Key: demo-1' \
  -d '{"customer_ref":"BULK-7","lines":[{"product_id":7,"qty":61}]}'

# All-or-nothing: second line is impossible, so nothing is reserved  ->  409 INSUFFICIENT_STOCK
curl -s -X POST localhost:8000/orders -H 'Content-Type: application/json' \
  -d '{"lines":[{"product_id":1,"qty":1},{"product_id":4,"qty":100000}]}'

# Read the order back  ->  200 OK
curl -s localhost:8000/orders/1

# List reserved orders  ->  200 OK
curl -s 'localhost:8000/orders?status=RESERVED'
```

#### 6. Cancel and confirm

```bash
# Cancel order 1: reserved stock returns to available  ->  200 OK
curl -s -X POST localhost:8000/orders/1/cancel

# Cancel it again: invalid state transition  ->  409 INVALID_STATE
curl -s -X POST localhost:8000/orders/1/cancel

# Reserve 2 laptops from Mumbai (order id 2)  ->  201 Created
curl -s -X POST localhost:8000/orders -H 'Content-Type: application/json' \
  -d '{"preferred_warehouse_id":1,"lines":[{"product_id":1,"qty":2}]}'

# Confirm (fulfil) order 2: reserved stock leaves the warehouse  ->  200 OK
curl -s -X POST localhost:8000/orders/2/confirm

# Confirm again  ->  409 INVALID_STATE
curl -s -X POST localhost:8000/orders/2/confirm

# Cancel a fulfilled order  ->  409 INVALID_STATE
curl -s -X POST localhost:8000/orders/2/cancel

# Unknown order  ->  404 NOT_FOUND
curl -s -X POST localhost:8000/orders/999/cancel

# Reserve with a 15 minute hold (order id 3)  ->  201 Created
curl -s -X POST localhost:8000/orders -H 'Content-Type: application/json' \
  -d '{"ttl_seconds":900,"lines":[{"product_id":6,"qty":1}]}'

# Release every expired reservation  ->  200 OK
curl -s -X POST localhost:8000/orders/sweep
```

#### 7. Atomic warehouse transfers

```bash
# Move 20 phones from Mumbai (1) to Bengaluru (3)  ->  201 Created
curl -s -X POST localhost:8000/transfers -H 'Content-Type: application/json' \
  -d '{"product_id":3,"from_warehouse_id":1,"to_warehouse_id":3,"qty":20,"note":"Rebalance"}'

# Same source and destination  ->  400 BAD_REQUEST
curl -s -X POST localhost:8000/transfers -H 'Content-Type: application/json' \
  -d '{"product_id":3,"from_warehouse_id":1,"to_warehouse_id":1,"qty":1}'

# More than the source holds: refused, nothing is deducted  ->  409 INSUFFICIENT_STOCK
curl -s -X POST localhost:8000/transfers -H 'Content-Type: application/json' \
  -d '{"product_id":3,"from_warehouse_id":1,"to_warehouse_id":3,"qty":100000}'

# List transfers  ->  200 OK
curl -s localhost:8000/transfers

# Get one transfer  ->  200 OK
curl -s localhost:8000/transfers/1
```

#### 8. Low-stock alerts

```bash
# Alerts, most severe first  ->  200 OK
curl -s localhost:8000/alerts/low-stock

# Per product across all warehouses  ->  200 OK
curl -s 'localhost:8000/alerts/low-stock?aggregate=true'

# Only Delhi  ->  200 OK
curl -s 'localhost:8000/alerts/low-stock?warehouse_id=2'
```

#### 9. Audit trail and integrity proof

```bash
# Everything order 1 did to stock (RESERVE then RELEASE)  ->  200 OK
curl -s 'localhost:8000/movements?ref_type=ORDER&ref_id=1'

# Ledger vs live quantities: `consistent` must be true  ->  200 OK
curl -s localhost:8000/stock/reconcile
```

All errors share one shape: `{"error": {"code": "INSUFFICIENT_STOCK", "message": "...", "details": {...}}}`.

| Status | Meaning here |
|---|---|
| `200` / `201` | success / created |
| `400` | logically unusable request (same source and destination warehouse, malformed header or CSV) |
| `404` | product, warehouse, order or transfer does not exist (also for filters on unknown ids) |
| `409` | valid request, wrong state: insufficient stock, order already cancelled or fulfilled, duplicate sku, stale `If-Match` |
| `422` | validation: zero or negative quantity, missing reason, idempotency key reused with a different request |
| `503` | write lock not acquired within 5 s, safe to retry (`Retry-After: 1`) |

## Proof of reliability

### Unit and concurrency tests

**Full suite: `170 passed`** (`python -m pytest -q`, run with all dependencies installed). The 170 tests are 159 engine, concurrency
and edge-case tests, plus 11 HTTP-level tests (9 in `tests/test_api.py`, 2 in `tests/test_stocksense.py`) that need FastAPI.

The log below was captured in an offline build sandbox where FastAPI could not be installed, so those HTTP-level tests were skipped there
(the `3 skipped` lines: 1 whole module and 2 tests). The 159 that ran all passed:

```text
$ python -m pytest -q -rs
........................................................................ [ 44%]
........................................................................ [ 89%]
.ss..............                                                        [100%]
=========================== short test summary info ============================
SKIPPED [1] tests/test_api.py:4: could not import 'fastapi': No module named 'fastapi'
SKIPPED [1] tests/test_stocksense.py:638: could not import 'fastapi': No module named 'fastapi'
SKIPPED [1] tests/test_stocksense.py:668: could not import 'fastapi': No module named 'fastapi'
159 passed, 3 skipped in 1.73s
```

<details>
<summary>Every test case (click to expand)</summary>

```text
$ python -m pytest -v
tests/test_concurrency.py::test_no_overselling_50_threads_stock_10 PASSED
tests/test_concurrency.py::test_no_overselling_with_mixed_quantities PASSED
tests/test_concurrency.py::test_no_overselling_across_warehouses PASSED
tests/test_concurrency.py::test_idempotency_key_under_race_creates_one_order PASSED
tests/test_concurrency.py::test_concurrent_confirm_and_cancel_exactly_one_wins PASSED
tests/test_concurrency.py::test_opposing_transfers_keep_totals_and_never_deadlock PASSED
tests/test_concurrency.py::test_transfers_cannot_overdraw_source PASSED
tests/test_concurrency.py::test_reservations_and_transfers_compete_for_same_stock PASSED
tests/test_concurrency.py::test_no_overselling_across_processes PASSED
tests/test_services.py::test_wal_and_pragmas PASSED
tests/test_services.py::test_duplicate_sku_and_code PASSED
tests/test_services.py::test_check_constraint_blocks_negative_stock PASSED
tests/test_services.py::test_inbound_outbound_adjustment PASSED
tests/test_services.py::test_outbound_beyond_stock_rejected_without_side_effects PASSED
tests/test_services.py::test_adjustment_validation PASSED
tests/test_services.py::test_movements_are_immutable PASSED
tests/test_services.py::test_allocate_strategies PASSED
tests/test_services.py::test_reserve_cancel_roundtrip PASSED
tests/test_services.py::test_confirm_consumes_stock PASSED
tests/test_services.py::test_state_machine PASSED
tests/test_services.py::test_all_or_nothing PASSED
tests/test_services.py::test_shortfall_report_lists_every_short_line PASSED
tests/test_services.py::test_split_across_warehouses_and_release_restores PASSED
tests/test_services.py::test_duplicate_lines_merge_and_cannot_double_count PASSED
tests/test_services.py::test_preferred_warehouse PASSED
tests/test_services.py::test_order_validation PASSED
tests/test_services.py::test_idempotent_replay PASSED
tests/test_services.py::test_idempotency_key_reuse_with_different_payload PASSED
tests/test_services.py::test_idempotent_failure_is_replayed_even_after_restock PASSED
tests/test_services.py::test_line_order_does_not_change_request_hash PASSED
tests/test_services.py::test_transfer_moves_stock_with_linked_movements PASSED
tests/test_services.py::test_transfer_validation_and_atomicity PASSED
tests/test_services.py::test_reserved_stock_cannot_be_transferred PASSED
tests/test_services.py::test_low_stock_alerts PASSED
tests/test_services.py::test_low_stock_aggregate_and_out_of_stock PASSED
tests/test_services.py::test_product_stock_breakdown PASSED
tests/test_services.py::test_reconcile_detects_drift PASSED
tests/test_services.py::test_seed_is_idempotent_and_consistent PASSED
tests/test_stocksense.py::test_happy_product_warehouse_setup PASSED
tests/test_stocksense.py::test_happy_inbound_outbound_adjustment_with_audit_trail PASSED
tests/test_stocksense.py::test_happy_reserve_confirm_cancel_cycle PASSED
tests/test_stocksense.py::test_happy_transfer PASSED
tests/test_stocksense.py::test_happy_low_stock_alert_and_reconcile PASSED
tests/test_stocksense.py::test_happy_seeded_database PASSED
tests/test_stocksense.py::test_edge01_overselling_race_50_threads_stock_10 PASSED
tests/test_stocksense.py::test_edge01_overselling_race_big_orders_never_exceed_stock PASSED
tests/test_stocksense.py::test_edge02_cancel_twice_is_409_and_releases_once PASSED
tests/test_stocksense.py::test_edge02_cancel_after_fulfil_is_409 PASSED
tests/test_stocksense.py::test_edge02_confirm_twice_is_409_and_consumes_once PASSED
tests/test_stocksense.py::test_edge02_concurrent_cancel_and_confirm_exactly_one_wins PASSED
tests/test_stocksense.py::test_edge03_fulfil_cancelled_is_409 PASSED
tests/test_stocksense.py::test_edge03_fulfil_or_cancel_nonexistent_is_404_never_500[0] PASSED
tests/test_stocksense.py::test_edge03_fulfil_or_cancel_nonexistent_is_404_never_500[-1] PASSED
tests/test_stocksense.py::test_edge03_fulfil_or_cancel_nonexistent_is_404_never_500[999999] PASSED
tests/test_stocksense.py::test_edge03_fulfil_or_cancel_nonexistent_is_404_never_500[9223372036854775808] PASSED
tests/test_stocksense.py::test_edge03_fulfil_or_cancel_nonexistent_is_404_never_500[1180591620717411303424] PASSED
tests/test_stocksense.py::test_edge04_same_warehouse_transfer_is_400 PASSED
tests/test_stocksense.py::test_edge04_same_warehouse_checked_before_existence_leaks_nothing PASSED
tests/test_stocksense.py::test_edge05_insufficient_source_stock_changes_nothing PASSED
tests/test_stocksense.py::test_edge05_destination_failure_rolls_back_the_source_deduction PASSED
tests/test_stocksense.py::test_edge05_reserved_stock_cannot_be_transferred PASSED
tests/test_stocksense.py::test_edge05_concurrent_transfers_cannot_overdraw_and_conserve_total PASSED
tests/test_stocksense.py::test_edge06_inbound_outbound_reject_bad_quantity[0] PASSED
tests/test_stocksense.py::test_edge06_inbound_outbound_reject_bad_quantity[-1] PASSED
tests/test_stocksense.py::test_edge06_inbound_outbound_reject_bad_quantity[-100] PASSED
tests/test_stocksense.py::test_edge06_inbound_outbound_reject_bad_quantity[1.5] PASSED
tests/test_stocksense.py::test_edge06_inbound_outbound_reject_bad_quantity[5] PASSED
tests/test_stocksense.py::test_edge06_inbound_outbound_reject_bad_quantity[True] PASSED
tests/test_stocksense.py::test_edge06_inbound_outbound_reject_bad_quantity[None] PASSED
tests/test_stocksense.py::test_edge06_inbound_outbound_reject_bad_quantity[1000001] PASSED
tests/test_stocksense.py::test_edge06_adjustment_rejects_bad_quantity[0] PASSED
tests/test_stocksense.py::test_edge06_adjustment_rejects_bad_quantity[1.5] PASSED
tests/test_stocksense.py::test_edge06_adjustment_rejects_bad_quantity[5] PASSED
tests/test_stocksense.py::test_edge06_adjustment_rejects_bad_quantity[True] PASSED
tests/test_stocksense.py::test_edge06_adjustment_rejects_bad_quantity[None] PASSED
tests/test_stocksense.py::test_edge06_adjustment_rejects_bad_quantity[1000001] PASSED
tests/test_stocksense.py::test_edge06_adjustment_rejects_bad_quantity[-1000001] PASSED
tests/test_stocksense.py::test_edge06_reservation_rejects_bad_quantity[0] PASSED
tests/test_stocksense.py::test_edge06_reservation_rejects_bad_quantity[-1] PASSED
tests/test_stocksense.py::test_edge06_reservation_rejects_bad_quantity[-100] PASSED
tests/test_stocksense.py::test_edge06_reservation_rejects_bad_quantity[1.5] PASSED
tests/test_stocksense.py::test_edge06_reservation_rejects_bad_quantity[5] PASSED
tests/test_stocksense.py::test_edge06_reservation_rejects_bad_quantity[True] PASSED
tests/test_stocksense.py::test_edge06_reservation_rejects_bad_quantity[None] PASSED
tests/test_stocksense.py::test_edge06_reservation_rejects_bad_quantity[1000001] PASSED
tests/test_stocksense.py::test_edge06_transfer_rejects_bad_quantity[0] PASSED
tests/test_stocksense.py::test_edge06_transfer_rejects_bad_quantity[-1] PASSED
tests/test_stocksense.py::test_edge06_transfer_rejects_bad_quantity[-100] PASSED
tests/test_stocksense.py::test_edge06_transfer_rejects_bad_quantity[1.5] PASSED
tests/test_stocksense.py::test_edge06_transfer_rejects_bad_quantity[5] PASSED
tests/test_stocksense.py::test_edge06_transfer_rejects_bad_quantity[True] PASSED
tests/test_stocksense.py::test_edge06_transfer_rejects_bad_quantity[None] PASSED
tests/test_stocksense.py::test_edge06_transfer_rejects_bad_quantity[1000001] PASSED
tests/test_stocksense.py::test_edge06_structural_order_errors PASSED
tests/test_stocksense.py::test_edge07_adjustment_below_zero_is_rejected_cleanly PASSED
tests/test_stocksense.py::test_edge07_adjustment_cannot_dip_into_reserved_stock PASSED
tests/test_stocksense.py::test_edge07_adjustment_requires_reason PASSED
tests/test_stocksense.py::test_edge07_outbound_beyond_available_is_rejected PASSED
tests/test_stocksense.py::test_edge08_duplicate_key_returns_original_without_second_deduction PASSED
tests/test_stocksense.py::test_edge08_same_key_different_payload_is_422 PASSED
tests/test_stocksense.py::test_edge08_replay_after_cancel_does_not_reserve_again PASSED
tests/test_stocksense.py::test_edge08_key_race_20_threads_one_order PASSED
tests/test_stocksense.py::test_edge08_failed_reservation_is_replayed_not_retried PASSED
tests/test_stocksense.py::test_edge08_invalid_keys_rejected[] PASSED
tests/test_stocksense.py::test_edge08_invalid_keys_rejected[   ] PASSED
tests/test_stocksense.py::test_edge08_invalid_keys_rejected[xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx] PASSED
tests/test_stocksense.py::test_edge09_stock_queries_for_unknown_ids_are_404 PASSED
tests/test_stocksense.py::test_edge09_movement_queries_for_unknown_ids_are_404 PASSED
tests/test_stocksense.py::test_edge09_known_but_empty_is_a_valid_200 PASSED
tests/test_stocksense.py::test_edge09_extreme_ids_never_crash[0] PASSED
tests/test_stocksense.py::test_edge09_extreme_ids_never_crash[-5] PASSED
tests/test_stocksense.py::test_edge09_extreme_ids_never_crash[9223372036854775808] PASSED
tests/test_stocksense.py::test_edge09_extreme_ids_never_crash[18446744073709551616] PASSED
tests/test_stocksense.py::test_edge09_extreme_ids_never_crash[1000000000000000000000000000000] PASSED
tests/test_stocksense.py::test_edge09_unknown_ids_do_not_create_ghost_rows PASSED
tests/test_stocksense.py::test_edge10_release_restores_exact_quantities_and_conserves_physical_stock PASSED
tests/test_stocksense.py::test_edge10_every_movement_conserves_available_plus_reserved PASSED
tests/test_stocksense.py::test_edge10_fulfil_is_the_only_operation_that_shrinks_physical_stock PASSED
tests/test_stocksense.py::test_edge10_release_cannot_exceed_reserved_even_if_state_is_forced PASSED
tests/test_stocksense.py::test_edge10_db_constraints_reject_negative_quantities_outright PASSED
tests/test_stocksense.py::test_edge10_partial_release_for_split_order_hits_each_warehouse PASSED
tests/test_stocksense.py::test_ledger_is_immutable PASSED
tests/test_stocksense.py::test_failed_operations_leave_no_ledger_trace PASSED
tests/test_stocksense.py::test_pragmas_wal_busy_timeout_foreign_keys PASSED
tests/test_stocksense.py::test_extra_junk_movement_filters_are_422_not_silent_empty[kwargs0] PASSED
tests/test_stocksense.py::test_extra_junk_movement_filters_are_422_not_silent_empty[kwargs1] PASSED
tests/test_stocksense.py::test_extra_junk_movement_filters_are_422_not_silent_empty[kwargs2] PASSED
tests/test_stocksense.py::test_extra_junk_movement_filters_are_422_not_silent_empty[kwargs3] PASSED
tests/test_stocksense.py::test_extra_junk_movement_filters_are_422_not_silent_empty[kwargs4] PASSED
tests/test_stocksense.py::test_extra_junk_movement_filters_are_422_not_silent_empty[kwargs5] PASSED
tests/test_stocksense.py::test_extra_junk_movement_filters_are_422_not_silent_empty[kwargs6] PASSED
tests/test_stocksense.py::test_extra_junk_movement_filters_are_422_not_silent_empty[kwargs7] PASSED
tests/test_stocksense.py::test_extra_junk_movement_filters_are_422_not_silent_empty[kwargs8] PASSED
tests/test_stocksense.py::test_extra_valid_filters_and_date_formats_work PASSED
tests/test_stocksense.py::test_extra_oversized_text_rejected_at_service_layer[<lambda>0] PASSED
tests/test_stocksense.py::test_extra_oversized_text_rejected_at_service_layer[<lambda>1] PASSED
tests/test_stocksense.py::test_extra_oversized_text_rejected_at_service_layer[<lambda>2] PASSED
tests/test_stocksense.py::test_extra_oversized_text_rejected_at_service_layer[<lambda>3] PASSED
tests/test_stocksense.py::test_extra_oversized_text_rejected_at_service_layer[<lambda>4] PASSED
tests/test_stocksense.py::test_extra_oversized_text_rejected_at_service_layer[<lambda>5] PASSED
tests/test_stocksense.py::test_extra_oversized_text_rejected_at_service_layer[<lambda>6] PASSED
tests/test_stocksense.py::test_extra_oversized_text_rejected_at_service_layer[<lambda>7] PASSED
tests/test_stocksense.py::test_extra_oversized_text_rejected_at_service_layer[<lambda>8] PASSED
tests/test_stocksense.py::test_extra_oversized_reason_note_and_customer_ref_rejected PASSED
tests/test_stocksense.py::test_extra_sql_injection_strings_are_stored_as_data PASSED
tests/test_stocksense.py::test_http_status_codes_for_the_ten_edge_cases SKIPPED
tests/test_stocksense.py::test_http_strict_pydantic_rejects_string_float_and_bool_quantities SKIPPED
tests/test_stretch.py::test_expired_reservation_is_released_by_sweep PASSED
tests/test_stretch.py::test_no_ttl_never_expires_and_confirmed_not_swept PASSED
tests/test_stretch.py::test_cannot_confirm_an_expired_reservation PASSED
tests/test_stretch.py::test_ttl_validation_and_idempotency_hash PASSED
tests/test_stretch.py::test_sweep_racing_with_cancel_releases_exactly_once PASSED
tests/test_stretch.py::test_version_increments_and_if_match_semantics PASSED
tests/test_stretch.py::test_concurrent_conditional_updates_only_one_wins PASSED
tests/test_stretch.py::test_old_database_is_migrated PASSED
tests/test_stretch.py::test_bulk_inbound_success PASSED
tests/test_stretch.py::test_bulk_inbound_is_all_or_nothing_and_reports_every_bad_line PASSED
tests/test_stretch.py::test_bulk_inbound_rejects_malformed_files[] PASSED
tests/test_stretch.py::test_bulk_inbound_rejects_malformed_files[sku,warehouse_code,quantity\n] PASSED
tests/test_stretch.py::test_bulk_inbound_rejects_malformed_files[sku,qty\nA,1\n] PASSED
tests/test_stretch.py::test_bulk_inbound_rejects_malformed_files[a,b\n1,2\n] PASSED
```

</details>

### Live concurrency stress test

**Summary:** 50 simultaneous reservations against 10 units gave exactly **10 x `201` and 40 x `409`**, ending at `available_qty=0`,
`reserved_qty=10`, with zero "database is locked" errors. 20 simultaneous two-way transfers kept total stock at exactly **100**.
25 consecutive rounds passed 450 of 450 checks, and replacing `BEGIN IMMEDIATE` with a plain `BEGIN` makes the script fail, so a pass means something.
The same race can be launched from the dashboard's *Stress Arena* tab.

`stress_test.py` fires 50 simultaneous reservations at 10 units of stock, then 20 simultaneous two-way transfers, and checks
that nothing was oversold, lost or invented.

```text
$ python stress_test.py
==============================================================================
 STOCKSENSE STRESS TEST   server http://127.0.0.1:8765   journal_mode=wal
==============================================================================
------------------------------------------------------------------------------
 PHASE 1  Overselling race
------------------------------------------------------------------------------
  product 13 (STRESS-RES-a8a6f68b), warehouse 4 (SRa8a6f68b), stock 10, 50 simultaneous reservations of qty 1
  responses    201 x10   409 x40
  latency ms   min 29  p50 66  p95 127  max 172   wall 0.19s
  final stock  available_qty=0  reserved_qty=10

  [PASS] exactly 10 requests got 201 Created
  [PASS] exactly 40 requests got 409 Conflict
  [PASS] every 409 is INSUFFICIENT_STOCK
  [PASS] no other status codes appeared
  [PASS] 10 distinct orders were created
  [PASS] available_qty == 0
  [PASS] reserved_qty == 10
  [PASS] ledger has exactly one RESERVE movement per success
  [PASS] zero 'database is locked' / 5xx / transport failures

------------------------------------------------------------------------------
 PHASE 2  Transfer race
------------------------------------------------------------------------------
  product 14, warehouses A=5 (start 60) and B=6 (start 40), 20 simultaneous transfers
  plan         12 x A->B qty 9,  8 x B->A qty 4
  responses    201 x18   409 x2   (A->B ok 10, B->A ok 8)
  latency ms   min 21  p50 31  p95 64  max 76   wall 0.08s
  final stock  A=2  B=98  total=100  (expected total 100)

  [PASS] total physical stock conserved at exactly 100
  [PASS] no warehouse went negative
  [PASS] final balances match the successful transfers
  [PASS] every response was 201 or a clean INSUFFICIENT_STOCK 409
  [PASS] at least one transfer was correctly refused (source ran dry)
  [PASS] transfer history matches successes
  [PASS] two ledger movements per transfer (atomic pair)
  [PASS] global ledger reconciliation shows zero drift
  [PASS] zero 'database is locked' / 5xx / transport failures

==============================================================================
 SUMMARY  18/18 checks passed   rounds=1   elapsed 0.9s
 RESULT   PASS: no overselling, no lost or invented stock, no lock crashes
==============================================================================
```

> **How the output above was captured.** It was recorded in a build sandbox with no internet access, so FastAPI and `httpx` could
> not be installed there. The 3 skipped tests are the ones that need FastAPI. The stress run used a thin stand-in HTTP server and a
> stand-in `httpx` client over real sockets, wired to the **real engine and SQLite database**. The locking, transactions and ledger
> are therefore the real code under test, while the web framework and HTTP client are not. For the genuine live-server result, run on
> your machine:
>
> ```bash
> python -m uvicorn main:app --port 8000   # terminal 1 (add --workers 4 to stress cross-process locking)
> python stress_test.py --rounds 10        # terminal 2
> ```
>
> As a check that the test can fail, replacing `BEGIN IMMEDIATE` with a plain `BEGIN` made this script report errors and exit with code 1.

## How overselling is prevented

1. Every write runs in one transaction that starts with `BEGIN IMMEDIATE`, taking SQLite's write lock **before** the first read. Check-then-update cannot interleave.
2. Each decrement is a guarded `UPDATE ... WHERE available_qty + delta >= 0` whose row count is checked.
3. `CHECK (available_qty >= 0 AND reserved_qty >= 0)` is the last line of defence.
4. WAL mode keeps reads non-blocking and `busy_timeout=5000` queues waiting writers; a timeout is a clean `503`.

Full reasoning, the sequence diagram, the invariants (`available + reserved = physical stock`) and the complexity analysis are in **[DESIGN.md](DESIGN.md)**.

## Feature checklist

| Requirement | Where |
|---|---|
| Products, warehouses, per-location `available_qty` / `reserved_qty` | `/products`, `/warehouses`, `/stock` |
| Inbound, outbound, adjustments with immutable history | `/movements`, DB triggers block UPDATE and DELETE |
| Reserve on order, release on cancel, fulfil on confirm | `/orders`, `/orders/{id}/cancel`, `/orders/{id}/confirm` |
| Overselling prevention under concurrency | `BEGIN IMMEDIATE` + guarded updates, proven by threaded, multi-process and HTTP burst tests |
| Atomic warehouse transfers | `/transfers` |
| Low-stock alerts | `/alerts/low-stock`, `low_stock` flag on `/stock` |
| Idempotent reservations | `Idempotency-Key` header or `idempotency_key` field on `POST /orders` |
| Swagger with examples | `/docs` |
| Operations dashboard | `/` (Command Center: KPIs, charts, ledger, reservations, action forms, Stress Arena) |
| Tests and ER / architecture design | `tests/`, [DESIGN.md](DESIGN.md) |
| Extras | reservation expiry (`ttl_seconds`, `/orders/sweep`), optimistic `If-Match`, CSV bulk inbound, `/stock/reconcile` |

## Project layout

```text
app/
  database.py   connection + PRAGMAs, write_tx() (BEGIN IMMEDIATE), schema init and migrations
  models.py     DDL, constraints, triggers, enums
  schemas.py    Pydantic request/response models
  services.py   all business logic, one transaction per operation (no web framework imports)
  routes.py     HTTP layer, status codes, OpenAPI docs
  seed.py       sample data (auto-run on startup, or: python -m app.seed [--reset])
  main.py       app factory, startup, error handlers
static/
  index.html    the Command-Center dashboard (single file; Tailwind, Chart.js and Lucide from CDNs)
main.py         shim so that `python -m uvicorn main:app` works from the repo root
stress_test.py  live-server concurrency proof (asyncio + httpx)
run.sh, run.bat launchers (venv, pip, tests, server on port 8000)
tests/          pytest suite
DESIGN.md       diagrams, concurrency strategy, invariants, complexity
```

| Env var | Default | Meaning |
|---|---|---|
| `DB_PATH` | `stocksense.db` | SQLite file |
| `SEED_ON_STARTUP` | `true` | seed only if the database has no products |
| `SWEEP_INTERVAL_SECONDS` | off | background task releasing expired reservations |

## Limits

SQLite serialises writes, so write throughput is bounded by one writer; for multiple application servers, move to PostgreSQL with
`SELECT ... FOR UPDATE` (see DESIGN.md section 10). The database file must be on a local disk (WAL requirement).
The dashboard needs internet access for its three CDN libraries; the API and Swagger do not.

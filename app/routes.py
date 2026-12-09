"""HTTP layer: validation, status codes and OpenAPI documentation only.

All business rules live in ``services.py``. Each handler's docstring is rendered as the endpoint
description in Swagger UI (``/docs``), so it documents behaviour and every status code it can return.

Status code conventions used across the API
    200 OK                 read succeeded, or an action on an existing resource succeeded
    201 Created            a new resource or ledger entry was written
    400 Bad Request        the request is well-formed JSON but logically unusable
                           (same source and destination warehouse, malformed header or CSV body)
    404 Not Found          a referenced product, warehouse, order or transfer does not exist
    409 Conflict           valid request, wrong state: insufficient stock, already cancelled or
                           fulfilled, duplicate sku or code, stale If-Match version
    422 Unprocessable      schema or range validation failed (zero or negative quantity, missing field)
    503 Service Unavailable  write lock not acquired within the busy timeout, retry after 1 second
"""
from typing import Annotated, Optional

from fastapi import APIRouter, Body, Header, Query, Request, Response
from starlette.concurrency import run_in_threadpool

from . import schemas, services
from .services import BadRequest

Limit = Annotated[int, Query(ge=1, le=500, description="Page size (1-500)")]
Offset = Annotated[int, Query(ge=0, description="Number of items to skip")]

# --------------------------------------------------------------------------- example payloads
_TS = "2026-12-09T10:15:00.000+00:00"
EX_PRODUCT = {"id": 1, "sku": "LAP-PRO-14", "name": "ProBook 14 Laptop",
              "description": "14-inch professional laptop", "unit": "unit", "created_at": _TS}
EX_WAREHOUSE = {"id": 1, "code": "MUM", "name": "Mumbai Central Hub", "location": "Mumbai, Maharashtra",
                "created_at": _TS}
EX_STOCK = {"product_id": 7, "sku": "MOU-WL-02", "product_name": "Wireless Mouse", "warehouse_id": 1,
            "warehouse_code": "MUM", "available_qty": 40, "reserved_qty": 0, "reorder_threshold": 15,
            "low_stock": False, "updated_at": _TS, "version": 2}
EX_MOVEMENT = {"id": 101, "product_id": 7, "warehouse_id": 1, "type": "INBOUND", "available_delta": 50,
               "reserved_delta": 0, "available_after": 90, "reserved_after": 0, "reason": "PO-2026-118",
               "ref_type": None, "ref_id": None, "created_at": _TS}
EX_ORDER = {"id": 17, "status": "RESERVED", "customer_ref": "CUST-42", "created_at": _TS, "updated_at": _TS,
            "expires_at": "2026-12-09T10:30:00.000+00:00",
            "lines": [{"product_id": 1, "qty": 2, "allocations": [{"warehouse_id": 1, "qty": 2}]},
                      {"product_id": 7, "qty": 60,
                       "allocations": [{"warehouse_id": 1, "qty": 40}, {"warehouse_id": 2, "qty": 20}]}]}
EX_TRANSFER = {"id": 4, "product_id": 3, "from_warehouse_id": 1, "to_warehouse_id": 3, "qty": 20,
               "note": "Rebalance ahead of festive sale", "created_at": _TS,
               "out_movement_id": 205, "in_movement_id": 206}
EX_ALERT = {"product_id": 10, "sku": "WEB-HD-04", "product_name": "HD Webcam", "warehouse_id": 1,
            "warehouse_code": "MUM", "available_qty": 3, "reserved_qty": 0, "reorder_threshold": 10,
            "deficit": 7, "severity": "LOW"}


def _page(item: dict) -> dict:
    return {"items": [item], "total": 1, "limit": 100, "offset": 0}


def _ok(code: int, description: str, example: dict) -> dict:
    """A documented success response with a realistic example body."""
    return {code: {"description": description, "content": {"application/json": {"example": example}}}}


def _err(code: int, description: str, error_code: str, message: str, details: Optional[dict] = None) -> dict:
    """A documented error response using the API's standard error envelope."""
    return {code: {
        "model": schemas.ErrorResponse,
        "description": description,
        "content": {"application/json": {"example": {"error": {
            "code": error_code, "message": message, "details": details or {}}}}},
    }}


E400_TRANSFER = _err(400, "Source and destination warehouse are the same", "BAD_REQUEST",
                     "source and destination warehouse must differ",
                     {"from_warehouse_id": 1, "to_warehouse_id": 1})
E400_HEADER = _err(400, "Malformed request header or CSV body", "BAD_REQUEST",
                   "If-Match must be the integer version, e.g. 3")
E404_PRODUCT = _err(404, "Product not found", "NOT_FOUND", "Product 999 not found", {"product_id": 999})
E404_WAREHOUSE = _err(404, "Warehouse not found", "NOT_FOUND", "Warehouse 999 not found", {"warehouse_id": 999})
E404_ORDER = _err(404, "Order not found", "NOT_FOUND", "Order 999 not found", {"order_id": 999})
E404_TRANSFER = _err(404, "Transfer not found", "NOT_FOUND", "Transfer 999 not found", {"transfer_id": 999})
E404_ANY = _err(404, "Product or warehouse not found", "NOT_FOUND", "Product 999 not found",
                {"product_id": 999})
E409_DUP_PRODUCT = _err(409, "SKU already exists", "CONFLICT", "Product with sku 'LAP-PRO-14' already exists",
                        {"sku": "LAP-PRO-14"})
E409_DUP_WAREHOUSE = _err(409, "Warehouse code already exists", "CONFLICT",
                          "Warehouse with code 'MUM' already exists", {"code": "MUM"})
E409_STOCK = _err(409, "Not enough available stock", "INSUFFICIENT_STOCK",
                  "Insufficient stock to reserve the order",
                  {"shortfalls": [{"product_id": 4, "requested": 10, "available": 3}]})
E409_MOVE = _err(409, "Operation would make available stock negative", "INSUFFICIENT_STOCK",
                 "Insufficient stock for this operation",
                 {"product_id": 7, "warehouse_id": 1, "available_qty": 5, "reserved_qty": 0,
                  "available_delta": -6, "reserved_delta": 0})
E409_STATE = _err(409, "Order is already in a terminal state", "INVALID_STATE",
                  "Order 17 is already CANCELLED, it cannot become CANCELLED",
                  {"order_id": 17, "current_status": "CANCELLED", "requested_status": "CANCELLED"})
E409_VERSION = _err(409, "Stock level changed since you read it", "VERSION_CONFLICT",
                    "Stock level was modified since you read it",
                    {"expected_version": 3, "current_version": 5})
E422 = _err(422, "Validation error (e.g. quantity must be > 0)", "VALIDATION_ERROR",
            "Request validation failed",
            {"errors": [{"loc": ["body", "qty"], "msg": "Input should be greater than or equal to 1",
                         "type": "greater_than_equal"}]})
E422_KEY = _err(422, "Idempotency key reused with a different request", "IDEMPOTENCY_KEY_REUSED",
                "Idempotency key was already used with a different request", {"idempotency_key": "order-1001"})
E503 = _err(503, "Database busy, retry after 1 second (see Retry-After header)", "DATABASE_BUSY",
            "database is busy, retry shortly")

# ============================================================================== products
products = APIRouter(prefix="/products", tags=["Products"])


@products.post(
    "", response_model=schemas.ProductOut, status_code=201, summary="Create a product",
    responses={**_ok(201, "Product created", EX_PRODUCT), **E409_DUP_PRODUCT, **E422},
)
def create_product(body: schemas.ProductCreate):
    """Create a catalogue product.

    A product is only a definition (SKU, name, unit). Stock is tracked separately per warehouse in
    `/stock`, and appears the first time stock is received (`POST /movements`) or a threshold is set.

    **Status codes**
    - `201` product created
    - `409` a product with this `sku` already exists
    - `422` missing or empty `sku` / `name`
    """
    return services.create_product(body.sku, body.name, body.description, body.unit)


@products.get(
    "", response_model=schemas.ProductPage, summary="List products",
    responses=_ok(200, "A page of products", _page(EX_PRODUCT)),
)
def list_products(limit: Limit = 100, offset: Offset = 0):
    """List products ordered by id, with pagination.

    **Status codes**
    - `200` page of products (`items`, `total`, `limit`, `offset`)
    """
    return services.list_products(limit, offset)


@products.get(
    "/{product_id}", response_model=schemas.ProductOut, summary="Get a product",
    responses={**_ok(200, "The product", EX_PRODUCT), **E404_PRODUCT},
)
def get_product(product_id: int):
    """Fetch one product by id.

    **Status codes**
    - `200` product returned
    - `404` no product with this id (ids outside the 64-bit range are also 404)
    """
    return services.get_product(product_id)


# ============================================================================ warehouses
warehouses = APIRouter(prefix="/warehouses", tags=["Warehouses"])


@warehouses.post(
    "", response_model=schemas.WarehouseOut, status_code=201, summary="Create a warehouse",
    responses={**_ok(201, "Warehouse created", EX_WAREHOUSE), **E409_DUP_WAREHOUSE, **E422},
)
def create_warehouse(body: schemas.WarehouseCreate):
    """Create a warehouse (a stock location).

    **Status codes**
    - `201` warehouse created
    - `409` a warehouse with this `code` already exists
    - `422` missing or empty `code` / `name`
    """
    return services.create_warehouse(body.code, body.name, body.location)


@warehouses.get(
    "", response_model=schemas.WarehousePage, summary="List warehouses",
    responses=_ok(200, "A page of warehouses", _page(EX_WAREHOUSE)),
)
def list_warehouses(limit: Limit = 100, offset: Offset = 0):
    """List warehouses ordered by id, with pagination.

    **Status codes**
    - `200` page of warehouses
    """
    return services.list_warehouses(limit, offset)


@warehouses.get(
    "/{warehouse_id}", response_model=schemas.WarehouseOut, summary="Get a warehouse",
    responses={**_ok(200, "The warehouse", EX_WAREHOUSE), **E404_WAREHOUSE},
)
def get_warehouse(warehouse_id: int):
    """Fetch one warehouse by id.

    **Status codes**
    - `200` warehouse returned
    - `404` no warehouse with this id
    """
    return services.get_warehouse(warehouse_id)


# ================================================================================== stock
stock = APIRouter(prefix="/stock", tags=["Stock"])


@stock.get(
    "", response_model=schemas.StockPage, summary="Stock levels per product and warehouse",
    responses={**_ok(200, "A page of stock levels", _page(EX_STOCK)), **E404_ANY},
)
def list_stock(
    product_id: Optional[int] = Query(None, description="Only this product (404 if it does not exist)"),
    warehouse_id: Optional[int] = Query(None, description="Only this warehouse (404 if it does not exist)"),
    low_stock_only: bool = Query(False, description="Only levels at or below their reorder threshold"),
    limit: Limit = 100,
    offset: Offset = 0,
):
    """List stock levels: one row per product at each warehouse where it is tracked.

    - `available_qty` can be reserved or shipped. `reserved_qty` is held for open orders.
    - `low_stock` is `true` when `available_qty <= reorder_threshold`.
    - `version` increments on every change; send it as `If-Match` to the threshold endpoint for
      optimistic updates.

    **Status codes**
    - `200` page of stock levels
    - `404` `product_id` or `warehouse_id` filter refers to something that does not exist
      (an unknown filter is never silently an empty list)
    """
    return services.list_stock(product_id, warehouse_id, low_stock_only, limit, offset)


# NOTE: declared before "/{product_id}" so that "reconcile" is not parsed as a product id.
@stock.get(
    "/reconcile", response_model=schemas.ReconcileOut, summary="Verify ledger against quantities",
    responses=_ok(200, "Reconciliation report", {"consistent": True, "checked_levels": 36, "drift": []}),
)
def reconcile():
    """Audit check: do the immutable movements add up to the live quantities?

    For every stock level the sum of `available_delta` and `reserved_delta` over all its movements
    must equal the current `available_qty` and `reserved_qty`. `consistent: true` with an empty
    `drift` list proves no quantity ever changed without a ledger entry.

    **Status codes**
    - `200` report returned (inspect `consistent`; this endpoint does not fail on drift)
    """
    return services.reconcile()


@stock.get(
    "/{product_id}", response_model=schemas.ProductStockOut,
    summary="Stock of one product across all warehouses",
    responses={**_ok(200, "Per-warehouse breakdown with totals", {
        "product_id": 7, "sku": "MOU-WL-02", "name": "Wireless Mouse",
        "warehouses": [EX_STOCK],
        "totals": {"available_qty": 95, "reserved_qty": 0, "on_hand_qty": 95,
                   "reorder_threshold": 45, "low_stock": False}}), **E404_PRODUCT},
)
def get_product_stock(product_id: int):
    """Stock of one product at every warehouse, plus totals.

    `on_hand_qty = available_qty + reserved_qty` (physical units in the building).

    **Status codes**
    - `200` breakdown returned
    - `404` product does not exist
    """
    return services.get_product_stock(product_id)


@stock.put(
    "/{product_id}/{warehouse_id}/threshold", response_model=schemas.StockLevelOut,
    summary="Set the reorder (low-stock) threshold",
    responses={**_ok(200, "Threshold updated, new version returned", {**EX_STOCK, "reorder_threshold": 25,
                                                                          "version": 3}),
               **E400_HEADER, **E404_ANY, **E409_VERSION, **E422},
)
def set_threshold(
    product_id: int,
    warehouse_id: int,
    body: schemas.ThresholdUpdate = Body(..., openapi_examples={
        "raise_threshold": {"summary": "Raise the reorder point", "value": {"reorder_threshold": 25}},
        "disable_alert": {"summary": "Effectively disable the alert", "value": {"reorder_threshold": 0}},
    }),
    if_match: Optional[str] = Header(
        None, alias="If-Match", description="Expected `version` of the stock level, e.g. `3`"),
):
    """Set when a product at a warehouse counts as low stock.

    Creates the stock level (with zero quantity) if it does not exist yet.

    **Optimistic locking (optional):** send `If-Match: <version>` using the `version` you read from
    `GET /stock`. If anyone changed that stock level since, the update is refused with `409` and the
    response tells you the `current_version`, so a stale client cannot overwrite newer data.

    **Status codes**
    - `200` threshold updated
    - `400` `If-Match` is not an integer
    - `404` product or warehouse does not exist
    - `409` `VERSION_CONFLICT`: the stock level changed since `If-Match` version
    - `422` threshold is negative, non-integer or above 1,000,000
    """
    expected = None
    if if_match is not None:
        raw = if_match.strip().strip('"')
        if not raw.isdigit():
            raise BadRequest("If-Match must be the integer version, e.g. 3", {"if_match": if_match})
        expected = int(raw)
    return services.set_threshold(product_id, warehouse_id, body.reorder_threshold, expected)


# =============================================================================== movements
movements = APIRouter(prefix="/movements", tags=["Movements"])

_MOVEMENT_EXAMPLES = {
    "inbound": {"summary": "Receive stock from a supplier",
                "value": {"type": "INBOUND", "product_id": 7, "warehouse_id": 1, "quantity": 50,
                          "reason": "PO-2026-118"}},
    "outbound": {"summary": "Ship stock out (non-order)",
                 "value": {"type": "OUTBOUND", "product_id": 7, "warehouse_id": 1, "quantity": 10,
                           "reason": "Trade show samples"}},
    "adjustment_loss": {"summary": "Cycle-count correction (signed, reason required)",
                        "value": {"type": "ADJUSTMENT", "product_id": 7, "warehouse_id": 1, "quantity": -2,
                                  "reason": "2 units damaged, found in cycle count"}},
}


@movements.post(
    "", response_model=schemas.MovementOut, status_code=201,
    summary="Record inbound, outbound or adjustment",
    responses={**_ok(201, "Movement recorded", EX_MOVEMENT), **E404_ANY, **E409_MOVE, **E422, **E503},
)
def create_movement(body: schemas.MovementCreate = Body(..., openapi_examples=_MOVEMENT_EXAMPLES)):
    """Record a stock movement. Every call writes one immutable ledger row.

    | type | quantity | effect on `available_qty` |
    |---|---|---|
    | `INBOUND` | `> 0` | increases (creates the stock level on first receipt) |
    | `OUTBOUND` | `> 0` | decreases |
    | `ADJUSTMENT` | signed, non-zero, `reason` required | increases or decreases |

    A movement that would make `available_qty` negative is rejected and changes nothing. Reserved
    stock can never be taken by an outbound or adjustment, only released or fulfilled via its order.

    **Status codes**
    - `201` movement recorded; response includes `available_after` and `reserved_after`
    - `404` product or warehouse does not exist
    - `409` `INSUFFICIENT_STOCK`: would drive available stock below zero
    - `422` quantity is zero, negative (for inbound/outbound), non-integer or above 1,000,000;
      `reason` missing for an adjustment
    - `503` database busy, retry after the `Retry-After` header
    """
    return services.record_movement(body.type, body.product_id, body.warehouse_id, body.quantity, body.reason)


_CSV_EXAMPLE = ("sku,warehouse_code,quantity,reason\n"
                "LAP-PRO-14,MUM,10,PO-9001\n"
                "CAB-USBC-1M,DEL,200,PO-9002\n")


@movements.post(
    "/bulk-inbound", response_model=schemas.BulkInboundOut, status_code=201,
    summary="Bulk inbound stock from CSV",
    openapi_extra={"requestBody": {"required": True, "content": {
        "text/csv": {"schema": {"type": "string"}, "example": _CSV_EXAMPLE}}}},
    responses={**_ok(201, "All rows applied", {"rows_applied": 2, "units_added": 210}),
               **E400_HEADER,
               **_err(422, "One or more rows are invalid, nothing was applied", "VALIDATION_ERROR",
                      "CSV rejected, no rows were applied",
                      {"error_count": 1, "errors": [{"line": 3, "errors": ["unknown sku 'NOPE'"]}]}),
               **E503},
)
async def bulk_inbound(request: Request):
    """Receive stock for many products and warehouses at once from a CSV body.

    Send the CSV as the raw request body with `Content-Type: text/csv`. Header row required:
    `sku, warehouse_code, quantity` and optional `reason`. Maximum 5000 rows.

    **All-or-nothing:** every row is validated first. If any row is bad, the `422` lists *every*
    bad line number with its problems and no stock is changed.

    **Status codes**
    - `201` all rows applied (`rows_applied`, `units_added`)
    - `400` body is not valid UTF-8
    - `422` missing header columns, no rows, unknown sku or warehouse_code, or quantity not an
      integer between 1 and 1,000,000 (details list the offending lines)
    - `503` database busy, retry after the `Retry-After` header
    """
    raw = await request.body()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise BadRequest("CSV body must be UTF-8 encoded")
    return await run_in_threadpool(services.bulk_inbound, text)


@movements.get(
    "", response_model=schemas.MovementPage, summary="Immutable movement audit history",
    responses={**_ok(200, "A page of movements, newest first", _page(EX_MOVEMENT)), **E404_ANY},
)
def list_movements(
    product_id: Optional[int] = Query(None, description="Only this product (404 if it does not exist)"),
    warehouse_id: Optional[int] = Query(None, description="Only this warehouse (404 if it does not exist)"),
    type: Optional[str] = Query(None, description="INBOUND, OUTBOUND, ADJUSTMENT, RESERVE, RELEASE, "
                                                  "FULFIL, TRANSFER_OUT or TRANSFER_IN"),
    ref_type: Optional[str] = Query(None, description="`ORDER` or `TRANSFER`"),
    ref_id: Optional[int] = Query(None, description="Id of the order or transfer that caused the movement"),
    date_from: Optional[str] = Query(None, description="ISO-8601 lower bound, e.g. 2026-12-01T00:00:00+00:00"),
    date_to: Optional[str] = Query(None, description="ISO-8601 upper bound"),
    limit: Limit = 100,
    offset: Offset = 0,
):
    """The audit trail. Movements are append-only: the database itself rejects UPDATE and DELETE.

    Every quantity change in the system appears here: receipts, shipments, adjustments, reservations
    (`RESERVE`), cancellations (`RELEASE`), fulfilments (`FULFIL`) and both legs of a transfer.
    Filter by `ref_type=ORDER&ref_id=17` to see exactly what one order did to stock.

    **Status codes**
    - `200` page of movements, newest first
    - `404` `product_id` or `warehouse_id` filter does not exist
    - `422` `ref_id` outside the valid range
    """
    return services.list_movements(product_id, warehouse_id, type, ref_type, ref_id, date_from, date_to,
                                   limit, offset)


# ================================================================================== orders
orders = APIRouter(prefix="/orders", tags=["Orders & Reservations"])

_ORDER_EXAMPLES = {
    "simple": {
        "summary": "Single line",
        "value": {"customer_ref": "CUST-1", "lines": [{"product_id": 1, "qty": 2}]},
    },
    "idempotent_multi_line": {
        "summary": "Two lines, preferred warehouse, idempotency key, 15 minute hold",
        "value": {"customer_ref": "CUST-42", "preferred_warehouse_id": 1, "idempotency_key": "order-1001",
                  "ttl_seconds": 900, "lines": [{"product_id": 1, "qty": 2}, {"product_id": 6, "qty": 5}]},
    },
    "split_across_warehouses": {
        "summary": "More than any single warehouse holds (seeded mouse: 40 / 30 / 25)",
        "value": {"customer_ref": "BULK-7", "lines": [{"product_id": 7, "qty": 60}]},
    },
}


@orders.post(
    "", response_model=schemas.OrderOut, status_code=201, summary="Place an order and reserve stock",
    responses={**_ok(201, "Order placed, stock reserved", EX_ORDER),
               **_ok(200, "Idempotent replay: the original order is returned, nothing new was reserved",
                     EX_ORDER),
               **E404_ANY, **E409_STOCK, **E422, **E503},
)
def create_order(
    response: Response,
    body: schemas.OrderCreate = Body(..., openapi_examples=_ORDER_EXAMPLES),
    idempotency_key_header: Optional[str] = Header(
        None, alias="Idempotency-Key", description="Makes the request safe to retry (1-255 characters)"),
):
    """Reserve stock for an order. Moves quantity from `available_qty` to `reserved_qty`.

    **All-or-nothing:** if any line cannot be fully reserved, nothing is reserved and the `409` body
    lists the shortfall of *every* short line. Duplicate products in one order are merged.

    **Warehouse allocation** per line: the `preferred_warehouse_id` if it alone covers the line,
    otherwise the single warehouse with the smallest sufficient stock (best fit), otherwise a split
    across warehouses, largest stock first. The chosen `allocations` are returned.

    **Idempotency:** send `Idempotency-Key` (header) or `idempotency_key` (body).
    - same key, same request: `200`, header `Idempotent-Replay: true`, the *same order id* is
      returned and stock is not deducted again (also when the first attempt failed with `409`)
    - same key, different request: `422`

    **Expiry:** with `ttl_seconds` the reservation is released automatically by the sweeper
    (`POST /orders/sweep`) once it expires, and an expired order can no longer be confirmed.

    **Status codes**
    - `201` order created and stock reserved
    - `200` idempotent replay of an earlier identical request
    - `400` `Idempotency-Key` header and `idempotency_key` body field disagree
    - `404` a product or the preferred warehouse does not exist
    - `409` `INSUFFICIENT_STOCK` with per-line `shortfalls`
    - `422` empty or oversized `lines` (1-100), quantity not an integer from 1 to 1,000,000, or the
      idempotency key was reused with a different request
    - `503` database busy, retry after the `Retry-After` header
    """
    key = idempotency_key_header or body.idempotency_key
    if idempotency_key_header and body.idempotency_key and idempotency_key_header != body.idempotency_key:
        raise BadRequest("Idempotency-Key header and idempotency_key body field differ")
    order, replayed = services.reserve_order(
        [ln.model_dump() for ln in body.lines], body.customer_ref, body.preferred_warehouse_id, key,
        body.ttl_seconds)
    if replayed:
        response.status_code = 200
        response.headers["Idempotent-Replay"] = "true"
    return order


@orders.post(
    "/sweep", response_model=schemas.SweepOut, summary="Release expired reservations",
    responses=_ok(200, "Sweep result", {"count": 1, "released_order_ids": [17]}),
)
def sweep_expired():
    """Cancel every `RESERVED` order whose `expires_at` has passed and return its stock to available.

    Safe to call repeatedly and concurrently: each order is released exactly once. The same sweep runs
    automatically in the background when `SWEEP_INTERVAL_SECONDS` is set.

    **Status codes**
    - `200` sweep finished (`count` may be 0)
    """
    return services.release_expired_orders()


@orders.get(
    "", response_model=schemas.OrderPage, summary="List orders",
    responses={**_ok(200, "A page of orders, newest first", _page(EX_ORDER)), **E422},
)
def list_orders(
    status: Optional[str] = Query(None, description="`RESERVED`, `CONFIRMED` or `CANCELLED`"),
    limit: Limit = 100,
    offset: Offset = 0,
):
    """List orders with their lines and warehouse allocations, newest first.

    **Status codes**
    - `200` page of orders
    - `422` `status` is not one of the three valid values
    """
    return services.list_orders(status, limit, offset)


@orders.get(
    "/{order_id}", response_model=schemas.OrderOut, summary="Get an order",
    responses={**_ok(200, "The order", EX_ORDER), **E404_ORDER},
)
def get_order(order_id: int):
    """Fetch one order with its lines and the warehouse each unit was reserved from.

    **Status codes**
    - `200` order returned
    - `404` no order with this id
    """
    return services.get_order(order_id)


@orders.post(
    "/{order_id}/cancel", response_model=schemas.OrderOut,
    summary="Cancel an order and release its reservation",
    responses={**_ok(200, "Order cancelled, stock released", {**EX_ORDER, "status": "CANCELLED"}),
               **E404_ORDER, **E409_STATE},
)
def cancel_order(order_id: int):
    """Cancel a `RESERVED` order. Returns exactly the reserved quantities to `available_qty` at the
    warehouses they came from (`RELEASE` movements). Physical stock is never exceeded.

    State machine: `RESERVED -> CANCELLED` or `RESERVED -> CONFIRMED`. Anything else is refused,
    including cancelling twice, so stock can never be released twice. Under concurrent confirm and
    cancel calls on one order, exactly one wins.

    **Status codes**
    - `200` order cancelled and stock released
    - `404` no order with this id
    - `409` `INVALID_STATE`: already `CANCELLED` or already `CONFIRMED`
    """
    return services.cancel_order(order_id)


@orders.post(
    "/{order_id}/confirm", response_model=schemas.OrderOut, summary="Confirm (fulfil) an order",
    responses={**_ok(200, "Order fulfilled, reserved stock consumed", {**EX_ORDER, "status": "CONFIRMED"}),
               **E404_ORDER, **E409_STATE},
)
def confirm_order(order_id: int):
    """Fulfil a `RESERVED` order. The reserved units leave the warehouse (`FULFIL` movements:
    `reserved_qty` decreases, `available_qty` is unchanged). This is the only operation that
    shrinks physical stock for an order.

    **Status codes**
    - `200` order confirmed
    - `404` no order with this id
    - `409` `INVALID_STATE`: already `CONFIRMED`, `CANCELLED`, or its reservation has expired
    """
    return services.confirm_order(order_id)


# ============================================================================== transfers
transfers = APIRouter(prefix="/transfers", tags=["Transfers"])


@transfers.post(
    "", response_model=schemas.TransferOut, status_code=201,
    summary="Atomically transfer stock between warehouses",
    responses={**_ok(201, "Stock moved", EX_TRANSFER), **E400_TRANSFER, **E404_ANY, **E409_MOVE, **E422,
               **E503},
)
def create_transfer(body: schemas.TransferCreate = Body(..., openapi_examples={
    "rebalance": {"summary": "Move 20 phones from Mumbai to Bengaluru",
                  "value": {"product_id": 3, "from_warehouse_id": 1, "to_warehouse_id": 3, "qty": 20,
                            "note": "Rebalance ahead of festive sale"}},
    "small": {"summary": "Move 5 keyboards from Delhi to Mumbai",
              "value": {"product_id": 6, "from_warehouse_id": 2, "to_warehouse_id": 1, "qty": 5}},
})):
    """Move available stock from one warehouse to another in a single atomic transaction.

    Writes two linked movements (`TRANSFER_OUT`, `TRANSFER_IN`) sharing the transfer id. If any
    step fails nothing changes: the source is never debited without the destination being credited.
    Total quantity across warehouses is unchanged. Reserved stock cannot be transferred, only
    available stock.

    **Status codes**
    - `201` transfer completed
    - `400` source and destination warehouse are the same
    - `404` product or either warehouse does not exist
    - `409` `INSUFFICIENT_STOCK`: source `available_qty` is lower than `qty` (details show both numbers)
    - `422` `qty` is zero, negative, non-integer or above 1,000,000
    - `503` database busy, retry after the `Retry-After` header
    """
    return services.transfer_stock(body.product_id, body.from_warehouse_id, body.to_warehouse_id,
                                   body.qty, body.note)


@transfers.get(
    "", response_model=schemas.TransferPage, summary="List transfers",
    responses={**_ok(200, "A page of transfers, newest first", _page(EX_TRANSFER)), **E404_PRODUCT},
)
def list_transfers(
    product_id: Optional[int] = Query(None, description="Only this product (404 if it does not exist)"),
    limit: Limit = 100,
    offset: Offset = 0,
):
    """List completed transfers, newest first.

    **Status codes**
    - `200` page of transfers
    - `404` `product_id` filter does not exist
    """
    return services.list_transfers(product_id, limit, offset)


@transfers.get(
    "/{transfer_id}", response_model=schemas.TransferOut, summary="Get a transfer",
    responses={**_ok(200, "The transfer", EX_TRANSFER), **E404_TRANSFER},
)
def get_transfer(transfer_id: int):
    """Fetch one transfer, including the ids of its two ledger movements.

    **Status codes**
    - `200` transfer returned
    - `404` no transfer with this id
    """
    return services.get_transfer(transfer_id)


# ================================================================================== alerts
alerts = APIRouter(prefix="/alerts", tags=["Alerts"])


@alerts.get(
    "/low-stock", response_model=schemas.AlertsOut, summary="Low-stock alerts",
    responses={**_ok(200, "Alerts, most severe first", {"count": 1, "items": [EX_ALERT]}), **E404_ANY},
)
def low_stock(
    warehouse_id: Optional[int] = Query(None, description="Only this warehouse (404 if it does not exist)"),
    product_id: Optional[int] = Query(None, description="Only this product (404 if it does not exist)"),
    aggregate: bool = Query(False, description="Sum across warehouses per product instead of per location"),
):
    """Stock levels where `available_qty <= reorder_threshold`, most severe first.

    - `deficit = reorder_threshold - available_qty`; results are sorted by deficit, descending.
    - `severity` is `OUT_OF_STOCK` when nothing is available, otherwise `LOW`.
    - Reserved stock does not count as available, so a large reservation can trigger an alert.
    - `aggregate=true` evaluates each product across all warehouses combined (no warehouse fields).

    **Status codes**
    - `200` alerts returned (`count` may be 0)
    - `404` `product_id` or `warehouse_id` filter does not exist
    """
    return services.low_stock_alerts(warehouse_id, product_id, aggregate)


ALL_ROUTERS = [products, warehouses, stock, movements, orders, transfers, alerts]

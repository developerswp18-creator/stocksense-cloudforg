"""HTTP layer: validation, status codes and OpenAPI documentation only.
All business rules live in services.py."""
from typing import Annotated, Optional

from fastapi import APIRouter, Body, Header, Query, Request, Response
from starlette.concurrency import run_in_threadpool

from . import schemas, services
from .services import ValidationFailure

Limit = Annotated[int, Query(ge=1, le=500, description="Page size")]
Offset = Annotated[int, Query(ge=0, description="Items to skip")]


def _err(code: int, description: str, example_code: str, example_details: Optional[dict] = None) -> dict:
    return {
        "model": schemas.ErrorResponse,
        "description": description,
        "content": {"application/json": {"example": {"error": {
            "code": example_code, "message": description, "details": example_details or {}}}}},
    }


E400 = {400: _err(400, "Bad request", "BAD_REQUEST", {"from_warehouse_id": 1, "to_warehouse_id": 1})}
E404 = {404: _err(404, "Resource not found", "NOT_FOUND", {"product_id": 999})}
E409 = {409: _err(409, "Conflict", "CONFLICT")}
E422 = {422: _err(422, "Validation error", "VALIDATION_ERROR")}
E503 = {503: _err(503, "Database busy, retry shortly (see Retry-After)", "DATABASE_BUSY")}
E_STOCK = {409: _err(409, "Insufficient stock", "INSUFFICIENT_STOCK",
                     {"shortfalls": [{"product_id": 4, "requested": 10, "available": 3}]})}

# ------------------------------------------------------------------ products
products = APIRouter(prefix="/products", tags=["Products"])


@products.post("", response_model=schemas.ProductOut, status_code=201, summary="Create a product",
               responses={**E409, **E422})
def create_product(body: schemas.ProductCreate):
    return services.create_product(body.sku, body.name, body.description, body.unit)


@products.get("", response_model=schemas.ProductPage, summary="List products")
def list_products(limit: Limit = 100, offset: Offset = 0):
    return services.list_products(limit, offset)


@products.get("/{product_id}", response_model=schemas.ProductOut, summary="Get a product", responses=E404)
def get_product(product_id: int):
    return services.get_product(product_id)


# ---------------------------------------------------------------- warehouses
warehouses = APIRouter(prefix="/warehouses", tags=["Warehouses"])


@warehouses.post("", response_model=schemas.WarehouseOut, status_code=201, summary="Create a warehouse",
                 responses={**E409, **E422})
def create_warehouse(body: schemas.WarehouseCreate):
    return services.create_warehouse(body.code, body.name, body.location)


@warehouses.get("", response_model=schemas.WarehousePage, summary="List warehouses")
def list_warehouses(limit: Limit = 100, offset: Offset = 0):
    return services.list_warehouses(limit, offset)


@warehouses.get("/{warehouse_id}", response_model=schemas.WarehouseOut, summary="Get a warehouse",
                responses=E404)
def get_warehouse(warehouse_id: int):
    return services.get_warehouse(warehouse_id)


# --------------------------------------------------------------------- stock
stock = APIRouter(prefix="/stock", tags=["Stock"])


@stock.get("", response_model=schemas.StockPage, summary="Stock levels per product and warehouse",
           description="`low_stock` is true when `available_qty <= reorder_threshold`.")
def list_stock(product_id: Optional[int] = None, warehouse_id: Optional[int] = None,
               low_stock_only: bool = False, limit: Limit = 100, offset: Offset = 0):
    return services.list_stock(product_id, warehouse_id, low_stock_only, limit, offset)


# NOTE: declared before "/{product_id}" so "reconcile" is not parsed as an id.
@stock.get("/reconcile", response_model=schemas.ReconcileOut, summary="Verify ledger vs. quantities",
           description="Checks that the sum of all movement deltas equals the current available and "
                       "reserved quantity of every stock level. `consistent: true` means zero drift.")
def reconcile():
    return services.reconcile()


@stock.get("/{product_id}", response_model=schemas.ProductStockOut,
           summary="Stock of one product across all warehouses", responses=E404)
def get_product_stock(product_id: int):
    return services.get_product_stock(product_id)


@stock.put("/{product_id}/{warehouse_id}/threshold", response_model=schemas.StockLevelOut,
           summary="Set the reorder (low-stock) threshold",
           description="Optional optimistic locking: send `If-Match: <version>` (the `version` from "
                       "`GET /stock`). If the stock level changed since, the call fails with 409 "
                       "`VERSION_CONFLICT` and reports `current_version`.",
           responses={**E404, **E422,
                      409: _err(409, "Stock level changed since you read it", "VERSION_CONFLICT",
                                {"expected_version": 3, "current_version": 5})})
def set_threshold(product_id: int, warehouse_id: int, body: schemas.ThresholdUpdate,
                  if_match: Optional[str] = Header(None, alias="If-Match",
                                                   description="Expected `version` of the stock level")):
    expected = None
    if if_match is not None:
        raw = if_match.strip().strip('"')
        if not raw.isdigit():
            raise ValidationFailure("If-Match must be the integer version, e.g. 3")
        expected = int(raw)
    return services.set_threshold(product_id, warehouse_id, body.reorder_threshold, expected)


# ----------------------------------------------------------------- movements
movements = APIRouter(prefix="/movements", tags=["Movements"])


@movements.post("", response_model=schemas.MovementOut, status_code=201,
                summary="Record inbound, outbound or adjustment",
                description="INBOUND adds stock, OUTBOUND removes it, ADJUSTMENT applies a signed delta "
                            "and requires a `reason`. Operations that would make stock negative return 409 "
                            "and change nothing.",
                responses={**E404, **E_STOCK, **E422, **E503})
def create_movement(body: schemas.MovementCreate):
    return services.record_movement(body.type, body.product_id, body.warehouse_id, body.quantity, body.reason)


_CSV_EXAMPLE = ("sku,warehouse_code,quantity,reason\n"
                "LAP-PRO-14,MUM,10,PO-9001\n"
                "CAB-USBC-1M,DEL,200,PO-9002\n")


@movements.post("/bulk-inbound", response_model=schemas.BulkInboundOut, status_code=201,
                summary="Bulk inbound stock from CSV",
                description="Send the CSV as the raw request body (`Content-Type: text/csv`). Columns: "
                            "`sku, warehouse_code, quantity, reason` (reason optional). All-or-nothing: if any "
                            "row is invalid the 422 lists every bad line and nothing is applied. Max 5000 rows.",
                openapi_extra={"requestBody": {"required": True, "content": {
                    "text/csv": {"schema": {"type": "string"}, "example": _CSV_EXAMPLE}}}},
                responses={**E422, **E503})
async def bulk_inbound(request: Request):
    raw = await request.body()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValidationFailure("CSV body must be UTF-8")
    return await run_in_threadpool(services.bulk_inbound, text)


@movements.get("", response_model=schemas.MovementPage, summary="Immutable movement audit history",
               description="Newest first. `date_from` / `date_to` are ISO-8601 timestamps.")
def list_movements(product_id: Optional[int] = None, warehouse_id: Optional[int] = None,
                   type: Optional[str] = Query(None, description="e.g. INBOUND, RESERVE, TRANSFER_OUT"),
                   ref_type: Optional[str] = Query(None, description="ORDER or TRANSFER"),
                   ref_id: Optional[int] = None, date_from: Optional[str] = None,
                   date_to: Optional[str] = None, limit: Limit = 100, offset: Offset = 0):
    return services.list_movements(product_id, warehouse_id, type, ref_type, ref_id, date_from, date_to,
                                   limit, offset)


# -------------------------------------------------------------------- orders
orders = APIRouter(prefix="/orders", tags=["Orders & Reservations"])

_ORDER_EXAMPLES = {
    "simple": {
        "summary": "Single line",
        "value": {"customer_ref": "CUST-1", "lines": [{"product_id": 1, "qty": 2}]},
    },
    "idempotent_multi_line": {
        "summary": "Two lines, preferred warehouse, idempotency key",
        "value": {"customer_ref": "CUST-42", "preferred_warehouse_id": 1,
                  "idempotency_key": "order-1001",
                  "lines": [{"product_id": 1, "qty": 2}, {"product_id": 6, "qty": 5}]},
    },
    "split_across_warehouses": {
        "summary": "Quantity larger than any single warehouse (seeded mouse: 40/30/25)",
        "value": {"customer_ref": "BULK-7", "lines": [{"product_id": 7, "qty": 60}]},
    },
}


@orders.post("", response_model=schemas.OrderOut, status_code=201, summary="Place an order and reserve stock",
             description=(
                 "All-or-nothing: if any line cannot be fully reserved nothing is reserved and the 409 "
                 "body lists every shortfall. A line may be split across warehouses.\n\n"
                 "**Idempotency**: send `Idempotency-Key` (header) or `idempotency_key` (body). Replaying the "
                 "same key with the same body returns the original result (HTTP 200, header "
                 "`Idempotent-Replay: true`) without reserving again. Same key with a different body is 422."),
             responses={**E404, **E_STOCK, **E422, **E503,
                        200: {"description": "Idempotent replay of an earlier request",
                              "model": schemas.OrderOut}})
def create_order(
    response: Response,
    body: schemas.OrderCreate = Body(..., openapi_examples=_ORDER_EXAMPLES),
    idempotency_key_header: Optional[str] = Header(None, alias="Idempotency-Key",
                                                   description="Makes the request safe to retry"),
):
    key = idempotency_key_header or body.idempotency_key
    if idempotency_key_header and body.idempotency_key and idempotency_key_header != body.idempotency_key:
        raise ValidationFailure("Idempotency-Key header and idempotency_key body field differ")
    order, replayed = services.reserve_order(
        [ln.model_dump() for ln in body.lines], body.customer_ref, body.preferred_warehouse_id, key,
        body.ttl_seconds)
    if replayed:
        response.status_code = 200
        response.headers["Idempotent-Replay"] = "true"
    return order


@orders.post("/sweep", response_model=schemas.SweepOut, summary="Release expired reservations",
             description="Cancels every RESERVED order whose `expires_at` has passed and returns its stock "
                         "to available. Also runs automatically when `SWEEP_INTERVAL_SECONDS` is set.")
def sweep_expired():
    return services.release_expired_orders()


@orders.get("", response_model=schemas.OrderPage, summary="List orders", responses=E422)
def list_orders(status: Optional[str] = Query(None, description="RESERVED, CONFIRMED or CANCELLED"),
                limit: Limit = 100, offset: Offset = 0):
    return services.list_orders(status, limit, offset)


@orders.get("/{order_id}", response_model=schemas.OrderOut, summary="Get an order", responses=E404)
def get_order(order_id: int):
    return services.get_order(order_id)


@orders.post("/{order_id}/cancel", response_model=schemas.OrderOut,
             summary="Cancel an order and release its reservation",
             description="Valid from RESERVED only. An already CANCELLED or CONFIRMED order returns 409, "
                         "and stock is never released twice.",
             responses={**E404, **E409})
def cancel_order(order_id: int):
    return services.cancel_order(order_id)


@orders.post("/{order_id}/confirm", response_model=schemas.OrderOut,
             summary="Confirm (fulfil) an order",
             description="Valid from RESERVED only: reserved stock leaves the warehouse. An already CONFIRMED "
                         "or CANCELLED order returns 409. An unknown order returns 404.",
             responses={**E404, **E409})
def confirm_order(order_id: int):
    return services.confirm_order(order_id)


# ----------------------------------------------------------------- transfers
transfers = APIRouter(prefix="/transfers", tags=["Transfers"])


@transfers.post("", response_model=schemas.TransferOut, status_code=201,
                summary="Atomically transfer stock between warehouses",
                description="Moves *available* stock only (reserved stock cannot be transferred). Writes two "
                            "linked movements, TRANSFER_OUT and TRANSFER_IN, in one transaction. Same source "
                            "and destination returns 400.",
                responses={**E400, **E404, **E_STOCK, **E422, **E503})
def create_transfer(body: schemas.TransferCreate):
    return services.transfer_stock(body.product_id, body.from_warehouse_id, body.to_warehouse_id,
                                   body.qty, body.note)


@transfers.get("", response_model=schemas.TransferPage, summary="List transfers")
def list_transfers(product_id: Optional[int] = None, limit: Limit = 100, offset: Offset = 0):
    return services.list_transfers(product_id, limit, offset)


@transfers.get("/{transfer_id}", response_model=schemas.TransferOut, summary="Get a transfer",
               responses=E404)
def get_transfer(transfer_id: int):
    return services.get_transfer(transfer_id)


# -------------------------------------------------------------------- alerts
alerts = APIRouter(prefix="/alerts", tags=["Alerts"])


@alerts.get("/low-stock", response_model=schemas.AlertsOut, summary="Low-stock alerts",
            description="Stock levels with `available_qty <= reorder_threshold`, most severe first "
                        "(`deficit = threshold - available`). `aggregate=true` sums across warehouses per product.")
def low_stock(warehouse_id: Optional[int] = None, product_id: Optional[int] = None, aggregate: bool = False):
    return services.low_stock_alerts(warehouse_id, product_id, aggregate)


ALL_ROUTERS = [products, warehouses, stock, movements, orders, transfers, alerts]

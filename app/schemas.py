"""Pydantic request/response models with OpenAPI examples."""
from typing import Annotated, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_QTY = 1_000_000

# strict=True: "5", 5.0 and true are rejected, only real JSON integers pass
PosQty = Annotated[int, Field(strict=True, ge=1, le=MAX_QTY)]
SignedQty = Annotated[int, Field(strict=True, ge=-MAX_QTY, le=MAX_QTY)]


def _ex(*examples):
    return ConfigDict(json_schema_extra={"examples": list(examples)})


# ------------------------------------------------------------------ requests
class ProductCreate(BaseModel):
    sku: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=200)
    description: Optional[str] = Field(None, max_length=1000)
    unit: str = Field("unit", max_length=32)
    model_config = _ex({"sku": "TAB-10-PRO", "name": "10in Pro Tablet",
                        "description": "10-inch tablet, 128GB", "unit": "unit"})


class WarehouseCreate(BaseModel):
    code: str = Field(..., min_length=1, max_length=32)
    name: str = Field(..., min_length=1, max_length=200)
    location: Optional[str] = Field(None, max_length=200)
    model_config = _ex({"code": "HYD", "name": "Hyderabad Fulfilment Centre",
                        "location": "Hyderabad, Telangana"})


class MovementCreate(BaseModel):
    type: Literal["INBOUND", "OUTBOUND", "ADJUSTMENT"]
    product_id: int
    warehouse_id: int
    quantity: SignedQty = Field(..., description="> 0 for INBOUND/OUTBOUND; signed non-zero for ADJUSTMENT")
    reason: Optional[str] = Field(None, max_length=500, description="Required for ADJUSTMENT")

    @model_validator(mode="after")
    def _check_quantity_for_type(self):
        if self.type == "ADJUSTMENT":
            if self.quantity == 0:
                raise ValueError("adjustment quantity must not be zero")
            if not (self.reason or "").strip():
                raise ValueError("reason is required for ADJUSTMENT")
        elif self.quantity <= 0:
            raise ValueError(f"{self.type} quantity must be greater than 0")
        return self

    model_config = _ex(
        {"type": "INBOUND", "product_id": 1, "warehouse_id": 1, "quantity": 50, "reason": "PO-2026-118"},
        {"type": "ADJUSTMENT", "product_id": 1, "warehouse_id": 1, "quantity": -2,
         "reason": "Damaged units found in cycle count"},
    )


class OrderLineIn(BaseModel):
    product_id: int
    qty: PosQty


class OrderCreate(BaseModel):
    lines: List[OrderLineIn] = Field(..., min_length=1, max_length=100)
    customer_ref: Optional[str] = Field(None, max_length=100)
    preferred_warehouse_id: Optional[int] = Field(None, description="Try this warehouse first")
    ttl_seconds: Optional[int] = Field(
        None, ge=1, le=2_592_000,
        description="Reservation lifetime. After this the reservation is released by the sweeper "
                    "(POST /orders/sweep or the background task) and the order can no longer be confirmed.")
    idempotency_key: Optional[str] = Field(
        None, min_length=1, max_length=255,
        description="Alternative to the Idempotency-Key header. Same key + same body replays the first result.")
    model_config = _ex({
        "customer_ref": "CUST-42",
        "preferred_warehouse_id": 1,
        "idempotency_key": "order-1001",
        "ttl_seconds": 900,
        "lines": [{"product_id": 1, "qty": 2}, {"product_id": 7, "qty": 60}],
    })


class TransferCreate(BaseModel):
    product_id: int
    from_warehouse_id: int
    to_warehouse_id: int
    qty: PosQty
    note: Optional[str] = Field(None, max_length=500)
    model_config = _ex({"product_id": 3, "from_warehouse_id": 1, "to_warehouse_id": 3, "qty": 20,
                        "note": "Rebalance ahead of festive sale"})


class ThresholdUpdate(BaseModel):
    reorder_threshold: int = Field(..., ge=0, le=MAX_QTY)
    model_config = _ex({"reorder_threshold": 25})


# ----------------------------------------------------------------- responses
class ProductOut(BaseModel):
    id: int
    sku: str
    name: str
    description: Optional[str] = None
    unit: str
    created_at: str


class WarehouseOut(BaseModel):
    id: int
    code: str
    name: str
    location: Optional[str] = None
    created_at: str


class StockLevelOut(BaseModel):
    product_id: int
    sku: str
    product_name: str
    warehouse_id: int
    warehouse_code: str
    available_qty: int
    reserved_qty: int
    reorder_threshold: int
    low_stock: bool
    updated_at: str
    version: int = Field(0, description="Increments on every change. Send as If-Match for optimistic updates.")


class StockTotals(BaseModel):
    available_qty: int
    reserved_qty: int
    on_hand_qty: int
    reorder_threshold: int
    low_stock: bool


class ProductStockOut(BaseModel):
    product_id: int
    sku: str
    name: str
    warehouses: List[StockLevelOut]
    totals: StockTotals


class MovementOut(BaseModel):
    id: int
    product_id: int
    warehouse_id: int
    type: str
    available_delta: int
    reserved_delta: int
    available_after: int
    reserved_after: int
    reason: Optional[str] = None
    ref_type: Optional[str] = None
    ref_id: Optional[int] = None
    created_at: str


class AllocationOut(BaseModel):
    warehouse_id: int
    qty: int


class OrderLineOut(BaseModel):
    product_id: int
    qty: int
    allocations: List[AllocationOut]


class OrderOut(BaseModel):
    id: int
    status: Literal["RESERVED", "CONFIRMED", "CANCELLED"]
    customer_ref: Optional[str] = None
    created_at: str
    updated_at: str
    expires_at: Optional[str] = None
    lines: List[OrderLineOut]
    model_config = _ex({
        "id": 17, "status": "RESERVED", "customer_ref": "CUST-42",
        "created_at": "2026-12-09T10:15:00.000+00:00", "updated_at": "2026-12-09T10:15:00.000+00:00",
        "lines": [{"product_id": 1, "qty": 2, "allocations": [{"warehouse_id": 1, "qty": 2}]},
                  {"product_id": 7, "qty": 60,
                   "allocations": [{"warehouse_id": 1, "qty": 40}, {"warehouse_id": 2, "qty": 20}]}],
    })


class SweepOut(BaseModel):
    count: int
    released_order_ids: List[int]


class BulkInboundOut(BaseModel):
    rows_applied: int
    units_added: int


class TransferOut(BaseModel):
    id: int
    product_id: int
    from_warehouse_id: int
    to_warehouse_id: int
    qty: int
    note: Optional[str] = None
    created_at: str
    out_movement_id: Optional[int] = None
    in_movement_id: Optional[int] = None


class AlertOut(BaseModel):
    product_id: int
    sku: str
    product_name: str
    warehouse_id: Optional[int] = None
    warehouse_code: Optional[str] = None
    available_qty: int
    reserved_qty: int
    reorder_threshold: int
    deficit: int
    severity: Literal["LOW", "OUT_OF_STOCK"]


class AlertsOut(BaseModel):
    count: int
    items: List[AlertOut]


class DriftItem(BaseModel):
    product_id: int
    warehouse_id: int
    available_qty: int
    reserved_qty: int
    ledger_available: int
    ledger_reserved: int


class ReconcileOut(BaseModel):
    consistent: bool
    checked_levels: int
    drift: List[DriftItem]


class _Page(BaseModel):
    total: int
    limit: int
    offset: int


class ProductPage(_Page):
    items: List[ProductOut]


class WarehousePage(_Page):
    items: List[WarehouseOut]


class StockPage(_Page):
    items: List[StockLevelOut]


class MovementPage(_Page):
    items: List[MovementOut]


class OrderPage(_Page):
    items: List[OrderOut]


class TransferPage(_Page):
    items: List[TransferOut]


class ErrorBody(BaseModel):
    code: str
    message: str
    details: dict = {}


class ErrorResponse(BaseModel):
    error: ErrorBody
    model_config = _ex({"error": {"code": "INSUFFICIENT_STOCK",
                                  "message": "Insufficient stock to reserve the order",
                                  "details": {"shortfalls": [{"product_id": 4, "requested": 10, "available": 3}]}}})

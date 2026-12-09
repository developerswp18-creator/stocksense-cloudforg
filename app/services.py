"""Business logic. Framework-free: takes and returns plain dicts.

Every quantity change goes through ``_apply_delta``, which performs a guarded
UPDATE and writes the ledger row in the same transaction.
"""
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import sqlite3
from typing import Any, Iterable, Optional

from .database import read_conn, utcnow, write_tx

MAX_QTY = 1_000_000
MAX_LINES = 100
MAX_PAGE = 500
MAX_TTL = 30 * 24 * 3600
MAX_ID = 2**63 - 1  # SQLite INTEGER range; larger ids would crash the driver
MAX_CSV_ROWS = 5000
MOVEMENT_TYPES = ("INBOUND", "OUTBOUND", "ADJUSTMENT", "RESERVE", "RELEASE", "FULFIL", "TRANSFER_OUT",
                  "TRANSFER_IN")
REF_TYPES = ("ORDER", "TRANSFER")


# ------------------------------------------------------------------ errors
class DomainError(Exception):
    status_code = 400
    code = "ERROR"

    def __init__(self, message: str, details: Optional[dict] = None, headers: Optional[dict] = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}
        self.headers = headers or {}

    def body(self) -> dict:
        return {"error": {"code": self.code, "message": self.message, "details": self.details}}


class BadRequest(DomainError):
    status_code, code = 400, "BAD_REQUEST"


class NotFound(DomainError):
    status_code, code = 404, "NOT_FOUND"


class Conflict(DomainError):
    status_code, code = 409, "CONFLICT"


class InsufficientStock(DomainError):
    status_code, code = 409, "INSUFFICIENT_STOCK"


class InvalidState(DomainError):
    status_code, code = 409, "INVALID_STATE"


class ValidationFailure(DomainError):
    status_code, code = 422, "VALIDATION_ERROR"


class VersionConflict(DomainError):
    status_code, code = 409, "VERSION_CONFLICT"


class IdempotencyMismatch(DomainError):
    status_code, code = 422, "IDEMPOTENCY_KEY_REUSED"


# ----------------------------------------------------------------- helpers
def _row(r: Optional[sqlite3.Row]) -> Optional[dict]:
    return dict(r) if r is not None else None


def _id_ok(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= MAX_ID


def _check_qty(value: Any, field: str = "qty") -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationFailure(f"{field} must be an integer")
    if value < 1 or value > MAX_QTY:
        raise ValidationFailure(f"{field} must be between 1 and {MAX_QTY}")
    return value


def _text(value: Any, field: str, max_len: int, required: bool = False) -> Optional[str]:
    """Bound free-text input at the service layer too, so direct callers cannot bypass the HTTP schema."""
    if value is None:
        if required:
            raise ValidationFailure(f"{field} is required")
        return None
    if not isinstance(value, str):
        raise ValidationFailure(f"{field} must be a string")
    value = value.strip()
    if required and not value:
        raise ValidationFailure(f"{field} is required")
    if len(value) > max_len:
        raise ValidationFailure(f"{field} must be at most {max_len} characters")
    return value


def _iso(value: Optional[str], field: str) -> Optional[str]:
    """Parse an ISO-8601 date/time (naive means UTC) into the stored fixed-width UTC format."""
    if value is None or value == "":
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        raise ValidationFailure(f"{field} must be an ISO-8601 date or timestamp", {field: value})
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def _page(limit: int, offset: int) -> tuple[int, int]:
    if not isinstance(limit, int) or not isinstance(offset, int) or limit < 1 or offset < 0:
        raise ValidationFailure("limit must be >= 1 and offset >= 0")
    return min(limit, MAX_PAGE), offset


def _require_product(conn, product_id: int) -> dict:
    r = None if not _id_ok(product_id) else conn.execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()
    if r is None:
        raise NotFound(f"Product {product_id} not found", {"product_id": product_id})
    return dict(r)


def _require_warehouse(conn, warehouse_id: int) -> dict:
    r = None if not _id_ok(warehouse_id) else conn.execute("SELECT * FROM warehouses WHERE id=?", (warehouse_id,)).fetchone()
    if r is None:
        raise NotFound(f"Warehouse {warehouse_id} not found", {"warehouse_id": warehouse_id})
    return dict(r)


# ----------------------------------------------------- ledger core (private)
def _set_threshold(
    conn, product_id: int, warehouse_id: int, threshold: int, expected_version: Optional[int] = None
) -> None:
    """Set the reorder threshold. With ``expected_version`` the UPDATE only applies if the
    row is still at that version (optimistic concurrency), else VersionConflict."""
    now = utcnow()
    conn.execute(
        "INSERT OR IGNORE INTO stock_levels(product_id, warehouse_id, available_qty, reserved_qty,"
        " reorder_threshold, updated_at) VALUES (?,?,0,0,0,?)",
        (product_id, warehouse_id, now),
    )
    cur = conn.execute(
        "UPDATE stock_levels SET reorder_threshold=?, updated_at=?, version=version+1"
        " WHERE product_id=? AND warehouse_id=? AND (? IS NULL OR version=?)",
        (threshold, now, product_id, warehouse_id, expected_version, expected_version),
    )
    if cur.rowcount == 0:
        current = conn.execute(
            "SELECT version FROM stock_levels WHERE product_id=? AND warehouse_id=?",
            (product_id, warehouse_id),
        ).fetchone()["version"]
        raise VersionConflict(
            "Stock level was modified since you read it",
            {"expected_version": expected_version, "current_version": current},
        )


def _apply_delta(
    conn,
    product_id: int,
    warehouse_id: int,
    mtype: str,
    a_delta: int,
    r_delta: int,
    reason: Optional[str],
    ref_type: Optional[str],
    ref_id: Optional[int],
) -> int:
    """Guarded quantity change plus immutable ledger row. Returns movement id.

    The WHERE clause refuses any change that would drive a quantity negative,
    so even without the surrounding write lock this could not oversell.
    """
    now = utcnow()
    if a_delta > 0:
        conn.execute(
            "INSERT OR IGNORE INTO stock_levels(product_id, warehouse_id, available_qty, reserved_qty,"
            " reorder_threshold, updated_at) VALUES (?,?,0,0,0,?)",
            (product_id, warehouse_id, now),
        )
    cur = conn.execute(
        "UPDATE stock_levels SET available_qty = available_qty + :a, reserved_qty = reserved_qty + :r,"
        " updated_at = :now, version = version + 1 WHERE product_id = :p AND warehouse_id = :w"
        " AND available_qty + :a >= 0 AND reserved_qty + :r >= 0",
        {"a": a_delta, "r": r_delta, "now": now, "p": product_id, "w": warehouse_id},
    )
    if cur.rowcount == 0:
        lvl = conn.execute(
            "SELECT available_qty, reserved_qty FROM stock_levels WHERE product_id=? AND warehouse_id=?",
            (product_id, warehouse_id),
        ).fetchone()
        raise InsufficientStock(
            "Insufficient stock for this operation",
            {
                "product_id": product_id,
                "warehouse_id": warehouse_id,
                "available_qty": lvl["available_qty"] if lvl else 0,
                "reserved_qty": lvl["reserved_qty"] if lvl else 0,
                "available_delta": a_delta,
                "reserved_delta": r_delta,
            },
        )
    after = conn.execute(
        "SELECT available_qty, reserved_qty FROM stock_levels WHERE product_id=? AND warehouse_id=?",
        (product_id, warehouse_id),
    ).fetchone()
    cur = conn.execute(
        "INSERT INTO stock_movements(product_id, warehouse_id, type, available_delta, reserved_delta,"
        " available_after, reserved_after, reason, ref_type, ref_id, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (product_id, warehouse_id, mtype, a_delta, r_delta, after["available_qty"],
         after["reserved_qty"], reason, ref_type, ref_id, now),
    )
    return cur.lastrowid


# --------------------------------------------------------- products / warehouses
def create_product(sku: str, name: str, description: Optional[str] = None, unit: str = "unit") -> dict:
    sku = _text(sku, "sku", 64, required=True)
    name = _text(name, "name", 200, required=True)
    description = _text(description, "description", 1000)
    unit = _text(unit, "unit", 32) or "unit"
    with write_tx() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO products(sku, name, description, unit, created_at) VALUES (?,?,?,?,?)",
                (sku, name, description, unit, utcnow()),
            )
        except sqlite3.IntegrityError:
            raise Conflict(f"Product with sku '{sku}' already exists", {"sku": sku})
        return _require_product(conn, cur.lastrowid)


def list_products(limit: int = 100, offset: int = 0) -> dict:
    limit, offset = _page(limit, offset)
    with read_conn() as conn:
        total = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        rows = conn.execute("SELECT * FROM products ORDER BY id LIMIT ? OFFSET ?", (limit, offset))
        return {"items": [dict(r) for r in rows], "total": total, "limit": limit, "offset": offset}


def get_product(product_id: int) -> dict:
    with read_conn() as conn:
        return _require_product(conn, product_id)


def create_warehouse(code: str, name: str, location: Optional[str] = None) -> dict:
    code = _text(code, "code", 32, required=True)
    name = _text(name, "name", 200, required=True)
    location = _text(location, "location", 200)
    with write_tx() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO warehouses(code, name, location, created_at) VALUES (?,?,?,?)",
                (code, name, location, utcnow()),
            )
        except sqlite3.IntegrityError:
            raise Conflict(f"Warehouse with code '{code}' already exists", {"code": code})
        return _require_warehouse(conn, cur.lastrowid)


def list_warehouses(limit: int = 100, offset: int = 0) -> dict:
    limit, offset = _page(limit, offset)
    with read_conn() as conn:
        total = conn.execute("SELECT COUNT(*) FROM warehouses").fetchone()[0]
        rows = conn.execute("SELECT * FROM warehouses ORDER BY id LIMIT ? OFFSET ?", (limit, offset))
        return {"items": [dict(r) for r in rows], "total": total, "limit": limit, "offset": offset}


def get_warehouse(warehouse_id: int) -> dict:
    with read_conn() as conn:
        return _require_warehouse(conn, warehouse_id)


# --------------------------------------------------------------------- stock
_STOCK_SELECT = (
    "SELECT s.product_id, p.sku, p.name AS product_name, s.warehouse_id, w.code AS warehouse_code,"
    " s.available_qty, s.reserved_qty, s.reorder_threshold,"
    " (s.available_qty <= s.reorder_threshold) AS low_stock, s.updated_at, s.version"
    " FROM stock_levels s JOIN products p ON p.id = s.product_id"
    " JOIN warehouses w ON w.id = s.warehouse_id"
)


def _stock_dict(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["low_stock"] = bool(d["low_stock"])
    return d


def _check_filters(conn, product_id: Optional[int], warehouse_id: Optional[int]) -> None:
    """Filtering by an id that does not exist is a 404, not an empty 200."""
    if product_id is not None:
        _require_product(conn, product_id)
    if warehouse_id is not None:
        _require_warehouse(conn, warehouse_id)


def list_stock(
    product_id: Optional[int] = None,
    warehouse_id: Optional[int] = None,
    low_stock_only: bool = False,
    limit: int = 100,
    offset: int = 0,
) -> dict:
    limit, offset = _page(limit, offset)
    where, params = [], []
    if product_id is not None:
        where.append("s.product_id = ?"); params.append(product_id)
    if warehouse_id is not None:
        where.append("s.warehouse_id = ?"); params.append(warehouse_id)
    if low_stock_only:
        where.append("s.available_qty <= s.reorder_threshold")
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    with read_conn() as conn:
        _check_filters(conn, product_id, warehouse_id)
        total = conn.execute(
            "SELECT COUNT(*) FROM stock_levels s" + clause, params
        ).fetchone()[0]
        rows = conn.execute(
            _STOCK_SELECT + clause + " ORDER BY s.product_id, s.warehouse_id LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()
        return {"items": [_stock_dict(r) for r in rows], "total": total, "limit": limit, "offset": offset}


def get_product_stock(product_id: int) -> dict:
    with read_conn() as conn:
        p = _require_product(conn, product_id)
        rows = conn.execute(
            _STOCK_SELECT + " WHERE s.product_id=? ORDER BY s.warehouse_id", (product_id,)
        ).fetchall()
        levels = [_stock_dict(r) for r in rows]
    avail = sum(l["available_qty"] for l in levels)
    resv = sum(l["reserved_qty"] for l in levels)
    thr = sum(l["reorder_threshold"] for l in levels)
    return {
        "product_id": p["id"],
        "sku": p["sku"],
        "name": p["name"],
        "warehouses": levels,
        "totals": {
            "available_qty": avail,
            "reserved_qty": resv,
            "on_hand_qty": avail + resv,
            "reorder_threshold": thr,
            "low_stock": avail <= thr,
        },
    }


def set_threshold(
    product_id: int, warehouse_id: int, threshold: int, expected_version: Optional[int] = None
) -> dict:
    if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold < 0 or threshold > MAX_QTY:
        raise ValidationFailure(f"threshold must be an integer between 0 and {MAX_QTY}")
    with write_tx() as conn:
        _require_product(conn, product_id)
        _require_warehouse(conn, warehouse_id)
        if expected_version is not None and (
            isinstance(expected_version, bool) or not isinstance(expected_version, int)
            or not 0 <= expected_version <= MAX_ID
        ):
            raise ValidationFailure("expected version must be a non-negative integer")
        _set_threshold(conn, product_id, warehouse_id, threshold, expected_version)
        r = conn.execute(
            _STOCK_SELECT + " WHERE s.product_id=? AND s.warehouse_id=?", (product_id, warehouse_id)
        ).fetchone()
        return _stock_dict(r)


# ----------------------------------------------------------------- movements
def record_movement(
    mtype: str,
    product_id: int,
    warehouse_id: int,
    quantity: int,
    reason: Optional[str] = None,
) -> dict:
    """INBOUND / OUTBOUND (quantity > 0) or ADJUSTMENT (signed, non-zero, reason required)."""
    if mtype not in ("INBOUND", "OUTBOUND", "ADJUSTMENT"):
        raise ValidationFailure("type must be INBOUND, OUTBOUND or ADJUSTMENT")
    reason = _text(reason, "reason", 500)
    if mtype == "ADJUSTMENT":
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity == 0 or abs(quantity) > MAX_QTY:
            raise ValidationFailure(f"adjustment quantity must be a non-zero integer, |q| <= {MAX_QTY}")
        if not reason or not reason.strip():
            raise ValidationFailure("reason is required for ADJUSTMENT")
        delta = quantity
    else:
        _check_qty(quantity, "quantity")
        delta = quantity if mtype == "INBOUND" else -quantity
    with write_tx() as conn:
        _require_product(conn, product_id)
        _require_warehouse(conn, warehouse_id)
        mid = _apply_delta(conn, product_id, warehouse_id, mtype, delta, 0, reason, None, None)
        return _movement(conn, mid)


def bulk_inbound(csv_text: str) -> dict:
    """Receive stock for many (sku, warehouse_code) pairs from CSV, all-or-nothing.

    Columns: sku, warehouse_code, quantity, [reason]. Every row is validated first and all
    problems are reported together with their line numbers; nothing is written unless every
    row is valid.
    """
    try:
        reader = csv.DictReader(io.StringIO(csv_text))
        reader.fieldnames = [(h or "").strip().lower() for h in (reader.fieldnames or [])]
        missing = {"sku", "warehouse_code", "quantity"} - set(reader.fieldnames)
        if missing:
            raise ValidationFailure("CSV header must contain sku, warehouse_code, quantity",
                                    {"missing_columns": sorted(missing)})
        rows = []
        for line_no, row in enumerate(reader, start=2):
            rows.append((line_no, row))
            if len(rows) > MAX_CSV_ROWS:
                raise ValidationFailure(f"CSV may contain at most {MAX_CSV_ROWS} rows")
    except csv.Error as exc:
        raise ValidationFailure(f"Malformed CSV: {exc}")
    if not rows:
        raise ValidationFailure("CSV contains no data rows")

    with write_tx() as conn:
        products = {r["sku"]: r["id"] for r in conn.execute("SELECT id, sku FROM products")}
        warehouses = {r["code"]: r["id"] for r in conn.execute("SELECT id, code FROM warehouses")}
        errors, plan = [], []
        for line_no, row in rows:
            sku = (row.get("sku") or "").strip()
            code = (row.get("warehouse_code") or "").strip()
            raw_qty = (row.get("quantity") or "").strip()
            problems = []
            if sku not in products:
                problems.append(f"unknown sku '{sku}'")
            if code not in warehouses:
                problems.append(f"unknown warehouse_code '{code}'")
            try:
                qty = int(raw_qty)
                if not 1 <= qty <= MAX_QTY:
                    problems.append(f"quantity must be between 1 and {MAX_QTY}")
            except ValueError:
                qty = 0
                problems.append(f"quantity '{raw_qty}' is not an integer")
            if problems:
                errors.append({"line": line_no, "errors": problems})
            else:
                plan.append((products[sku], warehouses[code], qty, (row.get("reason") or "").strip()))
        if errors:
            raise ValidationFailure(
                "CSV rejected, no rows were applied",
                {"error_count": len(errors), "errors": errors[:50]},
            )
        # sorted so the order of writes is deterministic regardless of file order
        for pid, wid, qty, reason in sorted(plan, key=lambda t: (t[0], t[1])):
            _apply_delta(conn, pid, wid, "INBOUND", qty, 0, reason or "Bulk CSV inbound", None, None)
        return {"rows_applied": len(plan), "units_added": sum(t[2] for t in plan)}


def _movement(conn, movement_id: int) -> dict:
    return dict(conn.execute("SELECT * FROM stock_movements WHERE id=?", (movement_id,)).fetchone())


def list_movements(
    product_id: Optional[int] = None,
    warehouse_id: Optional[int] = None,
    mtype: Optional[str] = None,
    ref_type: Optional[str] = None,
    ref_id: Optional[int] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
) -> dict:
    limit, offset = _page(limit, offset)
    if mtype is not None and mtype not in MOVEMENT_TYPES:
        raise ValidationFailure(f"type must be one of {', '.join(MOVEMENT_TYPES)}")
    if ref_type is not None and ref_type not in REF_TYPES:
        raise ValidationFailure("ref_type must be ORDER or TRANSFER")
    date_from, date_to = _iso(date_from, "date_from"), _iso(date_to, "date_to")
    if date_from and date_to and date_from > date_to:
        raise ValidationFailure("date_from must not be after date_to")
    where, params = [], []
    for col, val in (("product_id", product_id), ("warehouse_id", warehouse_id), ("type", mtype),
                     ("ref_type", ref_type), ("ref_id", ref_id)):
        if val is not None:
            where.append(f"{col} = ?"); params.append(val)
    if date_from:
        where.append("created_at >= ?"); params.append(date_from)
    if date_to:
        where.append("created_at <= ?"); params.append(date_to)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    if ref_id is not None and not _id_ok(ref_id):
        raise ValidationFailure("ref_id must be a positive integer within the 64-bit range")
    with read_conn() as conn:
        _check_filters(conn, product_id, warehouse_id)
        total = conn.execute("SELECT COUNT(*) FROM stock_movements" + clause, params).fetchone()[0]
        rows = conn.execute(
            "SELECT * FROM stock_movements" + clause + " ORDER BY id DESC LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()
        return {"items": [dict(r) for r in rows], "total": total, "limit": limit, "offset": offset}


# ------------------------------------------------------------ allocation algo
def allocate(levels: Iterable[tuple[int, int]], qty: int, preferred: Optional[int] = None):
    """Choose warehouses to cover ``qty``. Pure function.

    levels: (warehouse_id, available_qty) pairs.
    Strategy, in order:
      1. preferred warehouse if it alone covers qty;
      2. best fit: the single warehouse with the smallest sufficient stock
         (keeps big stocks intact for big orders), ties by lowest id;
      3. greedy split, largest stock first (fewest shipments), ties by id.
    Returns [(warehouse_id, qty)] or None when total stock is insufficient.
    """
    levels = [(w, a) for w, a in levels if a > 0]
    if sum(a for _, a in levels) < qty:
        return None
    if preferred is not None:
        for w, a in levels:
            if w == preferred and a >= qty:
                return [(w, qty)]
    fits = [(a, w) for w, a in levels if a >= qty]
    if fits:
        _, w = min(fits)
        return [(w, qty)]
    remaining, out = qty, []
    for w, a in sorted(levels, key=lambda x: (-x[1], x[0])):
        take = min(remaining, a)
        out.append((w, take))
        remaining -= take
        if remaining == 0:
            break
    return out


# -------------------------------------------------------------------- orders
def _normalize_lines(lines: Any) -> list[tuple[int, int]]:
    if not isinstance(lines, (list, tuple)) or not lines:
        raise ValidationFailure("an order needs at least one line")
    if len(lines) > MAX_LINES:
        raise ValidationFailure(f"an order may have at most {MAX_LINES} lines")
    merged: dict[int, int] = {}
    for ln in lines:
        pid = ln.get("product_id") if isinstance(ln, dict) else None
        if isinstance(pid, bool) or not isinstance(pid, int):
            raise ValidationFailure("each line needs an integer product_id")
        qty = _check_qty(ln.get("qty"), "qty")
        merged[pid] = merged.get(pid, 0) + qty
        if merged[pid] > MAX_QTY:
            raise ValidationFailure(f"total qty per product must be <= {MAX_QTY}")
    return sorted(merged.items())


def _request_hash(merged, customer_ref, preferred, ttl_seconds=None) -> str:
    canon = json.dumps(
        {"lines": merged, "customer_ref": customer_ref, "preferred": preferred, "ttl": ttl_seconds},
        sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(canon.encode()).hexdigest()


def get_order_in(conn, order_id: int) -> dict:
    o = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone() if _id_ok(order_id) else None
    if o is None:
        raise NotFound(f"Order {order_id} not found", {"order_id": order_id})
    out = dict(o)
    lines = []
    for ln in conn.execute("SELECT * FROM order_lines WHERE order_id=? ORDER BY product_id", (order_id,)):
        allocs = conn.execute(
            "SELECT warehouse_id, qty FROM reservations WHERE order_line_id=? ORDER BY warehouse_id",
            (ln["id"],),
        ).fetchall()
        lines.append({
            "product_id": ln["product_id"],
            "qty": ln["qty"],
            "allocations": [dict(a) for a in allocs],
        })
    out["lines"] = lines
    return out


def _reserve(conn, merged, customer_ref, preferred, ttl_seconds=None) -> dict:
    if preferred is not None:
        _require_warehouse(conn, preferred)
    allocations: dict[int, list[tuple[int, int]]] = {}
    shortfalls = []
    for pid, qty in merged:
        _require_product(conn, pid)
        levels = [
            (r["warehouse_id"], r["available_qty"])
            for r in conn.execute(
                "SELECT warehouse_id, available_qty FROM stock_levels WHERE product_id=? AND available_qty>0"
                " ORDER BY warehouse_id", (pid,))
        ]
        plan = allocate(levels, qty, preferred)
        if plan is None:
            shortfalls.append({"product_id": pid, "requested": qty,
                               "available": sum(a for _, a in levels)})
        else:
            allocations[pid] = plan
    if shortfalls:
        raise InsufficientStock("Insufficient stock to reserve the order", {"shortfalls": shortfalls})

    now = utcnow()
    oid = conn.execute(
        "INSERT INTO orders(status, customer_ref, created_at, updated_at, expires_at)"
        " VALUES ('RESERVED',?,?,?,?)",
        (customer_ref, now, now, utcnow(ttl_seconds) if ttl_seconds else None),
    ).lastrowid
    for pid, qty in merged:
        lid = conn.execute(
            "INSERT INTO order_lines(order_id, product_id, qty) VALUES (?,?,?)", (oid, pid, qty)
        ).lastrowid
        for wid, q in allocations[pid]:
            _apply_delta(conn, pid, wid, "RESERVE", -q, q, f"Reserved for order {oid}", "ORDER", oid)
            conn.execute(
                "INSERT INTO reservations(order_line_id, warehouse_id, qty) VALUES (?,?,?)", (lid, wid, q)
            )
    return get_order_in(conn, oid)


def reserve_order(
    lines: Any,
    customer_ref: Optional[str] = None,
    preferred_warehouse_id: Optional[int] = None,
    idempotency_key: Optional[str] = None,
    ttl_seconds: Optional[int] = None,
) -> tuple[dict, bool]:
    """Reserve stock for an order. Returns (order, replayed).

    All-or-nothing. With an idempotency key, the key lookup, the reservation and
    the key insert share one write transaction, so concurrent duplicates
    serialise and exactly one order is created.
    """
    merged = _normalize_lines(lines)
    customer_ref = _text(customer_ref, "customer_ref", 100)
    if idempotency_key is not None:
        idempotency_key = idempotency_key.strip()
        if not idempotency_key or len(idempotency_key) > 255:
            raise ValidationFailure("idempotency key must be 1-255 characters")
    if preferred_warehouse_id is not None and (
        isinstance(preferred_warehouse_id, bool) or not isinstance(preferred_warehouse_id, int)
    ):
        raise ValidationFailure("preferred_warehouse_id must be an integer")
    if ttl_seconds is not None and (
        isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not 1 <= ttl_seconds <= MAX_TTL
    ):
        raise ValidationFailure(f"ttl_seconds must be an integer between 1 and {MAX_TTL}")
    rhash = _request_hash(merged, customer_ref, preferred_warehouse_id, ttl_seconds)

    pending: Optional[InsufficientStock] = None
    with write_tx() as conn:
        if idempotency_key:
            row = conn.execute("SELECT * FROM idempotency_keys WHERE key=?", (idempotency_key,)).fetchone()
            if row is not None:
                if row["request_hash"] != rhash:
                    raise IdempotencyMismatch(
                        "Idempotency key was already used with a different request",
                        {"idempotency_key": idempotency_key},
                    )
                body = json.loads(row["response_json"])
                if row["status_code"] >= 400:
                    raise InsufficientStock(
                        body["message"], body.get("details"), headers={"Idempotent-Replay": "true"}
                    )
                # same order id and allocations; status reflects any later cancel/confirm
                return get_order_in(conn, row["order_id"]), True

        conn.execute("SAVEPOINT reserve")
        try:
            order = _reserve(conn, merged, customer_ref, preferred_warehouse_id, ttl_seconds)
        except InsufficientStock as exc:
            conn.execute("ROLLBACK TO reserve")
            conn.execute("RELEASE reserve")
            if not idempotency_key:
                raise
            conn.execute(
                "INSERT INTO idempotency_keys(key, request_hash, status_code, response_json, order_id, created_at)"
                " VALUES (?,?,?,?,NULL,?)",
                (idempotency_key, rhash, 409,
                 json.dumps({"message": exc.message, "details": exc.details}), utcnow()),
            )
            pending = exc
        else:
            conn.execute("RELEASE reserve")
            if idempotency_key:
                conn.execute(
                    "INSERT INTO idempotency_keys(key, request_hash, status_code, response_json, order_id,"
                    " created_at) VALUES (?,?,?,?,?,?)",
                    (idempotency_key, rhash, 201, json.dumps(order), order["id"], utcnow()),
                )
            return order, False
    # transaction committed (so the failed key is stored); now surface the error
    raise pending


def get_order(order_id: int) -> dict:
    with read_conn() as conn:
        return get_order_in(conn, order_id)


def list_orders(status: Optional[str] = None, limit: int = 100, offset: int = 0) -> dict:
    limit, offset = _page(limit, offset)
    if status is not None and status not in ("RESERVED", "CONFIRMED", "CANCELLED"):
        raise ValidationFailure("status must be RESERVED, CONFIRMED or CANCELLED")
    clause, params = (" WHERE status=?", [status]) if status else ("", [])
    with read_conn() as conn:
        total = conn.execute("SELECT COUNT(*) FROM orders" + clause, params).fetchone()[0]
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM orders" + clause + " ORDER BY id DESC LIMIT ? OFFSET ?", params + [limit, offset])]
        return {"items": [get_order_in(conn, i) for i in ids], "total": total, "limit": limit, "offset": offset}


def _transition(order_id: int, target: str, expired: bool = False) -> dict:
    """RESERVED -> CONFIRMED (fulfil) or CANCELLED (release). Everything else is 409.

    The status flip is a conditional UPDATE, so of any set of concurrent confirm/cancel
    calls exactly one claims the order; every other caller gets InvalidState and
    stock is moved exactly once.
    """
    if not _id_ok(order_id):
        raise NotFound(f"Order {order_id} not found", {"order_id": order_id})
    with write_tx() as conn:
        head = conn.execute("SELECT status, expires_at FROM orders WHERE id=?", (order_id,)).fetchone()
        if head is None:
            raise NotFound(f"Order {order_id} not found", {"order_id": order_id})
        if (target == "CONFIRMED" and head["status"] == "RESERVED" and head["expires_at"]
                and head["expires_at"] <= utcnow()):
            raise InvalidState(
                f"Reservation for order {order_id} has expired and will be released",
                {"order_id": order_id, "expires_at": head["expires_at"]},
            )
        cur = conn.execute(
            "UPDATE orders SET status=?, updated_at=? WHERE id=? AND status='RESERVED'",
            (target, utcnow(), order_id),
        )
        if cur.rowcount == 0:
            current = conn.execute("SELECT status FROM orders WHERE id=?", (order_id,)).fetchone()["status"]
            raise InvalidState(
                f"Order {order_id} is already {current}, it cannot become {target}",
                {"order_id": order_id, "current_status": current, "requested_status": target},
            )
        rows = conn.execute(
            "SELECT l.product_id, r.warehouse_id, r.qty FROM reservations r"
            " JOIN order_lines l ON l.id = r.order_line_id WHERE l.order_id=?"
            " ORDER BY l.product_id, r.warehouse_id", (order_id,)
        ).fetchall()
        for r in rows:
            if target == "CANCELLED":
                _apply_delta(conn, r["product_id"], r["warehouse_id"], "RELEASE", r["qty"], -r["qty"],
                             (f"Released: order {order_id} expired" if expired else f"Released: order {order_id} cancelled"), "ORDER", order_id)
            else:
                _apply_delta(conn, r["product_id"], r["warehouse_id"], "FULFIL", 0, -r["qty"],
                             f"Fulfilled: order {order_id} confirmed", "ORDER", order_id)
        return get_order_in(conn, order_id)


def release_expired_orders(now: Optional[str] = None) -> dict:
    """Cancel every RESERVED order whose TTL has passed, returning its stock to available.

    Each order is released in its own transaction, so a concurrent confirm/cancel on one
    order cannot block or poison the rest of the sweep; losing that race is skipped.
    """
    now = now or utcnow()
    with read_conn() as conn:
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM orders WHERE status='RESERVED' AND expires_at IS NOT NULL AND expires_at <= ?"
            " ORDER BY id", (now,))]
    released = []
    for oid in ids:
        try:
            _transition(oid, "CANCELLED", expired=True)
            released.append(oid)
        except InvalidState:
            pass
    return {"count": len(released), "released_order_ids": released}


def cancel_order(order_id: int) -> dict:
    return _transition(order_id, "CANCELLED")


def confirm_order(order_id: int) -> dict:
    return _transition(order_id, "CONFIRMED")


# ----------------------------------------------------------------- transfers
def transfer_stock(
    product_id: int, from_warehouse_id: int, to_warehouse_id: int, qty: int, note: Optional[str] = None
) -> dict:
    _check_qty(qty)
    note = _text(note, "note", 500)
    if from_warehouse_id == to_warehouse_id:
        raise BadRequest(
            "source and destination warehouse must differ",
            {"from_warehouse_id": from_warehouse_id, "to_warehouse_id": to_warehouse_id},
        )
    with write_tx() as conn:
        _require_product(conn, product_id)
        _require_warehouse(conn, from_warehouse_id)
        _require_warehouse(conn, to_warehouse_id)
        src = conn.execute(
            "SELECT available_qty, reserved_qty FROM stock_levels WHERE product_id=? AND warehouse_id=?",
            (product_id, from_warehouse_id),
        ).fetchone()
        avail = src["available_qty"] if src else 0
        if avail < qty:
            raise InsufficientStock(
                "Source warehouse has insufficient available stock (reserved stock cannot be transferred)",
                {"product_id": product_id, "warehouse_id": from_warehouse_id, "requested": qty,
                 "available_qty": avail, "reserved_qty": src["reserved_qty"] if src else 0},
            )
        tid = conn.execute(
            "INSERT INTO transfers(product_id, from_warehouse_id, to_warehouse_id, qty, note, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (product_id, from_warehouse_id, to_warehouse_id, qty, note, utcnow()),
        ).lastrowid
        out_id = _apply_delta(conn, product_id, from_warehouse_id, "TRANSFER_OUT", -qty, 0,
                              f"Transfer {tid} to warehouse {to_warehouse_id}", "TRANSFER", tid)
        in_id = _apply_delta(conn, product_id, to_warehouse_id, "TRANSFER_IN", qty, 0,
                             f"Transfer {tid} from warehouse {from_warehouse_id}", "TRANSFER", tid)
        t = _transfer_in(conn, tid)
        t["out_movement_id"], t["in_movement_id"] = out_id, in_id
        return t


def _transfer_in(conn, tid: int) -> dict:
    r = conn.execute("SELECT * FROM transfers WHERE id=?", (tid,)).fetchone() if _id_ok(tid) else None
    if r is None:
        raise NotFound(f"Transfer {tid} not found", {"transfer_id": tid})
    t = dict(r)
    mv = conn.execute(
        "SELECT id, type FROM stock_movements WHERE ref_type='TRANSFER' AND ref_id=?", (tid,)
    ).fetchall()
    for m in mv:
        t["out_movement_id" if m["type"] == "TRANSFER_OUT" else "in_movement_id"] = m["id"]
    return t


def get_transfer(transfer_id: int) -> dict:
    with read_conn() as conn:
        return _transfer_in(conn, transfer_id)


def list_transfers(product_id: Optional[int] = None, limit: int = 100, offset: int = 0) -> dict:
    limit, offset = _page(limit, offset)
    clause, params = (" WHERE product_id=?", [product_id]) if product_id is not None else ("", [])
    with read_conn() as conn:
        _check_filters(conn, product_id, None)
        total = conn.execute("SELECT COUNT(*) FROM transfers" + clause, params).fetchone()[0]
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM transfers" + clause + " ORDER BY id DESC LIMIT ? OFFSET ?", params + [limit, offset])]
        return {"items": [_transfer_in(conn, i) for i in ids], "total": total, "limit": limit, "offset": offset}


# -------------------------------------------------------------------- alerts
def low_stock_alerts(
    warehouse_id: Optional[int] = None, product_id: Optional[int] = None, aggregate: bool = False
) -> dict:
    """Levels with available_qty <= reorder_threshold, most severe first.

    deficit = threshold - available. aggregate=True sums across warehouses per product.
    """
    where, params = [], []
    if warehouse_id is not None:
        where.append("s.warehouse_id = ?"); params.append(warehouse_id)
    if product_id is not None:
        where.append("s.product_id = ?"); params.append(product_id)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    with read_conn() as conn:
        _check_filters(conn, product_id, warehouse_id)
        if aggregate:
            rows = conn.execute(
                "SELECT s.product_id, p.sku, p.name AS product_name, SUM(s.available_qty) AS available_qty,"
                " SUM(s.reserved_qty) AS reserved_qty, SUM(s.reorder_threshold) AS reorder_threshold"
                " FROM stock_levels s JOIN products p ON p.id = s.product_id" + clause +
                " GROUP BY s.product_id HAVING SUM(s.available_qty) <= SUM(s.reorder_threshold)", params
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT s.product_id, p.sku, p.name AS product_name, s.warehouse_id, w.code AS warehouse_code,"
                " s.available_qty, s.reserved_qty, s.reorder_threshold FROM stock_levels s"
                " JOIN products p ON p.id = s.product_id JOIN warehouses w ON w.id = s.warehouse_id"
                + clause + (" AND" if clause else " WHERE") + " s.available_qty <= s.reorder_threshold", params
            ).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        d["deficit"] = d["reorder_threshold"] - d["available_qty"]
        d["severity"] = "OUT_OF_STOCK" if d["available_qty"] == 0 else "LOW"
        items.append(d)
    items.sort(key=lambda d: (-d["deficit"], d["product_id"], d.get("warehouse_id") or 0))
    return {"count": len(items), "items": items}


# ----------------------------------------------------------------- reconcile
def reconcile() -> dict:
    """Verify SUM(movement deltas) == current quantities for every stock level."""
    with read_conn() as conn:
        checked = conn.execute("SELECT COUNT(*) FROM stock_levels").fetchone()[0]
        drift = conn.execute(
            "SELECT s.product_id, s.warehouse_id, s.available_qty, s.reserved_qty,"
            " COALESCE(SUM(m.available_delta),0) AS ledger_available,"
            " COALESCE(SUM(m.reserved_delta),0) AS ledger_reserved"
            " FROM stock_levels s LEFT JOIN stock_movements m"
            " ON m.product_id = s.product_id AND m.warehouse_id = s.warehouse_id"
            " GROUP BY s.product_id, s.warehouse_id"
            " HAVING s.available_qty <> ledger_available OR s.reserved_qty <> ledger_reserved"
        ).fetchall()
    return {"consistent": not drift, "checked_levels": checked, "drift": [dict(r) for r in drift]}

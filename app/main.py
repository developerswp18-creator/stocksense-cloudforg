"""Application entry point: `uvicorn app.main:app` (or `uvicorn main:app` from the repo root)."""
import asyncio
import logging
import os
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import database, routes, seed, services

log = logging.getLogger("stocksense")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

DESCRIPTION = """
Multi-warehouse inventory engine.

* **Oversell-proof**: every write runs in a `BEGIN IMMEDIATE` SQLite transaction (WAL mode) with guarded updates.
* **Immutable ledger**: every quantity change writes a row to `/movements`. `/stock/reconcile` proves it.
* **Idempotent reservations**: send an `Idempotency-Key` header on `POST /orders`.
* Sample data is seeded automatically on first start, so every example in this page works as-is.
"""


async def _sweeper(interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            result = await asyncio.to_thread(services.release_expired_orders)
            if result["count"]:
                log.info("Released %s expired reservations: %s", result["count"], result["released_order_ids"])
        except Exception:  # keep the loop alive
            log.exception("expiry sweep failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    database.init_db()
    if os.environ.get("SEED_ON_STARTUP", "true").lower() not in ("0", "false", "no"):
        if seed.seed_db():
            log.info("Seeded sample products, warehouses and stock")
    task = None
    interval = float(os.environ.get("SWEEP_INTERVAL_SECONDS", "0") or 0)
    if interval > 0:
        task = asyncio.create_task(_sweeper(interval))
    try:
        yield
    finally:
        if task:
            task.cancel()


def _error(status: int, code: str, message: str, details=None, headers=None) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"code": code, "message": message, "details": details or {}}},
        headers=headers,
    )


def create_app() -> FastAPI:
    app = FastAPI(
        title="STOCKSENSE Inventory Engine",
        version="1.0.0",
        description=DESCRIPTION,
        lifespan=lifespan,
        openapi_tags=[
            {"name": "Products"}, {"name": "Warehouses"}, {"name": "Stock"}, {"name": "Movements"},
            {"name": "Orders & Reservations"}, {"name": "Transfers"}, {"name": "Alerts"}, {"name": "Ops"},
        ],
    )

    @app.exception_handler(services.DomainError)
    async def domain_error(_: Request, exc: services.DomainError):
        return _error(exc.status_code, exc.code, exc.message, exc.details, exc.headers)

    @app.exception_handler(database.LockTimeout)
    async def lock_timeout(_: Request, exc: database.LockTimeout):
        return _error(503, "DATABASE_BUSY", str(exc), headers={"Retry-After": "1"})

    @app.exception_handler(sqlite3.OperationalError)
    async def sqlite_operational(_: Request, exc: sqlite3.OperationalError):
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            return _error(503, "DATABASE_BUSY", "database is busy, retry shortly", headers={"Retry-After": "1"})
        log.exception("database error")
        return _error(500, "INTERNAL_ERROR", "internal database error")

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError):
        problems = [{"loc": [str(p) for p in e.get("loc", [])], "msg": e.get("msg"), "type": e.get("type")}
                    for e in exc.errors()]
        return _error(422, "VALIDATION_ERROR", "Request validation failed", {"errors": problems})

    @app.get("/health", tags=["Ops"], summary="Liveness and database mode")
    def health():
        with database.read_conn() as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            conn.execute("SELECT 1")
        return {"status": "ok", "journal_mode": mode}

    for router in routes.ALL_ROUTERS:
        app.include_router(router)

    # Command-Center dashboard: a static page that talks to the API above. Swagger stays at /docs.
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

        @app.get("/", include_in_schema=False)
        def dashboard():
            return FileResponse(STATIC_DIR / "index.html")
    return app


app = create_app()

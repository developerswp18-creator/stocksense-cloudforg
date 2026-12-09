import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import database, services  # noqa: E402


@pytest.fixture()
def db(tmp_path, monkeypatch):
    """Fresh file-based SQLite DB per test (file, not :memory:, so WAL and
    multi-connection behaviour match production). Asserts ledger consistency
    on teardown."""
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    database.init_db()
    yield
    report = services.reconcile()
    assert report["consistent"], f"ledger drift after test: {report['drift']}"


@pytest.fixture()
def world(db):
    """Two products, three warehouses, no stock."""
    p1 = services.create_product("SKU-1", "Widget")
    p2 = services.create_product("SKU-2", "Gadget")
    w1 = services.create_warehouse("W1", "Warehouse 1")
    w2 = services.create_warehouse("W2", "Warehouse 2")
    w3 = services.create_warehouse("W3", "Warehouse 3")
    return {"p1": p1["id"], "p2": p2["id"], "w1": w1["id"], "w2": w2["id"], "w3": w3["id"]}


def stock(pid, wid):
    r = services.list_stock(product_id=pid, warehouse_id=wid)["items"]
    return (r[0]["available_qty"], r[0]["reserved_qty"]) if r else (0, 0)

"""HTTP-level tests. Skipped automatically when FastAPI/httpx are not installed."""
import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("SEED_ON_STARTUP", "true")
    from app.main import create_app
    with TestClient(create_app()) as c:   # context manager runs lifespan (init + seed)
        yield c
        assert c.get("/stock/reconcile").json()["consistent"] is True


def test_health_and_seed(client):
    assert client.get("/health").json() == {"status": "ok", "journal_mode": "wal"}
    assert client.get("/products").json()["total"] == 12
    assert client.get("/warehouses").json()["total"] == 3
    assert client.get("/alerts/low-stock").json()["count"] >= 4


def test_openapi_has_examples_and_all_areas(client):
    spec = client.get("/openapi.json").json()
    for path in ("/products", "/warehouses", "/stock", "/stock/reconcile", "/movements", "/orders",
                 "/orders/{order_id}/cancel", "/orders/{order_id}/confirm", "/transfers",
                 "/alerts/low-stock"):
        assert path in spec["paths"], path
    assert client.get("/docs").status_code == 200


def test_create_product_and_conflicts(client):
    body = {"sku": "NEW-1", "name": "New"}
    assert client.post("/products", json=body).status_code == 201
    r = client.post("/products", json=body)
    assert r.status_code == 409 and r.json()["error"]["code"] == "CONFLICT"
    r = client.post("/products", json={"sku": ""})
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"
    assert client.get("/products/9999").status_code == 404


def test_reserve_cancel_flow_and_error_shape(client):
    before = client.get("/stock/1").json()["totals"]
    r = client.post("/orders", json={"lines": [{"product_id": 1, "qty": 2}]})
    assert r.status_code == 201 and r.json()["status"] == "RESERVED"
    oid = r.json()["id"]
    assert client.get("/stock/1").json()["totals"]["reserved_qty"] == before["reserved_qty"] + 2
    assert client.post(f"/orders/{oid}/cancel").json()["status"] == "CANCELLED"
    assert client.post(f"/orders/{oid}/confirm").status_code == 409
    after = client.get("/stock/1").json()["totals"]
    assert after["available_qty"] == before["available_qty"]

    r = client.post("/orders", json={"lines": [{"product_id": 1, "qty": 999999}]})
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "INSUFFICIENT_STOCK" and err["details"]["shortfalls"][0]["product_id"] == 1


def test_idempotency_header_replay(client):
    body = {"lines": [{"product_id": 2, "qty": 1}]}
    h = {"Idempotency-Key": "abc-123"}
    first = client.post("/orders", json=body, headers=h)
    again = client.post("/orders", json=body, headers=h)
    assert first.status_code == 201 and again.status_code == 200
    assert again.headers["Idempotent-Replay"] == "true"
    assert first.json()["id"] == again.json()["id"]
    other = client.post("/orders", json={"lines": [{"product_id": 2, "qty": 2}]}, headers=h)
    assert other.status_code == 422 and other.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"


def test_movements_and_transfer(client):
    r = client.post("/movements", json={"type": "ADJUSTMENT", "product_id": 1, "warehouse_id": 1, "quantity": -1})
    assert r.status_code == 422                                  # reason required
    r = client.post("/movements", json={"type": "OUTBOUND", "product_id": 1, "warehouse_id": 1,
                                        "quantity": 100000})
    assert r.status_code == 409
    t = client.post("/transfers", json={"product_id": 3, "from_warehouse_id": 1, "to_warehouse_id": 3, "qty": 5})
    assert t.status_code == 201
    mv = client.get("/movements", params={"ref_type": "TRANSFER", "ref_id": t.json()["id"]}).json()
    assert mv["total"] == 2
    same = client.post("/transfers", json={"product_id": 3, "from_warehouse_id": 1, "to_warehouse_id": 1, "qty": 1})
    assert same.status_code == 400


def test_threshold_and_alert_flag(client):
    r = client.put("/stock/1/1/threshold", json={"reorder_threshold": 10_000})
    assert r.status_code == 200 and r.json()["low_stock"] is True
    ids = [a["product_id"] for a in client.get("/alerts/low-stock", params={"warehouse_id": 1}).json()["items"]]
    assert 1 in ids


def test_bulk_inbound_csv(client):
    csv_ok = "sku,warehouse_code,quantity,reason\nLAP-PRO-14,MUM,10,PO-1\nCAB-USBC-1M,DEL,5,PO-2\n"
    before = client.get("/stock/1").json()["totals"]["available_qty"]
    r = client.post("/movements/bulk-inbound", content=csv_ok, headers={"Content-Type": "text/csv"})
    assert r.status_code == 201 and r.json() == {"rows_applied": 2, "units_added": 15}
    assert client.get("/stock/1").json()["totals"]["available_qty"] == before + 10
    bad = client.post("/movements/bulk-inbound", content="sku,warehouse_code,quantity\nNOPE,MUM,1\n",
                      headers={"Content-Type": "text/csv"})
    assert bad.status_code == 422 and bad.json()["error"]["details"]["errors"][0]["line"] == 2


def test_ttl_sweep_and_if_match(client):
    r = client.post("/orders", json={"lines": [{"product_id": 1, "qty": 1}], "ttl_seconds": 60})
    assert r.status_code == 201 and r.json()["expires_at"]
    assert client.post("/orders/sweep").json() == {"count": 0, "released_order_ids": []}

    lvl = client.get("/stock", params={"product_id": 1, "warehouse_id": 1}).json()["items"][0]
    ok = client.put("/stock/1/1/threshold", json={"reorder_threshold": 12}, headers={"If-Match": str(lvl["version"])})
    assert ok.status_code == 200 and ok.json()["version"] == lvl["version"] + 1
    stale = client.put("/stock/1/1/threshold", json={"reorder_threshold": 13}, headers={"If-Match": str(lvl["version"])})
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "VERSION_CONFLICT"
    assert client.put("/stock/1/1/threshold", json={"reorder_threshold": 13},
                      headers={"If-Match": "abc"}).status_code == 422

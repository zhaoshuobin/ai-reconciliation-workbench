from __future__ import annotations

from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.database import SessionLocal
from app.main import app
from app.models import ProductSKU, ReconciliationOrder
from scripts.seed_data import seed_database


def test_customers_stats_search_alias_and_delete_order() -> None:
    seed_database()
    idem_key = "test-polish-order-001"
    temp_alias = "M8测试手动别名"

    with SessionLocal() as db:
        leftover = db.scalar(
            select(ReconciliationOrder).where(
                ReconciliationOrder.idempotency_key == idem_key
            )
        )
        if leftover is not None:
            db.delete(leftover)
        sku = db.scalar(select(ProductSKU).where(ProductSKU.sku_code == "HW-304-M8"))
        if sku is not None and temp_alias in (sku.aliases or []):
            sku.aliases = [a for a in sku.aliases if a != temp_alias]
        db.commit()

    try:
        with TestClient(app) as client:
            # 1. GET /api/customers
            resp_cust = client.get("/api/customers")
            assert resp_cust.status_code == 200
            customers = resp_cust.json()
            assert len(customers) == 5
            assert all(Decimal(c["credit_limit"]) > Decimal("0") for c in customers)

            # 2. POST /api/skus/{sku_code}/aliases (OPERATOR 403, REVIEWER 200)
            resp_forbid = client.post(
                "/api/skus/HW-304-M8/aliases",
                headers={"X-User-Role": "OPERATOR"},
                json={"alias": temp_alias},
            )
            assert resp_forbid.status_code == 403

            resp_alias = client.post(
                "/api/skus/HW-304-M8/aliases",
                headers={"X-User-Role": "REVIEWER"},
                json={"alias": temp_alias},
            )
            assert resp_alias.status_code == 200
            assert temp_alias in resp_alias.json()["aliases"]

            # 3. Create order & search with ?q=
            resp_create = client.post(
                "/api/orders/reconcile",
                json={
                    "idempotency_key": idem_key,
                    "raw_input": f"哈喽，华通五金下单：{temp_alias} 2盒，单价45元/盒。一共90块。",
                },
            )
            assert resp_create.status_code == 200
            order_id = resp_create.json()["id"]
            assert resp_create.json()["status"] == "APPROVED"

            resp_search = client.get(f"/api/orders?q={idem_key}")
            assert resp_search.status_code == 200
            assert len(resp_search.json()) == 1
            assert resp_search.json()[0]["id"] == order_id

            # 4. GET /api/stats
            resp_stats = client.get("/api/stats")
            assert resp_stats.status_code == 200
            stats = resp_stats.json()
            assert stats["sku_count"] == 10
            assert stats["customer_count"] == 5
            assert Decimal(stats["approved_total_amount"]) >= Decimal("90.00")

            # 5. DELETE /api/orders/{id} (OPERATOR 403, REVIEWER 204)
            resp_del_forbid = client.delete(
                f"/api/orders/{order_id}",
                headers={"X-User-Role": "OPERATOR"},
            )
            assert resp_del_forbid.status_code == 403

            resp_del = client.delete(
                f"/api/orders/{order_id}",
                headers={"X-User-Role": "REVIEWER"},
            )
            assert resp_del.status_code == 204
            assert client.get(f"/api/orders/{order_id}").status_code == 404
    finally:
        with SessionLocal() as db:
            sku = db.scalar(select(ProductSKU).where(ProductSKU.sku_code == "HW-304-M8"))
            if sku is not None and temp_alias in (sku.aliases or []):
                sku.aliases = [a for a in sku.aliases if a != temp_alias]
                db.commit()

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.database import SessionLocal
from app.main import _commit_order_idempotent, app
from app.models import OrderStatus, ReconciliationOrder
from scripts.seed_data import seed_database


def test_export_csv_and_rbac_enforcement() -> None:
    seed_database()
    idem_key = "test-m9-export-rbac-001"

    with SessionLocal() as db:
        leftover = db.scalar(
            select(ReconciliationOrder).where(
                ReconciliationOrder.idempotency_key == idem_key
            )
        )
        if leftover is not None:
            db.delete(leftover)
            db.commit()

    try:
        with TestClient(app) as client:
            # 1. OPERATOR 可以正常提交订单
            resp_create = client.post(
                "/api/orders/reconcile",
                headers={"X-User-Role": "OPERATOR"},
                json={
                    "idempotency_key": idem_key,
                    "raw_input": "哈喽，华通五金下单：8号白钢丝 10盒，单价45元/盒。一共500块。",
                },
            )
            assert resp_create.status_code == 200
            order_id = resp_create.json()["id"]

            # 2. OPERATOR 调用审批接口 -> 403 Forbidden
            resp_forbid_dec = client.post(
                f"/api/orders/{order_id}/decision",
                headers={"X-User-Role": "OPERATOR"},
                json={"action": "APPROVE", "reviewer": "小王"},
            )
            assert resp_forbid_dec.status_code == 403

            # 3. OPERATOR 调用财务导出接口 -> 403 Forbidden
            resp_forbid_exp = client.get(
                "/api/orders/export?status=ALL",
                headers={"X-User-Role": "OPERATOR"},
            )
            assert resp_forbid_exp.status_code == 403

            # 4. REVIEWER 审批通过 -> 200
            resp_ok_dec = client.post(
                f"/api/orders/{order_id}/decision",
                headers={"X-User-Role": "REVIEWER"},
                json={
                    "action": "APPROVE",
                    "reviewer": "张财务",
                    "adjusted_total_amount": "450.00",
                    "comment": "核对无误放行",
                },
            )
            assert resp_ok_dec.status_code == 200
            assert resp_ok_dec.json()["status"] == "APPROVED"

            # 5. REVIEWER 导出 CSV -> 200 + UTF-8 BOM + 中文表头 + 精确金额
            resp_csv = client.get(
                "/api/orders/export?status=APPROVED",
                headers={"X-User-Role": "REVIEWER"},
            )
            assert resp_csv.status_code == 200
            assert "text/csv" in resp_csv.headers.get("content-type", "")
            assert resp_csv.content.startswith(b"\xef\xbb\xbf")
            text = resp_csv.content.decode("utf-8-sig")
            assert "订单ID,幂等键,状态" in text
            assert idem_key in text
            assert "450.00" in text
            assert "张财务" in text
    finally:
        with SessionLocal() as db:
            row = db.scalar(
                select(ReconciliationOrder).where(
                    ReconciliationOrder.idempotency_key == idem_key
                )
            )
            if row is not None:
                db.delete(row)
                db.commit()


def test_concurrent_idempotency_integrity_error_recovery() -> None:
    seed_database()
    idem_key = "test-m9-concurrent-idem-001"

    with SessionLocal() as db:
        leftover = db.scalar(
            select(ReconciliationOrder).where(
                ReconciliationOrder.idempotency_key == idem_key
            )
        )
        if leftover is not None:
            db.delete(leftover)
            db.commit()

        existing = ReconciliationOrder(
            idempotency_key=idem_key,
            thread_id="thread-m9-conc",
            raw_input="并发测试订单",
            status=OrderStatus.APPROVED,
            extracted_data={},
            validation_errors=[],
            total_amount=Decimal("90.00"),
        )
        db.add(existing)
        db.commit()
        db.refresh(existing)

        # 模拟并发穿透前序查询：再次提交相同 idempotency_key，触发 IntegrityError 后应优雅返回 existing
        duplicate = ReconciliationOrder(
            idempotency_key=idem_key,
            thread_id="thread-m9-conc-2",
            raw_input="并发测试订单",
            status=OrderStatus.APPROVED,
            extracted_data={},
            validation_errors=[],
            total_amount=Decimal("90.00"),
        )
        recovered = _commit_order_idempotent(db, duplicate)
        assert recovered.id == existing.id

        # 清理测试数据
        db.delete(existing)
        db.commit()

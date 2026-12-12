from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.database import SessionLocal
from app.main import app
from app.models import AuditLog, ProductSKU, ReconciliationOrder
from app.service import reconcile_file_order
from scripts.seed_data import seed_database


def test_audit_timeline_and_soft_void_lifecycle() -> None:
    """验证完整财务审计链路：挂起 -> 人工审批+反哺别名 -> 软作废 VOIDED -> 审计日志完整留痕。"""
    seed_database()
    idem_key = "test-audit-lifecycle-001"
    temp_alias = "8号审计测试白钢丝"

    with SessionLocal() as db:
        old = db.scalar(
            select(ReconciliationOrder).where(
                ReconciliationOrder.idempotency_key == idem_key
            )
        )
        if old is not None:
            for log in db.scalars(select(AuditLog).where(AuditLog.order_id == old.id)).all():
                db.delete(log)
            db.delete(old)
        sku = db.scalar(select(ProductSKU).where(ProductSKU.sku_code == "HW-304-M8"))
        if sku is not None and temp_alias in (sku.aliases or []):
            sku.aliases = [a for a in sku.aliases if a != temp_alias]
        db.commit()

    order_id: int | None = None
    try:
        with TestClient(app) as client:
            # 1. 提交含错别字订单 -> INTERRUPTED，写入 ORDER_INTERRUPTED 审计日志
            resp1 = client.post(
                "/api/orders/reconcile",
                json={
                    "idempotency_key": idem_key,
                    "raw_input": f"哈喽，华通五金下单：{temp_alias} 10盒，单价45元/盒。一共450块。",
                },
            )
            assert resp1.status_code == 200
            order_id = resp1.json()["id"]
            assert resp1.json()["status"] == "INTERRUPTED"

            # 2. 财务审批通过并反哺别名 -> 写入 HUMAN_APPROVED + ALIAS_LEARNED 两条日志
            resp2 = client.post(
                f"/api/orders/{order_id}/decision",
                headers={"X-User-Role": "REVIEWER"},
                json={
                    "action": "APPROVE",
                    "reviewer": "李总监",
                    "comment": "确认无误放行并收录别名",
                    "adjusted_total_amount": "450.00",
                    "learn_aliases": [{"alias": temp_alias, "sku_code": "HW-304-M8"}],
                },
            )
            assert resp2.status_code == 200
            assert resp2.json()["status"] == "APPROVED"

            # 3. 业务录入员尝试软作废 -> 403 Forbidden
            resp_forbid = client.post(
                f"/api/orders/{order_id}/void",
                headers={"X-User-Role": "OPERATOR"},
                json={"actor": "小王", "reason": "误操作"},
            )
            assert resp_forbid.status_code == 403

            # 4. 财务审批人软作废 -> VOIDED（再次作废返回 409）
            resp_void = client.post(
                f"/api/orders/{order_id}/void",
                headers={"X-User-Role": "REVIEWER"},
                json={"actor": "李总监", "reason": "客户取消本批采购"},
            )
            assert resp_void.status_code == 200
            assert resp_void.json()["status"] == "VOIDED"

            resp_void_again = client.post(
                f"/api/orders/{order_id}/void",
                headers={"X-User-Role": "REVIEWER"},
                json={"actor": "李总监", "reason": "重复作废"},
            )
            assert resp_void_again.status_code == 409

            # 5. 查询只追加审计时间线：末尾应严格按顺序包含本次完整 4 条记录
            resp_logs = client.get(f"/api/orders/{order_id}/audit-logs")
            assert resp_logs.status_code == 200
            logs = resp_logs.json()
            actions = [item["action"] for item in logs]
            assert actions[-4:] == [
                "ORDER_INTERRUPTED",
                "HUMAN_APPROVED",
                "ALIAS_LEARNED",
                "ORDER_VOIDED",
            ]
            assert logs[-1]["before_status"] == "APPROVED"
            assert logs[-1]["after_status"] == "VOIDED"
            assert logs[-1]["actor"] == "李总监"
    finally:
        with SessionLocal() as db:
            if order_id is not None:
                for log in db.scalars(
                    select(AuditLog).where(AuditLog.order_id == order_id)
                ).all():
                    db.delete(log)
                row = db.get(ReconciliationOrder, order_id)
                if row is not None:
                    db.delete(row)
            sku = db.scalar(select(ProductSKU).where(ProductSKU.sku_code == "HW-304-M8"))
            if sku is not None and temp_alias in (sku.aliases or []):
                sku.aliases = [a for a in sku.aliases if a != temp_alias]
            db.commit()


def test_file_upload_reserve_first_prevents_duplicate_vision_calls() -> None:
    """5 线程同时上传同一幂等键图片：验证文件上传接口同样先占坑防重，视觉解析只调 1 次。"""
    seed_database()
    idem_key = "test-file-concurrent-reserve-001"

    with SessionLocal() as db:
        old = db.scalar(
            select(ReconciliationOrder).where(
                ReconciliationOrder.idempotency_key == idem_key
            )
        )
        if old is not None:
            for log in db.scalars(select(AuditLog).where(AuditLog.order_id == old.id)).all():
                db.delete(log)
            db.delete(old)
            db.commit()

    vision_calls = 0
    lock = threading.Lock()
    barrier = threading.Barrier(5)

    def slow_vision(*_args, **_kwargs) -> str:
        nonlocal vision_calls
        with lock:
            vision_calls += 1
        time.sleep(0.15)
        return "哈喽，华通五金下单：8号白钢丝 2盒，单价45元/盒。一共90块。"

    def worker() -> int:
        barrier.wait()
        with SessionLocal() as db:
            order = reconcile_file_order(
                db,
                filename="chat.png",
                content=b"\x89PNG\r\n\x1a\nfake",
                idempotency_key=idem_key,
            )
            return order.id

    try:
        with patch("app.document_parser.parse_image_with_api", side_effect=slow_vision):
            with ThreadPoolExecutor(max_workers=5) as pool:
                ids = list(pool.map(lambda _: worker(), range(5)))

        assert vision_calls == 1
        assert len(set(ids)) == 1
    finally:
        with SessionLocal() as db:
            row = db.scalar(
                select(ReconciliationOrder).where(
                    ReconciliationOrder.idempotency_key == idem_key
                )
            )
            if row is not None:
                for log in db.scalars(
                    select(AuditLog).where(AuditLog.order_id == row.id)
                ).all():
                    db.delete(log)
                db.delete(row)
                db.commit()

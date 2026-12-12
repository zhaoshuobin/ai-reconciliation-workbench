from __future__ import annotations

from sqlalchemy import select

from app.database import SessionLocal
from app.mcp_server import (
    get_workbench_stats,
    list_customers,
    list_pending_reviews,
    list_product_skus,
    mcp,
    reconcile_wechat_order,
    submit_human_decision,
)
from app.models import ReconciliationOrder
from scripts.seed_data import seed_database


def test_mcp_server_tools_end_to_end() -> None:
    seed_database()
    idem_key = "test-mcp-order-001"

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
        assert mcp.name == "ai-reconciliation-workbench"

        skus = list_product_skus()
        assert len(skus) == 10
        assert any(s["sku_code"] == "HW-304-M8" for s in skus)

        customers = list_customers()
        assert len(customers) == 5

        # 1. 通过 MCP 提交算错账订单 -> INTERRUPTED
        created = reconcile_wechat_order(
            raw_input="哈喽，华通五金下单：8号白钢丝 10盒，单价45元/盒。一共500块。",
            idempotency_key=idem_key,
        )
        assert created["status"] == "INTERRUPTED"
        assert created["total_amount"] == "450.00"

        # 2. 幂等重试返回同一单
        dup = reconcile_wechat_order(
            raw_input="哈喽，华通五金下单：8号白钢丝 10盒，单价45元/盒。一共500块。",
            idempotency_key=idem_key,
        )
        assert dup["id"] == created["id"]

        # 3. 待审批列表包含此订单
        pending = list_pending_reviews()
        assert any(o["id"] == created["id"] for o in pending)

        # 4. 通过 MCP 执行人工审批放行
        approved = submit_human_decision(
            order_id=created["id"],
            action="APPROVE",
            reviewer="MCP财务审核员",
            comment="MCP 工具审批放行",
            adjusted_total_amount="450.00",
        )
        assert approved["status"] == "APPROVED"
        assert approved["total_amount"] == "450.00"

        stats = get_workbench_stats()
        assert stats["sku_count"] == 10
        assert stats["customer_count"] == 5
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

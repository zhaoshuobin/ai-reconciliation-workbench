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


def test_mcp_concurrent_duplicate_submit_calls_llm_only_once() -> None:
    """5 线程同时并发提交同一幂等键：验证「先占坑防重再调 LLM」，大模型严格只被调用 1 次。"""
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    from decimal import Decimal
    from unittest.mock import patch

    from app.schemas import ExtractedOrder, ExtractedOrderItem

    seed_database()
    idem_key = "test-mcp-concurrent-reserve-001"

    with SessionLocal() as db:
        leftover = db.scalar(
            select(ReconciliationOrder).where(
                ReconciliationOrder.idempotency_key == idem_key
            )
        )
        if leftover is not None:
            db.delete(leftover)
            db.commit()

    llm_calls = 0
    counter_lock = threading.Lock()
    barrier = threading.Barrier(5)

    def slow_fake_llm(*_args, **_kwargs) -> ExtractedOrder:
        nonlocal llm_calls
        with counter_lock:
            llm_calls += 1
        time.sleep(0.15)
        return ExtractedOrder(
            customer_text="华通五金",
            items=[
                ExtractedOrderItem(
                    sku_text="8号白钢丝",
                    quantity=12,
                    unit="盒",
                    quoted_unit_price=Decimal("45.00"),
                )
            ],
            stated_total=Decimal("500.00"),
        )

    def worker() -> dict:
        barrier.wait()
        return reconcile_wechat_order(
            raw_input="老张，华通五金补12盒8号白钢丝，45一盒，一共500块",
            idempotency_key=idem_key,
            extractor_mode="api",
        )

    try:
        with patch("app.extractor.extract_with_api", side_effect=slow_fake_llm):
            with ThreadPoolExecutor(max_workers=5) as pool:
                results = list(pool.map(lambda _: worker(), range(5)))

        # 关键断言：5 线程同时并发，LLM 严格只调用了 1 次，且全部返回同一条订单 ID
        assert llm_calls == 1
        assert len({r["id"] for r in results}) == 1

        with SessionLocal() as db:
            final_order = db.scalar(
                select(ReconciliationOrder).where(
                    ReconciliationOrder.idempotency_key == idem_key
                )
            )
            assert final_order is not None
            assert final_order.status.value == "INTERRUPTED"
            assert final_order.total_amount == Decimal("540.00")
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


def test_mcp_reserve_slot_released_on_llm_failure() -> None:
    """若 LLM 调用失败，必须释放 PENDING 占位行，允许同一幂等键重试成功。"""
    from unittest.mock import patch

    import pytest

    from app.extractor import ExtractionError

    seed_database()
    idem_key = "test-mcp-release-on-fail-001"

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
        with (
            patch(
                "app.extractor.extract_with_api",
                side_effect=ExtractionError("simulated LLM timeout"),
            ),
            pytest.raises(ExtractionError),
        ):
            reconcile_wechat_order(
                raw_input="测试超时释放",
                idempotency_key=idem_key,
                extractor_mode="api",
            )

        # 验证 PENDING 占位行已被清理
        with SessionLocal() as db:
            assert (
                db.scalar(
                    select(ReconciliationOrder).where(
                        ReconciliationOrder.idempotency_key == idem_key
                    )
                )
                is None
            )

        # 用同一幂等键重试（rule 模式）应正常成功
        retried = reconcile_wechat_order(
            raw_input="哈喽，华通五金下单：8号白钢丝 2盒，单价45元/盒。一共90块。",
            idempotency_key=idem_key,
            extractor_mode="rule",
        )
        assert retried["status"] == "APPROVED"
        assert retried["total_amount"] == "90.00"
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

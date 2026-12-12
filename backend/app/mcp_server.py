"""Model Context Protocol (MCP) Server for AI Reconciliation & HITL Workbench.

基于官方 ``mcp.server.fastmcp.FastMCP``，将核销台核心能力暴露为标准 MCP Tools，
可被 Claude Desktop、Cursor、Antigravity 等任意 MCP 客户端通过 stdio 挂载调用。

启动方式（在 ``backend/`` 目录下）：
    python -m app.mcp_server
"""

from __future__ import annotations

import uuid
from decimal import Decimal, InvalidOperation
from typing import Any

from mcp.server.fastmcp import FastMCP
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.database import SessionLocal, init_db
from app.models import Customer, OrderStatus, ProductSKU, ReconciliationOrder
from app.schemas import ExtractorMode, HumanDecisionAction
from app.workflow import resume_reconciliation_workflow, start_reconciliation_workflow

mcp = FastMCP(
    "ai-reconciliation-workbench",
    instructions=(
        "企业级非结构化单据与订单核销审批台 MCP 服务。"
        "所有金额计算均在后端使用 Python Decimal 确定性执行，写操作必须携带 idempotency_key。"
    ),
)


def _to_decimal_or_none(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, float):
        raise TypeError("金额禁止使用 float，请传入字符串或 Decimal")
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"无法解析金额：{value!r}") from exc


def _serialize_order(order: ReconciliationOrder) -> dict[str, Any]:
    return {
        "id": order.id,
        "idempotency_key": order.idempotency_key,
        "thread_id": order.thread_id,
        "status": order.status.value,
        "raw_input": order.raw_input,
        "total_amount": None if order.total_amount is None else str(order.total_amount),
        "validation_errors": list(order.validation_errors or []),
        "extracted_data": order.extracted_data or {},
    }


@mcp.tool()
def list_product_skus() -> list[dict[str, Any]]:
    """查询 SQLite 中的全部标准商品台账（SKU 编码、标准名、口语别名、标准单价）。"""
    init_db()
    with SessionLocal() as db:
        skus = list(db.scalars(select(ProductSKU).order_by(ProductSKU.id)).all())
    return [
        {
            "sku_code": s.sku_code,
            "standard_name": s.standard_name,
            "aliases": list(s.aliases or []),
            "standard_price": str(s.standard_price),
            "unit": s.unit,
        }
        for s in skus
    ]


@mcp.tool()
def list_customers() -> list[dict[str, Any]]:
    """查询全部客户台账与月结授信额度（Decimal 字符串）。"""
    init_db()
    with SessionLocal() as db:
        customers = list(db.scalars(select(Customer).order_by(Customer.id)).all())
    return [
        {
            "id": c.id,
            "name": c.name,
            "aliases": list(c.aliases or []),
            "credit_limit": str(c.credit_limit),
        }
        for c in customers
    ]


@mcp.tool()
def reconcile_wechat_order(
    raw_input: str,
    idempotency_key: str,
    extractor_mode: str = "rule",
) -> dict[str, Any]:
    """提交非结构化微信下单文本，采用「先占坑防重再调 LLM」模式执行核销与 LangGraph HITL 路由。"""
    init_db()
    mode = ExtractorMode(extractor_mode.strip().lower())

    with SessionLocal() as db:
        # 1. 先原子占坑（PENDING）：高并发下只有一个请求能抢到唯一索引，其余直接返回，绝不重复调 LLM
        thread_id = f"thread-{uuid.uuid4().hex[:12]}"
        order = ReconciliationOrder(
            idempotency_key=idempotency_key,
            thread_id=thread_id,
            raw_input=raw_input,
            status=OrderStatus.PENDING,
            extracted_data={"extractor_mode": mode.value},
            validation_errors=[],
            total_amount=None,
        )
        db.add(order)
        try:
            db.commit()
            db.refresh(order)
        except IntegrityError:
            db.rollback()
            existing = db.scalar(
                select(ReconciliationOrder).where(
                    ReconciliationOrder.idempotency_key == idempotency_key
                )
            )
            if existing is None:
                raise
            return _serialize_order(existing)

        # 2. 只有成功占坑的请求才调用工作流 / LLM；若抽取失败则释放 PENDING 占位行以允许重试
        try:
            state = start_reconciliation_workflow(
                thread_id=thread_id,
                raw_input=raw_input,
                extracted=None,
                extractor_mode=mode,
            )
        except Exception:
            db.delete(order)
            db.commit()
            raise

        if state.get("__interrupt__"):
            status = OrderStatus.INTERRUPTED
        else:
            status = OrderStatus(state.get("status") or state.get("recommended_status") or "PENDING")

        total_amount = _to_decimal_or_none(state.get("total_amount") or state.get("computed_total"))
        extracted_payload = {
            "predicted_label": state.get("predicted_label"),
            "recommended_status": state.get("recommended_status"),
            "customer_name": state.get("customer_name"),
            "items": state.get("items", []),
            "computed_total": state.get("computed_total"),
            "stated_total": state.get("stated_total"),
            "status": status.value,
            "extractor_mode": mode.value,
        }

        order.status = status
        order.extracted_data = extracted_payload
        order.validation_errors = list(state.get("validation_errors", []))
        order.total_amount = total_amount
        db.commit()
        db.refresh(order)
        return _serialize_order(order)


@mcp.tool()
def list_pending_reviews() -> list[dict[str, Any]]:
    """列出当前所有处于挂起待人工审批（INTERRUPTED）状态的异常订单。"""
    init_db()
    with SessionLocal() as db:
        orders = list(
            db.scalars(
                select(ReconciliationOrder)
                .where(ReconciliationOrder.status == OrderStatus.INTERRUPTED)
                .order_by(ReconciliationOrder.id.desc())
            ).all()
        )
    return [_serialize_order(o) for o in orders]


@mcp.tool()
def submit_human_decision(
    order_id: int,
    action: str,
    reviewer: str = "mcp_reviewer",
    comment: str | None = None,
    adjusted_total_amount: str | None = None,
) -> dict[str, Any]:
    """对挂起订单执行人工审批（APPROVE 或 REJECT），从 LangGraph SQLite 断点恢复。"""
    init_db()
    decision_action = HumanDecisionAction(action.strip().upper())
    adjusted = _to_decimal_or_none(adjusted_total_amount)

    with SessionLocal() as db:
        order = db.get(ReconciliationOrder, order_id)
        if order is None:
            raise ValueError(f"订单 {order_id} 不存在")
        if order.status != OrderStatus.INTERRUPTED:
            raise ValueError(f"订单 {order_id} 当前状态为 {order.status.value}，仅 INTERRUPTED 订单可审批")
        if not order.thread_id:
            order.thread_id = f"thread-{uuid.uuid4().hex[:12]}"

        state = resume_reconciliation_workflow(
            thread_id=order.thread_id,
            action=decision_action,
            reviewer=reviewer,
            comment=comment,
            adjusted_total_amount=adjusted,
            fallback_raw_input=order.raw_input,
        )

        order.status = OrderStatus(state["status"])
        order.total_amount = _to_decimal_or_none(
            state.get("total_amount") or state.get("computed_total")
        )
        extracted_data = dict(order.extracted_data or {})
        extracted_data["status"] = order.status.value
        extracted_data["human_decision"] = {
            "action": decision_action.value,
            "reviewer": reviewer,
            "comment": comment,
            "adjusted_total_amount": None if adjusted is None else str(adjusted),
            "learned_aliases": [],
        }
        order.extracted_data = extracted_data
        db.commit()
        db.refresh(order)
        return _serialize_order(order)


@mcp.tool()
def get_workbench_stats() -> dict[str, Any]:
    """获取核销审批台汇总统计与已通过核销总金额（纯 Decimal 汇总）。"""
    init_db()
    with SessionLocal() as db:
        orders = list(db.scalars(select(ReconciliationOrder)).all())
        approved_total = Decimal("0.00")
        counts = {"INTERRUPTED": 0, "APPROVED": 0, "REJECTED": 0}
        for order in orders:
            key = order.status.value
            if key in counts:
                counts[key] += 1
            if order.status == OrderStatus.APPROVED and order.total_amount is not None:
                approved_total += order.total_amount
        return {
            "total_orders": len(orders),
            "interrupted_orders": counts["INTERRUPTED"],
            "approved_orders": counts["APPROVED"],
            "rejected_orders": counts["REJECTED"],
            "approved_total_amount": str(approved_total.quantize(Decimal("0.01"))),
            "sku_count": db.query(ProductSKU).count(),
            "customer_count": db.query(Customer).count(),
        }


if __name__ == "__main__":
    mcp.run()

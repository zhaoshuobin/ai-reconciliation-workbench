"""Model Context Protocol (MCP) Server for AI Reconciliation & HITL Workbench.

基于官方 ``mcp.server.fastmcp.FastMCP``，与 FastAPI 共享同一套 ``app.service`` 核心服务层，
将核销台核心能力暴露为标准 MCP Tools（含 Reserve-First 并发占坑防重与只追加审计日志）。

启动方式（在 ``backend/`` 目录下）：
    python -m app.mcp_server
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from mcp.server.fastmcp import FastMCP
from sqlalchemy import select

from app.database import SessionLocal, init_db
from app.models import Customer, OrderStatus, ProductSKU, ReconciliationOrder
from app.schemas import ExtractorMode, HumanDecisionAction
from app.service import (
    amount_to_decimal,
    list_audit_logs,
    reconcile_text_order,
    submit_decision,
    void_order,
)

mcp = FastMCP(
    "ai-reconciliation-workbench",
    instructions=(
        "企业级非结构化单据与订单核销审批台 MCP 服务。"
        "所有金额计算均在后端使用 Python Decimal 确定性执行，写操作必须携带 idempotency_key。"
    ),
)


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
        order = reconcile_text_order(
            db,
            raw_input=raw_input,
            idempotency_key=idempotency_key,
            extractor_mode=mode,
            actor="mcp_client",
        )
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
    """对挂起订单执行人工审批（APPROVE 或 REJECT），从 LangGraph SQLite 断点恢复并写入审计日志。"""
    init_db()
    decision_action = HumanDecisionAction(action.strip().upper())
    adjusted = amount_to_decimal(adjusted_total_amount)
    with SessionLocal() as db:
        order = submit_decision(
            db,
            order_id=order_id,
            action=decision_action,
            reviewer=reviewer,
            comment=comment,
            adjusted_total_amount=adjusted,
        )
        return _serialize_order(order)


@mcp.tool()
def void_reconciliation_order(
    order_id: int,
    actor: str = "mcp_reviewer",
    reason: str = "财务合规软作废",
) -> dict[str, Any]:
    """软作废单笔订单（状态置为 VOIDED，严禁物理删除）并追加审计日志。"""
    init_db()
    with SessionLocal() as db:
        order = void_order(db, order_id=order_id, actor=actor, reason=reason)
        return _serialize_order(order)


@mcp.tool()
def get_order_audit_timeline(order_id: int) -> list[dict[str, Any]]:
    """查询单笔订单的不可篡改审计日志时间线。"""
    init_db()
    with SessionLocal() as db:
        logs = list_audit_logs(db, order_id)
    return [
        {
            "id": item.id,
            "action": item.action,
            "actor": item.actor,
            "before_status": item.before_status,
            "after_status": item.after_status,
            "before_amount": None if item.before_amount is None else str(item.before_amount),
            "after_amount": None if item.after_amount is None else str(item.after_amount),
            "detail": item.detail,
            "created_at": item.created_at.isoformat(),
        }
        for item in logs
    ]


@mcp.tool()
def get_workbench_stats() -> dict[str, Any]:
    """获取核销审批台汇总统计与已通过核销总金额（纯 Decimal 汇总）。"""
    init_db()
    with SessionLocal() as db:
        orders = list(db.scalars(select(ReconciliationOrder)).all())
        approved_total = Decimal("0.00")
        counts = {"INTERRUPTED": 0, "APPROVED": 0, "REJECTED": 0, "VOIDED": 0}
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
            "voided_orders": counts["VOIDED"],
            "approved_total_amount": str(approved_total.quantize(Decimal("0.01"))),
            "sku_count": db.query(ProductSKU).count(),
            "customer_count": db.query(Customer).count(),
        }


if __name__ == "__main__":
    mcp.run()

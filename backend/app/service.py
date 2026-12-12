"""统一核销与审批核心服务层（OrderService）。

REST API、文件上传接口、MCP Server 三端共用本模块，消除重复编排逻辑：
- 所有写入口统一采用「先原子占坑（PENDING）防重 → 再调用解析/LLM/工作流 → 写入终态」；
- 若上游解析或 LLM 调用异常，自动释放 PENDING 占位行，允许原幂等键重试；
- 订单全生命周期变更统一写入只追加（Append-Only）的 ``AuditLog`` 审计日志表；
- 支持财务合规的软作废（``VOIDED``），金额全程使用 Python ``Decimal``。
"""

from __future__ import annotations

import uuid
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.document_parser import parse_uploaded_document
from app.models import AuditLog, OrderStatus, ProductSKU, ReconciliationOrder
from app.schemas import AliasMapping, ExtractedOrder, ExtractorMode, HumanDecisionAction
from app.workflow import resume_reconciliation_workflow, start_reconciliation_workflow


class OrderNotFoundError(LookupError):
    """订单不存在。"""


class OrderStateError(ValueError):
    """订单当前状态不允许执行该操作。"""


def amount_to_decimal(value: Any) -> Decimal | None:
    """将定点字符串 / Decimal 安全转换为 Decimal，严禁 float。"""
    if value is None or value == "":
        return None
    if isinstance(value, float):
        raise TypeError("金额禁止使用 float，请传入 Decimal 或定点字符串")
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"无法解析金额：{value!r}") from exc


def workflow_extracted_data(state: dict[str, Any]) -> dict[str, Any]:
    """将 LangGraph 工作流 State 整理成可持久化的核销明细字典。"""
    return {
        "predicted_label": state.get("predicted_label"),
        "recommended_status": state.get("recommended_status"),
        "customer_name": state.get("customer_name"),
        "items": state.get("items", []),
        "computed_total": state.get("computed_total"),
        "stated_total": state.get("stated_total"),
        "status": state.get("status"),
        "decision": state.get("decision"),
        "total_amount": state.get("total_amount"),
    }


def append_audit_log(
    db: Session,
    *,
    order_id: int,
    action: str,
    actor: str = "system",
    before_status: str | None = None,
    after_status: str | None = None,
    before_amount: Decimal | None = None,
    after_amount: Decimal | None = None,
    detail: str | None = None,
) -> AuditLog:
    """向只追加审计日志表写入一条不可篡改记录。"""
    entry = AuditLog(
        order_id=order_id,
        action=action,
        actor=actor,
        before_status=before_status,
        after_status=after_status,
        before_amount=before_amount,
        after_amount=after_amount,
        detail=detail,
    )
    db.add(entry)
    return entry


def reserve_order_slot(
    db: Session,
    *,
    idempotency_key: str,
    thread_id: str,
    raw_input: str,
    initial_extracted_data: dict[str, Any],
) -> tuple[ReconciliationOrder, bool]:
    """原子占坑（PENDING）：抢到唯一索引返回 (order, True)，并发重复提交返回 (existing, False)。"""
    placeholder = ReconciliationOrder(
        idempotency_key=idempotency_key,
        thread_id=thread_id,
        raw_input=raw_input,
        status=OrderStatus.PENDING,
        extracted_data=initial_extracted_data,
        validation_errors=[],
        total_amount=None,
    )
    db.add(placeholder)
    try:
        db.commit()
        db.refresh(placeholder)
        return placeholder, True
    except IntegrityError:
        db.rollback()
        existing = db.scalar(
            select(ReconciliationOrder).where(
                ReconciliationOrder.idempotency_key == idempotency_key
            )
        )
        if existing is None:
            raise
        return existing, False


def _apply_workflow_result(
    db: Session,
    order: ReconciliationOrder,
    state: dict[str, Any],
    *,
    extractor_mode: ExtractorMode,
    actor: str,
    extra_metadata: dict[str, Any] | None = None,
) -> ReconciliationOrder:
    if state.get("__interrupt__"):
        status = OrderStatus.INTERRUPTED
    else:
        raw_status = state.get("status") or state.get("recommended_status")
        try:
            status = OrderStatus(raw_status)
        except (TypeError, ValueError):
            status = OrderStatus.PENDING

    total_amount = amount_to_decimal(
        state.get("total_amount") or state.get("computed_total")
    )
    extracted_payload = workflow_extracted_data(state)
    extracted_payload["status"] = status.value
    extracted_payload["extractor_mode"] = extractor_mode.value
    if extra_metadata:
        extracted_payload.update(extra_metadata)

    errors = list(state.get("validation_errors", []))
    order.status = status
    order.extracted_data = extracted_payload
    order.validation_errors = errors
    order.total_amount = total_amount

    audit_action = (
        "ORDER_AUTO_APPROVED"
        if status is OrderStatus.APPROVED
        else "ORDER_INTERRUPTED"
    )
    detail_text = (
        f"引擎({extractor_mode.value})核销通过，自动放行"
        if status is OrderStatus.APPROVED
        else f"引擎({extractor_mode.value})检测到异常并挂起：" + "；".join(errors[:3])
    )
    append_audit_log(
        db,
        order_id=order.id,
        action=audit_action,
        actor=actor,
        before_status=OrderStatus.PENDING.value,
        after_status=status.value,
        before_amount=None,
        after_amount=total_amount,
        detail=detail_text,
    )
    db.commit()
    db.refresh(order)
    return order


def reconcile_text_order(
    db: Session,
    *,
    raw_input: str,
    idempotency_key: str,
    extractor_mode: ExtractorMode = ExtractorMode.RULE,
    thread_id: str | None = None,
    extracted_data: ExtractedOrder | None = None,
    actor: str = "system",
) -> ReconciliationOrder:
    """文本订单核销（Reserve-First 占坑防重 → 工作流/LLM → 写终态与审计日志）。"""
    resolved_thread_id = (thread_id or "").strip() or f"thread-{uuid.uuid4().hex[:12]}"
    order, claimed = reserve_order_slot(
        db,
        idempotency_key=idempotency_key,
        thread_id=resolved_thread_id,
        raw_input=raw_input,
        initial_extracted_data={"extractor_mode": extractor_mode.value},
    )
    if not claimed:
        return order

    try:
        state = start_reconciliation_workflow(
            thread_id=resolved_thread_id,
            raw_input=raw_input,
            extracted=extracted_data,
            extractor_mode=extractor_mode,
        )
    except Exception:
        db.delete(order)
        db.commit()
        raise

    return _apply_workflow_result(
        db,
        order,
        state,
        extractor_mode=extractor_mode,
        actor=actor,
    )


def reconcile_file_order(
    db: Session,
    *,
    filename: str,
    content: bytes,
    idempotency_key: str,
    extractor_mode: ExtractorMode = ExtractorMode.RULE,
    thread_id: str | None = None,
    actor: str = "system",
) -> ReconciliationOrder:
    """文件单据核销（同样先占坑再调 PDF/Vision API 与 LLM，杜绝并发重复解析）。"""
    resolved_thread_id = (thread_id or "").strip() or f"thread-{uuid.uuid4().hex[:12]}"
    order, claimed = reserve_order_slot(
        db,
        idempotency_key=idempotency_key,
        thread_id=resolved_thread_id,
        raw_input=f"[文件解析中] {filename}",
        initial_extracted_data={
            "extractor_mode": extractor_mode.value,
            "source_file": filename,
        },
    )
    if not claimed:
        return order

    try:
        parsed = parse_uploaded_document(filename=filename, content=content)
        order.raw_input = parsed.extracted_text
        state = start_reconciliation_workflow(
            thread_id=resolved_thread_id,
            raw_input=parsed.extracted_text,
            extracted=None,
            extractor_mode=extractor_mode,
        )
    except Exception:
        db.delete(order)
        db.commit()
        raise

    return _apply_workflow_result(
        db,
        order,
        state,
        extractor_mode=extractor_mode,
        actor=actor,
        extra_metadata={
            "source_file": parsed.filename,
            "parser_engine": parsed.parser_engine,
        },
    )


def submit_decision(
    db: Session,
    *,
    order_id: int,
    action: HumanDecisionAction,
    reviewer: str,
    comment: str | None = None,
    adjusted_total_amount: Decimal | None = None,
    learn_aliases: list[AliasMapping] | None = None,
) -> ReconciliationOrder:
    """人工审批：从 LangGraph SQLite 断点恢复、反哺别名飞轮并写入审计日志。"""
    order = db.get(ReconciliationOrder, order_id)
    if order is None:
        raise OrderNotFoundError(f"订单 {order_id} 不存在")
    if order.status != OrderStatus.INTERRUPTED:
        raise OrderStateError("仅挂起（INTERRUPTED）状态的订单可以审批")

    if not order.thread_id:
        order.thread_id = f"thread-{uuid.uuid4().hex[:12]}"

    before_status = order.status.value
    before_amount = order.total_amount

    try:
        state = resume_reconciliation_workflow(
            thread_id=order.thread_id,
            action=action,
            reviewer=reviewer,
            comment=comment,
            adjusted_total_amount=adjusted_total_amount,
            fallback_raw_input=order.raw_input,
        )
    except (ValueError, KeyError) as exc:
        raise OrderStateError(f"无法从断点恢复工作流：{exc}") from exc

    raw_status = state.get("status")
    try:
        order.status = OrderStatus(raw_status)
    except (TypeError, ValueError) as exc:
        raise OrderStateError(f"工作流返回了非法的订单状态：{raw_status!r}") from exc

    order.total_amount = amount_to_decimal(
        state.get("total_amount") or state.get("computed_total")
    )

    learned_aliases: list[dict[str, str]] = []
    if action is HumanDecisionAction.APPROVE and learn_aliases:
        for mapping in learn_aliases:
            alias_text = mapping.alias.strip()
            if not alias_text:
                continue
            sku = db.scalar(
                select(ProductSKU).where(ProductSKU.sku_code == mapping.sku_code)
            )
            if sku is None:
                continue
            existing_aliases = list(sku.aliases or [])
            existing_norm = {a.strip().casefold() for a in existing_aliases}
            existing_norm.add(sku.standard_name.strip().casefold())
            if alias_text.casefold() not in existing_norm:
                sku.aliases = [*existing_aliases, alias_text]
                learned_aliases.append(
                    {
                        "alias": alias_text,
                        "sku_code": sku.sku_code,
                        "standard_name": sku.standard_name,
                    }
                )

    extracted_data = dict(order.extracted_data or {})
    extracted_data.update(
        {
            "status": order.status.value,
            "decision": state.get("decision"),
            "total_amount": state.get("total_amount"),
            "validation_errors": state.get(
                "validation_errors", extracted_data.get("validation_errors", [])
            ),
        }
    )
    extracted_data["human_decision"] = {
        "action": action.value,
        "reviewer": reviewer,
        "comment": comment,
        "adjusted_total_amount": (
            None if adjusted_total_amount is None else str(adjusted_total_amount)
        ),
        "learned_aliases": learned_aliases,
    }
    order.extracted_data = extracted_data

    append_audit_log(
        db,
        order_id=order.id,
        action=(
            "HUMAN_APPROVED" if action is HumanDecisionAction.APPROVE else "HUMAN_REJECTED"
        ),
        actor=reviewer,
        before_status=before_status,
        after_status=order.status.value,
        before_amount=before_amount,
        after_amount=order.total_amount,
        detail=comment or ("人工审批通过" if action is HumanDecisionAction.APPROVE else "人工审批驳回"),
    )
    if learned_aliases:
        alias_summary = "、".join(
            f"{a['alias']}→{a['sku_code']}" for a in learned_aliases
        )
        append_audit_log(
            db,
            order_id=order.id,
            action="ALIAS_LEARNED",
            actor=reviewer,
            before_status=order.status.value,
            after_status=order.status.value,
            before_amount=order.total_amount,
            after_amount=order.total_amount,
            detail=f"数据飞轮反哺商品别名库：{alias_summary}",
        )

    db.commit()
    db.refresh(order)
    return order


def void_order(
    db: Session,
    *,
    order_id: int,
    actor: str = "finance_reviewer",
    reason: str = "财务手工软作废",
) -> ReconciliationOrder:
    """财务合规软作废：严禁物理删除账目，将状态置为 VOIDED 并追加审计日志。"""
    order = db.get(ReconciliationOrder, order_id)
    if order is None:
        raise OrderNotFoundError(f"订单 {order_id} 不存在")
    if order.status == OrderStatus.VOIDED:
        raise OrderStateError(f"订单 {order_id} 已处于作废（VOIDED）状态")

    before_status = order.status.value
    before_amount = order.total_amount

    order.status = OrderStatus.VOIDED
    extracted_data = dict(order.extracted_data or {})
    extracted_data["status"] = OrderStatus.VOIDED.value
    extracted_data["void_record"] = {"actor": actor, "reason": reason}
    order.extracted_data = extracted_data

    append_audit_log(
        db,
        order_id=order.id,
        action="ORDER_VOIDED",
        actor=actor,
        before_status=before_status,
        after_status=OrderStatus.VOIDED.value,
        before_amount=before_amount,
        after_amount=order.total_amount,
        detail=reason,
    )
    db.commit()
    db.refresh(order)
    return order


def list_audit_logs(db: Session, order_id: int) -> list[AuditLog]:
    """按时间正序查询单笔订单的完整审计时间线。"""
    order = db.get(ReconciliationOrder, order_id)
    if order is None:
        raise OrderNotFoundError(f"订单 {order_id} 不存在")
    return list(
        db.scalars(
            select(AuditLog)
            .where(AuditLog.order_id == order_id)
            .order_by(AuditLog.id.asc())
        ).all()
    )

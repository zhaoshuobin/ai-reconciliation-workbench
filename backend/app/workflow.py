"""LangGraph HITL 核销工作流（Zero-Float Financial Policy）。

工作流拓扑::

    START -> validate -> (predicted_label == "NORMAL") -> auto_approve -> END
                       -> (其它判定)                     -> human_review -> END

金额约定：State 中所有金额一律以「定点字符串」（如 ``"1234.50"``）保存，
以便 MemorySaver / msgpack checkpoint 序列化；状态进入业务计算时再转成
``Decimal`` 并按 ``ROUND_HALF_UP`` 保留两位小数。绝不出现 ``float``。
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from sqlalchemy import select

from app.database import DATA_DIR, SessionLocal
from app.extractor import extract_order
from app.models import Customer, OrderStatus, ProductSKU
from app.reconciler import reconcile_order
from app.schemas import EvalLabel, ExtractedOrder, ExtractorMode, HumanDecisionAction

TWO_PLACES = Decimal("0.01")
ZERO_TWO = Decimal("0.00")

APPROVE = HumanDecisionAction.APPROVE.value


class WorkflowState(TypedDict, total=False):
    """工作流状态：跨 checkpoint 的所有值必须可被 msgpack 序列化。"""

    thread_id: str
    raw_input: str
    extractor_mode: str
    extracted: dict[str, Any] | None

    # validate_node 产出
    predicted_label: str | None
    recommended_status: str | None
    customer_name: str | None
    items: list[dict[str, Any]]
    computed_total: str | None
    stated_total: str | None
    validation_errors: list[str]

    # 终态
    status: str
    total_amount: str | None
    decision: str | None
    reviewer: str | None
    comment: str | None


def _q2(value: Decimal) -> Decimal:
    """统一保留两位小数，四舍五入。"""
    return value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _to_decimal(value: Any) -> Decimal | None:
    """把外部输入（``Decimal`` / 定点字符串 / 整数）转成两位小数的 ``Decimal``。"""
    if value is None or value == "":
        return None
    if isinstance(value, float):
        # 资金红线：float 一律不接受，避免二进制浮点误差污染金额
        raise TypeError("金额禁止使用 float，请传入 Decimal、整数或定点字符串")
    if isinstance(value, Decimal):
        amount = value
    else:
        try:
            amount = Decimal(str(value).strip())
        except InvalidOperation as exc:
            raise ValueError(f"无法解析金额：{value!r}") from exc
    if amount.is_nan() or amount.is_infinite():
        raise ValueError(f"金额必须为有限数值：{value!r}")
    if amount < ZERO_TWO:
        raise ValueError(f"金额不得为负数：{value!r}")
    return _q2(amount)


def _money_to_str(value: Decimal | None) -> str | None:
    """``Decimal`` -> 定点字符串，保证 State 中不残留 Decimal 对象。"""
    return None if value is None else str(_q2(value))


def _config(thread_id: str) -> dict[str, Any]:
    if not thread_id:
        raise ValueError("thread_id 不能为空")
    return {"configurable": {"thread_id": thread_id}}


# --------------------------------------------------------------------------- #
# 节点
# --------------------------------------------------------------------------- #
def validate_node(state: WorkflowState) -> dict[str, Any]:
    """读取标准台账并执行确定性核销，产出判定与明细。"""
    with SessionLocal() as session:
        skus = list(session.scalars(select(ProductSKU)).all())
        customers = list(session.scalars(select(Customer)).all())

    extracted_payload = state.get("extracted")
    if extracted_payload:
        extracted = ExtractedOrder.model_validate(extracted_payload)
    else:
        mode = ExtractorMode(state.get("extractor_mode") or ExtractorMode.RULE.value)
        extracted = extract_order(
            raw_input=state["raw_input"],
            skus=skus,
            customers=customers,
            mode=mode,
        )

    result = reconcile_order(
        raw_input=state["raw_input"],
        skus=skus,
        customers=customers,
        extracted=extracted,
    )
    # mode="json" 会把 Decimal 序列化成定点字符串、Enum 序列化成其值
    payload = result.model_dump(mode="json")

    return {
        "predicted_label": payload["predicted_label"],
        "recommended_status": payload["recommended_status"],
        "customer_name": payload["customer_name"],
        "items": payload["items"],
        "computed_total": payload["computed_total"],
        "stated_total": payload["stated_total"],
        "validation_errors": payload["validation_errors"],
    }


def route_after_validation(state: WorkflowState) -> str:
    """NORMAL 单自动放行，其余一律进入人工复核。"""
    if state.get("predicted_label") == EvalLabel.NORMAL.value:
        return "auto_approve"
    return "human_review"


def auto_approve_node(state: WorkflowState) -> dict[str, Any]:
    """无异常订单直接核销通过，无需人工介入。"""
    return {
        "status": OrderStatus.APPROVED.value,
        "total_amount": state.get("computed_total"),
        "decision": APPROVE,
        "reviewer": "system",
        "comment": None,
    }


def human_review_node(state: WorkflowState) -> dict[str, Any]:
    """挂起等待人工裁决；恢复后按 APPROVE / REJECT 更新终态。"""
    payload = {
        "thread_id": state.get("thread_id"),
        "predicted_label": state.get("predicted_label"),
        "customer_name": state.get("customer_name"),
        "computed_total": state.get("computed_total"),
        "stated_total": state.get("stated_total"),
        "validation_errors": state.get("validation_errors", []),
        "items": state.get("items", []),
    }
    decision = interrupt(payload)

    if not isinstance(decision, dict):
        raise ValueError("人工裁决必须是包含 action 的字典")

    raw_action = str(decision.get("action") or "").strip().upper()
    try:
        action = HumanDecisionAction(raw_action)
    except ValueError as exc:
        raise ValueError(f"非法的人工裁决动作：{raw_action!r}") from exc

    reviewer = str(decision.get("reviewer") or "finance_reviewer").strip() or "finance_reviewer"
    comment = decision.get("comment")
    adjusted = _to_decimal(decision.get("adjusted_total_amount"))

    if action is HumanDecisionAction.APPROVE:
        status = OrderStatus.APPROVED.value
        # 人工改价优先，否则沿用引擎计算出的总价
        total_amount = (
            _money_to_str(adjusted) if adjusted is not None else state.get("computed_total")
        )
    else:
        status = OrderStatus.REJECTED.value
        total_amount = state.get("computed_total")

    return {
        "status": status,
        "total_amount": total_amount,
        "decision": action.value,
        "reviewer": reviewer,
        "comment": None if comment is None else str(comment),
    }


# --------------------------------------------------------------------------- #
# 图装配与对外入口
# --------------------------------------------------------------------------- #
CHECKPOINT_DB_PATH = DATA_DIR / "langgraph_checkpoints.db"


def _create_default_checkpointer() -> SqliteSaver:
    """使用 SQLite 持久化 LangGraph 断点，确保服务重启后仍可按 thread_id 恢复。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(CHECKPOINT_DB_PATH), check_same_thread=False)
    saver = SqliteSaver(conn)
    saver.setup()
    return saver


def build_workflow(checkpointer: Any | None = None):
    """构建并编译带 HITL 断点的核销工作流。"""
    graph = StateGraph(WorkflowState)
    graph.add_node("validate", validate_node)
    graph.add_node("auto_approve", auto_approve_node)
    graph.add_node("human_review", human_review_node)

    graph.add_edge(START, "validate")
    graph.add_conditional_edges(
        "validate",
        route_after_validation,
        {"auto_approve": "auto_approve", "human_review": "human_review"},
    )
    graph.add_edge("auto_approve", END)
    graph.add_edge("human_review", END)

    return graph.compile(checkpointer=checkpointer or _create_default_checkpointer())


_GRAPH = None


def get_workflow_graph():
    """进程内复用同一个编译后的图与 MemorySaver，保证 thread_id 断点可恢复。"""
    global _GRAPH
    if _GRAPH is None:
        _GRAPH = build_workflow()
    return _GRAPH


def start_reconciliation_workflow(
    thread_id: str,
    raw_input: str,
    extracted: ExtractedOrder | dict[str, Any] | None = None,
    extractor_mode: ExtractorMode | str = ExtractorMode.RULE,
) -> dict[str, Any]:
    """启动一次核销；若被人工复核拦截，返回值中会带 ``__interrupt__``。"""
    if extracted is None:
        extracted_payload: dict[str, Any] | None = None
    elif isinstance(extracted, ExtractedOrder):
        extracted_payload = extracted.model_dump(mode="json")
    else:
        extracted_payload = dict(extracted)

    mode = (
        extractor_mode
        if isinstance(extractor_mode, ExtractorMode)
        else ExtractorMode(str(extractor_mode).strip().lower())
    )

    state: WorkflowState = {
        "thread_id": thread_id,
        "raw_input": raw_input,
        "extractor_mode": mode.value,
        "extracted": extracted_payload,
        "status": OrderStatus.PENDING.value,
    }
    return get_workflow_graph().invoke(state, config=_config(thread_id))


def resume_reconciliation_workflow(
    thread_id: str,
    action: HumanDecisionAction | str,
    reviewer: str,
    comment: str | None = None,
    adjusted_total_amount: Decimal | str | int | None = None,
    fallback_raw_input: str | None = None,
) -> dict[str, Any]:
    """提交人工裁决并恢复挂起的核销流程（若历史单据未落盘断点且提供原文，自动补建断点后恢复）。"""
    decision_action = (
        action
        if isinstance(action, HumanDecisionAction)
        else HumanDecisionAction(str(action).strip().upper())
    )
    adjusted = _to_decimal(adjusted_total_amount)

    graph = get_workflow_graph()
    cfg = _config(thread_id)
    snapshot = graph.get_state(cfg)
    if not snapshot.next:
        if fallback_raw_input:
            start_reconciliation_workflow(thread_id=thread_id, raw_input=fallback_raw_input)
            snapshot = graph.get_state(cfg)
        if not snapshot.next:
            raise ValueError(f"thread_id={thread_id} 当前未处于等待人工审批的断点状态")

    resume_value = {
        "action": decision_action.value,
        "reviewer": reviewer,
        "comment": comment,
        "adjusted_total_amount": _money_to_str(adjusted),
    }
    return graph.invoke(Command(resume=resume_value), config=cfg)

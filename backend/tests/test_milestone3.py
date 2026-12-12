from __future__ import annotations

import uuid
from collections.abc import Iterator
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.database import SessionLocal
from app.main import app
from app.models import ReconciliationOrder
from scripts.seed_data import seed_database

NORMAL_RAW_INPUT = "哈喽，华通五金下单：8号白钢丝 10盒，单价45元/盒。一共450块。"
MATH_ERROR_RAW_INPUT = "哈喽，华通五金下单：8号白钢丝 10盒，单价45元/盒。一共500块。"

_CREATED_KEYS: list[str] = []


def _new_idempotency_key(suffix: str) -> str:
    key = f"test-m3-{suffix}-{uuid.uuid4().hex[:12]}"
    _CREATED_KEYS.append(key)
    return key


@pytest.fixture(autouse=True)
def _cleanup_test_orders() -> Iterator[None]:
    """每个用例前后清理自己插入的核销订单行，避免污染开发库。"""
    seed_database()
    _CREATED_KEYS.clear()
    yield
    if _CREATED_KEYS:
        with SessionLocal() as db:
            rows = list(
                db.scalars(
                    select(ReconciliationOrder).where(
                        ReconciliationOrder.idempotency_key.in_(_CREATED_KEYS)
                    )
                ).all()
            )
            for row in rows:
                db.delete(row)
            db.commit()
    _CREATED_KEYS.clear()


def _post_reconcile(client: TestClient, raw_input: str, suffix: str) -> dict:
    response = client.post(
        "/api/orders/reconcile",
        json={
            "idempotency_key": _new_idempotency_key(suffix),
            "raw_input": raw_input,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _post_decision(client: TestClient, order_id: int, **payload: object):
    return client.post(f"/api/orders/{order_id}/decision", json=payload)


def test_normal_order_is_auto_approved_with_thread_id() -> None:
    with TestClient(app) as client:
        body = _post_reconcile(client, NORMAL_RAW_INPUT, "normal")

    assert body["status"] == "APPROVED"
    assert body["thread_id"]
    assert body["thread_id"].startswith("thread-")
    assert Decimal(body["total_amount"]) == Decimal("450.00")
    assert body["validation_errors"] == []


def test_interrupted_order_resumes_with_approve_decision() -> None:
    with TestClient(app) as client:
        body = _post_reconcile(client, MATH_ERROR_RAW_INPUT, "approve")
        assert body["status"] == "INTERRUPTED"
        assert body["thread_id"]

        order_id = body["id"]
        resp = _post_decision(
            client,
            order_id,
            action="APPROVE",
            adjusted_total_amount="450.00",
            comment="按核对金额放行",
        )
        assert resp.status_code == 200, resp.text
        decided = resp.json()

        assert decided["status"] == "APPROVED"
        assert Decimal(decided["total_amount"]) == Decimal("450.00")
        human_decision = decided["extracted_data"]["human_decision"]
        assert human_decision["action"] == "APPROVE"
        assert human_decision["comment"] == "按核对金额放行"
        assert human_decision["adjusted_total_amount"] == "450.00"

        # 已审批的订单不允许再次审批
        again = _post_decision(client, order_id, action="APPROVE")
        assert again.status_code == 409


def test_interrupted_order_can_be_rejected() -> None:
    with TestClient(app) as client:
        body = _post_reconcile(client, MATH_ERROR_RAW_INPUT, "reject")
        assert body["status"] == "INTERRUPTED"

        resp = _post_decision(
            client,
            body["id"],
            action="REJECT",
            comment="金额与自报总价不一致，退回重开",
        )
        assert resp.status_code == 200, resp.text
        decided = resp.json()

    assert decided["status"] == "REJECTED"
    assert decided["extracted_data"]["human_decision"]["action"] == "REJECT"


def test_get_order_returns_record_and_404_for_missing() -> None:
    with TestClient(app) as client:
        body = _post_reconcile(client, NORMAL_RAW_INPUT, "get")

        resp = client.get(f"/api/orders/{body['id']}")
        assert resp.status_code == 200
        fetched = resp.json()
        assert fetched["id"] == body["id"]
        assert Decimal(fetched["total_amount"]) == Decimal("450.00")

        missing = client.get("/api/orders/999999999")
        assert missing.status_code == 404


def test_sqlite_checkpoint_survives_process_restart() -> None:
    """验证 LangGraph 断点已落盘到 SQLite：重置内存图实例后，无需 fallback 即可直接恢复。"""
    import uuid

    import app.workflow as wf
    from app.models import OrderStatus
    from app.schemas import HumanDecisionAction
    from scripts.seed_data import seed_database

    seed_database()
    thread_id = f"thread-restart-proof-{uuid.uuid4().hex[:8]}"

    # 1. 启动工作流，在算错账订单处触发 interrupt 挂起并写入 langgraph_checkpoints.db
    state1 = wf.start_reconciliation_workflow(
        thread_id=thread_id,
        raw_input="哈喽，华通五金下单：8号白钢丝 10盒，单价45元/盒。一共500块。",
    )
    assert state1.get("__interrupt__")

    # 2. 彻底清空进程内存中的图实例，模拟 uvicorn 服务重启
    wf._GRAPH = None

    # 3. 不传 fallback_raw_input，纯靠 SQLite 硬盘断点直接恢复！
    resumed = wf.resume_reconciliation_workflow(
        thread_id=thread_id,
        action=HumanDecisionAction.APPROVE,
        reviewer="重启验收员",
        comment="重启后从 SQLite 断点直接恢复成功",
        adjusted_total_amount="450.00",
        fallback_raw_input=None,
    )
    assert resumed["status"] == OrderStatus.APPROVED.value
    assert resumed["total_amount"] == "450.00"
    assert resumed["reviewer"] == "重启验收员"

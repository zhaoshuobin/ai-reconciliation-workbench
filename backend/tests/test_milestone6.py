from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.database import SessionLocal
from app.main import app
from app.models import Customer, ProductSKU, ReconciliationOrder
from app.reconciler import reconcile_order
from app.schemas import EvalLabel
from scripts.seed_data import seed_database


def test_typo_generates_top3_sku_candidates() -> None:
    seed_database()
    with SessionLocal() as db:
        skus = list(db.scalars(select(ProductSKU)).all())
        customers = list(db.scalars(select(Customer)).all())

    result = reconcile_order(
        raw_input="哈喽，华通五金下单：8号白刚丝 10盒，单价45元/盒。一共450块。",
        skus=skus,
        customers=customers,
    )
    assert result.predicted_label == EvalLabel.MISSING_OR_TYPO
    assert len(result.items) == 1
    cands = result.items[0].candidates
    assert 1 <= len(cands) <= 3
    assert cands[0].sku_code == "HW-304-M8"
    assert cands[0].score >= 50


def test_hitl_alias_learning_flywheel_end_to_end() -> None:
    seed_database()
    novel_alias = "8号测试专用白刚丝"
    key1 = "test-m6-flywheel-1"
    key2 = "test-m6-flywheel-2"

    # Ensure clean state before test
    with SessionLocal() as db:
        for key in (key1, key2):
            row = db.scalar(
                select(ReconciliationOrder).where(
                    ReconciliationOrder.idempotency_key == key
                )
            )
            if row is not None:
                db.delete(row)
        sku = db.scalar(select(ProductSKU).where(ProductSKU.sku_code == "HW-304-M8"))
        if sku is not None and novel_alias in (sku.aliases or []):
            sku.aliases = [a for a in sku.aliases if a != novel_alias]
        db.commit()

    try:
        with TestClient(app) as client:
            # 1. 首次提交含未收录错别字 -> 挂起 INTERRUPTED，并带候选推荐
            resp1 = client.post(
                "/api/orders/reconcile",
                json={
                    "idempotency_key": key1,
                    "raw_input": f"哈喽，华通五金下单：{novel_alias} 10盒，单价45元/盒。一共450块。",
                },
            )
            assert resp1.status_code == 200
            order1 = resp1.json()
            assert order1["status"] == "INTERRUPTED"
            candidates = order1["extracted_data"]["items"][0]["candidates"]
            assert any(c["sku_code"] == "HW-304-M8" for c in candidates)

            # 2. 财务审批通过，同时反哺该别名到 HW-304-M8
            resp_dec = client.post(
                f"/api/orders/{order1['id']}/decision",
                json={
                    "action": "APPROVE",
                    "reviewer": "张财务",
                    "comment": "确认是M8白钢螺丝，加入别名库",
                    "adjusted_total_amount": "450.00",
                    "learn_aliases": [
                        {"alias": novel_alias, "sku_code": "HW-304-M8"}
                    ],
                },
            )
            assert resp_dec.status_code == 200
            dec_body = resp_dec.json()
            assert dec_body["status"] == "APPROVED"
            learned = dec_body["extracted_data"]["human_decision"]["learned_aliases"]
            assert len(learned) == 1
            assert learned[0]["alias"] == novel_alias
            assert learned[0]["sku_code"] == "HW-304-M8"

            # 3. 再次提交相同叫法的新订单 -> 系统已经学会，直接自动 APPROVED！
            resp2 = client.post(
                "/api/orders/reconcile",
                json={
                    "idempotency_key": key2,
                    "raw_input": f"哈喽，华通五金下单：{novel_alias} 10盒，单价45元/盒。一共450块。",
                },
            )
            assert resp2.status_code == 200
            order2 = resp2.json()
            assert order2["status"] == "APPROVED"
            assert order2["extracted_data"]["items"][0]["matched_sku_code"] == "HW-304-M8"
    finally:
        # Clean up test rows and remove the test alias from catalog
        with SessionLocal() as db:
            for key in (key1, key2):
                row = db.scalar(
                    select(ReconciliationOrder).where(
                        ReconciliationOrder.idempotency_key == key
                    )
                )
                if row is not None:
                    db.delete(row)
            sku = db.scalar(select(ProductSKU).where(ProductSKU.sku_code == "HW-304-M8"))
            if sku is not None and novel_alias in (sku.aliases or []):
                sku.aliases = [a for a in sku.aliases if a != novel_alias]
            db.commit()

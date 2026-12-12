from __future__ import annotations

from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.database import SessionLocal
from app.main import app
from app.models import Customer, OrderStatus, ProductSKU, ReconciliationOrder
from app.reconciler import reconcile_order
from app.schemas import EvalLabel
from scripts.run_eval import evaluate_all
from scripts.seed_data import generate_dirty_orders, seed_database


def _load_skus_and_customers() -> tuple[list[ProductSKU], list[Customer]]:
    seed_database()
    with SessionLocal() as db:
        skus = list(db.scalars(select(ProductSKU)).all())
        customers = list(db.scalars(select(Customer)).all())
    return skus, customers


def test_reconciler_four_scenarios() -> None:
    skus, customers = _load_skus_and_customers()

    # 1. NORMAL
    normal_res = reconcile_order(
        raw_input="哈喽，华通五金下单：8号白钢丝 10盒，单价45元/盒。一共450块。",
        skus=skus,
        customers=customers,
    )
    assert normal_res.predicted_label == EvalLabel.NORMAL
    assert normal_res.recommended_status == OrderStatus.APPROVED
    assert normal_res.computed_total == Decimal("450.00")
    assert normal_res.validation_errors == []

    # 2. MATH_ERROR
    math_res = reconcile_order(
        raw_input="哈喽，华通五金下单：8号白钢丝 10盒，单价45元/盒。一共500块。",
        skus=skus,
        customers=customers,
    )
    assert math_res.predicted_label == EvalLabel.MATH_ERROR
    assert math_res.recommended_status == OrderStatus.INTERRUPTED
    assert math_res.computed_total == Decimal("450.00")
    assert math_res.stated_total == Decimal("500.00")

    # 3. PRICE_DEVIATION (>10% off standard price 45.00)
    dev_res = reconcile_order(
        raw_input="哈喽，华通五金下单：8号白钢丝来10盒，按30元/盒算。一共300块。",
        skus=skus,
        customers=customers,
    )
    assert dev_res.predicted_label == EvalLabel.PRICE_DEVIATION
    assert dev_res.recommended_status == OrderStatus.INTERRUPTED
    assert dev_res.computed_total == Decimal("300.00")

    # 4. MISSING_OR_TYPO
    typo_res = reconcile_order(
        raw_input="哈喽，华通五金下单：8号白刚丝 10盒，单价45元/盒。一共450块。",
        skus=skus,
        customers=customers,
    )
    assert typo_res.predicted_label == EvalLabel.MISSING_OR_TYPO
    assert typo_res.recommended_status == OrderStatus.INTERRUPTED


def test_reconcile_endpoint_idempotency_and_list_orders() -> None:
    seed_database()
    idem_key = "test-m2-idem-order-001"

    # Clean up any leftover test row
    with SessionLocal() as db:
        leftover = db.scalar(
            select(ReconciliationOrder).where(
                ReconciliationOrder.idempotency_key == idem_key
            )
        )
        if leftover is not None:
            db.delete(leftover)
            db.commit()

    payload = {
        "idempotency_key": idem_key,
        "thread_id": "thread-m2-001",
        "raw_input": "哈喽，华通五金下单：8号白钢丝 10盒，单价45元/盒。一共500块。",
    }

    with TestClient(app) as client:
        resp1 = client.post("/api/orders/reconcile", json=payload)
        assert resp1.status_code == 200
        body1 = resp1.json()
        assert body1["status"] == "INTERRUPTED"
        assert Decimal(body1["total_amount"]) == Decimal("450.00")
        assert len(body1["validation_errors"]) >= 1

        # Second call with same idempotency_key must return the exact same row
        resp2 = client.post("/api/orders/reconcile", json=payload)
        assert resp2.status_code == 200
        body2 = resp2.json()
        assert body2["id"] == body1["id"]

        # GET /api/orders should include the created order
        resp_list = client.get("/api/orders")
        assert resp_list.status_code == 200
        orders = resp_list.json()
        assert any(o["id"] == body1["id"] for o in orders)

    # Verify only 1 row exists in DB and clean up
    with SessionLocal() as db:
        rows = list(
            db.scalars(
                select(ReconciliationOrder).where(
                    ReconciliationOrder.idempotency_key == idem_key
                )
            ).all()
        )
        assert len(rows) == 1
        db.delete(rows[0])
        db.commit()


def test_eval_benchmark_50_samples_perfect_accuracy() -> None:
    seed_database()
    generate_dirty_orders()
    stats = evaluate_all()

    assert stats["total"] == 50
    assert stats["correct"] == 50
    assert stats["accuracy"] == Decimal("1.0000")
    assert stats["misclassified"] == []

from __future__ import annotations

import json
from collections import Counter
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.database import EVALS_FILE_PATH, SessionLocal, init_db
from app.main import app
from app.models import Customer, OrderStatus, ProductSKU, ReconciliationOrder
from app.schemas import EvalDirtyOrderSample, EvalLabel
from scripts.seed_data import generate_dirty_orders, seed_database


def test_seed_idempotency_and_counts() -> None:
    sku_count_1, cust_count_1 = seed_database()
    sku_count_2, cust_count_2 = seed_database()

    assert sku_count_1 == 10
    assert sku_count_2 == 10
    assert cust_count_1 == 5
    assert cust_count_2 == 5

    with SessionLocal() as db:
        m8 = db.scalar(select(ProductSKU).where(ProductSKU.sku_code == "HW-304-M8"))
        assert m8 is not None
        assert m8.standard_name == "304不锈钢螺丝M8"
        assert "8号白钢丝" in m8.aliases
        assert "M8螺丝" in m8.aliases
        assert isinstance(m8.standard_price, Decimal)
        assert m8.standard_price == Decimal("45.00")

        customers = list(db.scalars(select(Customer)).all())
        assert len(customers) == 5
        assert all(isinstance(c.credit_limit, Decimal) for c in customers)


def test_dirty_orders_distribution_and_decimal_math() -> None:
    samples = generate_dirty_orders()
    assert len(samples) == 50
    assert EVALS_FILE_PATH.exists()

    raw = json.loads(EVALS_FILE_PATH.read_text(encoding="utf-8"))
    parsed = [EvalDirtyOrderSample.model_validate(item) for item in raw]
    counts = Counter(item.expected_label for item in parsed)

    assert counts[EvalLabel.NORMAL] == 15
    assert counts[EvalLabel.MATH_ERROR] == 15
    assert counts[EvalLabel.PRICE_DEVIATION] == 10
    assert counts[EvalLabel.MISSING_OR_TYPO] == 10

    for item in parsed:
        if item.expected_label == EvalLabel.NORMAL:
            assert item.expected_total == item.stated_total
        elif item.expected_label == EvalLabel.MATH_ERROR:
            assert item.expected_total != item.stated_total
        elif item.expected_label == EvalLabel.PRICE_DEVIATION:
            assert item.expected_total == item.stated_total
            deviated = any(
                abs(it.quoted_unit_price - it.standard_unit_price) / it.standard_unit_price
                > Decimal("0.10")
                for it in item.items
                if it.quoted_unit_price is not None and it.standard_unit_price is not None
            )
            assert deviated, f"{item.sample_id} did not deviate by >10%"


def test_reconciliation_order_idempotency_constraint() -> None:
    init_db()
    test_key = "test-idem-key-milestone1"
    with SessionLocal() as db:
        existing = db.scalar(
            select(ReconciliationOrder).where(
                ReconciliationOrder.idempotency_key == test_key
            )
        )
        if existing is not None:
            db.delete(existing)
            db.commit()

        order1 = ReconciliationOrder(
            idempotency_key=test_key,
            thread_id="thread-001",
            raw_input="测试下单：8号白钢丝 2盒 单价45 合计90",
            status=OrderStatus.PENDING,
            extracted_data={"items": []},
            validation_errors=[],
            total_amount=Decimal("90.00"),
        )
        db.add(order1)
        db.commit()

        order2 = ReconciliationOrder(
            idempotency_key=test_key,
            raw_input="重复提交",
            status=OrderStatus.PENDING,
        )
        db.add(order2)
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

        # Cleanup test row
        db.delete(order1)
        db.commit()


def test_fastapi_endpoints() -> None:
    seed_database()
    generate_dirty_orders()

    with TestClient(app) as client:
        resp_health = client.get("/health")
        assert resp_health.status_code == 200
        body_health = resp_health.json()
        assert body_health["status"] == "ok"
        assert body_health["sku_count"] == 10

        resp_skus = client.get("/api/skus")
        assert resp_skus.status_code == 200
        skus = resp_skus.json()
        assert len(skus) == 10
        assert any(s["sku_code"] == "HW-304-M8" for s in skus)

        resp_evals = client.get("/api/eval-samples?limit=5")
        assert resp_evals.status_code == 200
        eval_body = resp_evals.json()
        assert eval_body["total"] == 50
        assert eval_body["limit"] == 5
        assert len(eval_body["samples"]) == 5

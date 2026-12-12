from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app
from app.schemas import EvalLabel, ExtractedOrder, ExtractedOrderItem
from scripts.seed_data import generate_dirty_orders, seed_database


def test_eval_run_endpoint_rule_50_samples_and_confusion_matrix() -> None:
    seed_database()
    generate_dirty_orders()

    with TestClient(app) as client:
        resp = client.post("/api/evals/run", json={"mode": "rule", "limit": 50})
        assert resp.status_code == 200
        body = resp.json()
        assert body["mode"] == "rule"
        assert body["total"] == 50
        assert body["correct"] == 50
        assert Decimal(body["accuracy"]) == Decimal("1.0000")
        assert body["total_duration_ms"] >= 0
        assert body["avg_latency_ms"] >= 0
        assert body["misclassified"] == []

        cm = body["confusion_matrix"]
        assert cm["NORMAL"]["NORMAL"] == 15
        assert cm["MATH_ERROR"]["MATH_ERROR"] == 15
        assert cm["PRICE_DEVIATION"]["PRICE_DEVIATION"] == 10
        assert cm["MISSING_OR_TYPO"]["MISSING_OR_TYPO"] == 10


def test_eval_run_endpoint_balanced_sampling_limit_8() -> None:
    seed_database()
    generate_dirty_orders()

    with TestClient(app) as client:
        resp = client.post("/api/evals/run", json={"mode": "rule", "limit": 8})
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == 8
        assert body["correct"] == 8
        for label in (item.value for item in EvalLabel):
            assert body["by_label"][label]["total"] == 2
            assert body["by_label"][label]["correct"] == 2


def test_eval_run_endpoint_api_mode_mocked() -> None:
    seed_database()
    generate_dirty_orders()

    fake_extracted = ExtractedOrder(
        customer_text="华通五金",
        items=[
            ExtractedOrderItem(
                sku_text="8号白钢丝",
                quantity=10,
                unit="盒",
                quoted_unit_price=Decimal("45.00"),
            )
        ],
        stated_total=Decimal("450.00"),
    )

    with (
        patch("app.extractor.extract_with_api", return_value=fake_extracted),
        TestClient(app) as client,
    ):
        resp = client.post("/api/evals/run", json={"mode": "api", "limit": 4})
        assert resp.status_code == 200
        body = resp.json()
        assert body["mode"] == "api"
        assert body["total"] == 4
        assert "confusion_matrix" in body
        assert "by_label" in body

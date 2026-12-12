from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.database import SessionLocal
from app.extractor import (
    ExtractionError,
    extract_order,
    extract_with_api,
    parse_llm_json,
)
from app.main import app
from app.models import Customer, ProductSKU, ReconciliationOrder
from app.schemas import ExtractedOrder, ExtractedOrderItem, ExtractorMode
from scripts.seed_data import seed_database


def _load_ledger() -> tuple[list[ProductSKU], list[Customer]]:
    seed_database()
    with SessionLocal() as db:
        skus = list(db.scalars(select(ProductSKU)).all())
        customers = list(db.scalars(select(Customer)).all())
    return skus, customers


def test_parse_llm_json_uses_decimal_and_handles_code_fence() -> None:
    raw = (
        "这里是抽取结果：\n```json\n"
        '{"customer_text": "华通五金", "items": [{"sku_text": "8号白钢丝", '
        '"quantity": 12, "unit": "盒", "quoted_unit_price": 45.5}], '
        '"stated_total": 546.0}\n```'
    )
    parsed = parse_llm_json(raw)
    assert parsed["customer_text"] == "华通五金"
    assert isinstance(parsed["items"][0]["quoted_unit_price"], Decimal)
    assert isinstance(parsed["stated_total"], Decimal)
    assert not isinstance(parsed["stated_total"], float)


def test_extract_with_api_missing_key_and_mocked_success(monkeypatch: pytest.MonkeyPatch) -> None:
    skus, customers = _load_ledger()
    for env_key in ("LLM_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(env_key, raising=False)

    with pytest.raises(ExtractionError):
        extract_with_api("测试文本", skus=skus, customers=customers)

    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-key")
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.raise_for_status.return_value = None
    mock_resp.json.return_value = {
        "choices": [
            {
                "message": {
                    "content": (
                        '{"customer_text": "鑫盛装饰", "items": [{"sku_text": "M8螺丝", '
                        '"quantity": 4, "unit": "盒", "quoted_unit_price": "45.00"}], '
                        '"stated_total": "180.00"}'
                    )
                }
            }
        ]
    }
    with patch("app.extractor.httpx.post", return_value=mock_resp):
        extracted = extract_order(
            "鑫盛装饰要4盒M8螺丝，45一盒，合计180",
            skus=skus,
            customers=customers,
            mode=ExtractorMode.API,
        )
    assert extracted.customer_text == "鑫盛装饰"
    assert extracted.stated_total == Decimal("180.00")


def test_reconcile_endpoint_with_api_extractor_mode() -> None:
    seed_database()
    idem_key = "test-m5-api-001"
    with SessionLocal() as db:
        leftover = db.scalar(
            select(ReconciliationOrder).where(
                ReconciliationOrder.idempotency_key == idem_key
            )
        )
        if leftover is not None:
            db.delete(leftover)
            db.commit()

    fake_extracted = ExtractedOrder(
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

    with (
        patch("app.extractor.extract_with_api", return_value=fake_extracted),
        TestClient(app) as client,
    ):
        resp = client.post(
            "/api/orders/reconcile",
            json={
                "idempotency_key": idem_key,
                "raw_input": "老张，华通五金这边补12盒8号白钢丝，45一盒，一共500块",
                "extractor_mode": "api",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "INTERRUPTED"
        assert Decimal(body["total_amount"]) == Decimal("540.00")
        assert body["extracted_data"]["extractor_mode"] == "api"

    with SessionLocal() as db:
        row = db.scalar(
            select(ReconciliationOrder).where(
                ReconciliationOrder.idempotency_key == idem_key
            )
        )
        if row is not None:
            db.delete(row)
            db.commit()

from __future__ import annotations

import io
from decimal import Decimal
from unittest.mock import patch

from fastapi.testclient import TestClient
from pypdf import PdfWriter
from sqlalchemy import select

from app.database import SessionLocal
from app.main import app
from app.models import ReconciliationOrder
from scripts.seed_data import seed_database


def _make_blank_pdf_bytes() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def test_parse_document_rejects_invalid_extension_and_empty_file() -> None:
    with TestClient(app) as client:
        resp_ext = client.post(
            "/api/documents/parse",
            files={"file": ("order.txt", b"hello", "text/plain")},
        )
        assert resp_ext.status_code == 400

        resp_empty = client.post(
            "/api/documents/parse",
            files={"file": ("order.pdf", b"", "application/pdf")},
        )
        assert resp_empty.status_code == 400


def test_parse_document_pdf_and_reconcile_file_idempotency() -> None:
    seed_database()
    idem_key = "test-m7-pdf-order-001"

    with SessionLocal() as db:
        leftover = db.scalar(
            select(ReconciliationOrder).where(
                ReconciliationOrder.idempotency_key == idem_key
            )
        )
        if leftover is not None:
            db.delete(leftover)
            db.commit()

    sample_pdf_text = "哈喽，华通五金下单：8号白钢丝 10盒，单价45元/盒。一共500块。"
    pdf_bytes = _make_blank_pdf_bytes()

    try:
        with (
            patch("app.document_parser.parse_pdf_bytes", return_value=sample_pdf_text),
            TestClient(app) as client,
        ):
            # 1. 预览解析接口
            resp_parse = client.post(
                "/api/documents/parse",
                files={"file": ("purchase_order.pdf", pdf_bytes, "application/pdf")},
            )
            assert resp_parse.status_code == 200
            body_parse = resp_parse.json()
            assert body_parse["file_type"] == "pdf"
            assert body_parse["parser_engine"] == "pypdf"
            assert body_parse["extracted_text"] == sample_pdf_text

            # 2. 一键上传并核销（含幂等防重）
            resp1 = client.post(
                "/api/orders/reconcile-file",
                files={"file": ("purchase_order.pdf", pdf_bytes, "application/pdf")},
                data={"idempotency_key": idem_key, "extractor_mode": "rule"},
            )
            assert resp1.status_code == 200
            order1 = resp1.json()
            assert order1["status"] == "INTERRUPTED"
            assert Decimal(order1["total_amount"]) == Decimal("450.00")
            assert order1["extracted_data"]["source_file"] == "purchase_order.pdf"
            assert order1["extracted_data"]["parser_engine"] == "pypdf"

            resp2 = client.post(
                "/api/orders/reconcile-file",
                files={"file": ("purchase_order.pdf", pdf_bytes, "application/pdf")},
                data={"idempotency_key": idem_key, "extractor_mode": "rule"},
            )
            assert resp2.status_code == 200
            assert resp2.json()["id"] == order1["id"]
    finally:
        with SessionLocal() as db:
            row = db.scalar(
                select(ReconciliationOrder).where(
                    ReconciliationOrder.idempotency_key == idem_key
                )
            )
            if row is not None:
                db.delete(row)
                db.commit()


def test_reconcile_file_image_screenshot_mocked() -> None:
    seed_database()
    idem_key = "test-m7-img-order-001"
    with SessionLocal() as db:
        leftover = db.scalar(
            select(ReconciliationOrder).where(
                ReconciliationOrder.idempotency_key == idem_key
            )
        )
        if leftover is not None:
            db.delete(leftover)
            db.commit()

    fake_png = b"\x89PNG\r\n\x1a\nfake-wechat-screenshot"
    transcribed = "哈喽，华通五金下单：8号白钢丝 4盒，单价45元/盒。一共180块。"

    try:
        with (
            patch(
                "app.document_parser.parse_image_with_api",
                return_value=transcribed,
            ),
            TestClient(app) as client,
        ):
            resp = client.post(
                "/api/orders/reconcile-file",
                files={"file": ("wechat_chat.png", fake_png, "image/png")},
                data={"idempotency_key": idem_key, "extractor_mode": "rule"},
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "APPROVED"
            assert Decimal(body["total_amount"]) == Decimal("180.00")
            assert body["extracted_data"]["source_file"] == "wechat_chat.png"
            assert body["extracted_data"]["parser_engine"] == "api_vision"
    finally:
        with SessionLocal() as db:
            row = db.scalar(
                select(ReconciliationOrder).where(
                    ReconciliationOrder.idempotency_key == idem_key
                )
            )
            if row is not None:
                db.delete(row)
                db.commit()

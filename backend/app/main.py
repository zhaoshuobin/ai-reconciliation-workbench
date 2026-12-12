from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Response,
    UploadFile,
)
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import EVALS_FILE_PATH, REPO_ROOT, get_db, init_db
from app.document_parser import DocumentParseError, parse_uploaded_document
from app.export_utils import orders_to_csv_bytes
from app.extractor import ExtractionError
from app.models import AuditLog, Customer, OrderStatus, ProductSKU, ReconciliationOrder
from app.schemas import (
    AddAliasRequest,
    AuditLogSchema,
    CustomerSchema,
    DocumentParseResponse,
    EvalDirtyOrderSample,
    EvalRunRequest,
    EvalRunResponse,
    EvalSamplesResponse,
    ExtractorMode,
    HealthResponse,
    HumanDecisionAction,
    OrderDecisionRequest,
    OrderReconcileRequest,
    OrderVoidRequest,
    ProductSKUSchema,
    ReconciliationOrderSchema,
    WorkbenchStatsResponse,
)
from app.service import (
    OrderNotFoundError,
    OrderStateError,
    list_audit_logs,
    reconcile_file_order,
    reconcile_text_order,
    submit_decision,
    void_order,
)
from scripts.run_eval import evaluate_all


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="AI Reconciliation & HITL Workbench",
    version="0.4.0",
    description="企业级非结构化单据与订单核销审批台（AI Reconciliation & HITL Workbench）",
    lifespan=lifespan,
)

FRONTEND_DIR = REPO_ROOT / "frontend"
if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")


@app.get("/", include_in_schema=False)
def serve_workbench() -> FileResponse:
    index_file = FRONTEND_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="前端页面尚未构建")
    return FileResponse(index_file)


def _amount_to_decimal(value: Any) -> Decimal | None:
    """把工作流返回的定点字符串 / Decimal 统一转成 ``Decimal``，绝不使用 float。"""
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"无法解析金额：{value!r}") from exc


def _workflow_extracted_data(state: dict[str, Any]) -> dict[str, Any]:
    """把工作流 State 整理成可持久化的核销明细。"""
    return {
        "predicted_label": state.get("predicted_label"),
        "recommended_status": state.get("recommended_status"),
        "customer_name": state.get("customer_name"),
        "items": state.get("items", []),
        "computed_total": state.get("computed_total"),
        "stated_total": state.get("stated_total"),
        "validation_errors": state.get("validation_errors", []),
    }


def require_reviewer_role(
    x_user_role: str | None = Header(default=None, alias="X-User-Role"),
) -> str:
    """校验调用方角色：仅财务审批人（REVIEWER）可执行敏感操作；未传时默认放行以保持向后兼容。"""
    role = (x_user_role or "REVIEWER").strip().upper()
    if role != "REVIEWER":
        raise HTTPException(
            status_code=403,
            detail="权限不足：仅财务审批人（REVIEWER）可执行此操作",
        )
    return role


def _commit_order_idempotent(
    db: Session, order: ReconciliationOrder
) -> ReconciliationOrder:
    """幂等提交订单：并发重复提交命中唯一索引时回滚并返回已存在的记录。"""
    db.add(order)
    try:
        db.commit()
        db.refresh(order)
        return order
    except IntegrityError:
        db.rollback()
        existing = db.scalar(
            select(ReconciliationOrder).where(
                ReconciliationOrder.idempotency_key == order.idempotency_key
            )
        )
        if existing is None:
            raise
        return existing


@app.get("/health", response_model=HealthResponse, tags=["System"])
def health_check(db: Session = Depends(get_db)) -> HealthResponse:
    sku_count = db.query(ProductSKU).count()
    return HealthResponse(
        status="ok",
        service="ai-reconciliation-workbench",
        database="sqlite",
        sku_count=sku_count,
    )


@app.get("/api/skus", response_model=list[ProductSKUSchema], tags=["Catalog"])
def list_skus(db: Session = Depends(get_db)) -> list[ProductSKU]:
    return list(db.scalars(select(ProductSKU).order_by(ProductSKU.id)).all())


@app.post(
    "/api/skus/{sku_code}/aliases",
    response_model=ProductSKUSchema,
    tags=["Catalog"],
)
def add_sku_alias(
    sku_code: str,
    payload: AddAliasRequest,
    _role: str = Depends(require_reviewer_role),
    db: Session = Depends(get_db),
) -> ProductSKU:
    """手动为标准商品补充口语别名（幂等去重）。"""
    sku = db.scalar(select(ProductSKU).where(ProductSKU.sku_code == sku_code))
    if sku is None:
        raise HTTPException(status_code=404, detail=f"商品 {sku_code} 不存在")

    alias_text = payload.alias.strip()
    if not alias_text:
        raise HTTPException(status_code=400, detail="别名不能为空")

    existing_aliases = list(sku.aliases or [])
    existing_norm = {a.strip().casefold() for a in existing_aliases}
    existing_norm.add(sku.standard_name.strip().casefold())
    if alias_text.casefold() not in existing_norm:
        sku.aliases = [*existing_aliases, alias_text]
        db.commit()
        db.refresh(sku)
    return sku


@app.get("/api/customers", response_model=list[CustomerSchema], tags=["Catalog"])
def list_customers(db: Session = Depends(get_db)) -> list[Customer]:
    """返回所有客户台账与授信额度。"""
    return list(db.scalars(select(Customer).order_by(Customer.id)).all())


@app.get("/api/stats", response_model=WorkbenchStatsResponse, tags=["System"])
def get_workbench_stats(db: Session = Depends(get_db)) -> WorkbenchStatsResponse:
    """聚合工作台统计与已核销总金额（纯 Decimal 汇总）。"""
    orders = list(db.scalars(select(ReconciliationOrder)).all())
    approved_total = Decimal("0.00")
    interrupted = 0
    approved = 0
    rejected = 0
    for order in orders:
        if order.status == OrderStatus.INTERRUPTED:
            interrupted += 1
        elif order.status == OrderStatus.APPROVED:
            approved += 1
            if order.total_amount is not None:
                approved_total += order.total_amount
        elif order.status == OrderStatus.REJECTED:
            rejected += 1

    return WorkbenchStatsResponse(
        total_orders=len(orders),
        interrupted_orders=interrupted,
        approved_orders=approved,
        rejected_orders=rejected,
        approved_total_amount=approved_total.quantize(Decimal("0.01")),
        sku_count=db.query(ProductSKU).count(),
        customer_count=db.query(Customer).count(),
    )


@app.get("/api/eval-samples", response_model=EvalSamplesResponse, tags=["Evals"])
def get_eval_samples(
    limit: int = Query(default=5, ge=1, le=100, description="返回的评测样本数量"),
) -> EvalSamplesResponse:
    if not EVALS_FILE_PATH.exists():
        raise HTTPException(
            status_code=404,
            detail="evals/dirty_orders.json 未生成，请先运行 backend/scripts/seed_data.py",
        )

    raw_data = json.loads(EVALS_FILE_PATH.read_text(encoding="utf-8"))
    all_samples = [EvalDirtyOrderSample.model_validate(item) for item in raw_data]
    return EvalSamplesResponse(
        total=len(all_samples),
        limit=limit,
        samples=all_samples[:limit],
    )


@app.post(
    "/api/evals/run",
    response_model=EvalRunResponse,
    tags=["Evals"],
)
def run_eval_benchmark(payload: EvalRunRequest) -> EvalRunResponse:
    """按指定抽取引擎与均衡抽样数量，在脏数据评测集上运行自动化 Eval 并返回 4×4 混淆矩阵。"""
    if not EVALS_FILE_PATH.exists():
        raise HTTPException(
            status_code=404,
            detail="evals/dirty_orders.json 未生成，请先运行 backend/scripts/seed_data.py",
        )
    stats = evaluate_all(mode=payload.mode, limit=payload.limit)
    return EvalRunResponse.model_validate(stats)


@app.post(
    "/api/orders/reconcile",
    response_model=ReconciliationOrderSchema,
    tags=["Reconciliation"],
)
def reconcile_order_endpoint(
    payload: OrderReconcileRequest,
    db: Session = Depends(get_db),
) -> ReconciliationOrder:
    """核销一单并入库；通过统一 OrderService 执行「先占坑防重再调 LLM」并记录审计日志。"""
    try:
        return reconcile_text_order(
            db,
            raw_input=payload.raw_input,
            idempotency_key=payload.idempotency_key,
            extractor_mode=payload.extractor_mode,
            thread_id=payload.thread_id,
            extracted_data=payload.extracted_data,
            actor="web_api",
        )
    except ExtractionError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"大模型结构化抽取失败：{exc}",
        ) from exc


@app.post(
    "/api/documents/parse",
    response_model=DocumentParseResponse,
    tags=["Documents"],
)
async def parse_document_endpoint(
    file: UploadFile = File(..., description="PDF 或图片/微信截图单据"),
) -> DocumentParseResponse:
    """上传 PDF 或图片单据，仅提取其中的原始文字供预览确认。"""
    content = await file.read()
    try:
        return parse_uploaded_document(filename=file.filename or "upload.bin", content=content)
    except DocumentParseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post(
    "/api/orders/reconcile-file",
    response_model=ReconciliationOrderSchema,
    tags=["Reconciliation"],
)
async def reconcile_file_endpoint(
    file: UploadFile = File(..., description="PDF 或图片/微信截图单据"),
    idempotency_key: str = Form(..., min_length=1, max_length=128),
    extractor_mode: ExtractorMode = Form(default=ExtractorMode.RULE),
    thread_id: str | None = Form(default=None),
    db: Session = Depends(get_db),
) -> ReconciliationOrder:
    """上传 PDF / 微信截图单据并一键完成占坑防重、解析、核销与入库。"""
    content = await file.read()
    try:
        return reconcile_file_order(
            db,
            filename=file.filename or "upload.bin",
            content=content,
            idempotency_key=idempotency_key,
            extractor_mode=extractor_mode,
            thread_id=thread_id,
            actor="file_upload",
        )
    except DocumentParseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ExtractionError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"大模型结构化抽取失败：{exc}",
        ) from exc


@app.get(
    "/api/orders",
    response_model=list[ReconciliationOrderSchema],
    tags=["Reconciliation"],
)
def list_orders(
    status: str | None = Query(default=None, description="可选状态过滤"),
    q: str | None = Query(default=None, description="关键字搜索（原文/幂等键/客户/thread_id）"),
    db: Session = Depends(get_db),
) -> list[ReconciliationOrder]:
    """按 id 倒序返回已入库的核销订单，支持状态筛选与关键字搜索。"""
    stmt = select(ReconciliationOrder)
    if status and status.strip().upper() != "ALL":
        try:
            stmt = stmt.where(ReconciliationOrder.status == OrderStatus(status.strip().upper()))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"非法状态筛选：{status}") from exc

    orders = list(db.scalars(stmt.order_by(ReconciliationOrder.id.desc())).all())
    keyword = (q or "").strip().casefold()
    if not keyword:
        return orders

    matched: list[ReconciliationOrder] = []
    for order in orders:
        ex = order.extracted_data or {}
        haystack = " ".join(
            [
                str(order.id),
                order.idempotency_key or "",
                order.thread_id or "",
                order.raw_input or "",
                str(ex.get("customer_name") or ""),
                str(ex.get("source_file") or ""),
            ]
        ).casefold()
        if keyword in haystack:
            matched.append(order)
    return matched


@app.get(
    "/api/orders/export",
    tags=["Reconciliation"],
)
def export_orders_csv(
    status: str = Query(
        default="APPROVED",
        description="APPROVED / INTERRUPTED / REJECTED / ALL",
    ),
    _role: str = Depends(require_reviewer_role),
    db: Session = Depends(get_db),
) -> Response:
    """按状态导出核销订单为 CSV（带 UTF-8 BOM，Windows Excel 直接打开不乱码）。"""
    normalized = status.strip().upper()
    stmt = select(ReconciliationOrder)
    if normalized != "ALL":
        try:
            target_status = OrderStatus(normalized)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail="status 仅支持 APPROVED / INTERRUPTED / REJECTED / ALL",
            ) from exc
        stmt = stmt.where(ReconciliationOrder.status == target_status)

    orders = list(db.scalars(stmt.order_by(ReconciliationOrder.id.desc())).all())
    csv_bytes = orders_to_csv_bytes(orders)
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="reconciliation_orders.csv"'
        },
    )


@app.get(
    "/api/orders/{order_id}",
    response_model=ReconciliationOrderSchema,
    tags=["Reconciliation"],
)
def get_order(order_id: int, db: Session = Depends(get_db)) -> ReconciliationOrder:
    """查询单笔核销订单。"""
    order = db.get(ReconciliationOrder, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail=f"订单 {order_id} 不存在")
    return order


@app.delete(
    "/api/orders/{order_id}",
    status_code=204,
    tags=["Reconciliation"],
)
def delete_order(
    order_id: int,
    _role: str = Depends(require_reviewer_role),
    db: Session = Depends(get_db),
) -> Response:
    """删除单笔测试/作废订单（仅财务审批人可执行）。"""
    order = db.get(ReconciliationOrder, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail=f"订单 {order_id} 不存在")
    db.delete(order)
    db.commit()
    return Response(status_code=204)


@app.post(
    "/api/orders/{order_id}/decision",
    response_model=ReconciliationOrderSchema,
    tags=["Reconciliation"],
)
def submit_order_decision(
    order_id: int,
    payload: OrderDecisionRequest,
    _role: str = Depends(require_reviewer_role),
    db: Session = Depends(get_db),
) -> ReconciliationOrder:
    """对挂起订单提交人工裁决，并从 LangGraph 断点恢复核销流程。"""
    try:
        return submit_decision(
            db,
            order_id=order_id,
            action=payload.action,
            reviewer=payload.reviewer,
            comment=payload.comment,
            adjusted_total_amount=payload.adjusted_total_amount,
            learn_aliases=payload.learn_aliases,
        )
    except OrderNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except OrderStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post(
    "/api/orders/{order_id}/void",
    response_model=ReconciliationOrderSchema,
    tags=["Reconciliation"],
)
def void_order_endpoint(
    order_id: int,
    payload: OrderVoidRequest,
    _role: str = Depends(require_reviewer_role),
    db: Session = Depends(get_db),
) -> ReconciliationOrder:
    """财务合规软作废：将订单标记为 VOIDED 并写入只追加审计日志，严禁物理抹除账目。"""
    try:
        return void_order(
            db,
            order_id=order_id,
            actor=payload.actor,
            reason=payload.reason,
        )
    except OrderNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except OrderStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get(
    "/api/orders/{order_id}/audit-logs",
    response_model=list[AuditLogSchema],
    tags=["Audit"],
)
def get_order_audit_logs_endpoint(
    order_id: int,
    db: Session = Depends(get_db),
) -> list[AuditLog]:
    """查询单笔订单的不可篡改审计时间线。"""
    try:
        return list_audit_logs(db, order_id)
    except OrderNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

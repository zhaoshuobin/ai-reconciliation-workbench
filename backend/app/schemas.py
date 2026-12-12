from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.models import OrderStatus


class EvalLabel(str, Enum):
    NORMAL = "NORMAL"
    MATH_ERROR = "MATH_ERROR"
    PRICE_DEVIATION = "PRICE_DEVIATION"
    MISSING_OR_TYPO = "MISSING_OR_TYPO"


class ProductSKUBase(BaseModel):
    sku_code: str = Field(..., min_length=1, max_length=64)
    standard_name: str = Field(..., min_length=1, max_length=200)
    aliases: list[str] = Field(default_factory=list)
    standard_price: Decimal = Field(..., ge=Decimal("0.00"), decimal_places=2)
    unit: str = Field(..., min_length=1, max_length=32)


class ProductSKUCreate(ProductSKUBase):
    pass


class ProductSKUSchema(ProductSKUBase):
    model_config = ConfigDict(from_attributes=True)

    id: int


class CustomerBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    aliases: list[str] = Field(default_factory=list)
    credit_limit: Decimal = Field(..., ge=Decimal("0.00"), decimal_places=2)


class CustomerCreate(CustomerBase):
    pass


class CustomerSchema(CustomerBase):
    model_config = ConfigDict(from_attributes=True)

    id: int


class ReconciliationOrderCreate(BaseModel):
    idempotency_key: str = Field(..., min_length=1, max_length=128)
    thread_id: str | None = Field(default=None, max_length=128)
    raw_input: str = Field(..., min_length=1)
    status: OrderStatus = Field(default=OrderStatus.PENDING)
    extracted_data: dict[str, Any] | None = None
    validation_errors: list[str] = Field(default_factory=list)
    total_amount: Decimal | None = Field(default=None, ge=Decimal("0.00"), decimal_places=2)


class ReconciliationOrderSchema(ReconciliationOrderCreate):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    updated_at: datetime


class EvalOrderItem(BaseModel):
    sku_code: str | None = None
    sku_text: str
    quantity: int | None = None
    unit: str | None = None
    quoted_unit_price: Decimal | None = None
    standard_unit_price: Decimal | None = None


class EvalDirtyOrderSample(BaseModel):
    sample_id: str
    customer_name: str
    customer_alias_used: str
    raw_input: str
    expected_label: EvalLabel
    expected_total: Decimal | None = None
    stated_total: Decimal | None = None
    items: list[EvalOrderItem] = Field(default_factory=list)
    notes: str


class HealthResponse(BaseModel):
    status: str
    service: str
    database: str
    sku_count: int


class EvalSamplesResponse(BaseModel):
    total: int
    limit: int
    samples: list[EvalDirtyOrderSample]


class ExtractedOrderItem(BaseModel):
    """LLM / 规则抽取层输出的单行商品明细（尚未与标准台账匹配）。"""

    sku_text: str
    quantity: int | None = None
    unit: str | None = None
    quoted_unit_price: Decimal | None = None


class ExtractedOrder(BaseModel):
    """从非结构化文本抽取出的订单草稿。"""

    customer_text: str | None = None
    items: list[ExtractedOrderItem] = Field(default_factory=list)
    stated_total: Decimal | None = None


class SKUCandidate(BaseModel):
    """模糊匹配给出的候选标准商品（score 仅为相似度，不参与金额计算）。"""

    sku_code: str
    standard_name: str
    standard_price: Decimal
    unit: str
    score: int = Field(..., ge=0, le=100)


class ValidatedOrderItem(BaseModel):
    """与标准商品台账匹配并完成确定性校验后的单行明细。"""

    sku_text: str
    matched_sku_code: str | None = None
    matched_standard_name: str | None = None
    quantity: int | None = None
    unit: str | None = None
    quoted_unit_price: Decimal | None = None
    standard_unit_price: Decimal | None = None
    line_total: Decimal | None = None
    price_deviation_pct: Decimal | None = None
    errors: list[str] = Field(default_factory=list)
    candidates: list[SKUCandidate] = Field(default_factory=list)


class ReconciliationResult(BaseModel):
    """核销引擎的完整判定结果。"""

    predicted_label: EvalLabel
    recommended_status: OrderStatus
    customer_name: str | None = None
    items: list[ValidatedOrderItem] = Field(default_factory=list)
    computed_total: Decimal | None = None
    stated_total: Decimal | None = None
    validation_errors: list[str] = Field(default_factory=list)


class ExtractorMode(str, Enum):
    """订单抽取层可选的实现模式。"""

    RULE = "rule"
    API = "api"


class OrderReconcileRequest(BaseModel):
    """核销请求：必须携带幂等键，可选地透传已抽取的结构化数据。"""

    idempotency_key: str = Field(..., min_length=1, max_length=128)
    raw_input: str = Field(..., min_length=1)
    thread_id: str | None = None
    extracted_data: ExtractedOrder | None = None
    extractor_mode: ExtractorMode = Field(default=ExtractorMode.RULE)


class HumanDecisionAction(str, Enum):
    """人工复核节点可提交的裁决动作。"""

    APPROVE = "APPROVE"
    REJECT = "REJECT"


class AliasMapping(BaseModel):
    """人工复核时提交的别名学习映射：把口语别名绑定到标准 SKU。"""

    alias: str = Field(..., min_length=1, max_length=100)
    sku_code: str = Field(..., min_length=1, max_length=64)


class OrderDecisionRequest(BaseModel):
    """HITL 断点恢复时提交的人工裁决。"""

    action: HumanDecisionAction
    reviewer: str = Field(default="finance_reviewer", min_length=1, max_length=64)
    comment: str | None = Field(default=None, max_length=500)
    adjusted_total_amount: Decimal | None = Field(
        default=None, ge=Decimal("0.00"), decimal_places=2
    )
    learn_aliases: list[AliasMapping] = Field(default_factory=list)


class DocumentParseResponse(BaseModel):
    """上传单据（PDF / 图片）解析后的纯文本转录结果。"""

    filename: str
    file_type: str  # "pdf" | "image"
    parser_engine: str  # "pypdf" | "codebuddy_vision" | "api_vision"
    extracted_text: str


class EvalLabelBucket(BaseModel):
    """单一标签的评测统计（准确率为 Decimal，保留 4 位小数）。"""

    total: int
    correct: int
    accuracy: Decimal


class EvalMisclassifiedItem(BaseModel):
    """单条误判样本：期望标签与预测标签不一致的明细。"""

    sample_id: str
    expected_label: str
    predicted_label: str
    raw_input: str
    validation_errors: list[str] = Field(default_factory=list)


class EvalRunRequest(BaseModel):
    """评测请求：指定抽取模式与均衡抽样条数。"""

    mode: ExtractorMode = Field(default=ExtractorMode.RULE)
    limit: int = Field(default=50, ge=1, le=50)


class EvalRunResponse(BaseModel):
    """评测响应：总体 / 分类准确率、混淆矩阵与误判明细。"""

    mode: ExtractorMode
    total: int
    correct: int
    accuracy: Decimal
    total_duration_ms: int
    avg_latency_ms: int
    by_label: dict[str, EvalLabelBucket]
    confusion_matrix: dict[str, dict[str, int]]
    misclassified: list[EvalMisclassifiedItem] = Field(default_factory=list)


class AddAliasRequest(BaseModel):
    alias: str = Field(..., min_length=1, max_length=100)


class WorkbenchStatsResponse(BaseModel):
    total_orders: int
    interrupted_orders: int
    approved_orders: int
    rejected_orders: int
    approved_total_amount: Decimal
    sku_count: int
    customer_count: int


class OrderVoidRequest(BaseModel):
    actor: str = Field(default="finance_reviewer", min_length=1, max_length=64)
    reason: str = Field(default="财务手工软作废", min_length=1, max_length=500)


class AuditLogSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    order_id: int
    action: str
    actor: str
    before_status: str | None = None
    after_status: str | None = None
    before_amount: Decimal | None = None
    after_amount: Decimal | None = None
    detail: str | None = None
    created_at: datetime

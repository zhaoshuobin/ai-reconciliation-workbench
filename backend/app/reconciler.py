"""确定性订单抽取与核销引擎（Zero-Float Financial Policy）。

本模块只做两件事：
1. 把微信口语化文本按确定性规则解析成 ``ExtractedOrder`` 草稿；
2. 把草稿与标准商品台账 / 客户台账做匹配与校验，产出 ``ReconciliationResult``。

所有金额、单价、小计、总价与价格偏离度的计算一律使用 ``Decimal``
（``ROUND_HALF_UP`` 保留两位小数），绝不使用 ``float``。
"""

from __future__ import annotations

import re
from decimal import Decimal, ROUND_HALF_UP
from difflib import SequenceMatcher

from app.models import Customer, OrderStatus, ProductSKU
from app.schemas import (
    EvalLabel,
    ExtractedOrder,
    ExtractedOrderItem,
    ReconciliationResult,
    SKUCandidate,
    ValidatedOrderItem,
)

TWO_PLACES = Decimal("0.01")
ZERO_TWO = Decimal("0.00")
HUNDRED = Decimal("100")
DEVIATION_THRESHOLD = Decimal("0.10")

# 模糊候选的相似度下限（仅用于排序提示，绝不参与任何金额计算）
CANDIDATE_MIN_SCORE = 25
CANDIDATE_DEFAULT_TOP_K = 3

# 口语里常见的计量单位（足够覆盖种子数据，且不会误伤 "1000m" / "40x40" 之类）
UNIT_CHARS = "盒箱打件套包袋卷张"

_QTY_RE = re.compile(rf"([0-9]+)\s*([{UNIT_CHARS}])")
_UNIT_ONLY_RE = re.compile(rf"(?:/|一)\s*([{UNIT_CHARS}])")

_PRICE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"单价(?:还是)?\s*([0-9]+(?:\.[0-9]+)?)"),
    re.compile(r"按\s*([0-9]+(?:\.[0-9]+)?)"),
    re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*元\s*/"),
    re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*一\s*[" + UNIT_CHARS + r"]"),
)

_STATED_TOTAL_RE = re.compile(
    r"(?:一共|合计|总价算下来是|总共|总计)\s*([0-9]+(?:\.[0-9]+)?)"
)

_CLOSING_KEYWORDS = ("一共", "合计", "总价算下来是", "总共", "总计")

_TOKEN_SPLIT_RE = re.compile(r"[，,；;。\n]")

_TRIM_CHARS = " \t\r\n，,；;。．.:：、！？!?()（）"

_PREFIX_FILLERS = ("给我发", "要一批", "麻烦", "要", "帮", "再", "还")
_SUFFIX_FILLERS = ("来",)


def _q2(value: Decimal) -> Decimal:
    """统一保留两位小数，四舍五入。"""
    return value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _normalize(value: str) -> str:
    return value.strip().casefold()


# --------------------------------------------------------------------------- #
# 抽取层
# --------------------------------------------------------------------------- #
def _match_customer_text(raw_input: str, customers: list[Customer]) -> str | None:
    """在原文中寻找出现的客户全称 / 简称，命中长度最长者优先。"""
    best: str | None = None
    for customer in customers:
        candidates = [customer.name, *(customer.aliases or [])]
        for candidate in candidates:
            if candidate and candidate in raw_input:
                if best is None or len(candidate) > len(best):
                    best = candidate
    return best


def _extract_stated_total(raw_input: str) -> Decimal | None:
    match = _STATED_TOTAL_RE.search(raw_input)
    if match is None:
        return None
    return _q2(Decimal(match.group(1)))


def _extract_price(token: str) -> Decimal | None:
    for pattern in _PRICE_PATTERNS:
        match = pattern.search(token)
        if match is not None:
            return _q2(Decimal(match.group(1)))
    return None


def _extract_unit(token: str, qty_match: re.Match[str] | None) -> str | None:
    if qty_match is not None:
        return qty_match.group(2)
    unit_match = _UNIT_ONLY_RE.search(token)
    if unit_match is not None:
        return unit_match.group(1)
    return None


def _residual_sku_text(token: str) -> str:
    """去掉数量、单价与口语连接词后剩下的商品文本。"""
    text = _QTY_RE.sub("", token)
    for pattern in _PRICE_PATTERNS:
        text = pattern.sub("", text)
    text = text.strip(_TRIM_CHARS)

    for _ in range(3):
        trimmed = text
        for filler in _PREFIX_FILLERS:
            if trimmed.startswith(filler):
                trimmed = trimmed[len(filler):].strip(_TRIM_CHARS)
                break
        for filler in _SUFFIX_FILLERS:
            if trimmed.endswith(filler):
                trimmed = trimmed[: -len(filler)].strip(_TRIM_CHARS)
                break
        if trimmed == text:
            break
        text = trimmed
    return text


def _split_body(raw_input: str) -> str:
    """裁掉开头的问候语和结尾的报总价段落，只留商品明细部分。"""
    body = raw_input.split("：", 1)[1] if "：" in raw_input else raw_input
    cut = len(body)
    for keyword in _CLOSING_KEYWORDS:
        index = body.find(keyword)
        if index != -1:
            cut = min(cut, index)
    return body[:cut]


def _parse_items(body: str) -> list[ExtractedOrderItem]:
    items: list[ExtractedOrderItem] = []

    for raw_token in _TOKEN_SPLIT_RE.split(body):
        token = raw_token.strip(_TRIM_CHARS)
        if not token:
            continue

        qty_match = _QTY_RE.search(token)
        quantity = int(qty_match.group(1)) if qty_match is not None else None
        unit = _extract_unit(token, qty_match)
        price = _extract_price(token)

        # 纯单价片段（如 "单价45元/盒" / "45一盒"）：挂到上一行明细
        if price is not None and quantity is None:
            if items and items[-1].quoted_unit_price is None:
                items[-1].quoted_unit_price = price
                if items[-1].unit is None and unit is not None:
                    items[-1].unit = unit
            continue

        # 既没有数量也没有单价的寒暄/补充说明，直接跳过
        if quantity is None and price is None:
            continue

        items.append(
            ExtractedOrderItem(
                sku_text=_residual_sku_text(token),
                quantity=quantity,
                unit=unit,
                quoted_unit_price=price,
            )
        )
    return items


def extract_order_from_text(raw_input: str, customers: list[Customer]) -> ExtractedOrder:
    """按确定性规则从口语文本中抽取订单草稿；缺失字段保留 ``None``。"""
    return ExtractedOrder(
        customer_text=_match_customer_text(raw_input, customers),
        items=_parse_items(_split_body(raw_input)),
        stated_total=_extract_stated_total(raw_input),
    )


# --------------------------------------------------------------------------- #
# 核销层
# --------------------------------------------------------------------------- #
def _build_sku_index(skus: list[ProductSKU]) -> dict[str, ProductSKU]:
    index: dict[str, ProductSKU] = {}
    for sku in skus:
        index[_normalize(sku.sku_code)] = sku
        index[_normalize(sku.standard_name)] = sku
        for alias in sku.aliases or []:
            index.setdefault(_normalize(alias), sku)
    return index


def _resolve_customer(customers: list[Customer], customer_text: str | None) -> Customer | None:
    if not customer_text:
        return None
    key = _normalize(customer_text)
    for customer in customers:
        if _normalize(customer.name) == key:
            return customer
        if any(_normalize(alias) == key for alias in (customer.aliases or [])):
            return customer
    return None


def recommend_sku_candidates(
    sku_text: str,
    skus: list[ProductSKU],
    top_k: int = CANDIDATE_DEFAULT_TOP_K,
) -> list[SKUCandidate]:
    """用 ``difflib`` 相似度为未匹配商品文本推荐候选标准商品。

    对每个 SKU 取其标准名与全部别名中的最高相似度，换算成 0-100 的整数
    ``score``；过滤低于 ``CANDIDATE_MIN_SCORE`` 的候选，按 ``score`` 降序
    取前 ``top_k`` 个。``score`` 只是匹配提示，不参与任何金额计算。
    """
    query = _normalize(sku_text or "")
    if not query or top_k <= 0:
        return []

    candidates: list[SKUCandidate] = []
    for sku in skus:
        best_ratio = 0.0
        for name in (sku.standard_name, *(sku.aliases or [])):
            if not name:
                continue
            ratio = SequenceMatcher(None, query, _normalize(name)).ratio()
            if ratio > best_ratio:
                best_ratio = ratio

        score = int(round(best_ratio * 100))
        if score < CANDIDATE_MIN_SCORE:
            continue

        candidates.append(
            SKUCandidate(
                sku_code=sku.sku_code,
                standard_name=sku.standard_name,
                standard_price=sku.standard_price,
                unit=sku.unit,
                score=score,
            )
        )

    # sort 是稳定排序：同分时保留台账原始顺序，保证结果可复现
    candidates.sort(key=lambda candidate: candidate.score, reverse=True)
    return candidates[:top_k]


def reconcile_order(
    raw_input: str,
    skus: list[ProductSKU],
    customers: list[Customer],
    extracted: ExtractedOrder | None = None,
) -> ReconciliationResult:
    """用 Decimal 完成确定性核销，返回带优先级判定的结果。"""
    if extracted is None:
        extracted = extract_order_from_text(raw_input, customers)

    sku_index = _build_sku_index(skus)
    customer = _resolve_customer(customers, extracted.customer_text)

    has_missing = False
    has_deviation = False
    has_math_error = False
    validation_errors: list[str] = []

    if not extracted.items:
        validation_errors.append("[MISSING_OR_TYPO] 未识别到任何商品明细，无法核销")
        has_missing = True

    validated_items: list[ValidatedOrderItem] = []
    valid_line_count = 0

    for item in extracted.items:
        sku = sku_index.get(_normalize(item.sku_text or ""))
        errors: list[str] = []

        matched_code: str | None = None
        matched_name: str | None = None
        standard_price: Decimal | None = None
        line_total: Decimal | None = None
        deviation_pct: Decimal | None = None
        candidates: list[SKUCandidate] = []

        if sku is None:
            errors.append(
                f"[MISSING_OR_TYPO] 未能匹配标准商品：{item.sku_text or '(空文本)'}"
            )
            has_missing = True
            if item.sku_text:
                candidates = recommend_sku_candidates(item.sku_text, skus)
        else:
            matched_code = sku.sku_code
            matched_name = sku.standard_name
            standard_price = sku.standard_price

            if item.quantity is None:
                errors.append("[MISSING_OR_TYPO] 缺少采购数量 quantity")
                has_missing = True
            if item.quoted_unit_price is None:
                errors.append("[MISSING_OR_TYPO] 缺少单价 quoted_unit_price")
                has_missing = True

            if item.quantity is not None and item.quoted_unit_price is not None:
                line_total = _q2(Decimal(item.quantity) * item.quoted_unit_price)
                valid_line_count += 1

            if item.quoted_unit_price is not None and standard_price > ZERO_TWO:
                delta = abs(item.quoted_unit_price - standard_price)
                deviation_pct = _q2(delta / standard_price * HUNDRED)
                if delta > standard_price * DEVIATION_THRESHOLD:
                    errors.append(
                        "[PRICE_DEVIATION] 单价 "
                        f"{item.quoted_unit_price} 偏离标准价 {standard_price}，"
                        f"偏离度 {deviation_pct}%"
                    )
                    has_deviation = True

        validated_items.append(
            ValidatedOrderItem(
                sku_text=item.sku_text,
                matched_sku_code=matched_code,
                matched_standard_name=matched_name,
                quantity=item.quantity,
                unit=item.unit,
                quoted_unit_price=item.quoted_unit_price,
                standard_unit_price=standard_price,
                line_total=line_total,
                price_deviation_pct=deviation_pct,
                errors=errors,
                candidates=candidates,
            )
        )
        for error in errors:
            if error not in validation_errors:
                validation_errors.append(error)

    computed_total: Decimal | None = None
    if valid_line_count > 0:
        computed_total = _q2(
            sum(
                (line.line_total for line in validated_items if line.line_total is not None),
                ZERO_TWO,
            )
        )

    if (
        extracted.stated_total is not None
        and computed_total is not None
        and computed_total != extracted.stated_total
    ):
        validation_errors.append(
            "[MATH_ERROR] 明细合计 "
            f"{computed_total} 与客户自报总价 {extracted.stated_total} 不一致"
        )
        has_math_error = True

    if (
        customer is not None
        and computed_total is not None
        and computed_total > customer.credit_limit
    ):
        validation_errors.append(
            "[CREDIT_LIMIT] 订单总额 "
            f"{computed_total} 超过客户 {customer.name} 的授信额度 {customer.credit_limit}"
        )

    if has_missing:
        predicted_label = EvalLabel.MISSING_OR_TYPO
    elif has_deviation:
        predicted_label = EvalLabel.PRICE_DEVIATION
    elif has_math_error:
        predicted_label = EvalLabel.MATH_ERROR
    else:
        predicted_label = EvalLabel.NORMAL

    recommended_status = (
        OrderStatus.APPROVED if predicted_label is EvalLabel.NORMAL else OrderStatus.INTERRUPTED
    )

    return ReconciliationResult(
        predicted_label=predicted_label,
        recommended_status=recommended_status,
        customer_name=customer.name if customer is not None else None,
        items=validated_items,
        computed_total=computed_total,
        stated_total=extracted.stated_total,
        validation_errors=validation_errors,
    )

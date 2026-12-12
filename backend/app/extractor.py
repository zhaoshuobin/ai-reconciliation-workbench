"""非结构化订单抽取器（Zero-Float Financial Policy）。

支持两种通用、可移植的抽取模式：
1. ``rule``：零延迟、离线的确定性规则解析（开箱即用，默认）。
2. ``api``：标准 OpenAI / DeepSeek 兼容 Chat Completions API（Structured Output JSON）。

严格遵守 AGENTS.md 红线：
- LLM 只负责信息抽取，绝不允许 LLM 算账或篡改客户自报总价；
- 严禁 LLM 自动纠正商品名错别字（留给下游确定性核销层精准拦截）；
- JSON 反序列化全程使用 ``parse_float=Decimal``，杜绝任何 ``float``。
"""

from __future__ import annotations

import json
import os
import re
from decimal import Decimal
from typing import Any

import httpx
from dotenv import load_dotenv

from app.models import Customer, ProductSKU
from app.reconciler import extract_order_from_text
from app.schemas import ExtractedOrder, ExtractorMode

load_dotenv()

DEFAULT_API_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_API_MODEL = "deepseek-chat"

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


class ExtractionError(RuntimeError):
    """外部大模型抽取失败时抛出的统一异常。"""


def parse_llm_json(text: str) -> dict[str, Any]:
    """从纯 JSON 或 Markdown 代码块中解析首个 JSON 对象，全程使用 Decimal。"""
    cleaned = (text or "").strip()
    if not cleaned:
        raise ExtractionError("模型返回为空，无法解析结构化订单")

    candidate = cleaned
    fence_match = _CODE_FENCE_RE.search(cleaned)
    if fence_match is not None:
        candidate = fence_match.group(1).strip()
    else:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            candidate = cleaned[start : end + 1]

    try:
        parsed = json.loads(candidate, parse_float=Decimal)
    except json.JSONDecodeError as exc:
        raise ExtractionError(f"模型返回的不是合法 JSON：{exc}") from exc

    if not isinstance(parsed, dict):
        raise ExtractionError("模型返回的 JSON 根节点必须是对象（dict）")
    return parsed


def build_extraction_prompt(
    raw_input: str,
    skus: list[ProductSKU],
    customers: list[Customer],
) -> str:
    """构造严格遵循 Schema-First 与零算账红线的抽取提示词。"""
    sku_hints = [
        f"- {s.standard_name}（编码:{s.sku_code}，单位:{s.unit}，常见叫法:{'、'.join(s.aliases or [])}）"
        for s in skus
    ]
    customer_hints = [
        f"- {c.name}（简称:{'、'.join(c.aliases or [])}）"
        for c in customers
    ]

    return (
        "你是企业单据信息抽取助手。请从下面的非结构化下单文本中提取订单字段，"
        "并**仅输出一个严格合法的 JSON 对象**（不要输出多余解释）：\n"
        '{\n'
        '  "customer_text": "原文中出现的客户名称或简称，没有则 null",\n'
        '  "items": [\n'
        '    {\n'
        '      "sku_text": "原文中出现的商品名称/简称（必须原样保留，严禁自动纠正错别字！）",\n'
        '      "quantity": 10,\n'
        '      "unit": "盒/箱/打等计量单位，没有则 null",\n'
        '      "quoted_unit_price": "45.00"\n'
        '    }\n'
        '  ],\n'
        '  "stated_total": "原文中客户自己写的总价字符串，没有写则 null"\n'
        '}\n\n'
        "严格规则（红线）：\n"
        "1. 严禁自行计算或修正总价！stated_total 只能照抄原文中客户自报的总价，没写就填 null。\n"
        "2. 严禁自动纠正商品名的错别字！sku_text 必须原样保留原文用词，方便下游核销层拦截错别字。\n"
        "3. 原文缺失数量或单价时，对应字段必须填 null，严禁猜测或套用参考价。\n"
        "4. 所有金额/单价字段使用字符串或 null 表示。\n\n"
        "参考客户台账（仅用于识别称呼与客户名区分）：\n"
        + "\n".join(customer_hints)
        + "\n\n参考商品台账（仅用于理解语义，不要替换原文错别字）：\n"
        + "\n".join(sku_hints)
        + f"\n\n待抽取原始文本：\n{raw_input}"
    )


def _resolve_api_key() -> str:
    for env_name in ("LLM_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY"):
        value = os.getenv(env_name, "").strip()
        if value:
            return value
    raise ExtractionError(
        "未配置大模型 API Key：请在环境变量或 .env 中设置 LLM_API_KEY / DEEPSEEK_API_KEY / OPENAI_API_KEY"
    )


def extract_with_api(
    raw_input: str,
    skus: list[ProductSKU],
    customers: list[Customer],
    timeout: int = 30,
) -> ExtractedOrder:
    """调用 OpenAI / DeepSeek 兼容 HTTP API 执行结构化订单抽取。"""
    api_key = _resolve_api_key()
    base_url = os.getenv("LLM_BASE_URL", DEFAULT_API_BASE_URL).strip().rstrip("/")
    model = os.getenv("LLM_MODEL", DEFAULT_API_MODEL).strip() or DEFAULT_API_MODEL
    prompt = build_extraction_prompt(raw_input=raw_input, skus=skus, customers=customers)

    try:
        resp = httpx.post(
            f"{base_url}/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": model,
                "temperature": 0,
                "response_format": {"type": "json_object"},
                "messages": [
                    {
                        "role": "system",
                        "content": "You are a strict JSON information extraction engine. Never do math.",
                    },
                    {"role": "user", "content": prompt},
                ],
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        body = resp.json()
        content = body["choices"][0]["message"]["content"]
    except httpx.HTTPError as exc:
        raise ExtractionError(f"调用大模型 API 失败：{exc}") from exc
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise ExtractionError(f"大模型 API 响应结构异常：{exc}") from exc

    parsed = parse_llm_json(content)
    try:
        return ExtractedOrder.model_validate(parsed)
    except Exception as exc:
        raise ExtractionError(f"抽取结果未通过 ExtractedOrder 校验：{exc}") from exc


def extract_order(
    raw_input: str,
    skus: list[ProductSKU],
    customers: list[Customer],
    mode: ExtractorMode = ExtractorMode.RULE,
) -> ExtractedOrder:
    """按指定引擎分发订单抽取。"""
    if mode is ExtractorMode.RULE:
        return extract_order_from_text(raw_input=raw_input, customers=customers)
    if mode is ExtractorMode.API:
        return extract_with_api(raw_input=raw_input, skus=skus, customers=customers)
    raise ExtractionError(f"不支持的抽取模式：{mode!r}")

"""核销订单 CSV 导出工具（Zero-Float Financial Policy）。

所有金额字段直接以字符串形式输出，绝不经过 ``float`` 转换，
并附带 UTF-8 BOM 以保证 Windows Excel 打开中文不乱码。
"""

from __future__ import annotations

import csv
import io
from decimal import Decimal
from typing import Any

from app.models import ReconciliationOrder

CSV_HEADER: list[str] = [
    "订单ID",
    "幂等键",
    "状态",
    "客户名",
    "预测标签",
    "引擎计算总价",
    "客户自报总价",
    "最终核销总金额",
    "审批人",
    "审批动作",
    "审批备注",
    "来源文件",
    "创建时间",
    "更新时间",
]

BOM = "\ufeff"


def _text(value: Any) -> str:
    """把任意标量安全转成字符串；``None`` 输出空串。"""
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


def _money(value: Any) -> str:
    """金额列转字符串；严禁 float 参与，出现则直接报错。"""
    if isinstance(value, float):
        raise TypeError("金额禁止使用 float，请传入 Decimal、整数或定点字符串")
    return _text(value)


def _nested(data: dict[str, Any] | None, *keys: str) -> Any:
    """按路径读取嵌套字典，缺失时返回 ``None``。"""
    current: Any = data
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def orders_to_csv_bytes(orders: list[ReconciliationOrder]) -> bytes:
    """把核销订单列表序列化为带 BOM 的 UTF-8 CSV 字节流。"""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(CSV_HEADER)

    for order in orders:
        extracted = order.extracted_data or {}
        writer.writerow(
            [
                _text(order.id),
                _text(order.idempotency_key),
                _text(getattr(order.status, "value", order.status)),
                _text(extracted.get("customer_name")),
                _text(extracted.get("predicted_label")),
                _money(extracted.get("computed_total")),
                _money(extracted.get("stated_total")),
                _money(order.total_amount),
                _text(_nested(extracted, "human_decision", "reviewer")),
                _text(_nested(extracted, "human_decision", "action")),
                _text(_nested(extracted, "human_decision", "comment")),
                _text(extracted.get("source_file")),
                _text(order.created_at.isoformat() if order.created_at else None),
                _text(order.updated_at.isoformat() if order.updated_at else None),
            ]
        )

    return (BOM + buffer.getvalue()).encode("utf-8")

"""合成脏数据评测脚本（Zero-Float Financial Policy）。

读取 SQLite 台账（ProductSKU / Customer）与 ``evals/dirty_orders.json`` 的 50 条样本，
逐条调用确定性的 ``reconcile_order``，统计总体与分类准确率，并打印全部误判样本。

可独立运行：

    python backend/scripts/run_eval.py

也可被测试导入：

    from scripts.run_eval import evaluate_all
"""

from __future__ import annotations

import json
import sys
import time
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from sqlalchemy import select

# Ensure `backend/` is on sys.path regardless of working directory
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database import EVALS_FILE_PATH, SessionLocal, init_db
from app.extractor import ExtractionError, extract_order
from app.models import Customer, ProductSKU
from app.reconciler import reconcile_order
from app.schemas import EvalDirtyOrderSample, EvalLabel, ExtractorMode

FOUR_PLACES = Decimal("0.0001")


def _ratio(correct: int, total: int) -> Decimal:
    """准确率（0~1），保留 4 位小数；分母为 0 时返回 0。"""
    if total <= 0:
        return Decimal("0.0000")
    return (Decimal(correct) / Decimal(total)).quantize(FOUR_PLACES, rounding=ROUND_HALF_UP)


def load_ledger() -> tuple[list[ProductSKU], list[Customer]]:
    """从 SQLite 台账读取全部标准商品与客户。"""
    init_db()
    with SessionLocal() as db:
        skus = list(db.scalars(select(ProductSKU).order_by(ProductSKU.id)).all())
        customers = list(db.scalars(select(Customer).order_by(Customer.id)).all())
    return skus, customers


def load_samples(path: Path = EVALS_FILE_PATH) -> list[EvalDirtyOrderSample]:
    """读取并校验评测数据集。"""
    if not path.exists():
        raise FileNotFoundError(
            f"{path} 未生成，请先运行 backend/scripts/seed_data.py"
        )
    raw_data = json.loads(path.read_text(encoding="utf-8"))
    return [EvalDirtyOrderSample.model_validate(item) for item in raw_data]


def select_balanced_samples(
    samples: list[EvalDirtyOrderSample],
    limit: int,
) -> list[EvalDirtyOrderSample]:
    """按 ``EvalLabel`` 的 4 类轮询抽样，保证小批量评测覆盖均衡。

    - ``limit >= len(samples)`` 时直接返回全部样本；
    - 否则在 4 类标签间 round-robin 依次取 1 条（如 ``limit=8`` 时 4 类各 2 条），
      某一类取尽后跳过，继续由剩余类别补齐，直到凑满 ``limit`` 条。
    抽样结果保持每个类别内部的原始顺序。
    """
    if limit >= len(samples):
        return list(samples)

    buckets: dict[str, list[EvalDirtyOrderSample]] = {label.value: [] for label in EvalLabel}
    for sample in samples:
        buckets[sample.expected_label.value].append(sample)

    ordered_labels = [label.value for label in EvalLabel]
    cursors = {label: 0 for label in ordered_labels}

    picked: list[EvalDirtyOrderSample] = []
    while len(picked) < limit:
        progressed = False
        for label in ordered_labels:
            if len(picked) >= limit:
                break
            bucket = buckets[label]
            cursor = cursors[label]
            if cursor < len(bucket):
                picked.append(bucket[cursor])
                cursors[label] = cursor + 1
                progressed = True
        if not progressed:
            break

    return picked


def _resolve_mode(mode: ExtractorMode | str) -> ExtractorMode:
    """把字符串 / 枚举统一解析为 ``ExtractorMode``。"""
    if isinstance(mode, ExtractorMode):
        return mode
    return ExtractorMode(str(mode).strip().lower())


def evaluate_all(
    path: Path = EVALS_FILE_PATH,
    mode: ExtractorMode | str = ExtractorMode.RULE,
    limit: int = 50,
) -> dict:
    """在脏数据样本上评测「抽取 + 核销」链路，返回统计结果字典。

    默认 ``mode=RULE``、``limit=50``（即全量 50 条），保持向后兼容；
    返回值在原有 total / correct / accuracy / by_label / misclassified 之外，
    新增 mode、total_duration_ms、avg_latency_ms 与 4×4 confusion_matrix。
    """
    resolved_mode = _resolve_mode(mode)
    skus, customers = load_ledger()
    samples = select_balanced_samples(load_samples(path), limit)

    label_values = [label.value for label in EvalLabel]
    label_totals: dict[str, int] = {label: 0 for label in label_values}
    label_corrects: dict[str, int] = {label: 0 for label in label_values}
    confusion_matrix: dict[str, dict[str, int]] = {
        expected: {predicted: 0 for predicted in label_values} for expected in label_values
    }
    misclassified: list[dict] = []

    correct = 0
    total_duration_ns = 0
    for sample in samples:
        started_ns = time.perf_counter_ns()
        predicted: str
        validation_errors: list[str]
        try:
            extracted = extract_order(
                sample.raw_input,
                skus,
                customers,
                mode=resolved_mode,
            )
            result = reconcile_order(
                sample.raw_input,
                skus,
                customers,
                extracted=extracted,
            )
            predicted = result.predicted_label.value
            validation_errors = list(result.validation_errors)
        except ExtractionError as exc:
            # 单条抽取失败记为误判，不中断整批评测
            predicted = "EXTRACTION_ERROR"
            validation_errors = [str(exc)]
        finally:
            total_duration_ns += time.perf_counter_ns() - started_ns

        expected = sample.expected_label.value
        label_totals[expected] += 1
        if predicted in confusion_matrix[expected]:
            confusion_matrix[expected][predicted] += 1

        if predicted == expected:
            correct += 1
            label_corrects[expected] += 1
        else:
            misclassified.append(
                {
                    "sample_id": sample.sample_id,
                    "expected_label": expected,
                    "predicted_label": predicted,
                    "raw_input": sample.raw_input,
                    "validation_errors": validation_errors,
                }
            )

    total = len(samples)
    total_duration_ms = total_duration_ns // 1_000_000
    avg_latency_ms = total_duration_ms // total if total > 0 else 0
    by_label = {
        label: {
            "total": label_totals[label],
            "correct": label_corrects[label],
            "accuracy": _ratio(label_corrects[label], label_totals[label]),
        }
        for label in label_values
    }

    return {
        "mode": resolved_mode.value,
        "total": total,
        "correct": correct,
        "accuracy": _ratio(correct, total),
        "total_duration_ms": total_duration_ms,
        "avg_latency_ms": avg_latency_ms,
        "by_label": by_label,
        "confusion_matrix": confusion_matrix,
        "misclassified": misclassified,
    }


def main() -> None:
    stats = evaluate_all()

    print(
        f"[EVAL] mode={stats['mode']} samples={stats['total']} correct={stats['correct']} "
        f"duration={stats['total_duration_ms']}ms avg={stats['avg_latency_ms']}ms"
    )
    print(f"[EVAL] overall accuracy = {stats['accuracy']}")
    for label, bucket in stats["by_label"].items():
        print(
            f"  - {label:<16} {bucket['correct']}/{bucket['total']} "
            f"({bucket['accuracy']})"
        )

    if not stats["misclassified"]:
        print("[EVAL] no misclassified samples.")
        return

    print(f"[EVAL] {len(stats['misclassified'])} misclassified sample(s):")
    for item in stats["misclassified"]:
        print(
            f"  - {item['sample_id']}: expected={item['expected_label']} "
            f"predicted={item['predicted_label']} errors={item['validation_errors']}"
        )


if __name__ == "__main__":
    main()

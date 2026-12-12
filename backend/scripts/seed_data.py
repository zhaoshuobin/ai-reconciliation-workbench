from __future__ import annotations

import json
import random
import sys
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from faker import Faker
from sqlalchemy import select

# Ensure `backend/` is on sys.path regardless of working directory
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database import EVALS_FILE_PATH, SessionLocal, init_db
from app.models import Customer, ProductSKU
from app.schemas import EvalDirtyOrderSample, EvalLabel, EvalOrderItem

TWO_PLACES = Decimal("0.01")

SEED_SKUS: list[dict] = [
    {
        "sku_code": "HW-304-M8",
        "standard_name": "304不锈钢螺丝M8",
        "aliases": ["8号白钢丝", "M8螺丝", "304八号螺丝", "M8白钢螺栓"],
        "standard_price": Decimal("45.00"),
        "unit": "盒",
    },
    {
        "sku_code": "HW-304-M10",
        "standard_name": "304不锈钢膨胀螺栓M10",
        "aliases": ["10号膨胀丝", "M10拉爆", "白钢拉爆10个的", "M10膨胀螺丝"],
        "standard_price": Decimal("68.00"),
        "unit": "盒",
    },
    {
        "sku_code": "HW-ZN-NUTM8",
        "standard_name": "镀锌六角螺母M8",
        "aliases": ["8号镀锌帽", "M8螺帽", "六角帽M8"],
        "standard_price": Decimal("18.50"),
        "unit": "盒",
    },
    {
        "sku_code": "HW-DRILL-6MM",
        "standard_name": "高速钢麻花钻头6mm",
        "aliases": ["6厘钻头", "6mm麻花钻", "6号铁钻头"],
        "standard_price": Decimal("32.00"),
        "unit": "盒",
    },
    {
        "sku_code": "HW-CUT-105",
        "standard_name": "树脂砂轮切割片105mm",
        "aliases": ["105切割片", "小砂轮片", "角磨机切片105"],
        "standard_price": Decimal("55.00"),
        "unit": "盒",
    },
    {
        "sku_code": "HW-SEAL-995",
        "standard_name": "中性硅酮结构密封胶995",
        "aliases": ["995结构胶", "黑色玻璃胶", "幕墙胶995"],
        "standard_price": Decimal("288.00"),
        "unit": "箱",
    },
    {
        "sku_code": "HW-FOAM-750",
        "standard_name": "聚氨酯发泡填缝剂750ml",
        "aliases": ["大瓶发泡胶", "门窗发泡剂", "750发泡胶"],
        "standard_price": Decimal("192.00"),
        "unit": "箱",
    },
    {
        "sku_code": "HW-TAPE-5M",
        "standard_name": "加厚耐磨钢卷尺5米",
        "aliases": ["5米卷尺", "五米盒尺", "拉尺5m"],
        "standard_price": Decimal("120.00"),
        "unit": "打",
    },
    {
        "sku_code": "HW-BRKT-L40",
        "standard_name": "加厚镀锌直角角码40x40",
        "aliases": ["40角码", "镀锌L铁", "直角铁片40"],
        "standard_price": Decimal("75.00"),
        "unit": "箱",
    },
    {
        "sku_code": "HW-GLOVE-PU",
        "standard_name": "防滑丁腈劳保手套",
        "aliases": ["丁腈手套", "干活手套", "劳保防滑手套"],
        "standard_price": Decimal("144.00"),
        "unit": "箱",
    },
]

SEED_CUSTOMERS: list[dict] = [
    {
        "name": "华通机电五金有限公司",
        "aliases": ["华通五金", "华通机电", "老张华通"],
        "credit_limit": Decimal("50000.00"),
    },
    {
        "name": "鑫盛建筑装饰工程部",
        "aliases": ["鑫盛装饰", "鑫盛工程", "李工鑫盛"],
        "credit_limit": Decimal("80000.00"),
    },
    {
        "name": "宏达钢结构安装有限公司",
        "aliases": ["宏达钢构", "宏达安装", "王总宏达"],
        "credit_limit": Decimal("120000.00"),
    },
    {
        "name": "恒力水电暖通商行",
        "aliases": ["恒力水电", "恒力商行", "陈老板恒力"],
        "credit_limit": Decimal("35000.00"),
    },
    {
        "name": "顺发市政工程材料部",
        "aliases": ["顺发市政", "顺发材料", "赵姐顺发"],
        "credit_limit": Decimal("100000.00"),
    },
]

TYPO_VARIANTS: dict[str, list[str]] = {
    "HW-304-M8": ["304不绣刚螺丝M8", "8号白刚丝", "M8罗丝"],
    "HW-304-M10": ["10号膨账丝", "M10拉暴", "十号膨涨螺栓"],
    "HW-ZN-NUTM8": ["8号度锌帽", "M8罗母", "六角罗帽8号"],
    "HW-DRILL-6MM": ["6厘转头", "6mm麻花转", "6号钻投"],
    "HW-CUT-105": ["105切哥片", "105沙轮片", "角磨切偏105"],
    "HW-SEAL-995": ["995结够胶", "中性硅铜胶995", "995玻离胶"],
    "HW-FOAM-750": ["750发炮胶", "聚氨脂发泡剂", "发泡添缝剂"],
    "HW-TAPE-5M": ["5米卷池", "5m钢卷池", "五米盒池"],
    "HW-BRKT-L40": ["40度锌角码", "直角脚码40", "40L型角马"],
    "HW-GLOVE-PU": ["丁晴劳保手套", "防滑老保手套", "丁精手套"],
}


def q2(value: Decimal) -> Decimal:
    return value.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def fmt_price(value: Decimal) -> str:
    """Format Decimal cleanly for colloquial WeChat text (e.g., 45 or 18.5)."""
    normalized = q2(value)
    if normalized == normalized.to_integral_value():
        return str(int(normalized))
    return format(normalized.normalize(), "f")


def seed_database() -> tuple[int, int]:
    """Idempotently seed ProductSKU and Customer tables."""
    init_db()
    with SessionLocal() as db:
        for sku_data in SEED_SKUS:
            existing = db.scalar(
                select(ProductSKU).where(ProductSKU.sku_code == sku_data["sku_code"])
            )
            if existing is None:
                db.add(ProductSKU(**sku_data))
            else:
                existing.standard_name = sku_data["standard_name"]
                existing.aliases = sku_data["aliases"]
                existing.standard_price = sku_data["standard_price"]
                existing.unit = sku_data["unit"]

        for cust_data in SEED_CUSTOMERS:
            existing = db.scalar(
                select(Customer).where(Customer.name == cust_data["name"])
            )
            if existing is None:
                db.add(Customer(**cust_data))
            else:
                existing.aliases = cust_data["aliases"]
                existing.credit_limit = cust_data["credit_limit"]

        db.commit()
        sku_count = db.query(ProductSKU).count()
        customer_count = db.query(Customer).count()
        return sku_count, customer_count


def _pick_greeting(rng: random.Random, faker: Faker, customer_alias: str) -> str:
    contact = faker.last_name() + rng.choice(["老板", "哥", "姐", "工", "总"])
    templates = [
        f"老板在吗？我是{customer_alias}的{contact}，今天要批货：",
        f"哈喽，{customer_alias}下单，{contact}发来的清单：",
        f"哥，帮{customer_alias}备下货，下午派车拉，{contact}这边要：",
        f"你好，我们是{customer_alias}（{contact}），麻烦安排发货：",
        f"急单！{customer_alias}工地急用，{contact}要以下东西：",
    ]
    return rng.choice(templates)


def _pick_closing(rng: random.Random, stated_total: Decimal, faker: Faker) -> str:
    addr = faker.street_address()
    total_str = fmt_price(stated_total)
    templates = [
        f"一共{total_str}块，送{addr}，麻烦核对下开单。",
        f"合计{total_str}元，走月结账期，收货地址{addr}。",
        f"总价算下来是{total_str}，没问题我就让财务记账了。",
        f"总共{total_str}块钱，下午3点前送到{addr}，谢了！",
    ]
    return rng.choice(templates)


def _build_normal_sample(
    idx: int, rng: random.Random, faker: Faker
) -> EvalDirtyOrderSample:
    customer = rng.choice(SEED_CUSTOMERS)
    cust_alias = rng.choice(customer["aliases"])
    selected_skus = rng.sample(SEED_SKUS, k=rng.choice([1, 2, 2, 3]))

    items: list[EvalOrderItem] = []
    line_texts: list[str] = []
    total = Decimal("0.00")

    for sku in selected_skus:
        qty = rng.randint(2, 25)
        price = sku["standard_price"]
        sku_text = rng.choice([sku["standard_name"], *sku["aliases"]])
        line_total = q2(Decimal(qty) * price)
        total = q2(total + line_total)

        items.append(
            EvalOrderItem(
                sku_code=sku["sku_code"],
                sku_text=sku_text,
                quantity=qty,
                unit=sku["unit"],
                quoted_unit_price=price,
                standard_unit_price=price,
            )
        )
        line_texts.append(f"{sku_text} {qty}{sku['unit']}，单价{fmt_price(price)}元/{sku['unit']}")

    raw_input = (
        f"{_pick_greeting(rng, faker, cust_alias)}"
        + "；".join(line_texts)
        + f"。{_pick_closing(rng, total, faker)}"
    )
    return EvalDirtyOrderSample(
        sample_id=f"EVAL-{idx:03d}",
        customer_name=customer["name"],
        customer_alias_used=cust_alias,
        raw_input=raw_input,
        expected_label=EvalLabel.NORMAL,
        expected_total=total,
        stated_total=total,
        items=items,
        notes="信息完整，单价符合标准台账且总价计算准确。",
    )


def _build_math_error_sample(
    idx: int, rng: random.Random, faker: Faker
) -> EvalDirtyOrderSample:
    customer = rng.choice(SEED_CUSTOMERS)
    cust_alias = rng.choice(customer["aliases"])
    selected_skus = rng.sample(SEED_SKUS, k=rng.choice([1, 2, 2, 3]))

    items: list[EvalOrderItem] = []
    line_texts: list[str] = []
    expected_total = Decimal("0.00")

    for sku in selected_skus:
        qty = rng.randint(3, 20)
        price = sku["standard_price"]
        sku_text = rng.choice([sku["standard_name"], *sku["aliases"]])
        expected_total = q2(expected_total + Decimal(qty) * price)

        items.append(
            EvalOrderItem(
                sku_code=sku["sku_code"],
                sku_text=sku_text,
                quantity=qty,
                unit=sku["unit"],
                quoted_unit_price=price,
                standard_unit_price=price,
            )
        )
        line_texts.append(f"{sku_text} {qty}{sku['unit']}，{fmt_price(price)}一{sku['unit']}")

    # Deliberately introduce a clear arithmetic mistake with Decimal
    delta = rng.choice(
        [
            Decimal("30.00"),
            Decimal("-45.00"),
            Decimal("100.00"),
            Decimal("-100.00"),
            Decimal("55.00"),
            Decimal("-20.00"),
            Decimal("120.00"),
        ]
    )
    stated_total = q2(expected_total + delta)
    if stated_total <= Decimal("0.00"):
        stated_total = q2(expected_total + Decimal("80.00"))

    raw_input = (
        f"{_pick_greeting(rng, faker, cust_alias)}"
        + "，".join(line_texts)
        + f"。{_pick_closing(rng, stated_total, faker)}"
    )
    return EvalDirtyOrderSample(
        sample_id=f"EVAL-{idx:03d}",
        customer_name=customer["name"],
        customer_alias_used=cust_alias,
        raw_input=raw_input,
        expected_label=EvalLabel.MATH_ERROR,
        expected_total=expected_total,
        stated_total=stated_total,
        items=items,
        notes=f"算账错误：正确总价应为 {expected_total}，客户自报总价为 {stated_total}。",
    )


def _build_price_deviation_sample(
    idx: int, rng: random.Random, faker: Faker
) -> EvalDirtyOrderSample:
    customer = rng.choice(SEED_CUSTOMERS)
    cust_alias = rng.choice(customer["aliases"])
    selected_skus = rng.sample(SEED_SKUS, k=rng.choice([1, 2]))

    # Choose deviation strictly > 10% (between -30%..-15% or +15%..+25%)
    multiplier = rng.choice(
        [
            Decimal("0.72"),
            Decimal("0.78"),
            Decimal("0.82"),
            Decimal("0.85"),
            Decimal("1.16"),
            Decimal("1.22"),
        ]
    )

    items: list[EvalOrderItem] = []
    line_texts: list[str] = []
    total = Decimal("0.00")
    deviated_notes: list[str] = []

    for i, sku in enumerate(selected_skus):
        qty = rng.randint(4, 20)
        std_price = sku["standard_price"]
        quoted_price = q2(std_price * multiplier) if i == 0 else std_price
        sku_text = rng.choice([sku["standard_name"], *sku["aliases"]])
        total = q2(total + Decimal(qty) * quoted_price)

        if i == 0:
            pct = q2(((quoted_price - std_price) / std_price) * Decimal("100"))
            deviated_notes.append(
                f"{sku['sku_code']} 报价 {quoted_price} 偏离标准价 {std_price} ({pct}%)"
            )

        items.append(
            EvalOrderItem(
                sku_code=sku["sku_code"],
                sku_text=sku_text,
                quantity=qty,
                unit=sku["unit"],
                quoted_unit_price=quoted_price,
                standard_unit_price=std_price,
            )
        )
        line_texts.append(
            f"{sku_text}来{qty}{sku['unit']}，按{fmt_price(quoted_price)}元/{sku['unit']}算"
        )

    raw_input = (
        f"{_pick_greeting(rng, faker, cust_alias)}"
        + "；".join(line_texts)
        + f"。{_pick_closing(rng, total, faker)}"
    )
    return EvalDirtyOrderSample(
        sample_id=f"EVAL-{idx:03d}",
        customer_name=customer["name"],
        customer_alias_used=cust_alias,
        raw_input=raw_input,
        expected_label=EvalLabel.PRICE_DEVIATION,
        expected_total=total,
        stated_total=total,
        items=items,
        notes="单价偏离标准台账超过 10%：" + "；".join(deviated_notes),
    )


def _build_missing_or_typo_sample(
    idx: int, rng: random.Random, faker: Faker, subcase: str
) -> EvalDirtyOrderSample:
    customer = rng.choice(SEED_CUSTOMERS)
    cust_alias = rng.choice(customer["aliases"])
    sku = rng.choice(SEED_SKUS)
    std_price = sku["standard_price"]

    if subcase == "MISSING_QTY":
        sku_text = rng.choice(sku["aliases"])
        raw_input = (
            f"{_pick_greeting(rng, faker, cust_alias)}"
            f"要一批{sku_text}，单价还是{fmt_price(std_price)}元/{sku['unit']}，"
            "具体几箱等工地确认了再补发，先帮我留货。"
        )
        item = EvalOrderItem(
            sku_code=sku["sku_code"],
            sku_text=sku_text,
            quantity=None,
            unit=sku["unit"],
            quoted_unit_price=std_price,
            standard_unit_price=std_price,
        )
        note = "缺失必填字段：未提供采购数量（quantity）。"
        expected_total = None
        stated_total = None
    elif subcase == "MISSING_PRICE":
        qty = rng.randint(5, 30)
        sku_text = rng.choice(sku["aliases"])
        raw_input = (
            f"{_pick_greeting(rng, faker, cust_alias)}"
            f"给我发{qty}{sku['unit']}{sku_text}，价格按老规矩走，直接安排送货吧。"
        )
        item = EvalOrderItem(
            sku_code=sku["sku_code"],
            sku_text=sku_text,
            quantity=qty,
            unit=sku["unit"],
            quoted_unit_price=None,
            standard_unit_price=std_price,
        )
        note = "缺失必填字段：未提供单价（quoted_unit_price）与总价。"
        expected_total = q2(Decimal(qty) * std_price)
        stated_total = None
    else:  # TYPO_OR_OBSCURE
        qty = rng.randint(3, 18)
        typo_name = rng.choice(TYPO_VARIANTS[sku["sku_code"]])
        total = q2(Decimal(qty) * std_price)
        raw_input = (
            f"{_pick_greeting(rng, faker, cust_alias)}"
            f"要{typo_name} {qty}{sku['unit']}，单价{fmt_price(std_price)}元/{sku['unit']}，"
            f"{_pick_closing(rng, total, faker)}"
        )
        item = EvalOrderItem(
            sku_code=sku["sku_code"],
            sku_text=typo_name,
            quantity=qty,
            unit=sku["unit"],
            quoted_unit_price=std_price,
            standard_unit_price=std_price,
        )
        note = f"存在错别字/生僻简称：'{typo_name}'（标准品名：{sku['standard_name']}）。"
        expected_total = total
        stated_total = total

    return EvalDirtyOrderSample(
        sample_id=f"EVAL-{idx:03d}",
        customer_name=customer["name"],
        customer_alias_used=cust_alias,
        raw_input=raw_input,
        expected_label=EvalLabel.MISSING_OR_TYPO,
        expected_total=expected_total,
        stated_total=stated_total,
        items=[item],
        notes=note,
    )


def generate_dirty_orders(output_path: Path = EVALS_FILE_PATH) -> list[EvalDirtyOrderSample]:
    """Generate 50 deterministic colloquial WeChat dirty order samples."""
    Faker.seed(202604)
    faker = Faker("zh_CN")
    rng = random.Random(202604)

    samples: list[EvalDirtyOrderSample] = []
    idx = 1

    # 15 NORMAL
    for _ in range(15):
        samples.append(_build_normal_sample(idx, rng, faker))
        idx += 1

    # 15 MATH_ERROR
    for _ in range(15):
        samples.append(_build_math_error_sample(idx, rng, faker))
        idx += 1

    # 10 PRICE_DEVIATION
    for _ in range(10):
        samples.append(_build_price_deviation_sample(idx, rng, faker))
        idx += 1

    # 10 MISSING_OR_TYPO (3 missing qty, 3 missing price, 4 typo/obscure)
    subcases = (
        ["MISSING_QTY"] * 3
        + ["MISSING_PRICE"] * 3
        + ["TYPO_OR_OBSCURE"] * 4
    )
    for subcase in subcases:
        samples.append(_build_missing_or_typo_sample(idx, rng, faker, subcase))
        idx += 1

    output_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = [sample.model_dump(mode="json") for sample in samples]
    output_path.write_text(
        json.dumps(serialized, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return samples


def main() -> None:
    sku_count, customer_count = seed_database()
    samples = generate_dirty_orders()

    counts: dict[str, int] = {}
    for sample in samples:
        key = sample.expected_label.value
        counts[key] = counts.get(key, 0) + 1

    print(f"[OK] SQLite seeded: {sku_count} SKUs, {customer_count} Customers.")
    print(f"[OK] Generated {len(samples)} dirty order samples -> {EVALS_FILE_PATH}")
    print(f"[OK] Label distribution: {counts}")


if __name__ == "__main__":
    main()

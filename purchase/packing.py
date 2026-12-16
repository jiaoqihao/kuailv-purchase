"""整包采购方案。每个组合只使用同一供应商、同一品名的规格。"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from functools import reduce
from math import ceil, gcd, lcm
import re
import unicodedata

from .cards import CardLocation
from .matching import Offer, pack_size
from .plan import CATEGORIES, fingerprint, number


def clean(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split())


def sku_for(name: str, supplier: str, spec: str) -> str:
    # 页面没有快驴货号时使用完整的可见三元组。遇到重名冲突时禁止点击。
    return fingerprint([clean(name), clean(supplier), clean(spec)])


@dataclass(frozen=True)
class Product:
    name: str
    supplier: str
    spec: str
    size: Decimal
    unit: str
    price: Decimal
    bought: bool = False
    grade: int = 0
    sales: int = 0
    quality: str = ""

    @property
    def sku(self) -> str:
        return sku_for(self.name, self.supplier, self.spec)

    @property
    def family(self) -> tuple[str, str]:
        return clean(self.name), clean(self.supplier)

    def size_in(self, unit: str) -> Fraction | None:
        offer = Offer(self.sku, self.name, self.unit, self.size, self.price)
        return pack_size(offer, unit)

    @classmethod
    def from_card(cls, location: CardLocation) -> Product | None:
        card = location.card
        # 同一箱鲜鸡蛋的重量与枚数是并列标注，只按明确的整箱重量匹配。
        egg = re.fullmatch(r"([1-9]\d{0,3})斤/[1-9]\d{0,4}枚", card.spec)
        if (
            egg
            and location.name.startswith("鲜鸡蛋 ")
            and "箱装" in location.name
            and card.reason == "多重包装规格需复核"
            and card.price
            and location.supplier
            and not any(t in location.supplier for t in ("…", "..."))
        ):
            return cls(
                location.name,
                location.supplier,
                card.spec,
                Decimal(egg[1]),
                "斤",
                card.price,
                card.bought,
                card.grade,
                card.sales,
                card.quality,
            )
        if (
            not location.supplier
            or card.reason
            or not card.size
            or not card.price
            or not card.unit
            or "…" in location.supplier
            or "..." in location.supplier
        ):
            return None
        return cls(
            location.name,
            location.supplier,
            card.spec,
            card.size,
            card.unit,
            card.price,
            card.bought,
            card.grade,
            card.sales,
            card.quality,
        )


@dataclass(frozen=True)
class Pack:
    product: Product
    count: int

    @property
    def subtotal(self) -> Decimal:
        return self.product.price * self.count


@dataclass(frozen=True)
class Bundle:
    packs: tuple[Pack, ...]

    @property
    def bought(self) -> bool:
        return all(pack.product.bought for pack in self.packs)

    @property
    def total(self) -> Decimal:
        return sum((pack.subtotal for pack in self.packs), Decimal(0))

    @property
    def signature(self) -> str:
        return fingerprint(sorted((p.product.sku, p.count, number(p.product.price)) for p in self.packs))

    @property
    def quantities(self) -> dict[str, int]:
        return {p.product.sku: p.count for p in self.packs}

    def supplied(self, unit: str) -> Fraction:
        return sum((p.product.size_in(unit) * p.count for p in self.packs), Fraction())

    def info(self) -> dict:
        item = self.packs[0].product
        return {
            "id": self.signature,
            "title": item.name,
            "quality": item.quality,
            "sales": item.sales,
            "supplier": item.supplier,
            "bought": self.bought,
            "packs": [
                {"spec": p.product.spec, "price": number(p.product.price), "count": p.count}
                for p in self.packs
            ],
            "total": number(self.total),
        }


def _best(quantity: Fraction, products: list[tuple[Product, Fraction]], round_up=False) -> Bundle | None:
    """按同款整包组合取最近数量，等距多买，同量取最低总价。"""
    if not products:
        return None
    products = sorted(products, key=lambda pair: (-pair[1], pair[0].sku))
    scale = lcm(quantity.denominator, *(size.denominator for _, size in products))
    units = [int(size * scale) for _, size in products]
    step = reduce(gcd, units)
    target, left = divmod(int(quantity * scale), step)
    if left and not round_up:
        return None
    goal = quantity * scale / step
    # 最小包装向上取整已经能达到这个上界，更大的数量不可能更近。
    smallest = min(units) // step
    if round_up and goal <= smallest:
        best = min(products, key=lambda pair: (pair[1], pair[0].price))[0]
        return Bundle((Pack(best, 1),))
    limit = ceil(goal / smallest) * smallest if round_up else target
    if limit > 20000:
        raise ValueError("规格单位差异过大，请核对订货量和包装")
    sizes = [size // step for size in units]
    # 每种可达数量只保存最低成本、份数和最后一个规格。
    table: list[tuple[Decimal, int, int] | None] = [(Decimal(0), 0, -1)] + [None] * limit
    for amount in range(1, limit + 1):
        for i, size in enumerate(sizes):
            previous = table[amount - size] if size <= amount else None
            if previous is None:
                continue
            cost, count, _ = previous
            candidate = (cost + products[i][0].price, count + 1, i)
            current = table[amount]
            if current is None or candidate < current:
                table[amount] = candidate
    if round_up:
        valid = (i for i in range(1, limit + 1) if table[i])
        target = min(valid, key=lambda i: (abs(i - goal), -i), default=0)
    if not target or not table[target]:
        return None
    counts: Counter[int] = Counter()
    while target:
        best = table[target]
        if best is None:
            return None
        chosen = best[2]
        counts[chosen] += 1
        target -= sizes[chosen]
    return Bundle(tuple(Pack(products[i][0], counts[i]) for i in sorted(counts)))


def matches(line: dict, name: str, quality: str) -> bool:
    if not quality or CATEGORIES.get(line.get("category")) != quality:
        return False
    query = clean(line.get("original_query", line["query"]))
    title = re.sub(r"\s+(普通|优质|尖货)$", "", clean(name))
    category = {
        "苹果": r"(?:(?:山西|陕西|洛川|烟台|山东)?(?:冰糖心|红富士)?苹果|红富士(?:\d+-\d+果|\(小\))?)",
        "鸡蛋": r"鲜?鸡蛋(?: [红粉]壳黄心 中码 箱装)?",
        "黄瓜": r"黄瓜(?:\(自加工\)|\(青瓜\))?",
        "包菜": r"(?:\[[^\]]{1,12}\])?(?:京包菜(?:\(甘蓝圆白菜\)|紧实)?|圆白菜(?:绿甘蓝)?|圆包菜|平包菜|甘蓝圆白菜|甘蓝\(京包菜\)圆包菜|莲花白)",
        "牛心菜": r"(?:\[[^\]]{1,12}\])?(?:兰州包菜(?:\(牛心菜\))?|牛心菜(?:\(牛心白\)|\(流星包\))?|牛心白|尖包牛心菜|牛心包菜)",
        "大土豆": r"(?:\((?:大菜园|正佑)\))?(?:黄心)?土豆大号?(?:\([四五六七八\d]+两起\)|\d+两起)?",
    }.get(query)
    return title == query or bool(category and re.fullmatch(category, title))


def choices(line: dict, candidates: list[Product], *, round_up=False) -> list[Bundle]:
    """返回各同款的最低价整包组合和可选的历史购买组合。"""
    quantity = Fraction(Decimal(line["qty"]))
    if quantity <= 0:
        raise ValueError("订货数量必须为正数")
    if round_up:
        candidates = [
            p
            for p in candidates
            if matches(line, p.name, p.quality)
            and p.sales > 0
            and (not line.get("spec") or clean(p.spec) == clean(line["spec"]))
        ]
        ranked = list(dict.fromkeys((p.family, p.sales) for p in candidates))
        top = sorted(ranked, key=lambda key: -key[1])[:5]
    duplicates = Counter(p.sku for p in candidates)
    groups = defaultdict(list)
    for p in candidates:
        if (
            not p.name.strip()
            or not p.supplier.strip()
            or not p.spec.strip()
            or duplicates[p.sku] != 1
            or not p.price.is_finite()
            or p.price <= 0
            or not p.size.is_finite()
            or p.size <= 0
        ):
            continue
        size = p.size_in(line["unit"])
        if size and (round_up or size <= quantity):
            groups[(p.family, p.sales) if round_up else p.family].append((p, size))
    if round_up:
        # 同一张卡的多个包装只计一个销量名次，先取五款，不能用第六款补位。
        if any(
            key not in groups
            and any((p.family, p.sales) == key and duplicates[p.sku] > 1 for p in candidates)
            for key in top
        ):
            raise ValueError("前五商品存在同名同商户同规格，无法区分，请核对")
        bundles = [b for key in top if (b := _best(quantity, groups[key], True))]
        if not bundles:
            return []
        quantities = {b.supplied(line["unit"]) for b in bundles}
        preferred = {a for a in quantities if abs(a - quantity) * 5 <= quantity}
        if not preferred:
            preferred = {min(quantities, key=lambda a: (abs(a - quantity), -a))}
        return sorted(
            (b for b in bundles if b.supplied(line["unit"]) in preferred),
            key=lambda b: Fraction(b.total) / b.supplied(line["unit"]),
        )
    options = {}
    for group in groups.values():
        for subset in (group, [pair for pair in group if pair[0].bought]):
            best = _best(quantity, subset, round_up)
            if best:
                options[best.signature] = best
    return sorted(options.values(), key=lambda b: (b.total, not b.bought, len(b.packs), b.signature))


def exact_name(line: dict, title: str) -> bool:
    name = re.sub(r"\s+普通$", "", clean(title))
    return name == clean(line["query"])


def automatic_choice(line: dict, options: list[Bundle]) -> tuple[str | None, str]:
    if line.get("category") not in CATEGORIES:
        return None, "用餐类别缺失或冲突，请先确认客用餐、员工餐或尖货"
    if not options:
        return None, "未找到可核验的同品种、同等级整包商品，请核对品名、规格及单位"
    chosen = options[0]
    p = chosen.packs[0].product
    demand = Fraction(Decimal(line["qty"]))
    actual = chosen.supplied(line["unit"])
    note = ""
    if abs(actual - demand) * 5 > demand:
        qty = number(Decimal(actual.numerator) / Decimal(actual.denominator))
        note = f" · 销量前五无 ±20% 内方案，改选最近整包 {qty}{line['unit']}"
    return chosen.signature, f"{line['category']} · {p.quality} · 月售 {p.sales} · 前五中按订货单位比价" + note


def suggestion(line: dict, options: list[Bundle]) -> tuple[str | None, str]:
    if not options:
        return None, "可见商品无法整包满足需求，请核对规格、库存和单位"
    if line.get("spec", "").strip():
        return None, "原单有规格要求，请对照原文选择"
    exact = [o for o in options if exact_name(line, o.packs[0].product.name)]
    if not exact:
        return None, "商品名称有差异，请核对品种后选择"
    lowest = exact[0]
    history = next((o for o in exact if o.bought), None)
    if history:
        if Fraction(history.total) * 100 <= Fraction(lowest.total) * 105:
            return history.signature, "优先买过的同款，价差在 5% 以内"
        return None, "买过的同款贵超过 5%，请手动选择"
    if len(exact) == 1:
        return lowest.signature, "只有一款同名商品能整包满足，请核对"
    return None, "有多款同名商品，未识别到本店购买标记，请选择"

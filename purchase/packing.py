"""整包采购方案。每个组合只使用同一供应商、同一品名的规格。"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from functools import reduce
from math import gcd, lcm
import re
import unicodedata

from .cards import CardLocation
from .matching import Offer, pack_size
from .plan import fingerprint, number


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
            location.name, location.supplier, card.spec, card.size, card.unit, card.price, card.bought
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
        return fingerprint(
            sorted((p.product.sku, p.count, number(p.product.price)) for p in self.packs)
        )

    @property
    def quantities(self) -> dict[str, int]:
        return {p.product.sku: p.count for p in self.packs}

    def info(self) -> dict:
        item = self.packs[0].product
        return {
            "id": self.signature,
            "title": item.name,
            "supplier": item.supplier,
            "bought": self.bought,
            "packs": [
                {"spec": p.product.spec, "price": number(p.product.price), "count": p.count}
                for p in self.packs
            ],
            "total": number(self.total),
        }


def _best(quantity: Fraction, products: list[tuple[Product, Fraction]]) -> Bundle | None:
    """精确找零。先比整单价格，同价时优先少操作，其次优先大包装。"""
    if not products:
        return None
    products = sorted(products, key=lambda pair: (-pair[1], pair[0].sku))
    scale = lcm(quantity.denominator, *(size.denominator for _, size in products))
    units = [int(size * scale) for _, size in products]
    step = reduce(gcd, units)
    target, left = divmod(int(quantity * scale), step)
    if left:
        return None
    if target > 20000:
        raise ValueError("规格单位差异过大，请核对订货量和包装")
    sizes = [size // step for size in units]
    # 每种可达数量只保存最低成本、份数和最后一个规格。
    table: list[tuple[Decimal, int, int] | None] = [(Decimal(0), 0, -1)] + [None] * target
    for amount in range(1, target + 1):
        for i, size in enumerate(sizes):
            previous = table[amount - size] if size <= amount else None
            if previous is None:
                continue
            cost, count, _ = previous
            candidate = (cost + products[i][0].price, count + 1, i)
            current = table[amount]
            if current is None or candidate < current:
                table[amount] = candidate
    if not table[target]:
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


def choices(line: dict, candidates: list[Product]) -> list[Bundle]:
    """返回各同款的最低价整包组合和可选的历史购买组合。"""
    quantity = Fraction(Decimal(line["qty"]))
    if quantity <= 0:
        raise ValueError("订货数量必须为正数")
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
        if size and size <= quantity:
            groups[p.family].append((p, size))
    options = {}
    for group in groups.values():
        for subset in (group, [pair for pair in group if pair[0].bought]):
            best = _best(quantity, subset)
            if best:
                options[best.signature] = best
    return sorted(options.values(), key=lambda b: (b.total, not b.bought, len(b.packs), b.signature))


def exact_name(line: dict, title: str) -> bool:
    name = re.sub(r"\s+普通$", "", clean(title))
    return name == clean(line["query"])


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

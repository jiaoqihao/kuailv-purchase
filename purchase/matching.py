"""Compare offers already linked to one store and one order line.

Prices are yuan per pack. A quote's unit price uses the order's unit.
Only an explicitly approved, available, exact pack match can be recommended.
"""
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, localcontext
from fractions import Fraction


@dataclass(frozen=True)
class Offer:
    sku: str
    title: str
    unit: str
    size: Decimal
    price: Decimal
    bought: bool = False
    approved: bool = False
    available: bool = True


@dataclass(frozen=True)
class Quote:
    offer: Offer
    packs: int | None
    unit_price: Decimal | None
    total: Decimal | None
    reason: str


_GRAMS = {
    "斤": 500, "市斤": 500, "kg": 1000, "千克": 1000, "公斤": 1000,
    "g": 1, "克": 1, "公克": 1,
}
_COUNTS = {"件", "箱", "瓶", "袋", "个", "包", "盒", "桶", "罐", "份", "枚", "只"}


def _positive(value: Decimal) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value > 0


def _normalize(unit: str) -> str:
    return unit.strip().lower() if isinstance(unit, str) else ""


def pack_size(offer: Offer, unit: str) -> Fraction | None:
    """Return one pack in order units, or None for incompatible measurements."""
    unit = _normalize(unit)
    source = _normalize(offer.unit)
    if source in _GRAMS and unit in _GRAMS:
        return Fraction(offer.size) * _GRAMS[source] / _GRAMS[unit]
    if source == unit and unit in _COUNTS and offer.size == offer.size.to_integral_value():
        return Fraction(offer.size)
    return None


def _quote(quantity: Decimal, unit: str, offer: Offer, duplicate: bool) -> Quote:
    reasons = []
    if not offer.sku.strip() or not offer.title.strip():
        reasons.append("缺少商品编号或名称")
    if duplicate:
        reasons.append("商品编号重复，需核对报价")
    if offer.available is not True:
        reasons.append("缺货或库存未知")
    if offer.approved is not True:
        reasons.append("商品规格未确认")
    if not _positive(offer.size) or not _positive(offer.price):
        reasons.append("每包数量和价格必须是正数")
        return Quote(offer, None, None, None, "，".join(reasons))

    size = pack_size(offer, unit)
    if size is None:
        reasons.append("单位无法换算或包装规格无效")
        return Quote(offer, None, None, None, "，".join(reasons))

    # Exact rational arithmetic avoids turning a near-integer into a whole pack.
    count = Fraction(quantity) / size
    rate = Fraction(offer.price) / size
    with localcontext() as ctx:
        ctx.prec = 28
        unit_price = Decimal(rate.numerator) / Decimal(rate.denominator)
        if count.denominator != 1:
            reasons.append("无法整包满足订货数量")
            return Quote(offer, None, unit_price, None, "，".join(reasons))
        packs = count.numerator
        ctx.prec = max(ctx.prec, len(offer.price.as_tuple().digits) + len(str(packs)))
        total = offer.price * packs
    return Quote(offer, packs, unit_price, total, "，".join(reasons))


def _sort_key(quote: Quote):
    # All valid totals cover the same quantity, so sorting by total is equivalent
    # to sorting by the exact unit price, including repeating decimal prices.
    return (
        bool(quote.reason),
        quote.total if not quote.reason else Decimal(0),
        quote.unit_price if quote.unit_price is not None else Decimal("Infinity"),
        quote.offer.bought is not True,
        quote.offer.sku,
    )


def compare(quantity: Decimal, unit: str, offers: list[Offer]) -> list[Quote]:
    """Return one quote per candidate, including reasons for skipped candidates."""
    if not _positive(quantity):
        raise ValueError("订货数量必须是正数")
    unit = _normalize(unit)
    occurrences = Counter(offer.sku.strip() for offer in offers)
    quotes = [
        _quote(quantity, unit, offer, occurrences[offer.sku.strip()] > 1)
        for offer in offers
    ]
    return sorted(quotes, key=_sort_key)


def recommend(quotes: list[Quote], policy: str = "review") -> Quote | None:
    """Suggest a quote for a single line, or return None for manual review."""
    if policy not in {"review", "history5", "lowest"}:
        raise ValueError("未知选品规则")
    valid = sorted((q for q in quotes if not q.reason), key=_sort_key)
    if not valid:
        return None
    cheapest = valid[0]
    if len(valid) == 1 or policy == "lowest" or cheapest.offer.bought is True:
        return cheapest
    if policy == "history5":
        previous = next((q for q in valid if q.offer.bought is True), None)
        if previous and Fraction(previous.total) * 100 <= Fraction(cheapest.total) * 105:
            return previous
    return None

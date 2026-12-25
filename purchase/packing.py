"""整包采购方案。每个组合只使用同一供应商、同一品名的规格。"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from functools import reduce
from math import ceil, gcd, lcm
import re
import unicodedata

from .cards import CardLocation, PACK_UNIT, pack_measurement
from .matching import Offer, pack_size
from .piece_counts import check_pieces
from .plan import CATEGORIES, fingerprint, number
from .product_rules import rice_name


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
    purchase_label: str = field(default="",compare=False)
    stock_limit: int | None = field(default=None,compare=False)
    piece_labels: tuple[str,...] = field(default=(),compare=False)

    @property
    def sku(self) -> str:
        return sku_for(self.name, self.supplier, self.spec)

    @property
    def family(self) -> tuple[str, str]:
        return clean(self.name), clean(self.supplier)

    def size_in(self, unit: str) -> Fraction | None:
        offer = Offer(self.sku, self.name, self.unit, self.size, self.price)
        return pack_size(offer, unit)

    def size_for(self, line) -> Fraction | None:
        unit = line["unit"]
        if line.get("fill_missing") and isinstance(self.size, Fraction) and self.unit == unit:
            return self.size
        size = self.size_in(unit)
        if size is not None or not line.get("best_effort"):
            return size
        if line.get("fill_missing"):
            from .agent.packaging import parse_package, supplied, title_unit_weight
            from .agent.unit_bridge import carton_size, piece_count
            from .device import Review
            try:
                pack, _ = title_unit_weight(parse_package(self.spec), self.name)
                carton = carton_size(pack, line, {}, self.name)
                pieces = piece_count(pack, self.name, self.piece_labels) if unit == "个" else None
                return (carton or pieces or supplied(pack, line, 1, planning=True))[0]
            except Review:
                pass
        # 规格写“10袋”、标题明确“200g/袋”时，先核对单袋净重再换算整包。
        if self.unit in {"袋", "包"} and unit in {"斤", "市斤", "kg", "千克", "公斤", "g", "克", "公克"}:
            title = clean(self.name).casefold().replace(" ", "")
            per = re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)(kg|g|千克|公斤|克|公克|斤|市斤)/(袋|包)", title)
            all_weights = re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)(kg|g|千克|公斤|克|公克|斤|市斤)", title)
            if len(per) == len(all_weights) == 1 and per[0][2] == self.unit:
                amount = Offer(self.sku, self.name, per[0][1], Decimal(per[0][0]), self.price)
                each = pack_size(amount, unit)
                if each is not None:
                    return each * Fraction(self.size)
        if {self.unit, unit} <= {"包", "袋"}:
            return self.size_in(self.unit)
        contents, separator, package = clean(line.get("spec", "")).casefold().partition("/")
        if separator and package == unit and contents == clean(self.spec).casefold():
            return Fraction(1)
        if unit in {"包", "袋"} and self.unit in {"斤", "市斤", "kg", "千克", "公斤", "g", "克", "公克", "个", "只", "枚"}:
            return Fraction(1)
        return None

    @classmethod
    def from_card(cls, location: CardLocation, *, compare_only: bool = False, allow_multi=False) -> Product | None:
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
                card.purchase_label,
            )
        size, unit, reason = card.size, card.unit, card.reason
        if allow_multi and reason == "多重包装规格需复核":
            size, unit, reason = pack_measurement(card.spec, allow_multi=True)
        if (
            (not location.supplier and not compare_only)
            or reason
            or not size
            or not card.price
            or not unit
            or "…" in location.supplier
            or "..." in location.supplier
        ):
            return None
        return cls(
            location.name,
            location.supplier,
            card.spec,
            size,
            unit,
            card.price,
            card.bought,
            card.grade,
            card.sales,
            card.quality,
            card.purchase_label,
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

    def supplied_for(self, line) -> Fraction:
        return sum((pack.product.size_for(line) * pack.count for pack in self.packs), Fraction())

    def info(self) -> dict:
        item = self.packs[0].product
        return {
            "id": self.signature,
            "title": item.name,
            "quality": item.quality,
            "sales": item.sales,
            "supplier": item.supplier,
            "bought": self.bought,
            "purchase_label": item.purchase_label,
            "stock_limit": item.stock_limit,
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


def matches_quality(line: dict, quality: str) -> bool:
    expected = CATEGORIES.get(line.get("category"))
    if line.get("usb_no_grade") and line.get("best_effort") and not expected:
        return True
    return bool(expected and (line.get("best_effort") or quality == expected or (not quality and line.get("allow_ungraded") is True)))


def matches(line: dict, name: str, quality: str) -> bool:
    if line.get("_fixed_rice"):
        return bool(rice_name(name))
    if not matches_quality(line, quality):
        return False
    query = clean(line.get("original_query", line["query"]))
    title = re.sub(r"\s+(普通|优质|尖货)$", "", clean(name))
    if title in [part.strip() for part in query.split("/")]:
        return True
    if line.get("best_effort"):
        # 仅规整明确的品牌括号，不省略品牌、净含量或商品名称。
        branded = re.sub(r"^\[([^\]]+)\]", r"\1", title)
        if branded.casefold() == query.casefold():
            return True
        if query == "外婆菜" and re.fullmatch(
                r"(?:\[[^\]]+\])?(?:湘西(?:风味)?)?外婆菜(?:\d+(?:\.\d+)?(?:g|kg|克|斤)/[袋包])?",
                title, re.I):
            return True
    if line.get("best_effort") and query == "大米":
        description = re.sub(r"^\[[^\]]+\]", "", title)
        return (not any(word in description for word in ("糯米", "米饭", "米粉", "米饼", "米糕", "代餐", "碎米"))
                and bool(re.match(r"[^ ]*?(?:大米|长粒香米|东北珍珠米)[^ ]*?\d+(?:\.\d+)?\s*(?:kg|斤|公斤|千克)", description, re.I)))
    if line.get("best_effort") and query in {"肉包", "小馒头", "馒头"}:
        plain = re.sub(r"^\[[^\]]+\]", "", title)
        aliases = {"肉包": r"(?:手工|老面|手工老面)?(?:鲜肉包子?|猪肉包子?|酱肉大?包|肉包子?|小笼包\d+g鲜肉包子)",
                   "小馒头": r"(?:原味|奶香|小麦|速冻|迷你|手工)?小馒头",
                   "馒头": r"(?:新鲜|手工|原味|老面|鲜|奶香|速冻|迷你)*[小圆]?馒头(?:\(圆馒头\))?"}
        if re.fullmatch(aliases[query] + r"\s*(?:/?\d+(?:\.\d+)?\s*(?:g|kg|克|斤|个)(?:/袋)?)?", plain, re.I):
            return True
    category = {
        "水芹": r"(?:本地|新鲜)?水芹(?:菜)?(?:\(自加工\))?",
        "苹果": r"(?:(?:山西|陕西|洛川|烟台|山东)?(?:冰糖心|红富士)?苹果|红富士(?:\d+-\d+果|\(小\))?)",
        "鸡蛋": r"鲜?鸡蛋(?: [红粉]壳黄心 中码 箱装)?",
        "黄瓜": r"黄瓜(?:\(自加工\)|\(青瓜\))?",
        "小葱": r"(?:白头)?(?:小葱|香葱|小香葱)(?:水洗)?(?:\(自加工\))?",
        "长豆角": r"(?:长豆角|豇豆|长豇豆)(?:\(自加工\))?",
        "螺丝椒": r"(?:螺丝椒(?:\(龙椒\))?|龙椒)",
        "冬瓜": r"(?:(?:地|白皮|吊|小|毛)?冬瓜)(?:(?:切块)|\((?:不切块整个|切块|自加工)\))?",
        "玉米": (
            r"(?:新鲜)?(?:甜糯|甜|白糯|花糯|糯|黄|白|紫糯|花)?玉米(?:/台玉米)?"
            r"(?:带[壳皮]|去[壳皮]|\(带壳(?:玉米)?\))?(?:\(自加工\))?"
            r"(?:(?:部分缺粒(?:瘪粒)?介意勿拍)|\(偶有不饱满\))?"
        ),
        "包菜": r"(?:\[[^\]]{1,12}\])?(?:京包菜(?:\(甘蓝圆白菜\)|紧实)?|圆白菜(?:绿甘蓝)?|圆包菜|平包菜|甘蓝圆白菜|甘蓝\(京包菜\)圆包菜|莲花白)",
        "牛心菜": r"(?:\[[^\]]{1,12}\])?(?:兰州包菜(?:\(牛心菜\))?|牛心菜(?:\(牛心白\)|\(流星包\))?|牛心白|尖包牛心菜|牛心包菜)",
        "大土豆": r"(?:\((?:大菜园|正佑)\))?(?:黄心)?土豆大号?(?:\([四五六七八\d]+两起\)|\d+两起)?",
    }.get(query)
    return bool(category and re.fullmatch(category, title))


def matches_pack(line, product: Product) -> bool:
    def canonical(spec):
        value = clean(spec).casefold().replace(" ", "")
        return re.sub(rf"[x×*][1-9]\d{{0,4}}(?=(?:{PACK_UNIT})$)", "/", value)

    specified = line.get("spec")
    if not specified or canonical(specified) == canonical(product.spec):
        return True
    if not line.get("best_effort"):
        return False
    contents, separator, package = canonical(specified).partition("/")
    if not separator or package != line["unit"]:
        return False
    measurement = pack_measurement(contents)
    if measurement is None or measurement[2]:
        return False
    size, unit, _ = measurement
    return product.size_in(unit) == size


def preferred_products(line, candidates):
    compatible = [p for p in candidates if p.size.is_finite() and p.size > 0 and p.size_for(line)]
    if not line.get("best_effort"):
        return [p for p in compatible if matches_pack(line, p)]
    buyable = [p for p in compatible if p.supplier.strip()] or compatible
    eligible = [p for p in buyable if matches_pack(line, p)] or buyable
    grade = CATEGORIES.get(line.get("category"))
    preferred = [p for p in eligible if p.quality == grade]
    return preferred or eligible


def choices(line: dict, candidates: list[Product], *, round_up=False, same_product=matches) -> list[Bundle]:
    """返回各同款的最低价整包组合和可选的历史购买组合。"""
    quantity = Fraction(Decimal(line["qty"]))
    if quantity <= 0:
        raise ValueError("订货数量必须为正数")
    if line.get("spec"):
        candidates=[p for p in candidates if not check_pieces(line,p.name,p.spec,p.piece_labels).conflict]
    if round_up:
        def in_stock(product):
            if product.stock_limit is None:
                return True
            size=product.size_for(line)
            if not size or product.stock_limit<=0:
                return False
            q=quantity/size
            # 与整包算法保持一致，正好居中时取较大整数。库存不足则优先找其他可完整供应的报价。
            return max(1,(q.numerator*2+q.denominator)//(2*q.denominator))<=product.stock_limit
        candidates = preferred_products(line, [
            p for p in candidates if same_product(line, p.name, p.quality)
            and (p.sales > 0 or line.get("best_effort")) and in_stock(p)
        ])
        ranked = list(dict.fromkeys((p.family, p.sales) for p in candidates))
        top = sorted(ranked, key=lambda key: -key[1])[:5]
    def sku_key(product):
        # 销量排序可用卡片的销量区分同名同规格，手动搜索仍按购物车标识防重。
        return product.sku, product.sales if round_up else None

    duplicates = Counter(sku_key(p) for p in candidates)
    groups = defaultdict(list)
    for p in candidates:
        if (
            not p.name.strip()
            or (not p.supplier.strip() and not round_up)
            or not p.spec.strip()
            or duplicates[sku_key(p)] != 1
            or not p.price.is_finite()
            or p.price <= 0
            or not p.size.is_finite()
            or p.size <= 0
        ):
            continue
        size = p.size_for(line)
        if size and (round_up or size <= quantity):
            groups[(p.family, p.sales) if round_up else p.family].append((p, size))
    if round_up:
        # 同一张卡的多个包装只计一个销量名次，先取五款，不能用第六款补位。
        if not line.get("best_effort") and any(
            key not in groups
            and any((p.family, p.sales) == key and duplicates[sku_key(p)] > 1 for p in candidates)
            for key in top
        ):
            raise ValueError("前五商品存在同名、同商户、同规格且同销量的卡片，请核对")
        if line.get("best_effort"):
            bundles = []
            for key in top:
                by_spec = [_best(quantity, [variant], True) for variant in groups[key]]
                if by_spec:
                    bundles.append(min(by_spec, key=lambda b: (abs(b.supplied_for(line) - quantity),
                                                              -b.supplied_for(line), b.total)))
        else:
            bundles = [b for key in top if (b := _best(quantity, groups[key], True))]
        if not bundles:
            return []
        quantities = {b.supplied_for(line) for b in bundles}
        preferred = {a for a in quantities if abs(a - quantity) * 5 <= quantity}
        if not preferred:
            preferred = {min(quantities, key=lambda a: (abs(a - quantity), -a))}
        filtered = [b for b in bundles if b.supplied_for(line) in preferred]
        def rate(bundle):
            return Fraction(bundle.total) / bundle.supplied_for(line)
        best = min(map(rate,filtered))
        def priority(bundle):
            tagged = (all(p.product.purchase_label == "最近买过" and p.product.supplier
                          for p in bundle.packs) and rate(bundle) * 100 <= best * 105)
            expected = CATEGORIES.get(line.get("category"))
            quality_mismatch = (line.get("best_effort") and expected and
                                any(p.product.quality != expected for p in bundle.packs))
            return bool(quality_mismatch), not tagged, rate(bundle)
        return sorted(filtered, key=priority)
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
    category = line.get("category")
    if category not in CATEGORIES and not (line.get("usb_no_grade") and line.get("best_effort")):
        return None, "用餐类别缺失或冲突，请先确认客用餐、员工餐或尖货"
    if not options:
        return None, "未找到可核验的同品种、同等级整包商品，请核对品名、规格及单位"
    chosen = options[0]
    p = chosen.packs[0].product
    if not p.supplier.strip():
        return None, f"销量前五中最低价商品「{p.name}」未展示商户，请人工核对"
    demand = Fraction(Decimal(line["qty"]))
    actual = chosen.supplied_for(line)
    note = ""
    if all(pack.product.purchase_label == "最近买过" for pack in chosen.packs):
        note += " · 最近买过，单位价在最低价上浮 5% 内"
    if abs(actual - demand) * 5 > demand:
        qty = number(Decimal(actual.numerator) / Decimal(actual.denominator))
        note += f" · 销量前五无 ±20% 内方案，改选最近整包 {qty}{line['unit']}"
    if line.get("best_effort") and any(not matches_pack(line, pack.product) for pack in chosen.packs):
        note += f" · 规格按可购整包 {p.spec}"
    pieces=check_pieces(line,p.name,p.spec,p.piece_labels)
    if pieces.warning:
        note += " · "+pieces.warning
    return chosen.signature, f"{category or '原单未分级'} · {p.quality or '未标等级'} · 月售 {p.sales} · 前五中按订货单位比价" + note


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

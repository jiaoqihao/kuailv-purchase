"""销售包装、内装和并列计量。全部数量使用 Fraction，金额单独使用 Decimal。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from fractions import Fraction
import re

from ..checkout import require
from ..device import Review
from ..packing import clean
from ..plan import number

WEIGHTS = {"g": 1, "克": 1, "公克": 1, "kg": 1000, "千克": 1000, "公斤": 1000, "斤": 500, "市斤": 500}
VOLUME = {"ml": 1, "毫升": 1, "l": 1000, "升": 1000}
CONTAINERS = {"袋", "包", "盒", "瓶", "桶", "箱", "件", "罐", "筐", "板", "组", "提", "卷", "份", "扎", "把"}
COUNTS = {"个", "只", "枚", "条", "粒", "片", "颗", "支", "根", "块", "张"}
UNITS = set(WEIGHTS) | set(VOLUME) | CONTAINERS | COUNTS
UNIT = "(?:" + "|".join(sorted(UNITS, key=lambda u: (-len(u), u))) + ")"
MEASURE = re.compile(r"(\d{1,7}(?:\.\d{1,6})?)(" + UNIT + r")")
TERM = re.compile(r"(\d{1,7}(?:\.\d{1,6})?)(" + UNIT + r")(?:装)?$")


def decimal(value: Fraction):
    value = Fraction(value)
    result = Decimal(value.numerator) / Decimal(value.denominator)
    require(Fraction(result) == value, "单位换算不能以有限小数表示")
    return result


def nstr(value):
    return number(decimal(value))


def _unit(text):
    return clean(text).lower().replace(" ", "")


@dataclass(frozen=True)
class Package:
    source: str
    amounts: dict[str, Fraction]
    outer: str
    inner: str
    pieces: int
    single: str = ""

    def convert(self, unit, count=1):
        unit = _unit(unit)
        require(type(count) is int and count > 0, "购买份数需要正整数")
        if unit == "份" and unit not in self.amounts:
            return Fraction(count)
        if unit in self.amounts:
            return self.amounts[unit] * count
        for factors in (WEIGHTS, VOLUME):
            if unit in factors:
                equivalents = {q * factors[u] / factors[unit] for u, q in self.amounts.items() if u in factors}
                if len(equivalents) == 1:
                    return equivalents.pop() * count
        raise Review(f"包装 {self.source} 不能确定每份的{unit}数")

    def info(self, count=1):
        result = dict(source=self.source, outer=self.outer, inner=self.inner, pieces=self.pieces,
                      single=self.single, count=count, totals={k: nstr(v*count) for k, v in self.amounts.items()})
        if WEIGHTS.keys() & self.amounts.keys():
            result["kg"] = nstr(self.convert("kg", count))
        return result


def title_unit_weight(pack, title):
    """把明确的标题净重与当前销售包装对应起来。"""
    if WEIGHTS.keys() & pack.amounts.keys() or len(pack.amounts) != 1:
        return pack, ""
    unit, count = next(iter(pack.amounts.items()))
    if unit not in CONTAINERS or count.denominator != 1:
        return pack, ""
    text = _unit(title or "")
    weights = [m for m in MEASURE.finditer(text) if m[2] in WEIGHTS]
    if len(weights) != 1:
        return pack, ""
    weight, = weights
    prefix, suffix = text[:weight.start()], text[weight.end():]
    if re.search(r"(?:约|近|不少于|不低于|至少|不超过|最多|[\d.×x*~～\-至–—])[(\[【]*$", prefix):
        return pack, ""
    explicit = re.match(r"/" + unit + r"(?:$|[)\]】]|装$)", suffix)
    single = unit in {"袋", "包"} and count == 1 and re.fullmatch(r"装?[)\]】]?", suffix)
    amount = Fraction(weight[1])
    if amount <= 0 or not (explicit or single):
        return pack, ""
    return (replace(pack, amounts={**pack.amounts, weight[2]: amount * count}),
            "按商品标题明确的净重和销售包装份数换算")


def parse_package(raw):
    require(isinstance(raw, str) and 0 < len(raw) <= 140, "缺少实际包装证据")
    text = _unit(raw).replace("✕", "×").replace("＊", "×")
    text = re.sub(r"(?<=\w)[x*](?=\d)", "×", text)
    text = re.sub(r"^(?:规格:|净含量:?|每份|约每份)", "", text)
    single = ""
    if "," in text:
        head, text = text.rsplit(",", 1)
        prior = MEASURE.match(head)
        require(prior and prior[2] in WEIGHTS and re.search("[一-龥]", head[prior.end():]),
                "多种互斥包装无法换算")
        single = prior[0]
    text = re.sub(r"\((\d+(?:\.\d+)?"+UNIT+r")(?:装)?\)$", r"/\1", text)
    parts = text.split("/")
    require(1 <= len(parts) <= 5 and all(parts), "无法确认包装层级")
    # 单一明确重量的“/根”表示每个销售份为一根，沿用“/1根”的计量校验。
    # 组合装、近似重量及多层包装不能据此推断根数。
    if len(parts) == 2 and parts[1] == "根" and not single and not _unit(raw).startswith("约"):
        weight = MEASURE.fullmatch(parts[0])
        if weight and weight[2] in WEIGHTS:
            parts[1] = "1根"
    outer = ""
    parallels = []
    for part in parts[1:]:
        if part in CONTAINERS:
            require(not outer or outer == part, "外包装单位冲突")
            outer = part
        else:
            parallels.append(part)
    levels = parts[0].split("×")
    require(1 <= len(levels) <= 5, "包装层级过多")
    if len(levels) == 2 and levels[0].isdigit() and TERM.fullmatch(levels[1]):
        levels = [levels[1], levels[0]+"份"]
    measures = {}
    multiplier = 1

    def put(unit, amount):
        require(amount > 0 and (unit not in measures or measures[unit] == amount), "包装标注存在冲突")
        require(unit in WEIGHTS or unit in VOLUME or amount.denominator == 1, "包装件数不是整数")
        measures[unit] = amount

    for index in range(len(levels) - 1, -1, -1):
        match = TERM.fullmatch(levels[index])
        require(match, "请核实实际销售包装 " + raw)
        q, unit = Fraction(match[1]), match[2]
        if index:
            require(unit in CONTAINERS | COUNTS and q.denominator == 1, "乘法规格的内包装数无法确认")
        put(unit, q * multiplier)
        if index:
            multiplier *= int(q)
    for desc in parallels:
        label = TERM.fullmatch(desc)
        require(label, "并列规格无效")
        put(label[2], Fraction(label[1]))
    if outer:
        put(outer, Fraction(1))
    for factors in (WEIGHTS, VOLUME):
        require(len({q * factors[k] for k, q in measures.items() if k in factors}) <= 1, "并列规格重量或容量不一致")
    return Package(raw, measures, outer, levels[0], multiplier, single)


def supplied(pack, line, count, *, planning=False):
    """实购只接受成交包装或原单明确的等量包装。销售份数假设限定在付款前。"""
    unit = _unit(line["unit"])
    try:
        return pack.convert(unit, count), ""
    except Review:
        if unit in CONTAINERS and line.get("spec"):
            original = parse_package(line["spec"])
            if original.outer == unit:
                match = next((key for key in original.amounts if key in WEIGHTS or key in VOLUME), "")
                if match:
                    try:
                        if original.convert(match) == pack.convert(match):
                            return Fraction(count), "按原规格等量换算"
                    except Review:
                        pass
        if planning and unit in {"袋", "包"}:
            other = "包" if unit == "袋" else "袋"
            if other in pack.amounts:
                return pack.convert(other, count), f"销售包装以{other}替代{unit}，请确认"
            if not pack.outer and pack.pieces == 1 and pack.amounts.keys() & WEIGHTS.keys():
                return Fraction(count), f"暂按每销售份1{unit}，付款前核对实际包装"
        raise

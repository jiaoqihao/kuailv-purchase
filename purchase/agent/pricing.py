"""只计算可核对的方案及差异。选择哪款商品由模型或用户决定。"""

from decimal import Decimal, ROUND_HALF_UP
from dataclasses import replace
from fractions import Fraction
import re

from ..checkout import require
from ..device import Review
from ..history import stamp
from ..plan import number
from ..piece_counts import check_pieces
from .checkpoint import event
from .packaging import CONTAINERS, MEASURE, WEIGHTS, decimal, nstr, parse_package, supplied
from .schemas import encode

DIFFERENCES = {"完全符合", "同品异名", "数量偏差", "品牌替代", "品种替代", "等级变化", "包装替代", "信息不足"}


def title_unit_weight(pack, title):
    """仅使用标题明确标注的单袋等净重，乘以销售规格中的袋数。"""
    text = str(title or "").lower().replace(" ", "")
    if WEIGHTS.keys() & pack.amounts.keys() or len(pack.amounts) != 1:
        return pack, ""
    unit, count = next(iter(pack.amounts.items()))
    if unit not in CONTAINERS or count.denominator != 1:
        return pack, ""
    weights = [(Fraction(n), u) for n, u in MEASURE.findall(text) if u in WEIGHTS]
    matches = list(re.finditer(r"(\d+(?:\.\d+)?)(kg|千克|公斤|市斤|斤|公克|克|g)/(" +
                               re.escape(unit) + r")", text))
    if len(weights) != 1 or len(matches) != 1:
        return pack, ""
    m = matches[0]
    if m.start() and text[m.start()-1] in "约近~～-至":
        return pack, ""
    amount = Fraction(m[1])
    if amount <= 0 or amount != weights[0][0] or m[2] != weights[0][1]:
        return pack, ""
    return replace(pack, amounts={**pack.amounts, m[2]: amount * count}), "按商品标题明确的每袋净重和销售包装份数换算"


def nearest(demand, size):
    ratio = Fraction(demand) / size
    lower = max(1, ratio.numerator // ratio.denominator)
    return min((lower, lower + 1), key=lambda n: (abs(n - ratio), -n))


def quote(line, card):
    require(card.get("stock") == "available", "商品未在售")
    pack = parse_package(card["package"])
    pack, title_warning = title_unit_weight(pack, card.get("title"))
    size, warning = supplied(pack, line, 1, planning=True)
    pieces = check_pieces(line,card["title"],card["package"],card.get("piece_labels") or ())
    require(not pieces.conflict,pieces.conflict)
    warning = " ".join(text for text in (warning,title_warning,pieces.warning) if text)
    if line["unit"] in CONTAINERS:
        specific = {Fraction(n)*WEIGHTS[u] for n, u in MEASURE.findall(
            (line.get("spec") or line.get("name", "")).lower().replace(" ", "")) if u in WEIGHTS}
        if len(specific) == 1 and WEIGHTS.keys() & pack.amounts.keys():
            requested = next(iter(specific))
            actual_size = pack.convert("g")/size
            require(requested * 4/5 <= actual_size <= requested * 6/5,
                    "每包装净含量与原单指定规格相差超过20%，请确认替代关系")
    demand = Fraction(line["qty"])
    price = Decimal(card["sale_price"])
    require(demand > 0 and size > 0 and price.is_finite() and price > 0 and price.as_tuple().exponent >= -2,
            "无效数量或包价")
    count = nearest(demand, size)
    require(count <= 9999, "销售份数超出范围")
    promotion = card.get("promotion", "")
    target_count=count
    limit=(card.get("stock_evidence") or {}).get("limit")
    if limit is not None:
        require(type(limit) is int and limit>0,"库存不足或不可购买")
        count=min(count,limit)
    limits = re.findall(r"(?:限购?|仅剩|剩余)\s*(\d+)(?:件|包|袋|份|组|瓶|箱|盒|桶)", promotion)
    require(limit is not None or not limits or count <= min(map(int, limits)), "超过可购数量或促销限购")
    if count<target_count:
        warning=(warning+" " if warning else "")+f"库存仅可购 {count} 份，需另选其他商品补足"
    actual = size * count
    deviation = actual - demand
    total = price * count
    rate = total / decimal(actual)
    return dict(candidate_id=card["candidate_id"], title=card["title"], supplier=card["supplier"],
                package=card["package"], pack_price=number(price), count=count, size=nstr(size),
                actual=nstr(actual), unit=line["unit"], ordered=line["qty"], delta=nstr(deviation),
                delta_percent=number((decimal(deviation)*100/decimal(demand)).quantize(Decimal("0.01"),
                                     rounding=ROUND_HALF_UP)), within=abs(deviation)*5 <= demand,
                total=number(total), unit_price=number(rate.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)),
                promotion=promotion, warning=warning, package_info=pack.info(count),piece_evidence=pieces.detail,
                detail_screen=(card.get("detail") or {}).get("screen",""),
                purchase_label=card.get("purchase_label",""), appearance=card.get("appearance",""),
                target_count=target_count, stock_limit=limit, shortage=count<target_count)


def calculate(line, cards):
    quotes, failures = [], {}
    for card in cards:
        try:
            quotes.append(quote(line, card))
        except (Review, ValueError) as exc:
            failures[card["candidate_id"]] = str(exc)
    if quotes:
        acceptable = [q for q in quotes if q["within"]]
        if not acceptable:
            closest = min(abs(Decimal(q["delta"])) for q in quotes)
            acceptable = [q for q in quotes if abs(Decimal(q["delta"])) == closest]
            if any(Decimal(q["delta"]) > 0 for q in acceptable):
                acceptable = [q for q in acceptable if Decimal(q["delta"]) >= 0]
        best = min(Decimal(q["total"]) for q in acceptable)
        for q in quotes:
            q["difference_to_lowest"] = number(Decimal(q["total"]) - best)
            q["quantity_preferred"] = q in acceptable
            q["blocked"] = ("实配超过需求的两倍，请展开其他规格或继续搜索小包装"
                            if Decimal(q["actual"]) > 2*Decimal(q["ordered"]) else "")
    return quotes, failures


def compare(catalog):
    catalog.quotes, failures = calculate(catalog.line, [
        c for k, c in catalog.cards.items() if k not in catalog.blocked])
    if getattr(catalog, "filled", None):
        for q in catalog.quotes:
            if Decimal(q["actual"]) > Decimal(q["ordered"]) * Decimal("1.2"):
                q["blocked"] = "分批补购超出缺口20%，请尝试更小包装"
    catalog.quoted = True
    result = {"quotes": catalog.quotes, "excluded": failures}
    with catalog.db:
        event(catalog.db, catalog.source, "比价", result, catalog.code)
    return result


def explore(catalog,queries,seen_specs,opened_specs,max_queries):
    """先排查其他包装。只约束证据覆盖范围，同用途及品质仍由采购员判断。"""
    result = catalog.compare()
    result["checked_queries"] = sorted(queries)
    result["opened_specs"] = sorted(opened_specs)
    for q in result["quotes"]:
        if q.get("blocked") or q["within"] or q["shortage"] or catalog.locked_id:
            continue
        same_offer=[other for other in result["quotes"] if other["title"]==q["title"] and
                    other["supplier"]==q["supplier"] and not other["shortage"] and
                    not other["blocked"] and other["within"]]
        if same_offer:
            q["blocked"]="同商品已有偏差在20%内的包装，请核对其他规格"
        elif len(queries)<min(2,max_queries):
            q["blocked"]="数量偏差超过20%，先自行换用同义词或另一搜索词，寻找更接近需求的包装"
        elif seen_specs and not opened_specs:
            q["blocked"]="有折叠报价且数量偏差超过20%，请先展开合适商品的规格"
    if any(q.get("blocked") for q in result["quotes"]):
        with catalog.db:
            event(catalog.db,catalog.source,"包装探索",result,catalog.code)
    return result


def choose(catalog, args):
    require(catalog.quoted, "选品前请先观察当前报价")
    key = args["candidate_id"]
    choices = [q for q in catalog.quotes if q["candidate_id"] == key and q["count"] == args["count"]]
    require(len(choices) == 1 and key not in catalog.blocked, "候选或份数不在已计算报价中")
    require(not choices[0].get("blocked"), choices[0].get("blocked", "报价不可用"))
    require(args["difference"] in DIFFERENCES and args["reason"].strip(), "选择需说明理由和差异")
    if getattr(catalog, "locked_id", None):
        require(key == catalog.locked_id, "已有加购或指定商品，禁止另选后重复添加")
    choice = dict(choices[0], reason=args["reason"], difference=args["difference"],
                  visual=args.get("visual",""), photos=getattr(catalog,"photo_index",[]),
                  observation_id=catalog.cards[key]["observation_id"])
    with catalog.db:
        catalog.db.execute("INSERT INTO agent_decisions VALUES(NULL,?,?,?,?)",
                           (catalog.source, catalog.code, stamp(), encode(choice)))
        event(catalog.db, catalog.source, "选品", choice, catalog.code)
    catalog.selected = choice
    return choice

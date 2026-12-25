"""只计算可核对的方案及差异。选择哪款商品由模型或用户决定。"""

from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction
from math import ceil
import re

from ..checkout import require
from ..cards import purchase_label
from ..device import Review
from ..history import stamp
from ..plan import CATEGORIES, number
from ..piece_counts import check_pieces, piece_weight_issue
from ..product_rules import RICE, fixed_rice, rice_name, title_issue
from .checkpoint import event
from .identity import norm, same_title
from .memory import _same_package, preferred_product, repeat_match
from .packaging import CONTAINERS, MEASURE, WEIGHTS, decimal, nstr, parse_package, supplied, title_unit_weight
from .schemas import encode
from .unit_bridge import carton_size, piece_count, single_bag, single_weight, size_text

DIFFERENCES = {"完全符合", "同品异名", "数量偏差", "品牌替代", "品种替代", "等级变化", "包装替代", "信息不足"}


def nearest(demand, size):
    ratio = Fraction(demand) / size
    lower = max(1, ratio.numerator // ratio.denominator)
    return min((lower, lower + 1), key=lambda n: (abs(n - ratio), -n))


class EstimateNeeded(Review):
    """已核实的销售包装缺内装个数。模型可补充每份估算，价格和份数仍由程序核算。"""


def _planned_size(line, card, pack, store, previous, estimate):
    carton = carton_size(pack, line, store, card["title"])
    if carton:
        return *carton, False, True
    if line["unit"] == "个" and single_bag(pack):
        labels = card.get("piece_labels") or ()
        stated = piece_count(pack, card["title"], labels, planning=True)
        if stated:
            return *stated, "估算" in stated[1], False
        require(not any(re.search(r"\d\s*个", v) for v in [card["title"], *labels]),
                "标注的件数有范围或条件，请先核实每袋个数")
        if previous and previous.get("unit") == "个" and re.fullmatch(r"[1-9]\d{0,5}", previous.get("size", "")):
            n = previous["size"]
            return Fraction(n), f"根据同店同款上次实购估算每袋{n}个，请核实本次内装", True, False
        require(single_weight(pack), "单袋未列净重或个数，请查看详情核实内装")
        if estimate is None:
            raise EstimateNeeded("可按同款单个大小与包装重量估算每袋个数")
        require(isinstance(estimate, str) and re.fullmatch(r"[1-9][0-9]{0,5}", estimate),
                "每袋估算个数须为正整数")
        return Fraction(estimate), f"模型估算每袋约{estimate}个，请核实本次内装", True, False
    return *supplied(pack, line, 1, planning=True), False, False


def quote(line, card, *, store=None, memory=(), estimate=None, fast=False):
    require(card.get("stock") == "available", "商品未在售")
    store = store or {}
    issue = ("" if fast else title_issue(line, card["title"], store)) or piece_weight_issue(
        line, card["title"], card["package"], card.get("piece_labels") or ())
    require(not issue, issue)
    pack = parse_package(card["package"])
    pack, title_warning = title_unit_weight(pack, card.get("title"))
    if not fast and fixed_rice(line, store):
        require(single_weight(pack) and pack.convert("kg") == 25, "指定款大米只采购每袋25kg")
    previous = repeat_match(memory, card)
    price = Decimal(card["sale_price"])
    require(price.is_finite() and price > 0 and price.as_tuple().exponent >= -2, "无效包价")
    if fast:
        carton_size_result = carton_size(pack, line, store, card["title"])
        stated_pieces = (piece_count(pack, card["title"], card.get("piece_labels") or ())
                         if line["unit"] == "个" else None)
        size, warning = carton_size_result or stated_pieces or supplied(pack, line, 1)
        estimated, carton = False, bool(carton_size_result)
    else:
        size, warning, estimated, carton = _planned_size(line, card, pack, store, previous, estimate)
    require(estimate is None or estimated and warning.startswith("模型估算"), "不得用模型估算覆盖已核实的包装")
    pieces = check_pieces(line,card["title"],card["package"],card.get("piece_labels") or ())
    require(not pieces.conflict,pieces.conflict)
    if fast:
        require(not pieces.warning, pieces.warning)
    warning = " ".join(text for text in (warning,title_warning,pieces.warning) if text)
    if line["unit"] in CONTAINERS and not carton:
        specific = {Fraction(n)*WEIGHTS[u] for n, u in MEASURE.findall(
            (line.get("spec") or line.get("name", "")).lower().replace(" ", "")) if u in WEIGHTS}
        if len(specific) == 1 and (fast or WEIGHTS.keys() & pack.amounts.keys()):
            requested = next(iter(specific))
            actual_size = pack.convert("g")/size
            if fast:
                require(requested == actual_size, "每包装净含量与原单指定规格不符")
            else:
                require(requested * 4/5 <= actual_size <= requested * 6/5,
                        "每包装净含量与原单指定规格相差超过20%，请确认替代关系")
    demand = Fraction(line["qty"])
    require(demand > 0 and size > 0, "无效数量")
    count = ceil(demand / size) if fast else nearest(demand, size)
    if fast and line["unit"] not in WEIGHTS:
        require(size * count == demand, "整包数量与原单计数规格不符")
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
    if estimated:
        require(estimate is None or count == 1, "仅凭模型推测时先选一份能接近需求的包装，多份请核实每袋个数")
        require(abs(deviation)*5 <= demand and count == target_count,
                "估算用量偏差超过20%或库存不足，请换用其他包装")
    total = price * count
    rate = total / decimal(actual)
    result = dict(candidate_id=card["candidate_id"], title=card["title"], supplier=card["supplier"],
                package=card["package"], pack_price=number(price), count=count, size=size_text(size),
                actual=nstr(actual), unit=line["unit"], ordered=line["qty"], delta=nstr(deviation),
                delta_percent=number((decimal(deviation)*100/decimal(demand)).quantize(Decimal("0.01"),
                                     rounding=ROUND_HALF_UP)), within=abs(deviation)*5 <= demand,
                total=number(total), unit_price=number(rate.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)),
                promotion=promotion, warning=warning, package_info=pack.info(count),piece_evidence=pieces.detail,
                quality=card.get("quality", ""), monthly_sales=card.get("monthly_sales", ""),
                detail_screen=(card.get("detail") or {}).get("screen",""),
                purchase_label=card.get("purchase_label",""), appearance=card.get("appearance",""),
                target_count=target_count, stock_limit=limit, shortage=count<target_count)
    if estimated:
        result["estimated"] = True
    if fast:
        result["fast"] = True
        return result
    preferred = preferred_product(memory)
    if (preferred and not estimated and same_title(preferred["product"], card["title"])
            and _same_package(preferred["spec"], card["package"])):
        result["manual_preferred"] = True
    if previous:
        result["repeat_source"] = "同店人工换购" if previous["corrected"] else "同店已成交"
    elif purchase_label([result["purchase_label"]]):
        result["repeat_source"] = "快驴最近买过" if result["purchase_label"] == "最近买过" else "快驴买过"
    return result


def calculate(line, cards, *, store=None, memory=(), estimates=None):
    quotes, failures = [], {}
    for card in cards:
        try:
            quotes.append(quote(line, card, store=store, memory=memory))
        except EstimateNeeded as exc:
            if estimates is None:
                failures[card["candidate_id"]] = str(exc)
            else:
                estimates.append(dict(candidate_id=card["candidate_id"], title=card["title"],
                                      package=card["package"], pack_price=card["sale_price"], hint=str(exc)))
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
        fixed = fixed_rice(line, store or {})
        if fixed:
            full = [q for q in quotes if not q["shortage"]]
            cheapest = min(Decimal(q["pack_price"]) for q in full or quotes)
        for q in quotes:
            q["difference_to_lowest"] = number(Decimal(q["total"]) - best)
            q["quantity_preferred"] = q in acceptable
            q["blocked"] = ("实配超过需求的两倍，请展开其他规格或继续搜索小包装"
                            if Decimal(q["actual"]) > 2*Decimal(q["ordered"]) else "")
            if fixed and (Decimal(q["pack_price"]) > cheapest or full and q["shortage"]):
                q["blocked"] = "指定款大米有足量更优报价，请优先选择实时报价较低的25kg装"
        # 只对同名、同供货商、有货的可比报价比较缺口，避免为省总价漏掉一斤。
        exact = {(q["title"], q["supplier"]) for q in quotes if q["delta"] == "0"
                 and not q.get("estimated") and not q["blocked"] and not q["shortage"]}
        for q in quotes:
            if q["delta"] != "0" and (q["title"],q["supplier"]) in exact and not q["shortage"]:
                q["quantity_preferred"] = False
        # 同款同商家用实际用量与总价比规格。临近断货或估算包装不作为淘汰其他报价的依据。
        cheapest_by_amount = {}
        for q in quotes:
            if q["blocked"] or q["shortage"] or q.get("estimated") or not q["supplier"]:
                continue
            key = (norm(q["title"]), norm(q["supplier"]), q["quality"], q["actual"])
            offer = (Decimal(q["total"]), q["package"])
            cheapest_by_amount[key] = min(offer, cheapest_by_amount.get(key, offer))
        for q in quotes:
            key = (norm(q["title"]), norm(q["supplier"]), q["quality"], q["actual"])
            cheaper = cheapest_by_amount.get(key)
            if (not q["blocked"] and not q["shortage"] and not q.get("estimated") and cheaper
                    and Decimal(q["total"]) > cheaper[0] and q["package"] != cheaper[1]):
                q["blocked"] = f"同款同量已有更低总价 ¥{cheaper[0]}"
        banana = "香蕉" in line.get("name", "")
        exact_banana = banana and any(q["delta"] == "0" and "香蕉" in q["title"]
                                     and not q["blocked"] and not q["shortage"] for q in quotes)
        if exact_banana:
            for q in quotes:
                if not q["blocked"] and not q["within"] and not q["shortage"] and "香蕉" in q["title"]:
                    q["blocked"] = "已有准确数量的香蕉报价，请优先选合适包装"
        grade = CATEGORIES.get(line.get("category"))
        ranks = {"同店人工换购": 0, "同店已成交": 1, "快驴最近买过": 2, "快驴买过": 2}
        # 在等级、采购量相近的报价里比较单位价。缺货、明显超量不拉低基准。
        lowest = {}
        for q in quotes:
            if q["quantity_preferred"] and not q["shortage"] and not q["blocked"]:
                group = (q["quality"], Decimal(q["delta"]) < 0)
                rate = Decimal(q["unit_price"])
                lowest[group] = min(rate, lowest.get(group, rate))
        for q in quotes:
            reference = lowest.get((q["quality"], Decimal(q["delta"]) < 0))
            q["repeat_preferred"] = bool(q.get("repeat_source") and reference is not None
                                         and Decimal(q["unit_price"]) <= reference * Decimal("1.05"))
        def sales(q):
            m = re.search(r"(\d+(?:\.\d+)?)(万)?", q["monthly_sales"]) if banana else None
            return Decimal(m[1]) * (10000 if m[2] else 1) if m else 0

        quotes.sort(key=lambda q: (bool(q["blocked"]), q["shortage"], not q["quantity_preferred"],
                                   not q.get("manual_preferred"),
                                   Decimal(q["delta"]) < 0,
                                   bool(grade and q["quality"] != grade),
                                   ranks.get(q.get("repeat_source"), 3) if q["repeat_preferred"] else 3,
                                   Decimal(q["unit_price"]), Decimal(q["total"]), -sales(q), abs(Decimal(q["delta"]))))
    return quotes, failures


def compare(catalog):
    estimates = []
    current = getattr(catalog, "current_prices", None)
    catalog.quotes, failures = calculate(catalog.line, [
        c for k, c in catalog.cards.items() if k not in catalog.blocked and (current is None or k in current)],
        store=getattr(catalog, "store", None), memory=getattr(catalog, "memory", ()), estimates=estimates)
    catalog.estimate_options = [q for q in estimates if q["candidate_id"] in catalog.visible
                                and not catalog.locked_id and not catalog.filled]
    # 已加购的估算商品若重新报价，需保持原计划的包装、数量和包价。
    selected = catalog.selected or {}
    key = catalog.locked_id
    for q in catalog.quotes:
        if key == q["candidate_id"] and q.get("blocked", "").startswith(("同款同量", "已有准确数量的香蕉")):
            q["blocked"] = ""
    if key and key == selected.get("candidate_id") and (selected.get("estimated") or
                                                       catalog.line.get("unit") == "个"):
        for q in catalog.quotes:
            if q["candidate_id"] == key and any(q[k] != selected.get(k) for k in
                    ("title", "package", "size", "count", "pack_price")):
                q["blocked"] = "当前包装或报价与已加购的计划不符，请核实购物车"
    if getattr(catalog, "filled", None):
        for q in catalog.quotes:
            if Decimal(q["actual"]) > Decimal(q["ordered"]) * Decimal("1.2"):
                q["blocked"] = "分批补购超出缺口20%，请尝试更小包装"
    catalog.quoted = True
    result = {"quotes": catalog.quotes, "excluded": failures}
    if catalog.estimate_options:
        result["estimate_options"] = catalog.estimate_options
    with catalog.db:
        event(catalog.db, catalog.source, "比价", result, catalog.code)
    return result


def fast_compare(catalog):
    quotes, failures = [], {}
    current = catalog.current_prices
    for key, card in catalog.cards.items():
        if key in catalog.blocked or current is not None and key not in current:
            continue
        try:
            offer = quote(catalog.line, card, store=catalog.store, fast=True)
        except (Review, ValueError) as exc:
            failures[key] = str(exc)
        else:
            quotes.append(dict(offer, blocked="", difference_to_lowest=None))
    catalog.quotes, catalog.quoted = quotes, True
    return {"quotes": quotes, "excluded": failures}


def explore(catalog,queries,seen_specs,opened_specs,max_queries):
    """先排查其他包装。只约束证据覆盖范围，同用途及品质仍由采购员判断。"""
    result = catalog.compare()
    result["checked_queries"] = sorted(queries)
    result["opened_specs"] = sorted(opened_specs)
    if fixed_rice(catalog.line, getattr(catalog, "store", {})) and not catalog.locked_id:
        found = {rice_name(q["title"]) for q in result["quotes"]}
        missing = [n for n in RICE if n not in found and n not in queries]
        if missing:
            for q in result["quotes"]:
                q["blocked"] = "先核实另一款指定米的价格，请搜索" + missing[0]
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
    if any(q["candidate_id"] == key for q in getattr(catalog, "estimate_options", [])):
        require("estimated_size" in args, "请在 selection.estimated_size 填写估算每袋个数的正整数字符串")
    if "estimated_size" in args:
        require(not catalog.locked_id and key in catalog.visible and
                any(q["candidate_id"] == key for q in getattr(catalog,"estimate_options",[])),
                "只能对本屏待估算的单袋商品估算")
        q = quote(catalog.line, catalog.visible[key], store=catalog.store, memory=catalog.memory,
                  estimate=args["estimated_size"])
        require(q["count"] == args["count"], f"按估算应购买{q['count']}份，请核对销售份数")
        choices = [dict(q, blocked="", quantity_preferred=False, difference_to_lowest=None)]
    require(len(choices) == 1 and key not in catalog.blocked, "候选或份数不在已计算报价中")
    require(not choices[0].get("blocked"), choices[0].get("blocked", "报价不可用"))
    require(args["difference"] in DIFFERENCES and args["reason"].strip(), "选择需说明理由和差异")
    if getattr(catalog, "locked_id", None):
        require(key == catalog.locked_id, "已有加购或指定商品，禁止另选后重复添加")
    choice = dict(choices[0], reason=args["reason"], difference=args["difference"],
                  visual=args.get("visual",""), photos=getattr(catalog,"photo_index",[]),
                  observation_id=catalog.cards[key]["observation_id"])
    if choice.get("estimated"):
        choice["difference"] = "包装替代"
    with catalog.db:
        catalog.db.execute("INSERT INTO agent_decisions VALUES(NULL,?,?,?,?)",
                           (catalog.source, catalog.code, stamp(), encode(choice)))
        event(catalog.db, catalog.source, "选品", choice, catalog.code)
    catalog.selected = choice
    return choice

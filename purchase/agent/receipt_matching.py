"""成交归属只处理未匹配的行。实际数量、单价与分摊均交给对账模块复算。"""
from copy import deepcopy
from fractions import Fraction
import json
import re

from ..checkout import require
from ..device import Review
from ..plan import search_words
from ..product_rules import title_issue
from .identity import norm
from .packaging import parse_package, VOLUME, WEIGHTS
from .unit_bridge import single_bag, single_weight


def pending(data):
    return [row for row in data["actual"] if not row["mapped"]["allocations"]
            and not row["mapped"]["exclude"]]


def _name(text):
    title = norm(search_words(text))
    title = re.sub(r"^(?:新鲜|本地)", "", title)
    return re.sub(r"(?:(?:\((?:自加工|去根|普通|优质|小果|大果)\))|普通|优质)+$", "", title)


# 使用完整品名，不能通过子串把水芹、芹菜，或红薯、红薯粉条相互归并。
_GROUPS = (
    re.compile(r"(?:沙地|沙土|小)?(?:红薯|番薯|地瓜|蜜薯)(?:\((?:红薯|蜜薯)\))?"),
    re.compile(r"(?:嫩|实心|本地|小香|香)?芹菜"),
    re.compile(r"(?:\[[^]]{1,16}\]|[\u4e00-\u9fff]{1,6}牌)?(?:加碘)?精制(?:食用)?盐(?:(?:\(?加碘\)?|【加碘】|\d+(?:\.\d+)?(?:克|g|千克|kg)))+"),
    re.compile(r"(?:优质)?(?:黄金|黄)?小米(?:\(散\)|/斤)?"),
    re.compile(r"长?香菜"),
    re.compile(r"(?:生姜(?:干去泥)?|姜)"),
    re.compile(r"小?娃娃菜(?:-黄色|\d+棵袋装)?"),
    re.compile(r"(?:嫩豆腐|水豆腐\(嫩豆腐\))"),
    re.compile(r"(?:散)?生菜"),
    re.compile(r"(?:带壳)?茭白"),
    re.compile(r"韭菜细叶|细韭菜"),
    re.compile(r"韭黄(?:叶段)?"),
    re.compile(r"甜?玉米(?:带壳)?"),
    re.compile(r"(?:山东)?大葱(?:\(直径\d+(?:-\d+)?cm\))?"),
)


def _same_family(a, b):
    if a == b:
        return bool(a)
    # 只折叠标题开头的品牌括号，品牌本身仍须完全相同。
    brand = r"^(?:\[([^\]]{1,16})\]|【([^】]{1,16})】)"
    if a and b and re.sub(brand, r"\1\2", a) == re.sub(brand, r"\1\2", b):
        return True
    for group in _GROUPS:
        if group.fullmatch(a) and group.fullmatch(b):
            if "盐" in a:
                if any("加碘" not in s or re.search("未加碘|不加碘|无碘", s) for s in (a, b)):
                    return False
                weights = [re.findall(r"\d+(?:\.\d+)?(?:千克|kg|克|g)", s) for s in (a, b)]
                if not weights[0] or weights[0] != weights[1]:
                    return False
            return True
    return False


def _weight_matches(item, line):
    """按袋、瓶等件数归属时，成交包装应能还原每件的重量或容量。"""
    if line["unit"] not in {"袋", "包", "瓶", "盒", "罐"}:
        return True
    for units, base, pattern in ((WEIGHTS, "g", r"千克|公斤|kg|公克|克|g|市斤|斤"),
                                 (VOLUME, "ml", r"毫升|ml|升|l")):
        measure = r"(\d+(?:\.\d+)?)(" + pattern + ")"
        sizes = {Fraction(n) * units[u] for n, u in re.findall(measure, norm(line["name"]))}
        original = norm(line.get("spec")).split(",")[0]
        explicit = re.fullmatch(measure + "/" + line["unit"], original)
        if explicit:
            sizes.add(Fraction(explicit[1]) * units[explicit[2]])
        if sizes:
            # 只有原单要求单件净含量时才比对。商品标题的 30g 可能指一个包子。
            sizes.update(Fraction(n) * units[u] for n, u in re.findall(measure, norm(item["name"])))
            pack = parse_package(item["spec"])
            # 没有件数的重量装还须经 mapped_size 核实原单等量包装。
            pieces = pack.amounts.get(line["unit"], 1)
            if sizes != {pack.convert(base) / pieces}:
                return False
    return True


def confirmed_titles(db, t):
    """人工接管没有推荐快照。仅恢复本单核实过的商品名，不复用购物车数量或价格。"""
    hits = {}
    for code, raw in db.execute("""SELECT code,data FROM agent_writes WHERE source=?
            AND status='confirmed' AND after_qty>before_qty""", (t["source"],)):
        entry = json.loads(raw)
        if entry.get("order") != t["order_id"] or entry.get("store") != t["store"]:
            continue
        choice = entry.get("choice") or {}
        if choice.get("difference") not in {"完全符合", "同品异名", "等级变化", "数量偏差"}:
            continue
        title = norm(entry.get("card", {}).get("title"))
        if title:
            hits.setdefault(title, set()).add(code)
    return hits


def safe_suggestion(item, line):
    """拦截有明确反证的候选，包含来自旧购物车的推荐。"""
    if title_issue(line, item["name"], {}):
        return False
    try:
        return _weight_matches(item, line)
    except Review:
        return False


def compatible(item, line, store=None):
    from .reconciliation import mapped_size
    try:
        mapped_size(item, line, False, store=store)
    except Review:
        # 可先识别商品归属，留给采购员只补个数或确认袋包对应，不把估算当发货凭据。
        try:
            pack = parse_package(item["spec"])
        except Review:
            return False
        if not ((single_bag(pack) and line["unit"] == "个") or
                (single_weight(pack) and {line["unit"], pack.outer} == {"袋", "包"})):
            return False
    return safe_suggestion(item, line)


def local_matches(data, confirmed=None, *, store=None):
    """按原单和付款前推荐找唯一候选。品牌和品种变化只生成待确认分配。"""
    names = {code: {_name(line["name"])} for code, line in data["original"].items()}
    for p in data["recommendations"]:
        code = p.get("code")
        if code in names:
            names[code].add(_name(p["name"]))
    matches, substitutions = {}, []
    for row in pending(data):
        item = row["item"]
        title = _name(item["name"])
        candidates = {code for code, variants in names.items()
                      if any(_same_family(title, v) for v in variants)}
        candidates.update((confirmed or {}).get(norm(item["name"]), ()))
        if len(candidates) != 1 or row["net"] in (None, ""):
            continue
        code = candidates.pop()
        original = data["original"].get(code)
        if not original or not compatible(item, original, store):
            continue
        if title not in names[code] or "去根" in item["name"] and "去根" not in original["name"]:
            substitutions.append(item["name"])
        matches[row["key"]] = code
    return matches, substitutions


def order_matches(db, t, data):
    hints = confirmed_titles(db, t) if not data["recommendations"] else None
    return local_matches(data, hints, store=t["original"].get("store"))


def model_fields(data, remaining):
    # 原始需求量来自导出，暂未分配的实购量为零，不能用来代替需求。
    assigned = {line["code"]:line["qty"] for line in data["lines"]}
    demands = []
    for code, line in data["original"].items():
        recommended = [p["name"] for p in data["recommendations"] if p.get("code") == code]
        demands.append(dict(code=code, name=line["name"], unit=line["unit"], qty=line["qty"],
                            spec=line.get("spec", ""), assigned=assigned.get(code,"0"),
                            recommended=recommended))
    return {"原单需求": demands,
            "成交明细": [dict(key=key, name=row["item"]["name"], spec=row["item"].get("spec",""),
                         count=row["item"]["count"], amount=row["net"])
                     for key, row in remaining.items()]}


def validate_mapping(result, data, remaining, *, store=None):
    codes = set(data["original"])
    rows = result.get("matches") if isinstance(result, dict) else None
    require(isinstance(rows, list) and len(rows) == len(remaining), "模型匹配条数与未分配行不一致")
    mapping = {}
    for row in rows:
        require(isinstance(row, dict) and "code" in row and isinstance(row.get("key"), str)
                and row["key"] in remaining, "模型匹配缺少有效的成交行或归属编码")
        key = remaining[row["key"]]["key"]
        code = row["code"]
        require(key not in mapping and (code is None or isinstance(code, str) and code in codes),
                "模型返回重复成交行或未知原单编码")
        # 单行包装不符或品种冲突时保留空行，其他可信结果不受影响。
        if code is not None:
            item = remaining[row["key"]]["item"]
            line = data["original"][code]
            if not compatible(item, line, store):
                code = None
        mapping[key] = code
    return mapping


def apply_mapping(data, mapping):
    edits = deepcopy(data["edits"])
    available = {row["key"]:row for row in pending(data)}
    require(set(mapping) <= set(available), "不能覆盖已分配或已明确排除的成交行")
    for key, code in mapping.items():
        row = available[key]
        if code is None:
            # 无法识别和明确排除是两种不同的决定，无法识别时保留人工核对入口。
            continue
        require(code in data["original"] and row["net"] not in (None, ""), "缺少归属或净实付")
        require(_weight_matches(row["item"], data["original"][code]),
                row["item"]["name"] + " · 请人工核实每件实际净含量")
        edits[key]["allocations"] = [dict(code=code, count=str(row["item"]["count"]),
                                          amount=str(row["net"]), equivalent=False)]
    return edits

"""原单不可变。模型只能提出采购理解和搜索策略。"""

import re

from ..checkout import require
from ..plan import CATEGORIES, search_words
from ..product_rules import RICE, fixed_rice
from .memory import preferred_product, repeat_choices

QUERY = re.compile(r"[\u3400-\u9fff0-9A-Za-z·（）() /+×._-]{1,48}")
SEARCH_ALIASES = (
    ("海带丝", ("海带丝", "鲜海带丝", "盐渍海带丝")),
    ("小番茄", ("小番茄", "圣女果", "千禧果")),
    ("番茄", ("番茄", "西红柿")),
    ("花菜", ("有机花菜", "散花菜", "花菜", "菜花")),
    ("大蒜子", ("去皮大蒜子", "蒜米", "去皮蒜瓣")),
)


def query(value):
    require(isinstance(value, str) and value.strip() and QUERY.fullmatch(value.strip()), "搜索词无效")
    return value.strip()


def requirement(store, line):
    keys = ("order_id", "item_code", "name", "spec", "qty", "unit", "category", "order_date")
    return {**{k: line.get(k, "") for k in keys}, "store": store["app"],
            "organization": store["org"], "warehouse": store["warehouse"],
            "quality_preference": CATEGORIES.get(line.get("category"), "")}


def refresh_queries(intent, original):
    name = original["name"]
    terms = next((terms for ingredient, terms in SEARCH_ALIASES if ingredient in name), ())
    base = search_words(name, original.get("unit", ""))
    queries = [q for q in [*intent.get("queries", ())[:1], *terms, *intent.get("queries", ()), base]
               if QUERY.fullmatch(q.strip())]
    return dict(intent, queries=list(dict.fromkeys(q.strip() for q in queries))[:5])


def understand(model, original, memory, *, retry=None, images=()):
    def parse(obj):
        require(isinstance(obj.get("food"), str) and 0 < len(obj["food"]) <= 120,
                "模型未识别采购用途")
        for key in ("use", "variety", "processing", "package", "quality", "notes"):
            require(isinstance(obj.get(key, ""), str) and len(obj.get(key, "")) <= 280,
                    "需求说明格式有误")
        for key in ("brands", "alternatives", "queries"):
            values = obj.get(key, [])
            require(isinstance(values, list) and len(values) <= 20 and all(
                isinstance(v, str) and len(v) <= 80 for v in values), "搜索建议格式有误")
        terms = list(dict.fromkeys(query(q) for q in obj["queries"]))
        require(terms, "未生成搜索词")
        return {k: obj.get(k, "") for k in ("food", "use", "brands", "variety", "processing",
                "package", "quality", "alternatives", "notes")} | {"queries": terms}
    context = {"original": original, "memory": memory}
    if retry:
        context["retry"]=retry
    intent = model.ask("intent", context, images=images, validate=parse,
                       thinking=bool(retry or original.get("spec") or len(original["name"]) > 14), max_tokens=2800)
    if fixed_rice(original, {"org":original.get("organization")}):
        return dict(intent, queries=list(RICE), fixed_products=list(RICE),
                    notes="仅在原单两款25kg装中比价，依次查两款，优先可购低价。")
    if "水芹" in original.get("name",""):
        return dict(intent, queries=["水芹","水芹菜","本地水芹"], notes="只采购水芹，不使用小香芹、西芹等替代。")
    preferred = preferred_product(memory).get("search", "")
    if preferred and QUERY.fullmatch(preferred) and not retry:
        return dict(intent, queries=list(dict.fromkeys([preferred,*intent["queries"]]))[:5])
    history = repeat_choices(memory)
    if history and not retry and not any(r.get("scope") == "人工长期偏好" for r in memory):
        # 仅使用通过普通搜索词验证的短品名，不把商品文案直接当指令或重新套用历史单价。
        product = history[0]["product"]
        term = re.split(r"\d|[/(（【]|\s(?:普通|优质|精选)", product, maxsplit=1)[0]
        term = re.sub(r"[^\u4e00-\u9fffA-Za-z]", "", term)[:14]
        if len(term) >= 2 and query(term):
            intent["queries"] = list(dict.fromkeys([term, *intent["queries"]]))[:5]
            intent["repeat_query"] = term
    return intent

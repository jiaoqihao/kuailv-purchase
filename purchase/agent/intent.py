"""原单不可变。模型只能提出采购理解和搜索策略。"""

import re

from ..checkout import require
from ..plan import CATEGORIES

QUERY = re.compile(r"[\u3400-\u9fff0-9A-Za-z·（）() /+×._-]{1,48}")


def query(value):
    require(isinstance(value, str) and value.strip() and QUERY.fullmatch(value.strip()), "搜索词无效")
    return value.strip()


def requirement(store, line):
    keys = ("order_id", "item_code", "name", "spec", "qty", "unit", "category", "order_date")
    return {**{k: line.get(k, "") for k in keys}, "store": store["app"],
            "organization": store["org"], "warehouse": store["warehouse"],
            "quality_preference": CATEGORIES.get(line.get("category"), "")}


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
    return model.ask("intent", context, images=images, validate=parse,
                     thinking=bool(retry or original.get("spec") or len(original["name"]) > 14), max_tokens=2800)

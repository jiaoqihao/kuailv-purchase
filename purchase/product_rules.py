"""两项已明确的原单品种要求，对模型建议和历史经验也生效。"""
import re
from .piece_counts import compact

RICE = ("皇家粮仓金丰年珍珠米", "悦享东北大米")


def fixed_rice(line, store):
    name = compact(line.get("name"))
    return (store.get("org") == "新区万枫综合体" and
            (line.get("item_code") == "090010017" or all(word in name for word in RICE)))


def rice_name(title):
    text = re.sub(r"[\[\]【】·]", "", compact(title)).lower()
    matches = [name for name in RICE if text.startswith(name)]
    if len(matches) != 1:
        return ""
    suffix = text[len(matches[0]):]
    return matches[0] if re.fullmatch(r"(?:(?:25(?:\.0+)?(?:kg|千克|公斤)|50斤)(?:/袋)?|普通|优质)*", suffix) else ""


def title_issue(line, title, store):
    name = compact(line.get("name"))
    candidate = compact(title)
    if "水芹" in name and ("水芹" not in candidate or re.search(r"香芹|西芹|旱芹|饺子|水饺|馄饨", candidate)):
        return "原单要求水芹，只选明确标注水芹的商品，不用香芹或其他芹菜代替"
    if fixed_rice(line, store) and not rice_name(title):
        return "该店大米仅允许皇家粮仓金丰年珍珠米或悦享东北大米，每袋25kg"
    return ""

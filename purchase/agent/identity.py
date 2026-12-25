"""跨屏身份、包装行和实际成交商品的确定性比对。"""

from __future__ import annotations

from decimal import Decimal
from hashlib import sha256
import re

from ..checkout import require
from ..badges import control_badge, recent_badge
from ..packing import clean, sku_for
from ..plan import fingerprint, number
from ..plus import plus_centers

# 用于寻找页面本来展示的规格行。具体包装由 packaging 独立解析。
MEASURE = re.compile(r"\d+(?:\.\d+)?\s*(?:市斤|斤|公斤|千克|克|kg|g|毫升|升|ml|l|只|个|枚|袋|包|件|箱|桶|盒|瓶|罐|份|板|组|条|支|把|颗|扎)", re.I)
NOT_FOR_SALE = re.compile(r"已?售罄|已下架|缺货|补货中|售完|停售|暂不可购")
PRICE = re.compile(r"(?:共|整包价|包价|售价)?[¥￥]?(\d{1,7}(?:\.\d{1,2})?)(?:元)?")
BRAND = re.compile(r"^[\[【]([^\]】]+)[\]】]\s*(.+)$")


def norm(value):
    return clean(str(value or "")).replace(" ", "").casefold()


def same_title(a, b):
    a, b = norm(a), norm(b)
    if a == b:
        return bool(a)
    m, n = BRAND.match(a), BRAND.match(b)
    if m and n:
        return m[2] == n[2] and m[1].split("·")[-1] == n[1].split("·")[-1]
    return bool(m and m[2] == b or n and n[2] == a)


def evidence_key(card):
    if card.get("product_id") and card.get("spec_id"):
        return ["platform", card["product_id"], card["spec_id"], norm(card["supplier"])]
    return ["visible", norm(card["title"]), norm(card["package"]), norm(card.get("supplier")),
            norm(card.get("monthly_sales")).removeprefix("月售"), norm(card.get("quality"))]


def same_product(a, b):
    if any(a.get(k) and b.get(k) and norm(a[k]) != norm(b[k])
           for k in ("product_id", "spec_id", "supplier", "quality")):
        return False
    if all(a.get(k) and b.get(k) for k in ("product_id", "spec_id")):
        return norm(a.get("package")) == norm(b.get("package"))
    return evidence_key(a) == evidence_key(b)


def _cart_display_name(list_title, cart_title):
    # 快驴列表的颗型说明可能在购物车被替换成“原包”。保留核心品名及等级。
    sized = re.fullmatch(r"(.+)\([小中大]颗\)(普通|优质|尖货)?", norm(list_title))
    wrapped = re.fullmatch(r"(.+)原包(普通|优质|尖货)?", norm(cart_title))
    return bool(sized and wrapped and sized.groups() == wrapped.groups())


def matches_row(card, row, *, clicked=False):
    """缺商户或标题简写必须有本单已验证操作、包装和价格证据补强。"""
    if norm(card["package"]) != norm(row.spec):
        return False
    if row.supplier and card["supplier"] and norm(card["supplier"]) != norm(row.supplier):
        return False
    if norm(card["title"]) == norm(row.name) and row.supplier and card["supplier"]:
        return True
    return bool(clicked and (same_title(card["title"], row.name) or _cart_display_name(card["title"], row.name))
                and row.price is not None
                and Decimal(card["sale_price"]) == row.price)


def sku(card):
    return sku_for(card["title"], card["supplier"], card["package"])


def _row_price(frame, spec, price):
    """同一水平行的包价优先，避免把单位价、划线价或隔行金额用作售价。"""
    row = sorted((n for n in frame.nodes if abs(n.center[1] - spec.center[1]) < frame.width * .036
                  and n.center[0] > spec.center[0]), key=lambda n: n.center[0])
    values = [(i, clean(n.text)) for i, n in enumerate(row)]
    explicit = [n for n in row if re.match(r"^(?:共[¥￥]|整包价|包价|售价)", clean(n.text))]
    if explicit:
        return [n for n in explicit if (m := PRICE.fullmatch(clean(n.text))) and Decimal(m[1]) == price]
    # 首个现价旁可能同时出现灰色参考价，单位价有 /单位 后缀。
    for i, label in values:
        if label == "¥" and i + 1 < len(row):
            label = clean(row[i+1].text)
            i += 1
        elif not label.startswith("¥"):
            continue
        m = PRICE.fullmatch(label)
        if not m:
            continue
        per = clean(row[i+1].text) if i + 1 < len(row) else ""
        if per.startswith("/") and per[1:] in {"斤", "kg", "千克", "公斤", "克", "升"}:
            if norm(spec.text) != "1" + norm(per[1:]):
                return []
        return [row[i]] if Decimal(m[1]) == price else []
    return []


def plus_point(frame, image, spec):
    y = spec.center[1]
    require(.10 * frame.height < y < .92 * frame.height, "规格行靠近屏幕边缘，请滚动")
    buttons = [n for n in frame.nodes if clean(n.text) in {"+", "增加", "加购", "加入购物车"}
               and n.center[0] > max(frame.width * .72, spec.bounds[2])
               and abs(n.center[1] - y) < frame.width * .024]
    if buttons:
        require(len(buttons) == 1 and buttons[0].enabled, "加号不唯一或已禁用")
        return buttons[0].center
    points = plus_centers(image, y)
    require(len(points) == 1 and points[0][0] > spec.bounds[2], "没有核验到该行唯一的橙色加号")
    return points[0]


def _sales_below(frame, title, sales):
    gap = sales.center[1] - title.center[1]
    return sales.text.startswith("月售") and 0 < gap <= frame.height * .09


def observed_title_index(seen, card):
    """同名商品或标签共存时，使用当前卡片的独立销量行来消歧。"""
    frame = seen.frame
    nodes = frame.nodes
    title = norm(card["title"])
    if not title:
        return None
    matches = [i for i, node in enumerate(nodes) if norm(node.text) == title]
    if len(matches) == 1:
        return matches[0]
    evidence = {i for i in card["evidence"] if type(i) is int and 0 <= i < len(nodes)}
    matches = [i for i in matches if i in evidence]
    sales = norm(card.get("monthly_sales")).removeprefix("月售")
    if sales:
        labels = [nodes[i] for i in evidence if nodes[i].text.startswith("月售")
                  and norm(nodes[i].text).removeprefix("月售") == sales]
        if len(labels) != 1:
            return None
        label, = labels
        matches = [i for i in matches if _sales_below(frame, nodes[i], label)]
    return matches[0] if len(matches) == 1 else None


def substantiate(seen, card):
    """模型读图提出商品身份。校验原文、空间关联及价格后才构成可购买的报价。"""
    frame, image = seen.frame, seen.image
    nodes = frame.nodes
    require(seen.view["page"] in {"results", "spec", "detail"}, "非商品页")
    require(card["title"] and "…" not in card["title"] and "..." not in card["title"], "标题不完整")
    require(card["stock"] == "available", "已售罄" if card["stock"] == "sold_out"
            else "请展开选规格或全部规格以核实库存和整包价")
    require(re.fullmatch(r"\d{1,7}(?:\.\d{1,2})?", card["sale_price"]) and Decimal(card["sale_price"]) > 0,
            "未读到可核对的整包价")
    price = Decimal(card["sale_price"])
    evidence = {i for i in card["evidence"] if type(i) is int and 0 <= i < len(nodes)}
    require(not any(NOT_FOR_SALE.search(nodes[i].text) for i in evidence), "该商品已售罄或正在补货")
    title_index = observed_title_index(seen, card)
    require(title_index is not None, "标题未唯一定位，需查看商品详情")
    title = nodes[title_index]
    sales_nodes = [n for n in nodes if n.text.startswith("月售")]
    next_heading = min((n.center[1] for n in nodes if n.center[1] > title.center[1]
                        and norm(n.text) == norm(title.text)
                        and not any(s.center[1] == n.center[1] for s in sales_nodes)
                        and any(_sales_below(frame, n, s) for s in sales_nodes)), default=frame.height)
    spec_text = norm(card["package"])
    matches = []
    for i, node in enumerate(nodes):
        text = norm(node.text)
        if (not MEASURE.match(text) or text not in spec_text or not title.center[1] < node.center[1] < next_heading
                or node.center[1] - title.center[1] >= frame.height * .58):
            continue
        if i not in evidence and not (card["box"][1] <= node.center[1] <= card["box"][3]):
            continue
        prices = _row_price(frame, node, price)
        if len(prices) == 1:
            matches.append((i, prices[0]))
    require(len(matches) == 1, "未核对到唯一的包装行和实际整包价")
    idx, price_node = matches[0]
    spec = nodes[idx]
    # 折叠后的商品跨卡引用、截断的第二张卡片均不能借用第一张的商品名。
    others = {norm(c["title"]) for c in seen.view["cards"] if norm(c["title"]) != norm(card["title"])}
    require(not any(title.center[1] < n.center[1] < spec.center[1] and norm(n.text) in others
                    for n in nodes), "报价与商品标题跨卡，请展开后重新观察")
    for field in ("product_id", "spec_id"):
        if card.get(field):
            require(any(card[field] == nodes[i].text or
                        re.fullmatch(r"(?:SKU|货号|商品编号|规格编号)[:：]?\s*" + re.escape(card[field]),
                                     nodes[i].text, re.I) for i in evidence), "平台商品编号没有证据")
    supplier = clean(card.get("supplier", ""))
    if supplier:
        require(any(norm(n.text) in {norm(supplier), "供应商:"+norm(supplier)}
                    and (i in evidence or title.center[1] <= n.center[1] <= spec.center[1] + frame.height * .28)
                    for i, n in enumerate(nodes)), "商户没有观察证据")
    require(supplier or card.get("product_id") or card.get("monthly_sales"),
            "商户缺失且没有可补强的商品证据")
    if card.get("monthly_sales"):
        sales = norm(card["monthly_sales"]).removeprefix("月售")
        require(any(norm(n.text).removeprefix("月售") == sales and "月售" in n.text
                    and title.center[1] <= n.center[1] <= spec.center[1] for n in nodes),
                "月销量证据与卡片不一致")
    point = plus_point(frame, image, spec)
    from .stock import stock_limit
    from ..piece_counts import pack_labels
    from .photos import describe
    limit = stock_limit({i:(n.text,n.bounds) for i,n in enumerate(nodes)},idx,frame.width)
    label=control_badge(frame,title,spec)
    if not label:
        if not hasattr(seen,"title_badges"):
            seen.title_badges={}
        k=title.bounds[1]
        if k not in seen.title_badges:
            seen.title_badges[k]=recent_badge(image,k)
        label=seen.title_badges[k]
    crop = image.crop((0, max(0, title.bounds[1]), int(frame.width * .28),
                       min(frame.height, title.bounds[1]+int(frame.width*.28)))).resize((16, 16))
    descriptions = [n.text for n in nodes[title_index:idx] if n.text and
                    re.search(r"包装|加工|独立|真空|袋装|盒装|散装|桶装|瓶装|切块|去皮|整切", n.text)]
    return dict(card, title=clean(title.text), supplier=supplier, package=clean(spec.text),
                observed_package=card["package"], sale_price=number(price),
                observation_id=seen.id, screenshot=seen.digest, product_image=sha256(crop.tobytes()).hexdigest(),
                spec_index=idx, price_index=nodes.index(price_node), title_index=title_index, plus=list(point),
                photo=describe(seen,title),purchase_label=label,stock_evidence=limit,
                descriptions=list(dict.fromkeys(descriptions)),
                piece_labels=pack_labels(frame,title_index,idx))


def identifier(source, code, card):
    return "c_" + fingerprint([source, code, evidence_key(card)])[:16]

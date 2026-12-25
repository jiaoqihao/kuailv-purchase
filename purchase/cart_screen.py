"""仅读取购物车商品区域，排除其下方的推荐卡片。"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
import re
from typing import Callable

from .android import Node
from .cards import PACK_UNIT, brand_label
from .device import Frame, Review
from .packing import clean, sku_for


@dataclass(frozen=True)
class CartRow:
    name: str
    supplier: str
    spec: str
    count: int
    price: Decimal | None = None

    @property
    def sku(self):
        return sku_for(self.name, self.supplier, self.spec)


@dataclass(frozen=True)
class CartView:
    store: str
    rows: tuple[CartRow, ...] = ()
    unavailable: tuple[CartRow, ...] = ()
    gifts: tuple[str, ...] = ()
    displayed_total: Decimal | None = None

    @property
    def quantities(self) -> dict[str, int]:
        return {row.sku: row.count for row in self.rows}


_EMPTY = {"购物车为空，快来选购吧", "购物车为空", "购物车还是空的", "购物车空空如也", "购物车是空的"}
_END = {
    "没有更多了",
    "已到底",
    "到底了",
    "猜你喜欢",
    "为你推荐",
    "同行都在买",
    "推荐商品",
    "你可能还喜欢",
}
_SPEC = re.compile(
    r"(?:规格\s*:\s*)?(\d{1,7}(?:\.\d{1,4})?\s*(?:市斤|斤|千克|公斤|克|kg|g|件|箱|瓶|袋|个|包|盒|桶|罐|份|枚|只)"
    rf"(?:/\d+枚|\s*(?:/\s*|[x×*]\s*[1-9]\d{{0,4}}\s*)(?:{PACK_UNIT}))?)",
    re.I,
)
_AMOUNT = re.compile(r"(?:数量\s*:?\s*|[×xX]\s*)(\d{1,5})(?:份|件)?")
_TOTAL = re.compile(r"共\s*(\d+)\s*(?:件|份)商品")
_SHOP = re.compile(r"(?:供应商|商家|店铺)\s*:\s*(.+)")
_EXCLUDE = {"购物车", "管理", "全选", "编辑", "完成", "去结算", "进店", "满减", "配送费", "小计"}
_MINUS = {"-", "−", "减", "减少"}
_PLUS = {"+", "加", "增加"}


def _cart_gifts(nodes):
    """过滤同一行的赠品与凑单预告，只有已获赠品进入交接。"""
    gift_labels = {"已获赠品", "凑单可赠"}
    if not any(n.text.strip() in gift_labels for n in nodes):
        return set(), ()
    labels = [clean(n.text) for n in nodes]
    skip = set()
    gifts = []
    for i, label in enumerate(labels):
        if label not in gift_labels:
            continue
        # 真机把 x1 单独放在商品说明右边。只取同一行的静态文字，
        # 不跨到下一件付费商品，不把数量框、价格或促销门槛当作赠品证据。
        top, bottom = nodes[i].bounds[1::2]
        text = ""
        for j in range(i + 1, min(len(nodes), i + 6)):
            node, part = nodes[j], labels[j]
            if (node.kind != "TextView" or not top <= node.center[1] < bottom
                    or part in _MINUS | _PLUS or re.search(r"[¥￥]|包价|数量|供应商|缺货|售罄|已下架|失效", part)):
                break
            text += part
            if not re.fullmatch(r".*[一-龥].*[×xX]\s*[1-9]\d{0,4}", text):
                continue
            skip.update(range(i, j + 1))
            if label == "已获赠品":
                gifts.append(" ".join(labels[i+1:j+1]))
            if labels[j+1:j+2] == ["\ue008"]:
                skip.add(j + 1)
            # 同一活动的提示栏可能紧邻赠品，不能把它当成下一件商品的品名。
            end = i - 1 if i and labels[i - 1] == "\ue008" else i
            if (end >= 3 and labels[end-3] == "满赠" and labels[end-1] == "去凑单"
                    and ("已获得以下赠品" in labels[end-2] or
                         label == "凑单可赠" and "可获得以下赠品" in labels[end-2])
                    and all(n.kind == "TextView" for n in nodes[end-3:i])):
                skip.update(range(end - 3, i))
            break
    return skip, tuple(gifts)


def _without_cart_gifts(nodes):
    skip, _ = _cart_gifts(nodes)
    return tuple(n for k, n in enumerate(nodes) if k not in skip) if skip else nodes


def is_cart(frame: Frame) -> bool:
    labels = {n.text for n in frame.nodes}
    if "综合排序" in labels:
        return False
    return bool(
        labels & _EMPTY
        or "管理" in labels
        and ("去结算" in labels or "\ue058" in labels)
        or "购物车" in labels
        and labels & {"全选", "管理", "合计", "去结算"}
    )


def _body(frame: Frame, *, include_gifts=False) -> tuple[Node, ...]:
    """移除固定的门店栏及底部工具栏，保留商品区的阅读顺序。"""
    nodes = frame.nodes
    start = next(
        (
            i + 1
            for i, n in enumerate(nodes)
            if n.text in {"管理", "编辑"} and n.center[1] < 0.17 * frame.height
        ),
        0,
    )
    end = next(
        (
            i
            for i, n in enumerate(nodes)
            if n.text in _END
            or (
                n.center[1] > 0.75 * frame.height
                and (n.text in {"全选", "去结算", "合计", "合计："} or n.text.startswith("去结算("))
            )
        ),
        len(nodes),
    )
    body = nodes[start:end]
    return body if include_gifts else _without_cart_gifts(body)


def _join_pages(previous: tuple[Node, ...], current: tuple[Node, ...]) -> tuple[Node, ...]:
    """仅在相邻页面有唯一的连续商品重叠时拼接，不能把同价和同数量当作重叠证据。"""
    old = [clean(n.text) for n in previous]
    new = [clean(n.text) for n in current]
    matches = []
    for length in range(3, min(len(old), len(new)) + 1):
        if old[-length:] != new[:length]:
            continue
        labels = new[:length]
        # 规格之前必须看见品名，之后要能读到该行的份数。
        for k in range(1, length - 1):
            if (
                _SPEC.fullmatch(labels[k])
                and re.search("[一-龥]", labels[k - 1])
                and not _SPEC.fullmatch(labels[k - 1])
                and labels[k - 1] not in _EXCLUDE
                and any(_quantity(labels, j, current[j].kind) is not None for j in range(k + 1, length))
            ):
                matches.append(length)
                break
    if len(matches) == 1 and matches[0] < len(current):
        return previous + current[matches[0] :]

    # 固定促销栏及边缘裁切可能在翻页时改变。用连续的完整商品行核对交接位置。
    def items(nodes, labels):
        specs = [i for i, label in enumerate(labels) if i > 0 and _SPEC.fullmatch(label)]
        rows = []
        for index, end in zip(specs, specs[1:] + [len(nodes)]):
            if labels[index - 1] in _EXCLUDE or not re.search("[一-龥]", labels[index - 1]):
                continue
            quantities = [(i, count) for i in range(index + 1, end)
                          if (count := _quantity(labels, i, nodes[i].kind)) is not None]
            if len(quantities) == 1:
                i, count = quantities[0]
                rows.append(((labels[index - 1], labels[index], count, tuple(labels[index + 1:i])), index - 1))
        return rows

    first, second = items(previous, old), items(current, new)
    old_keys, new_keys = [key for key, _ in first], [key for key, _ in second]
    overlap = [size for size in range(2, min(len(first), len(second)) + 1)
               if old_keys[-size:] == new_keys[:size]]
    if len(overlap) == 1 and len(set(new_keys[:overlap[0]])) == overlap[0]:
        return previous[:first[-1][1]] + current[second[overlap[0] - 1][1]:]
    raise Review("购物车相邻两屏缺少唯一的重叠商品，请核对后重试")


def read_full_cart(frame: Frame, store: str, suppliers, scroll: Callable[[bool], Frame],
                   *, evidence=None, clearing=False) -> CartView:
    """完整读取后返回顶部。已给出可信总数的单屏购物车无需翻动。"""
    if not store or not is_cart(frame):
        raise Review("请先核实当前门店和购物车页面")
    labels = {n.text for n in frame.nodes}
    if labels & _EMPTY:
        return cart_view(frame, store, suppliers, evidence=evidence, clearing=clearing)
    if any(_TOTAL.fullmatch(clean(s)) for s in labels):
        try:
            return cart_view(frame, store, suppliers, evidence=evidence, clearing=clearing)
        except Review:
            pass
    if labels & _END and any(re.fullmatch(r"(今天|明天|后天)(上午|下午|晚上)?达", n.text)
                             and n.center[1] < .16*frame.height for n in frame.nodes):
        return _read_items(_body(frame), store, suppliers, complete=True, evidence=evidence, clearing=clearing)
    # 若打开时已在列表中间，仅看到底部推荐区不能证明上面没有同款。
    for _ in range(50):
        first = scroll(False)
        if _body(first) == _body(frame):
            break
        frame = first
    else:
        raise Review("购物车顶部无法定位，已停止")
    items = _body(first)
    page = first
    turns = 0
    while not any(n.text in _END for n in page.nodes):
        if turns >= 50:
            raise Review("购物车较长，未找到末尾，无法核对全部商品")
        page = scroll(True)
        turns += 1
        items = _join_pages(items, _body(page))

    if turns:
        for _ in range(turns + 3):
            if _body(scroll(False)) == _body(first):
                break
        else:
            raise Review("翻页后购物车内容发生变化，请重新核对")
    view = _read_items(items, store, suppliers, complete=True, evidence=evidence, clearing=clearing,
                       stitched=bool(turns))
    totals = {int(m[1]) for n in first.nodes if (m := _TOTAL.fullmatch(clean(n.text)))}
    if totals and totals != {sum(view.quantities.values())}:
        raise Review("购物车件数合计不一致")
    return view


def _quantity(labels: list[str], i: int, kind: str) -> int | None:
    m = _AMOUNT.fullmatch(labels[i])
    if m:
        return int(m[1])
    if not re.fullmatch(r"\d{1,5}", labels[i]):
        return None
    stepper = 0 < i < len(labels) - 1 and labels[i - 1] in _MINUS and labels[i + 1] in _PLUS
    if stepper or kind == "EditText":
        return int(labels[i])
    return None


def _parse_item(labels: list[str], supplier: str, count: int) -> CartRow:
    if not supplier or count <= 0:
        raise Review("购物车商品缺少可核对的供应商或数量")
    specs = [(i, match[1]) for i, text in enumerate(labels) if (match := _SPEC.fullmatch(text))]
    if len(specs) != 1:
        raise Review("购物车规格不完整或有歧义，请展开核对")
    index, spec = specs[0]
    names = [
        s
        for s in labels[:index]
        if s not in _EXCLUDE
        and s != supplier
        and re.search("[一-龥]", s)
        and not s.startswith(("已选", "领券", "折后"))
    ]
    if len(names) != 1:
        raise Review("购物车中的品名无法唯一识别")
    return CartRow(names[0], supplier, spec, count, _pack_price(labels[index + 1 :]))


def _pack_price(labels):
    prices = {Decimal(match[1]) for match in re.finditer(
        r"(?:包价|[¥￥])(\d{1,7}(?:\.\d{1,2})?)/(?:袋|箱|盒|包|份|件|桶|筐|瓶|组)", "".join(labels)
    )}
    return prices.pop() if len(prices) == 1 else None


def cart_view(frame: Frame, verified_store: str, known_suppliers=(), *, evidence=None, clearing=False) -> CartView:
    """只将明确空车或完整逐项读回的页面作为加购基线。"""
    if not verified_store or not is_cart(frame):
        raise Review("请打开目标门店的购物车并回到列表顶部")
    nodes = frame.nodes
    end = next((i for i, node in enumerate(nodes) if node.text in _END), len(nodes))
    return _read_items(nodes[:end], verified_store, known_suppliers, complete=end < len(nodes), evidence=evidence, clearing=clearing)


def _read_items(nodes, verified_store, known_suppliers, *, complete: bool, evidence=None, clearing=False,
                stitched=False) -> CartView:
    nodes = _without_cart_gifts(nodes)
    labels = [clean(n.text) for n in nodes]
    amounts = [
        (i, value) for i, n in enumerate(nodes) if (value := _quantity(labels, i, n.kind)) is not None
    ]
    totals = {int(m[1]) for label in labels if (m := _TOTAL.fullmatch(label))}
    empty = any(n.text in _EMPTY for n in nodes)
    if empty and not amounts and not any(totals) and not any(_SPEC.fullmatch(s) for s in labels):
        return CartView(verified_store)
    if empty or not amounts or (not complete and len(totals) != 1):
        raise Review("购物车未完整显示或数量不可读，无法确认原有商品")
    if any(t in {"失效商品", "已失效", "售罄", "已下架", "缺货", "失效"} for t in labels):
        raise Review("购物车有失效或缺货商品，请先核对")
    suppliers = {clean(s) for s in known_suppliers}
    rows = []
    supplier = ""
    start = 0
    counts = dict(amounts)
    for i, text in enumerate(labels):
        if i < start:
            continue
        if i in counts:
            tail = i + 1
            if tail < len(labels) and labels[tail].startswith("比上次购买降价"):
                tail += 1
            if not supplier and evidence and nodes[i].kind == "EditText" and labels[tail:tail+1] != ["自营"]:
                positions = [k for k in range(start + 1, i) if _SPEC.fullmatch(labels[k])]
                if len(positions) == 1:
                    k = positions[0]
                    name, spec = labels[k - 1], _SPEC.fullmatch(labels[k])[1]
                    price = _pack_price(labels[k + 1:i])
                    vendors = [seller for sku, (seller, shown) in evidence.items()
                               if sku_for(name, seller, spec) == sku and price == Decimal(shown)]
                    if len(vendors) == 1:
                        rows.append(_parse_item(labels[k - 1:i], vendors[0], counts[i]))
                        start = i + 1
                        continue
            # 商户标识只在品名内的品牌商品，严格核对整包价和步进器结构。
            if (
                not supplier
                and nodes[i].kind == "EditText"
                and i >= start + 8
                and labels[i - 1] == "/袋"
                and labels[i - 3] == "¥"
                and labels[i - 6] == "|"
                and _SPEC.fullmatch(labels[i - 7])
                and (brand_label(labels[i - 8]) or evidence or clearing)
                and labels[i+1:i+2] != ["自营"]
                and not any(_SPEC.fullmatch(t) for t in labels[start : i - 8])
            ):
                name, spec = labels[i-8], labels[i-7]
                vendor = brand_label(name)
                if not vendor:
                    if not re.search(r"[一-龥]", name) or not re.fullmatch(r"\d+(?:\.\d{1,2})?", labels[i-2]):
                        raise Review("购物车品名或整包价不完整")
                    candidates = [seller for sku, (seller, price) in (evidence or {}).items()
                                  if sku_for(name, seller, spec) == sku and Decimal(price) == Decimal(labels[i-2])]
                    if len(candidates) != 1 and not clearing:
                        raise Review("购物车未展示商户，品名、规格、包价与本单点击记录无法唯一对应")
                    vendor = candidates[0] if len(candidates) == 1 else "仅清空核对"
                rows.append(_parse_item(labels[i - 8 : i], vendor, counts[i]))
                start = i + 1
                continue
            # 实机自营卡片将供应商放在数量框之后，可隔一条降价提示。
            if tail < len(labels) and labels[tail] == "自营":
                specs = [k for k in range(start, i) if _SPEC.fullmatch(labels[k])]
                if len(specs) != 1 or specs[0] <= start or nodes[i].kind != "EditText":
                    raise Review("自营商品缺少可核对的品名、规格或数量")
                k = specs[0]
                if not stitched and not (
                    nodes[k - 1].center[1]
                    < nodes[k].center[1]
                    < nodes[i].center[1]
                    < nodes[tail].center[1]
                ):
                    raise Review("自营商品的名称与数量位置不一致")
                rows.append(_parse_item(labels[k - 1 : i], "自营", counts[i]))
                start = tail + 1
                supplier = ""
                continue
        header = _SHOP.fullmatch(text)
        if header or text in suppliers or text == "进店" and i > 0:
            if any(_SPEC.fullmatch(s) for s in labels[start:i]):
                raise Review("购物车存在缺少数量的商品")
            supplier = header[1].strip() if header else labels[i - 1] if text == "进店" else text
            start = i + 1
        if i in counts:
            rows.append(_parse_item(labels[start:i], supplier, counts[i]))
            start = i + 1
    if any(_SPEC.fullmatch(s) for s in labels[start:]):
        raise Review("购物车底部存在未读完的商品")
    if totals and totals != {sum(r.count for r in rows)}:
        raise Review("购物车显示的总件数与逐行读取不一致")
    normalized = []
    for row in rows:
        if evidence and row.supplier == "自营" and row.name.startswith("[云羚]") and row.price is not None:
            catalog_name = row.name.replace("[云羚]", "[快驴·云羚]", 1)
            known = evidence.get(sku_for(catalog_name, row.supplier, row.spec))
            if known and known[0] == row.supplier and Decimal(known[1]) == row.price:
                row = CartRow(catalog_name, row.supplier, row.spec, row.count, row.price)
        normalized.append(row)
    if any(count != 1 for count in Counter(r.sku for r in normalized).values()):
        raise Review("购物车含相同店铺、品名与规格的多行记录")
    return CartView(verified_store, tuple(normalized))

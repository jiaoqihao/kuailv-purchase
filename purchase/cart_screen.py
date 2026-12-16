"""仅读取购物车商品区域，排除其下方的推荐卡片。"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
import re
from typing import Callable

from .android import Node
from .cards import brand_label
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
    r"(?:规格\s*:\s*)?(\d{1,7}(?:\.\d{1,4})?\s*(?:市斤|斤|千克|公斤|克|kg|g|件|箱|瓶|袋|个|包|盒|桶|罐|份|枚|只)(?:/\d+枚)?)",
    re.I,
)
_AMOUNT = re.compile(r"(?:数量\s*:?\s*|[×xX]\s*)(\d{1,5})(?:份|件)?")
_TOTAL = re.compile(r"共\s*(\d+)\s*(?:件|份)商品")
_SHOP = re.compile(r"(?:供应商|商家|店铺)\s*:\s*(.+)")
_EXCLUDE = {"购物车", "管理", "全选", "编辑", "完成", "去结算", "进店", "满减", "配送费", "小计"}
_MINUS = {"-", "−", "减", "减少"}
_PLUS = {"+", "加", "增加"}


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


def _body(frame: Frame) -> tuple[Node, ...]:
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
    return nodes[start:end]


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
    if len(matches) != 1 or matches[0] == len(current):
        raise Review("购物车相邻两屏缺少唯一的重叠商品，请核对后重试")
    return previous + current[matches[0] :]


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
    view = _read_items(items, store, suppliers, complete=True, evidence=evidence, clearing=clearing)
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
    tail = "".join(labels[index + 1 :])
    price = re.search(r"(?:包价|[¥￥])(\d{1,7}(?:\.\d{1,2})?)/(?:袋|箱|盒|包|份|件|桶|筐|瓶|组)$", tail)
    return CartRow(names[0], supplier, spec, count, Decimal(price[1]) if price else None)


def cart_view(frame: Frame, verified_store: str, known_suppliers=(), *, evidence=None, clearing=False) -> CartView:
    """只将明确空车或完整逐项读回的页面作为加购基线。"""
    if not verified_store or not is_cart(frame):
        raise Review("请打开目标门店的购物车并回到列表顶部")
    nodes = frame.nodes
    end = next((i for i, node in enumerate(nodes) if node.text in _END), len(nodes))
    return _read_items(nodes[:end], verified_store, known_suppliers, complete=end < len(nodes), evidence=evidence, clearing=clearing)


def _read_items(nodes, verified_store, known_suppliers, *, complete: bool, evidence=None, clearing=False) -> CartView:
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
                    if not re.fullmatch(r".+ (普通|优质|尖货)", name) or not re.fullmatch(r"\d+(?:\.\d{1,2})?", labels[i-2]):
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
            tail = i + 1
            if tail < len(labels) and labels[tail].startswith("比上次购买降价"):
                tail += 1
            if tail < len(labels) and labels[tail] == "自营":
                specs = [k for k in range(start, i) if _SPEC.fullmatch(labels[k])]
                if len(specs) != 1 or specs[0] <= start or nodes[i].kind != "EditText":
                    raise Review("自营商品缺少可核对的品名、规格或数量")
                k = specs[0]
                if not (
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
    if any(count != 1 for count in Counter(r.sku for r in rows).values()):
        raise Review("购物车含相同店铺、品名与规格的多行记录")
    return CartView(verified_store, tuple(rows))

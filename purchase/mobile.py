"""快驴页面导航与控件定位。所有可点击点都来自当前屏幕。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Callable

from .android import PACKAGE, Node
from .cards import CardLocation, locate_cards
from .cart_screen import CartView, is_cart, read_full_cart
from .device import Device, Frame, Point, Review
from .packing import Product, clean
from .plus import plus_centers
from .stores import picker_target, store_check


def _only(nodes: list[Node], message: str) -> Node:
    if len(nodes) != 1 or not nodes[0].enabled:
        raise Review(message)
    return nodes[0]


def _cart_icon(frame: Frame) -> Node:
    return _only(
        [
            node
            for node in frame.nodes
            if node.text in {"购物车", "查看购物车", "\ue012"}
            and node.center[1] > frame.height * 0.55
        ],
        "找不到唯一的购物车入口，请在快驴打开购物车",
    )


def _assert_results(frame: Frame, query: str) -> None:
    labels = [n.text for n in frame.nodes]
    if "综合排序" not in labels or "筛选" not in labels:
        raise Review("请确认快驴已显示搜索结果，手机页面可能发生变化")
    head = frame.nodes[: labels.index("综合排序")]
    if not any(clean(n.text) == clean(query) and n.center[1] < frame.height * 0.13 for n in head):
        raise Review("搜索框内容与当前采购品项不一致")


def _locations(frame: Frame) -> list[CardLocation]:
    return locate_cards(tuple(n.text for n in frame.nodes))


def _searchable(text: str) -> bool:
    return bool(text.strip()) and len(text) <= 80 and all(c.isprintable() for c in text)


def active_layer(frame: Frame) -> Frame:
    """弹层下方的首页和搜索结果可能仍在 XML 中，不能点击这些背景控件。"""
    nodes = frame.nodes
    labels = [n.text for n in nodes]
    if "综合排序" not in labels:
        return frame
    order = labels.index("综合排序")
    # 从搜索页进入购物车或搜索输入层时，前层应优先于下面的旧结果。
    if (
        "管理" in labels[:order]
        or "选择收货地址" in labels[:order]
        or any(n.kind == "EditText" and n.focused for n in nodes[:order])
    ):
        end = next(
            (
                i
                for i, n in enumerate(nodes[:order])
                if i > 0 and n.text == "\ue005" and n.center[1] < frame.height * 0.12
            ),
            order,
        )
    else:
        end = next(
            (
                i
                for i, n in enumerate(nodes[order:], order)
                if n.text == "首页" and n.center[1] < frame.height * 0.18
            ),
            len(nodes),
        )
    if end == len(nodes):
        return frame
    visible = nodes[:end]
    return replace(
        frame, page=replace(frame.page, nodes=visible, texts=tuple(n.text for n in visible))
    )


@dataclass(frozen=True)
class Selection:
    frame: Frame
    location: CardLocation

    def plus(self, device: Device) -> Point:
        frame = self.frame
        spec = frame.nodes[self.location.spec_index]
        if not spec.enabled:
            raise Review("该规格已停用")
        y = spec.center[1]
        if y < frame.height * 0.12 or y > frame.height * 0.9:
            raise Review("规格行靠近屏幕边缘，请滚动至完整可见")
        # 同一横行可能出现多个包装，必须能唯一确定右侧加号的归属。
        nearby = [
            item
            for item in _locations(frame)
            if abs(frame.nodes[item.spec_index].center[1] - y) <= frame.width * 0.04
        ]
        if len(nearby) != 1:
            raise Review("同一行有多个规格，无法唯一定位加号")
        controls = [
            n
            for n in frame.nodes[self.location.spec_index + 1 : self.location.end_index]
            if clean(n.text) in {"+", "加入购物车", "增加", "加购"}
            and n.center[0] > max(frame.width * 0.72, spec.bounds[2])
            and abs(n.center[1] - y) <= frame.width * 0.022
        ]
        if controls:
            return _only(controls, "加号重复或已禁用").center
        # 实机上的橙色圆形加号可能没有文本。只有图形验证通过才能使用。
        points = plus_centers(device.image(), y)
        if len(points) != 1 or points[0][0] <= spec.bounds[2]:
            raise Review("未识别到该规格唯一的橙色加号")
        return points[0]


class MobileShop:
    def __init__(self, device: Device, store: str):
        if not store or not store.strip():
            raise Review("请先绑定快驴门店")
        self.device = device
        self.store = store
        self._verified = False

    def _read(self) -> Frame:
        frame = self.device.capture()
        if frame.page.package != PACKAGE:
            raise Review("快驴已离开前台")
        if any(
            n.text
            in {
                "确认订单",
                "提交订单",
                "确认支付",
                "立即支付",
                "支付订单",
                "订单结算",
                "收银台",
                "去支付",
                "重新登录",
                "安全验证",
                "确认删除",
                "重新选择",
                "操作过于频繁",
            }
            for n in frame.nodes
        ):
            raise Review("遇到结算、验证或确认页面，请在手机上核对")
        return active_layer(frame)

    def _tap(self, frame: Frame, node: Node) -> None:
        if not node.enabled or not frame.contains(node.center):
            raise Review("控件被禁用或超出屏幕")
        self.device.tap(node.center)

    def _state(self, frame: Frame) -> str:
        return store_check(frame.page, self.store)["status"]

    def _open_picker(self, frame: Frame) -> Frame:
        arrow = _only(
            [
                n
                for n in frame.nodes
                if n.text in {"\ue059", "选择收货地址", "切换门店"}
                and n.center[1] < frame.height * 0.16
            ],
            "无法识别当前门店，请打开快驴的选择收货地址页面",
        )
        self._tap(frame, arrow)
        picker = self._read()
        if self._state(picker) != "selection":
            raise Review("未进入门店选择页")
        return picker

    def _ensure_store(self, frame: Frame, switch: bool) -> Frame:
        state = self._state(frame)
        if state == "match" and is_cart(frame):
            return frame
        if state == "conflict" and not switch:
            raise Review("加购期间门店发生变化")
        if state != "selection" or picker_target(frame.page, self.store)[0] is None:
            if not is_cart(frame):
                raise Review("请先打开快驴购物车或选择收货地址页面")
            frame = self._open_picker(frame)
        target, active = picker_target(frame.page, self.store)
        if target is None:
            raise Review("门店全名缺失或重复，请核对快驴绑定")
        if not active:
            if not switch:
                raise Review("无法证明目标门店处于选中状态")
            self._tap(frame, target)
            frame = self._read()
            if is_cart(frame) and self._state(frame) == "match":
                return frame
            if not is_cart(frame):
                raise Review("选择门店后没有回到购物车")
            frame = self._open_picker(frame)
            if not picker_target(frame.page, self.store)[1]:
                raise Review("切店后无法确认目标门店已选中")
        self.device.back()
        frame = self._read()
        if not is_cart(frame) or self._state(frame) in {"selection", "conflict"}:
            raise Review("退出门店列表后无法核对购物车")
        return frame

    def cart(self, suppliers=(), *, switch=False) -> CartView:
        """先核对门店，再读取数量。写入后只核对，不能自动切换来掩盖错店。"""
        self._verified = False
        frame = self._read()
        if not is_cart(frame) and self._state(frame) != "selection":
            self._tap(frame, _cart_icon(frame))
            frame = self._read()
        frame = self._ensure_store(frame, switch)

        def move(forward):
            self.device.scroll(forward=forward)
            current = self._read()
            if not is_cart(current) or self._state(current) in {"selection", "conflict"}:
                raise Review("购物车翻页时门店或页面变化")
            return current

        view = read_full_cart(frame, self.store, suppliers, move)
        self._verified = True
        return view

    def _check_context(self, frame: Frame) -> None:
        if not self._verified or self._state(frame) in {"conflict", "selection"}:
            raise Review("当前门店与已核对的购物车不一致")

    def _open_search(self, frame: Frame) -> Frame:
        self._check_context(frame)
        if is_cart(frame):
            navigation = [n for n in frame.nodes if n.text in {"去选购", "继续选购", "去逛逛"}]
            if not navigation:
                navigation = [
                    n for n in frame.nodes if n.text == "首页" and n.center[1] > 0.8 * frame.height
                ]
            if navigation:
                self._tap(frame, _only(navigation, "无法定位购物车的选购入口"))
                frame = self._read()
            elif not any(n.text == "搜索" for n in frame.nodes):
                # 从搜索结果进入购物车时，系统返回键可回到上一次搜索。
                self.device.back()
                frame = self._read()
        self._check_context(frame)
        if "综合排序" in frame.page.texts:
            stop = next((i for i, n in enumerate(frame.nodes) if n.text in {"全部", "综合排序"}), 0)
            head = [
                n
                for n in frame.nodes[:stop]
                if 0.1 * frame.width < n.center[0] < 0.8 * frame.width
                and n.center[1] < frame.height * 0.11
                and n.text
                and n.text[0] < "\ue000"
                and n.text not in {"全部", "快递发货", "搜索"}
            ]
            self._tap(frame, _only(head, "无法定位上一次搜索词"))
            frame = self._read()
        if not any(n.kind == "EditText" for n in frame.nodes):
            entrance = _only(
                [
                    n
                    for n in frame.nodes
                    if n.text in {"搜索", "搜索商品", "搜商品"} and n.center[1] < 0.25 * frame.height
                ],
                "请在快驴首页展开商品搜索框",
            )
            self._tap(frame, entrance)
            frame = self._read()
        self._check_context(frame)
        return frame

    def search(self, query: str) -> list[Product]:
        if not _searchable(query):
            raise Review("搜索词无效，请检查原始品项")
        frame = self._open_search(self._read())
        editor = _only(
            [n for n in frame.nodes if n.kind == "EditText" and n.center[1] < frame.height * 0.2],
            "无法唯一定位搜索框",
        )
        if not editor.focused:
            self._tap(frame, editor)
        self.device.enter_query(query)
        frame = self._read()
        self._check_context(frame)
        if not any(
            n.kind == "EditText" and n.focused and clean(n.text) == clean(query) for n in frame.nodes
        ):
            raise Review("输入的搜索词未能读回")
        submit = _only(
            [n for n in frame.nodes if n.text == "搜索" and n.center[1] < frame.height * 0.2],
            "无法识别搜索按钮",
        )
        self._tap(frame, submit)
        for _ in range(4):
            frame = self._read()
            if "综合排序" in frame.page.texts:
                break
            self.device.settle()
        self._check_context(frame)
        _assert_results(frame, query)
        # 展开后所有下方行都会移动，所以每次展开都从新层级定位。
        opened = set()
        for _ in range(8):
            collapsed = [
                spot
                for spot in _locations(frame)
                if spot.card.reason.startswith("请点选规格")
                and spot.supplier
                and (spot.name, spot.supplier) not in opened
            ]
            if not collapsed:
                break
            target = collapsed[0]
            control = frame.nodes[target.spec_index]
            if control.text != "选规格" or control.center[1] > frame.height * 0.88:
                break
            opened.add((target.name, target.supplier))
            self._tap(frame, control)
            frame = self._read()
            self._check_context(frame)
            _assert_results(frame, query)
        return [p for loc in _locations(frame) if (p := Product.from_card(loc))]

    def _select(self, query: str, product: Product) -> Selection:
        frame = self._read()
        self._check_context(frame)
        _assert_results(frame, query)
        matches = []
        for spot in _locations(frame):
            current = Product.from_card(spot)
            if current and current.sku == product.sku:
                if (
                    current.price != product.price
                    or current.size != product.size
                    or current.unit != product.unit
                ):
                    raise Review("价格或规格已变更，请重新预览")
                matches.append(spot)
        if len(matches) != 1:
            raise Review("商品缺货、重名或已移出可见区域，请重新预览")
        return Selection(frame, matches[0])

    def add_one(self, query: str, product: Product, reserve: Callable[[], None]) -> None:
        """写入意图在最后一次读屏后提交。出现异常时调用方只做核对。"""
        selection = self._select(query, product)
        point = selection.plus(self.device)
        # 滚动、弹窗和异步刷新都可能使加号移位。二次定位必须一致。
        checked = self._select(query, product)
        if checked.plus(self.device) != point or not checked.frame.contains(point):
            raise Review("加号位置发生变化，请重新预览")
        reserve()
        self._verified = False
        self.device.tap(point)

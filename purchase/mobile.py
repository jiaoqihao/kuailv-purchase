"""快驴页面导航与控件定位。所有可点击点都来自当前屏幕。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Callable

from .android import PACKAGE, Node
from .cards import CardLocation, locate_cards
from .cart_screen import CartView, is_cart, read_full_cart
from .device import Device, Frame, Point, Review
from .packing import Product, clean, matches
from .plan import CATEGORIES
from .plus import plus_centers
from .stores import picker_names, picker_target, store_check


def _only(nodes: list[Node], message: str) -> Node:
    if len(nodes) != 1 or not nodes[0].enabled:
        raise Review(message)
    return nodes[0]


def _cart_icon(frame: Frame) -> Node:
    return _only(
        [
            node
            for node in frame.nodes
            if node.text in {"购物车", "查看购物车", "\ue012"} and node.center[1] > frame.height * 0.55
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
        home = next(
            (i for i, n in enumerate(nodes) if n.text == "首页" and n.center[1] < frame.height * 0.18),
            len(nodes),
        )
        if home < len(nodes) and any(n.kind == "EditText" and n.focused for n in nodes[:home]):
            visible = nodes[:home]
            return replace(
                frame, page=replace(frame.page, nodes=visible, texts=tuple(n.text for n in visible))
            )
        return frame
    order = labels.index("综合排序")
    # 部分快驴版本把浮层插在搜索结果和首页之间，优先识别完整购物车标题栏。
    carts = [
        i
        for i in range(order + 1, len(nodes) - 3)
        if labels[i] == "\ue058"
        and labels[i + 2] == "\ue059" and labels[i + 3] in {"管理", "退出管理"}
        and nodes[i].center[1] < frame.height * 0.16
    ]
    if len(carts) == 1 and not any(n.focused and n.kind == "EditText" for n in nodes):
        start = carts[0]
        end = next(
            (
                i
                for i in range(start + 4, len(nodes))
                if labels[i] == "首页" and nodes[i].center[1] < frame.height * 0.18
            ),
            len(nodes),
        )
        visible = nodes[start:end]
        return replace(
            frame, page=replace(frame.page, nodes=visible, texts=tuple(n.text for n in visible))
        )
    # 从搜索页进入购物车或搜索输入层时，前层应优先于下面的旧结果。
    if (
        "管理" in labels[:order] or "退出管理" in labels[:order]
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
    return replace(frame, page=replace(frame.page, nodes=visible, texts=tuple(n.text for n in visible)))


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
        self._ranked_query = ""
        self._verified_address = ""
        self.evidence = {}

    def _read(self) -> Frame:
        frame = self.device.capture()
        if frame.page.package != PACKAGE:
            raise Review("快驴已离开前台")
        if "快捷加购" in frame.page.texts:
            # 切店弹窗会询问是否把上一家店的购物车复制过来。
            no = _only([n for n in frame.nodes if n.text == "不用了"], "请关闭快捷加购提示")
            if not any("您已经切换门店" in n.text and "购物车" in n.text for n in frame.nodes):
                raise Review("无法识别快捷加购弹窗，请核对")
            self._tap(frame, no)
            frame = self.device.capture()
            if frame.page.package != PACKAGE or "快捷加购" in frame.page.texts:
                raise Review("请关闭快捷加购提示")
        if any(
            "网络不太给力" in n.text or "网络异常" in n.text or n.text == "没有网络" for n in frame.nodes
        ):
            raise Review("快驴网络异常，请恢复手机网络并关闭提示后重试")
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
                if n.text in {"\ue059", "选择收货地址", "切换门店"} and n.center[1] < frame.height * 0.16
            ],
            "无法识别当前门店，请打开快驴的选择收货地址页面",
        )
        self._tap(frame, arrow)
        picker = self._read()
        for _ in range(4):
            if self._state(picker) == "selection" and (
                picker_names(picker.page) or picker_target(picker.page, self.store)[0]
            ):
                break
            self.device.settle()
            picker = self._read()
        if self._state(picker) != "selection":
            raise Review("未进入门店选择页")
        return picker

    @staticmethod
    def _address(frame):
        # 只读购物车顶栏中地址图标和下拉箭头之间的完整文字。
        titles = [clean(n.text) for i,n in enumerate(frame.nodes)
                  if 0 < i < len(frame.nodes)-1 and n.center[1] < .16 * frame.height
                  and frame.nodes[i-1].text == "\ue058" and frame.nodes[i+1].text == "\ue059"]
        if len(titles) != 1 or len(titles[0]) < 8 or "…" in titles[0] or "..." in titles[0]:
            return ""
        return titles[0]

    def _ensure_store(self, frame: Frame, switch: bool) -> Frame:
        state = self._state(frame)
        if (state == "unknown" and self._verified_address and is_cart(frame)
                and self._address(frame) == self._verified_address):
            return frame
        self._verified_address = ""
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
            for _ in range(4):
                if is_cart(frame) and self._state(frame) != "selection":
                    break
                self.device.settle()
                frame = self._read()
            if is_cart(frame) and self._state(frame) == "match":
                return frame
            if not is_cart(frame):
                raise Review("选择门店后没有回到购物车")
            frame = self._open_picker(frame)
            if not picker_target(frame.page, self.store)[1]:
                raise Review("切店后无法确认目标门店已选中")
        # 只在同一单内复用已选门店。地址不完整、不唯一或发生变化时重新核验。
        active_name, checked = picker_target(frame.page, self.store)
        names = set(picker_names(frame.page))
        addresses = [clean(n.text).split("(期望送达时间")[0]
                     if i and frame.nodes[i-1].text in names else ""
                     for i,n in enumerate(frame.nodes)]
        index = frame.nodes.index(active_name) if checked else -1
        self.device.back()
        frame = self._read()
        if not is_cart(frame) or self._state(frame) in {"selection", "conflict"}:
            raise Review("退出门店列表后无法核对购物车")
        addr = self._address(frame)
        if (addr and 0 <= index < len(addresses)-1 and addresses[index+1].endswith(addr)
                and sum(a.endswith(addr) for a in addresses) == 1):
            self._verified_address = addr
        return frame

    def store_names(self):
        frame = self._read()
        if self._state(frame) != "selection":
            if not is_cart(frame):
                raise Review("请在快驴打开购物车，便于核对收货门店")
            frame = self._open_picker(frame)
        names = picker_names(frame.page)
        if not names:
            raise Review("未识别到完整的快驴门店列表，请检查手机")
        return names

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

        view = read_full_cart(frame, self.store, suppliers, move, evidence=self.evidence)
        self._verified = True
        return view

    def prepare_cart(self, *, expected=None, protect_phone=False):
        """每张新单仅执行一次，旧单续跑由账本核对已有份数。"""
        from .clear_cart import clear_verified

        frame = self._read()
        if protect_phone and not is_cart(frame) and self._state(frame) != "selection":
            raise Review("其他门店有待付款订单，请在付款结束后返回快驴购物车再继续")
        if not is_cart(frame) and self._state(frame) != "selection":
            self._tap(frame, _cart_icon(frame))
            frame = self._read()
        frame = self._ensure_store(frame, switch=expected is None)
        return clear_verified(self, frame, expected)

    def _check_context(self, frame: Frame) -> None:
        if not self._verified or self._state(frame) in {"conflict", "selection"}:
            raise Review("当前门店与已核对的购物车不一致")

    def _open_search(self, frame: Frame, *, retry=True) -> Frame:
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
            for _ in range(4):
                if "全部" in frame.page.texts or "商品分类" not in frame.page.texts:
                    break
                self.device.scroll(forward=False)
                frame = self._read()
                self._check_context(frame)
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
            # 新版首页的「搜索」有时先展示推荐词的结果，需要再点顶部词条。
            if retry and not any(n.kind == "EditText" for n in frame.nodes):
                self.device.settle()
                frame = self._read()
                if "综合排序" in frame.page.texts:
                    return self._open_search(frame, retry=False)
        self._check_context(frame)
        return frame

    def _ranked(self, frame, line):
        """选择销量与等级，滚动收集不同卡片及包装。列表顶置商品未必按月售排列。"""
        quality = CATEGORIES[line["category"]]

        def read():
            for _ in range(5):
                current = self._read()
                self._check_context(current)
                if "综合排序" in current.page.texts and "加载中..." not in current.page.texts:
                    return current
                self.device.settle()
            raise Review("快驴结果未加载完成")

        def control(screen, label):
            return _only([n for n in screen.nodes if n.text == label], "无法唯一识别" + label)

        self._tap(frame, control(frame, "销量"))
        frame = read()
        _assert_results(frame, line["query"])
        kind = "牛心白" if line.get("original_query", line["query"]) == "牛心菜" else ""
        expected = "已选：" + (kind + "，" if kind else "") + quality
        if "品质等级" in frame.page.texts and expected not in frame.page.texts:
            self._tap(frame, control(frame, "筛选"))
            panel = self._read()
            finish = control(panel, "确定")
            reset = control(panel, "重置")
            # 同一份层级可能同时含背景的分类快捷入口，只点筛选弹层内的选项。
            if kind:
                headings = [i for i, n in enumerate(panel.nodes)
                            if n.text == "商品分类" and n.bounds[2]-n.bounds[0] > panel.width*.6]
                if len(headings) == 1:
                    choices = [n for n in panel.nodes[headings[0]+1:headings[0]+9]
                               if n.text == kind and n.center[1] < reset.center[1]]
                else:
                    choices = []
                if choices:
                    self._tap(panel, _only(choices, "牛心白分类不唯一"))
                    panel = self._read()
                else:
                    expected = "已选：" + quality
            blocks = [
                i
                for i, n in enumerate(panel.nodes)
                if n.text == "品质等级" and n.bounds[2] - n.bounds[0] > panel.width * 0.6
            ]
            if len(blocks) != 1:
                raise Review("请核对快驴的品质等级筛选")
            choices = [
                n
                for n in panel.nodes[blocks[0] + 1 : blocks[0] + 9]
                if n.text == quality and n.center[1] < reset.center[1]
            ]
            self._tap(panel, _only(choices, "找不到对应品质等级，已暂停"))
            panel = self._read()
            if control(panel, "确定").center != finish.center:
                raise Review("筛选窗口发生变化")
            self._tap(panel, finish)
            frame = read()
            _assert_results(frame, line["query"])
            if expected not in frame.page.texts:
                raise Review("快驴品质等级未能回读")

        found = {}
        opened = set()
        previous = None
        visual_pages = 0
        for _ in range(30):
            self._validate_results(frame, line["query"])
            header = control(frame, "筛选").bounds[3]
            spots = [s for s in _locations(frame) if matches(line, s.name, s.card.quality)]
            for s in spots:
                p = Product.from_card(s)
                if p:
                    key = (p.sku, p.sales)
                    if key in found and found[key].price != p.price:
                        raise Review("同款价格在翻页时变化")
                    found[key] = p
            # 销量排序下同一商户同一款可能有多个规格，先等该卡片的商户和包价读全。
            if len({(p.family, p.sales) for p in found.values()}) >= 5:
                cutoff = sorted({(p.family, p.sales) for p in found.values()}, key=lambda k:-k[1])[4][1]
                if not any(s.card.sales >= cutoff and s.card.reason.startswith("请点选规格") for s in spots) and (
                    any(0 < s.card.sales < cutoff for s in spots) or "补货中" in frame.page.texts
                ):
                    break
            targets = [
                s
                for s in spots
                if s.card.reason.startswith("请点选规格")
                and header + 15 < frame.nodes[s.spec_index].center[1] < frame.height * 0.88
            ]
            if targets:
                s = targets[0]
                key = (s.name, s.supplier, s.card.sales)
                if key in opened:
                    raise Review("规格列表未展开或有重复商品")
                opened.add(key)
                self._tap(frame, frame.nodes[s.spec_index])
                frame = read()
                continue
            if (
                previous == frame.page.texts and any(n.text.startswith("月售") for n in frame.nodes)
            ) or any(n.text in {"没有更多了", "已到底", "到底了"} for n in frame.nodes):
                break
            if not any(n.text.startswith("月售") for n in frame.nodes):
                from .visual_cards import screen_text, visual_cards

                def visual(screen):
                    return visual_cards(screen_text(self.device, screen), screen.width)

                cards = visual(frame)
                if not cards or visual_pages >= 5:
                    raise Review("搜索列表不完整，无法验证同类销量前五，已暂停")
                visual_pages += 1
                pending = None
                for card in cards:
                    grades = sorted(
                        {(p.family, p.sales) for p in found.values()}, key=lambda pair: -pair[1]
                    )
                    if not matches(line, card.title, card.quality):
                        continue
                    if len(grades) >= 5 and card.sales < grades[4][1]:
                        continue
                    if card.expand and card.expand[1] < frame.height * 0.88:
                        pending = card
                        break
                    for product in card.products:
                        found[(product.sku, product.sales)] = product
                if pending:
                    checked = read()
                    self._validate_results(checked, line["query"])
                    if pending not in visual(checked):
                        raise Review("补读规格按钮移动，请重试")
                    self.device.tap(pending.expand)
                    frame = read()
                    if pending in visual(frame):
                        raise Review("未能展开补读的规格")
                    continue
                grades = sorted({(p.family, p.sales) for p in found.values()}, key=lambda pair: -pair[1])
                if len(grades) >= 5 and any(c.sales < grades[4][1] for c in cards):
                    if any(
                        c.sales >= grades[4][1] and matches(line, c.title, c.quality) and not c.products
                        for c in cards
                    ):
                        raise Review("前五商品有未能核验的规格，已暂停")
                    break
                self.device.scroll(forward=True)
                frame = read()
                continue
            previous = frame.page.texts
            self.device.scroll(forward=True)
            frame = read()
        else:
            raise Review("商品列表超过自动核对范围")
        if len({(p.family, p.sales) for p in found.values()}) < 5 and not any(
            n.text in {"没有更多了", "已到底", "到底了"} for n in frame.nodes
        ):
            raise Review("可核验的同类商品不足五款，且无法确认列表到底")
        return list(found.values())

    def _validate_results(self, frame, query):
        self._check_context(frame)
        if not self._ranked_query:
            _assert_results(frame, query)
        elif (
            query != self._ranked_query
            or "综合排序" not in frame.page.texts
            or "筛选" not in frame.page.texts
            or "管理" in frame.page.texts
            or "确定" in frame.page.texts
        ):
            raise Review("翻页时搜索上下文已变化")
        elif any(n.text == query and n.center[1] < frame.height * 0.13 for n in frame.nodes):
            _assert_results(frame, query)
        elif not any(n.text == "综合排序" and n.center[1] < frame.height * 0.25 for n in frame.nodes):
            raise Review("请核对顶部搜索词")

    def search(self, query: str, *, line=None) -> list[Product]:
        if not _searchable(query):
            raise Review("搜索词无效，请检查原始品项")
        self._ranked_query = ""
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
        for _ in range(8):
            frame = self._read()
            if "综合排序" in frame.page.texts and "筛选" in frame.page.texts and "加载中..." not in frame.page.texts:
                break
            self.device.settle()
        self._check_context(frame)
        _assert_results(frame, query)
        if (
            line is not None
            and "销量" not in frame.page.texts
            and self.device.identity != "offline-demo"
        ):
            raise Review("没有销量排序入口，请核对快驴版本")
        if line is not None and "销量" in frame.page.texts:
            self._ranked_query = query
            return self._ranked(frame, line)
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
        self._validate_results(frame, query)
        matches = []
        for spot in _locations(frame):
            current = Product.from_card(spot)
            if current and current.sku == product.sku:
                if (
                    current.price != product.price
                    or current.size != product.size
                    or current.unit != product.unit
                    or current.sales != product.sales
                    or current.quality != product.quality
                ):
                    raise Review("价格或规格已变更，请重新预览")
                matches.append(spot)
        if len(matches) != 1:
            raise Review("商品缺货、重名或已移出可见区域，请重新预览")
        return Selection(frame, matches[0])

    def add_one(self, query: str, product: Product, reserve: Callable[[], None]) -> None:
        """写入意图在最后一次读屏后提交。出现异常时调用方只做核对。"""
        if self._ranked_query:
            for _ in range(31):
                frame = self._read()
                self._validate_results(frame, query)
                bottom = next(n.bounds[3] for n in frame.nodes if n.text == "筛选")
                if any(
                    Product.from_card(s) == product
                    and bottom + 15 < frame.nodes[s.spec_index].center[1] < frame.height * 0.89
                    for s in _locations(frame)
                ):
                    break
                self.device.scroll(forward=False)
            else:
                raise Review("无法重新定位已核价的商品")
        selection = self._select(query, product)
        point = selection.plus(self.device)
        # 滚动、弹窗和异步刷新都可能使加号移位。二次定位必须一致。
        checked = self._select(query, product)
        if checked.plus(self.device) != point or not checked.frame.contains(point):
            raise Review("加号位置发生变化，请重新预览")
        reserve()
        self._verified = False
        self.device.tap(point)

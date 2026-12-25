"""快驴页面导航与控件定位。所有可点击点都来自当前屏幕。"""

from __future__ import annotations

from . import cancellation

from dataclasses import dataclass, replace
import re
from typing import Callable

from .android import PACKAGE, Node
from .availability import row_limit
from .cards import CardLocation, _is_title, locate_cards, monthly_sales, title_index
from .cart_screen import CartView, is_cart, read_full_cart
from .device import Device, Frame, Point, Review
from .packing import Product, clean, matches, matches_quality
from .plan import CATEGORIES
from .plus import plus_centers
from .stores import picker_names, picker_target, store_check


def _only(nodes: list[Node], message: str) -> Node:
    if len(nodes) != 1 or not nodes[0].enabled:
        raise Review(message)
    return nodes[0]


_SEARCH_HINT = "搜索想要的商品"


def _home_search_controls(frame: Frame) -> list[Node]:
    nodes = [n for n in frame.nodes if n.enabled and n.center[1] < .25 * frame.height
             and n.text in {_SEARCH_HINT, "搜索", "搜索商品", "搜商品"}]
    # 首页橙色按钮和搜索提示同时存在。提示文字所在输入区域才会打开可输入的搜索页。
    hints = [n for n in nodes if n.text == _SEARCH_HINT and .20 * frame.width < n.center[0] < .75 * frame.width]
    return hints or nodes


def _is_home(frame: Frame) -> bool:
    return (
        "综合排序" not in frame.page.texts
        and not any(n.kind == "EditText" and n.focused for n in frame.nodes)
        and any(n.text == "首页" and n.center[1] < frame.height * 0.16 for n in frame.nodes)
        and bool(_home_search_controls(frame))
    )


def _tab_point(device: Device, frame: Frame, target: str, tabs: tuple[str, ...]) -> Point:
    from .visual_cards import region_text

    # 新版底部导航使用图片绘制，只有整排标签和位置都能核对时才点击。
    try:
        words = region_text(device.image(), (0, round(frame.height * 0.93), frame.width, frame.height))
    except Review as exc:
        raise Review("无法读取快驴首页底部导航，请打开购物车后重试") from exc
    labels = sorted((x, y, label) for x, y, label in words if label in tabs and y > frame.height * 0.95)
    if (
        tuple(label for _, _, label in labels) != tabs
        or max(y for _, y, _ in labels) - min(y for _, y, _ in labels) > frame.width * 0.02
        or not all(frame.width * 0.15 < b[0] - a[0] < frame.width * 0.25 for a, b in zip(labels, labels[1:]))
    ):
        raise Review("无法核对快驴底部导航")
    x, y, _ = labels[tabs.index(target)]
    return x + round(frame.width * 0.04), y


def _home_cart_point(device: Device, frame: Frame) -> Point:
    return _tab_point(device, frame, "购物车", ("分类", "订单", "购物车", "我的"))


def _search_inputs(frame: Frame) -> list[Node]:
    return [n for n in frame.nodes if n.kind == "EditText" and n.center[1] < .2 * frame.height
            and n.bounds[2] - n.bounds[0] > .25 * frame.width]


def _query_visible(frame: Frame, query: str) -> bool:
    sort_y = next((n.center[1] for n in frame.nodes if n.text == "综合排序"), frame.height)
    return any(clean(n.text) == clean(query) and n.center[1] < min(frame.height * .13, sort_y) for n in frame.nodes)


def _assert_results(frame: Frame, query: str) -> None:
    if _result_header(frame) is None:
        raise Review("请确认快驴已显示搜索结果，手机页面可能发生变化")
    if not _query_visible(frame, query):
        raise Review("搜索框内容与当前采购品项不一致")


def _result_header(frame: Frame) -> Node | None:
    sorts = [n for n in frame.nodes if n.text == "综合排序"]
    if len(sorts) != 1:
        return None
    row = [n for n in frame.nodes if abs(n.center[1] - sorts[0].center[1]) < frame.height * 0.025]
    filters = [n for n in row if n.text == "筛选"]
    if len(filters) == 1:
        return filters[0]
    prices = [n for n in row if n.text == "价格"]
    sales = [n for n in row if n.text == "销量"]
    return prices[0] if len(prices) == len(sales) == 1 and sorts[0].center[0] < sales[0].center[0] < prices[0].center[0] else None


def _locations(frame: Frame) -> list[CardLocation]:
    return locate_cards(tuple(n.text for n in frame.nodes))


_RESULT_LIMIT = 10
_MAX_RESULT_SCREENS = 8
_SALE_LABEL = re.compile(r"月售\s*\d+(?:\.\d+)?[万千]?\+?")


class _ResultWindow:
    """Keep the first ten ranked result positions across overlapping viewports."""

    def __init__(self):
        self.visible = ()
        self.start = 0

    def admit(self, keys, *, expanded=False):
        if not keys:
            return 0
        if self.visible:
            if expanded:
                shared = min(len(self.visible), len(keys))
                if self.visible[:shared] != keys[:shared]:
                    return 0
            else:
                overlaps = [size for size in range(1, min(len(self.visible), len(keys)) + 1)
                            if self.visible[-size:] == keys[:size] and any(name for name, _ in keys[:size])]
                if not overlaps or self.visible == keys:
                    return 0
                self.start += len(self.visible) - min(overlaps)
        self.visible = keys
        return max(0, min(len(keys), _RESULT_LIMIT - self.start))

    @property
    def complete(self):
        return self.start + len(self.visible) >= _RESULT_LIMIT


def _searchable(text: str) -> bool:
    return bool(text.strip()) and len(text) <= 80 and all(c.isprintable() for c in text)


def _empty_results(frame: Frame) -> bool:
    return any(re.fullmatch(
        r"(?:暂未|未|没有|没)(?:找|搜(?:索)?)到(?:相关|匹配)?(?:的)?商品(?:[，,。！!].*)?"
        r"|暂无(?:相关商品|商品|搜索结果)[。！!]?|搜索无结果",
        n.text,
    ) for n in frame.nodes)


def failed_search(frame: Frame):
    """仅识别带关键词、顶栏返回和清除图标的商品搜索失败页。"""
    nodes = frame.nodes
    if frame.page.package != PACKAGE or frame.page.sensitive or len(nodes) < 5:
        return None
    back, field, clear, error, reload_button = nodes[:5]
    if (back.text != "\ue005" or clear.text != "\ue000" or not _searchable(field.text)
            or not re.fullmatch(r"服务器开小差了[,，]请稍后重试[。！!]?", error.text)
            or reload_button.text != "重新加载" or not field.enabled or not reload_button.enabled):
        return None
    w,h = frame.width,frame.height
    if not (0 < back.center[0] < .1*w < field.center[0] < clear.center[0] < w
            and back.bounds[2] <= field.bounds[0] and field.bounds[2] <= clear.bounds[0]+3
            and 0 < field.center[1] < .1*h and
            all(abs(n.center[1]-field.center[1]) < .02*h for n in (back,clear))
            and .25*h < error.center[1] < reload_button.center[1] < .85*h
            and all(.27*w < n.center[0] < .73*w for n in (error,reload_button))
            and frame.contains(reload_button.center)):
        return None
    stop = next((i for i,n in enumerate(nodes) if n.text=="首页" and n.center[1]<.18*h),len(nodes))
    if any(n.text!="\ue012" and not n.text.isdigit() or n.center[1]<.8*h for n in nodes[5:stop]):
        return None
    if any(re.search("支付|结算|下单|收银|确认|退款|删除|重新登录|安全验证|更换门店",n.text)
           for n in nodes[:stop]):
        return None
    return field,reload_button


def active_layer(frame: Frame) -> Frame:
    """弹层下方的首页和搜索结果可能仍在 XML 中，不能点击这些背景控件。"""
    nodes = frame.nodes
    labels = [n.text for n in nodes]
    pickers=[i for i,n in enumerate(nodes) if clean(n.text) in {"选择收货地址","切换门店","选择配送地址"}
             and n.center[1]<.15*frame.height]
    if len(pickers)==1:
        index=pickers[0]
        end=next((i for i in range(index+1,len(nodes)) if labels[i] in
                  {"管理","去结算","综合排序","\ue058"} or
                  labels[i]=="首页" and nodes[i].center[1]<.18*frame.height),len(nodes))
        if any(n.text in {"\ue01c","\ue01e"} for n in nodes[index+1:end]):
            start=index-1 if index and labels[index-1]=="\ue005" else index
            visible=nodes[start:end]
            return replace(frame,page=replace(frame.page,nodes=visible,texts=tuple(n.text for n in visible)))
    if failed_search(frame):
        stop = next((i for i,n in enumerate(nodes) if n.text=="首页" and n.center[1]<.18*frame.height),
                    len(nodes))
        visible=nodes[:stop]
        return replace(frame,page=replace(frame.page,nodes=visible,texts=tuple(n.text for n in visible)))
    # 从搜索编辑框、商品详情或无结果页打开的购物车也可能保留后台页面的全部节点。
    heads = [i for i in range(len(nodes)-4)
             if labels[i:i+2] == ["\ue005","\ue058"] and labels[i+3]=="\ue059"
             and labels[i+4] in {"管理","退出管理"} and nodes[i].center[0]<.12*frame.width
             and max(n.center[1] for n in nodes[i:i+5])<.16*frame.height]
    if len(heads)==1 and all(n.text not in {"综合排序","选择收货地址","加入购物车"}
                             for n in nodes[heads[0]+5:]):
        start=heads[0]
        end=next((i for i in range(start+5,len(nodes)) if labels[i]=="首页" and
                  nodes[i].center[1]<frame.height*.18),len(nodes))
        visible=nodes[start:end]
        return replace(frame,page=replace(frame.page,nodes=visible,texts=tuple(n.text for n in visible)))
    editors = [n for n in _search_inputs(frame) if n.focused]
    if len(editors) == 1:
        editor = editors[0]
        row = {n.center: n for n in nodes if n.text in {"搜索", "\ue005"}
               and abs(n.center[1] - editor.center[1]) < .025 * frame.height}
        buttons = [n for n in row.values() if n.text == "搜索" and n.center[0] > editor.center[0]]
        if len(buttons) == 1:
            visible = (editor, *row.values())
            return replace(frame, page=replace(frame.page, nodes=visible, texts=tuple(n.text for n in visible)))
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
    # 从搜索结果进入的详情层会保留整个搜索列表。底部“购物车”文字和图标是同一入口。
    heads = [i for i, n in enumerate(nodes) if i > order and n.text == "\ue005"
             and n.center[0] < .12 * frame.width and n.center[1] < .12 * frame.height]
    if len(heads) == 1 and {"加入收藏", "购物车", "加入购物车"} <= set(labels[heads[0]:]):
        end = next((i for i in range(heads[0], len(nodes))
                    if nodes[i].text == "首页" and nodes[i].center[1] < frame.height * .18), len(nodes))
        visible = nodes[heads[0]:end]
        return replace(frame, page=replace(frame.page, nodes=visible, texts=tuple(n.text for n in visible)))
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

    def quantity(self, device: Device, point: Point) -> int:
        return _row_quantity(self.frame, device, point)


@dataclass(frozen=True)
class VisualSelection:
    frame: Frame
    row_y: int

    def plus(self, device: Device) -> Point:
        points = plus_centers(device.image(), self.row_y)
        if len(points) != 1:
            raise Review("未识别到补读规格行唯一的橙色加号")
        return points[0]

    def quantity(self, device: Device, point: Point) -> int:
        return _row_quantity(self.frame, device, point)


def _row_quantity(frame: Frame, device: Device, point: Point) -> int:
    from .visual_cards import region_text

    width = frame.width
    x, y = point
    left, right = x - round(width * .115), x - round(width * .035)
    top, bottom = y - round(width * .026), y + round(width * .026)
    rows = [n for n in frame.nodes if left <= n.center[0] < right and top <= n.center[1] <= bottom]
    quantities = [int(m[1]) for n in rows if (m := re.fullmatch(r"(?:数量[：:]?)?(\d{1,4})", clean(n.text)))]
    if len(quantities) == 1:
        return quantities[0]
    if not quantities and any(clean(n.text) in {"+", "加购", "增加", "加入购物车"} and n.center == point
                              for n in frame.nodes) and not any(clean(n.text) in {"-", "−", "减少"} for n in rows):
        return 0

    image = device.image()
    numbers = [int(text) for _, _, text in region_text(image, (left, top, right, bottom))
               if re.fullmatch(r"\d{1,4}", text)]
    if len(numbers) == 1:
        return numbers[0]
    if not numbers and all(min(pixel) >= 220 for pixel in image.crop((left, top, right, bottom)).getdata()):
        return 0
    raise Review("商品页未能核对该规格的已加购份数")


class MobileShop:
    def __init__(self, device: Device, store: str, *, match_names=None):
        if not store or not store.strip():
            raise Review("请先绑定快驴门店")
        self.device = device
        self.store = store
        self._verified = False
        self._ranked_query = ""
        self._last_search = ""
        self.grade_filtered = False
        self._best_effort = False
        self._verified_address = ""
        self.evidence = {}
        self.match_names = match_names
        self.name_decisions = {}

    def same_product(self, line, name, quality):
        if matches(line, name, quality):
            return True
        query = clean(line.get("original_query", line["query"]))
        return matches_quality(line, quality) and self.name_decisions.get((query, clean(name)), False)

    def _resolve_names(self, line, names):
        if self.match_names is None:
            return
        query = clean(line.get("original_query", line["query"]))
        candidates = list(dict.fromkeys(
            clean(name) for name, grade in names
            if matches_quality(line, grade) and not matches(line, name, grade)
            and (query, clean(name)) not in self.name_decisions
            and not any(mark in name for mark in ("…", "..."))
        ))
        if candidates:
            try:
                approved = self.match_names(query, candidates)
            except Review:
                if not line.get("best_effort"):
                    raise
                approved = set()
            self.name_decisions.update({(query, name): name in approved for name in candidates})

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

    def _cart_page(self, frame: Frame, *, protect_phone=False, dismiss_search=True) -> Frame:
        if is_cart(frame) or self._state(frame) == "selection":
            return frame
        home = _is_home(frame)
        if protect_phone and not home:
            raise Review("其他门店有待付款订单，请在付款结束后返回快驴首页或购物车再继续")
        cutoff = 0.9 if home else 0.55
        entries = [n for n in frame.nodes if n.text in {"购物车", "查看购物车", "\ue012"}
                   and n.center[1] > frame.height * cutoff]
        if "加入收藏" in frame.page.texts and "加入购物车" in frame.page.texts:
            entries = [n for n in entries if n.text == "购物车" and n.center[1] > .9 * frame.height]
        if not home and not entries and dismiss_search:
            editors = [n for n in frame.nodes if n.kind == "EditText" and n.focused and n.center[1] < .2 * frame.height]
            backs = [n for n in frame.nodes if n.text == "\ue005" and n.center[0] < .12 * frame.width
                     and n.center[1] < .16 * frame.height]
            if len(editors) == len(backs) == 1:
                self._tap(frame, backs[0])
                return self._cart_page(self._read(), protect_phone=protect_phone, dismiss_search=False)
        if home and not entries:
            point = _home_cart_point(self.device, frame)
            checked = self._read()
            if (not _is_home(checked) or self._state(checked) == "selection" or not checked.contains(point)
                    or _home_cart_point(self.device, checked) != point):
                raise Review("快驴首页的购物车入口发生变化，请重试")
            self.device.tap(point)
        else:
            self._tap(frame, _only(entries, "找不到唯一的购物车入口，请打开快驴首页或购物车"))
        for _ in range(5):
            current = self._read()
            if is_cart(current) or self._state(current) == "selection":
                return current
            self.device.settle()
        raise Review("未能打开快驴购物车，请检查手机页面")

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
        if _is_home(frame):
            frame = self._cart_page(frame)
        if self._state(frame) != "selection":
            if not is_cart(frame):
                raise Review("请打开快驴首页或购物车，便于核对收货门店")
            frame = self._open_picker(frame)
        names = picker_names(frame.page)
        if not names:
            raise Review("未识别到完整的快驴门店列表，请检查手机")
        return names

    def open_cart(self):
        """返回快驴购物车页面，供采购员自行结算。"""
        self._cart_page(self._read())

    def cart(self, suppliers=(), *, switch=False) -> CartView:
        """先核对门店，再读取数量。写入后只核对，不能自动切换来掩盖错店。"""
        self._verified = False
        frame = self._cart_page(self._read())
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

        frame = self._cart_page(self._read(), protect_phone=protect_phone)
        frame = self._ensure_store(frame, switch=expected is None)
        cleared = clear_verified(self, frame, expected)
        self._verified = True
        return cleared

    def _check_context(self, frame: Frame) -> None:
        if not self._verified or self._state(frame) in {"conflict", "selection"}:
            raise Review("当前门店与已核对的购物车不一致")

    def _open_search(self, frame: Frame, *, retry=True, allow_visible_query=False) -> Frame:
        self._check_context(frame)
        if failed_search(frame):
            return self._edit_failed_search(frame)
        if any(n.focused for n in _search_inputs(frame)):
            return frame
        if is_cart(frame):
            navigation = [n for n in frame.nodes if n.text in {"去选购", "继续选购", "去逛逛"}]
            if not navigation:
                navigation = [
                    n for n in frame.nodes if n.text == "首页" and n.center[1] > 0.8 * frame.height
                ]
            if navigation:
                self._tap(frame, _only(navigation, "无法定位购物车的选购入口"))
                frame = self._read()
            else:
                tabs = ("首页", "分类", "订单", "购物车", "我的")
                try:
                    point = _tab_point(self.device, frame, "首页", tabs)
                except Review:
                    # 搜索内打开的购物车可能没有底栏，可返回上一次搜索。
                    self.device.back()
                else:
                    checked = self._read()
                    if not is_cart(checked) or _tab_point(self.device, checked, "首页", tabs) != point:
                        raise Review("快驴首页入口发生变化，请重试")
                    self.device.tap(point)
                frame = self._read()
            if is_cart(frame):
                raise Review("无法从购物车返回快驴首页或搜索页")
        self._check_context(frame)
        if failed_search(frame):
            return self._edit_failed_search(frame)
        if _empty_results(frame) and self._last_search:
            field = _only([n for n in frame.nodes if clean(n.text) == clean(self._last_search)
                           and n.center[1] < .13 * frame.height], "无法定位上次搜索词")
            self._tap(frame, field)
            frame = self._read()
            self._check_context(frame)
            return frame
        if "综合排序" in frame.page.texts:
            # 销量栏滚到屏幕顶端时，搜索框随列表移出屏幕。
            for _ in range(_MAX_RESULT_SCREENS):
                if self._last_search and _query_visible(frame, self._last_search):
                    break
                header = _result_header(frame)
                if header is None or header.center[1] >= frame.height * .075:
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
                and not "\ue000" <= n.text[0] <= "\uf8ff"
                and n.text not in {"全部", "快递发货", "搜索"}
            ]
            if self._last_search and not allow_visible_query:
                head = [n for n in head if clean(n.text) == clean(self._last_search)]
            if len(head) == 1:
                self._tap(frame, _only(head, "无法定位上一次搜索词"))
                frame = self._read()
            elif retry and _result_header(frame) is not None:
                self.device.back()
                frame = self._read()
                if _is_home(frame) or _search_inputs(frame):
                    return self._open_search(frame, retry=False)
                if "综合排序" in frame.page.texts:
                    # 返回后可能落到更早的一次结果页；只允许聚焦该页唯一可见的搜索词。
                    return self._open_search(frame, retry=False, allow_visible_query=True)
                raise Review("无法返回首页或重新展开搜索框")
            else:
                raise Review("无法定位上一次搜索词")
        if not _search_inputs(frame):
            entrance = _only(
                _home_search_controls(frame) if _is_home(frame) else [
                    n
                    for n in frame.nodes
                    if n.text in {"搜索", "搜索商品", "搜商品"} and n.center[1] < 0.25 * frame.height
                ],
                "请在快驴首页展开商品搜索框",
            )
            self._tap(frame, entrance)
            frame = self._read()
            # 新版首页的「搜索」有时先展示推荐词的结果，需要再点顶部词条。
            if retry and not _search_inputs(frame):
                self.device.settle()
                frame = self._read()
                if "综合排序" in frame.page.texts:
                    return self._open_search(frame, retry=False)
        self._check_context(frame)
        return frame

    def _edit_failed_search(self, frame):
        """在上次搜索失败页重新编辑，绝不点后层首页。"""
        target = failed_search(frame)
        current = self._read()
        self._check_context(current)
        if not target or failed_search(current)!=target:
            raise Review("快驴搜索失败页已变化，请重新观察")
        self._tap(current,target[0])
        for _ in range(3):
            current = self._read()
            self._check_context(current)
            if _search_inputs(current):
                return current
            self.device.settle()
        raise Review("快驴搜索服务异常，未能重新打开输入框")

    def _reload_search(self, frame, query):
        target = failed_search(frame)
        if not target or clean(target[0].text)!=clean(query):
            raise Review("故障页关键词不一致，停止重载")
        self.device.settle()
        current = self._read()
        self._check_context(current)
        if failed_search(current) != target:
            raise Review("搜索失败页已更新，未点击旧按钮")
        self._tap(current,target[1])
        self.device.settle()

    def _ranked(self, frame, line, *, prefer_grade=True):
        """选择销量与等级，滚动收集不同卡片及包装。列表顶置商品未必按月售排列。"""
        quality = CATEGORIES.get(line.get("category"), "")

        def read():
            for _ in range(5):
                current = self._read()
                self._check_context(current)
                if _empty_results(current) and _query_visible(current, line["query"]):
                    return current
                if "综合排序" in current.page.texts and "加载中..." not in current.page.texts:
                    return current
                self.device.settle()
            raise Review("快驴结果未加载完成")

        def control(screen, label):
            return _only([n for n in screen.nodes if n.text == label], "无法唯一识别" + label)

        if line.get("fill_missing"):
            return self._bounded_candidates(frame, line, read)
        self._tap(frame, control(frame, "销量"))
        frame = read()
        for _ in range(_MAX_RESULT_SCREENS):
            header = _result_header(frame)
            if _query_visible(frame, line["query"]) or header is None or header.center[1] >= frame.height * .075:
                break
            self.device.scroll(forward=False)
            frame = read()
        _assert_results(frame, line["query"])
        kind = "牛心白" if line.get("original_query", line["query"]) == "牛心菜" else ""
        expected = "已选：" + (kind + "，" if kind else "") + quality
        self.grade_filtered = expected in frame.page.texts
        if (quality and prefer_grade and not self._best_effort and "品质等级" in frame.page.texts and "筛选" in frame.page.texts
                and not self.grade_filtered):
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
            self.grade_filtered = True
            if line.get("best_effort") and _empty_results(frame):
                return []
            _assert_results(frame, line["query"])
            if expected not in frame.page.texts:
                raise Review("快驴品质等级未能回读")
        elif (self._best_effort or not prefer_grade) and any(label.startswith("已选：") for label in frame.page.texts) and "筛选" in frame.page.texts:
            self._tap(frame, control(frame, "筛选"))
            panel = self._read()
            self._tap(panel, control(panel, "重置"))
            panel = self._read()
            self._tap(panel, control(panel, "确定"))
            frame = read()
            _assert_results(frame, line["query"])
            self.grade_filtered = False

        return self._bounded_candidates(frame, line, read)

    def _bounded_candidates(self, frame, line, read):
        from .visual_cards import screen_text, visual_cards
        from .badges import recent_badge

        found = {}
        opened = set()
        window = _ResultWindow()
        expanded = False
        screens = 1

        def read_visual(screen):
            words = screen_text(self.device, screen)
            cards = visual_cards(words, screen.width, allow_ungraded=self._best_effort)
            sales = sorted((y, monthly_sales(match[0])) for _, y, text in words
                           if (match := _SALE_LABEL.match(text)))
            return cards, sales

        def remember(product):
            key = product.sku, product.sales
            if key in found and found[key].price != product.price:
                raise Review("同款价格在翻页时变化")
            if key in found and found[key].purchase_label=="最近买过" and not product.purchase_label:
                product=replace(product,purchase_label="最近买过")
            if key in found and found[key].stock_limit is not None and product.stock_limit is None:
                product=replace(product,stock_limit=found[key].stock_limit)
            found[key] = product

        for _ in range(_MAX_RESULT_SCREENS + _RESULT_LIMIT):
            self._validate_results(frame, line["query"])
            header = _result_header(frame).bounds[3]
            native_sales = [(i, monthly_sales(node.text)) for i, node in enumerate(frame.nodes)
                            if node.center[1] > header and _SALE_LABEL.fullmatch(node.text)]
            native_control = visual_control = None
            if native_sales:
                locations = _locations(frame)
                slots = []
                for index, sales in native_sales:
                    spots = tuple(spot for spot in locations if spot.title_index < index <= spot.spec_index)
                    name = spots[0].name if spots else self._title_above_sale(frame, index)
                    slots.append((index, (clean(name), sales), spots))
                # 缺货卡片经常省略月售，仍占据排序结果中的一个位置。
                for index, node in enumerate(frame.nodes[:-1]):
                    title = frame.nodes[index + 1]
                    if (node.text in {"补货中", "已售罄", "已下架"} and title.center[1] > header
                            and "到货提醒" in [n.text for n in frame.nodes[index + 2:index + 14]]):
                        if not any(index < i < index + 5 for i, _ in native_sales):
                            slots.append((index, (clean(title.text), -1), ()))
                slots.sort(key=lambda slot: slot[0])
                keys = tuple(key for _, key, _ in slots)
                limit = window.admit(keys, expanded=expanded)
                if not limit:
                    break
                spots = [spot for _, _, group in slots[:limit] for spot in group]
                self._resolve_names(line, ((spot.name, spot.card.quality) for spot in spots))
                named = {spot.title_index for spot in spots if spot.supplier}
                image, labels = None, {}
                for spot in spots:
                    if not self.same_product(line, spot.name, spot.card.quality):
                        continue
                    compare_only = spot.title_index not in named and frame.nodes[spot.end_index].text == "收起"
                    product = Product.from_card(spot, compare_only=compare_only, allow_multi=self._best_effort)
                    if product:
                        from .piece_counts import pack_labels
                        product=replace(product,stock_limit=row_limit(frame,spot.spec_index),
                            piece_labels=pack_labels(frame,spot.title_index,spot.spec_index))
                        if not product.purchase_label:
                            if image is None:
                                try:
                                    image = self.device.image()
                                except (AttributeError, Review, OSError):
                                    image = False
                            if image and spot.title_index not in labels:
                                title = frame.nodes[spot.title_index]
                                labels[spot.title_index]=recent_badge(image,title.bounds[1])
                            if labels.get(spot.title_index):
                                product = replace(product,purchase_label=labels[spot.title_index])
                        remember(product)
                    control = frame.nodes[spot.spec_index]
                    key = clean(spot.name), spot.card.sales
                    if (native_control is None and key not in opened and spot.card.reason.startswith("请点选规格")
                            and header + 15 < control.center[1] < frame.height * .88):
                        native_control = key, control
                    if native_control is None and key not in opened and self._best_effort:
                        # 「全部规格」可能排在商家进店按钮后面，不能只依赖价格旁的「选规格」。
                        stop=next((i for i,n in enumerate(frame.nodes) if i>spot.spec_index
                                   and (_SALE_LABEL.fullmatch(n.text) or n.text=="收起")),len(frame.nodes))
                        more=[n for n in frame.nodes[spot.spec_index+1:stop]
                              if n.text in {"全部规格","更多规格","展开规格"} and n.enabled
                              and control.center[1]<n.center[1]<frame.height*.88
                              and header+15<n.center[1] and n.center[0]>frame.width*.63]
                        if len(more)==1:
                            native_control=key,more[0]
            else:
                cards, sales = read_visual(frame)
                by_row = {card.sale_y: card for card in cards}
                keys = tuple((clean(by_row[y].title) if y in by_row else "", count) for y, count in sales)
                limit = window.admit(keys, expanded=expanded)
                if not limit:
                    break
                allowed = {y for y, _ in sales[:limit]}
                cards = [card for card in cards if card.sale_y in allowed]
                self._resolve_names(line, ((card.title, card.quality) for card in cards))
                for card in cards:
                    if not self.same_product(line, card.title, card.quality):
                        continue
                    for product in card.products:
                        remember(product)
                    key = clean(card.title), card.sales
                    if (visual_control is None and key not in opened and card.expand
                            and header + 15 < card.expand[1] < frame.height * .88):
                        visual_control = key, card

            if native_control:
                key, control = native_control
                opened.add(key)
                self._tap(frame, control)
            elif visual_control:
                key, card = visual_control
                checked = read()
                self._validate_results(checked, line["query"])
                if card not in read_visual(checked)[0]:
                    break
                opened.add(key)
                self.device.tap(card.expand)
            elif (window.complete or screens >= _MAX_RESULT_SCREENS
                  or any(t in {"没有更多了", "已到底", "到底了"} for t in frame.page.texts)):
                break
            else:
                self.device.scroll(forward=True)
                screens += 1
            expanded = bool(native_control or visual_control)
            frame = read()
        return list(found.values())

    @staticmethod
    def _title_above_sale(frame, index):
        sales = frame.nodes[index]
        near=[node for node in frame.nodes[max(0,index-12):index] if node.text.strip()]
        pos=title_index([node.text.strip() for node in near],len(near))
        if pos>=0 and _is_title(near[pos].text) and 0<sales.center[1]-near[pos].center[1]<frame.width*.27:
            return near[pos].text
        titles = [node for node in frame.nodes[max(0, index - 7):index]
                  if 0 < sales.center[1] - node.center[1] < frame.width * .13
                  and abs(node.bounds[0] - sales.bounds[0]) < frame.width * .08
                  and _is_title(node.text) and node.text not in {"普通","优质","尖货"}]
        return titles[-1].text if titles else ""

    def _validate_results(self, frame, query):
        self._check_context(frame)
        if not self._ranked_query:
            _assert_results(frame, query)
        elif (
            query != self._ranked_query
            or _result_header(frame) is None
            or "管理" in frame.page.texts
            or "确定" in frame.page.texts
        ):
            raise Review("翻页时搜索上下文已变化")
        elif any(n.text == query and n.center[1] < frame.height * 0.13 for n in frame.nodes):
            _assert_results(frame, query)
        elif not any(n.text == "综合排序" and n.center[1] < frame.height * 0.25 for n in frame.nodes):
            raise Review("请核对顶部搜索词")

    def search(self, query: str, *, line=None, prefer_grade=True) -> list[Product]:
        if not _searchable(query):
            raise Review("搜索词无效，请检查原始品项")
        self._ranked_query = ""
        self.grade_filtered = False
        self._best_effort = bool(line and line.get("best_effort"))
        frame = self._open_search(self._read())
        for _ in range(4):
            editors = _search_inputs(frame)
            if len([n for n in editors if n.focused] or editors) == 1:
                break
            self.device.settle()
            frame = self._read()
        else:
            raise Review("无法唯一定位搜索框")
        editor = _only([n for n in editors if n.focused] or editors, "无法唯一定位搜索框")
        if not editor.focused:
            self._tap(frame, editor)
        self.device.enter_query(query)
        for _ in range(4):
            frame = self._read()
            self._check_context(frame)
            focused = [n for n in _search_inputs(frame) if n.focused and clean(n.text) == clean(query)]
            if len(focused) == 1:
                x, y = focused[0].center
                buttons = {n.center: n for n in frame.nodes if n.text == "搜索" and n.center[0] > x
                           and abs(n.center[1] - y) < frame.height * .025}
                if len(buttons) == 1:
                    self._tap(frame, next(iter(buttons.values())))
                    break
            self.device.settle()
        else:
            raise Review("无法识别搜索按钮" if len(focused) == 1 else "输入的搜索词未能读回")
        self._last_search = query
        reloads = 0
        for _ in range(8):
            frame = self._read()
            if failed_search(frame):
                if reloads >= 2:
                    raise Review("快驴搜索服务仍不可用，已重载两次，保留已加商品")
                self._reload_search(frame,query)
                reloads += 1
                continue
            if _empty_results(frame) and _query_visible(frame, query):
                self._check_context(frame)
                return []
            header = _result_header(frame)
            if header is not None and "加载中..." not in frame.page.texts:
                if _query_visible(frame, query):
                    break
                if header.center[1] < frame.height * .075:
                    self.device.scroll(forward=False)
                    continue
            self.device.settle()
        self._check_context(frame)
        _assert_results(frame, query)
        if (
            line is not None
            and "销量" not in frame.page.texts
            and not line.get("fill_missing")
            and self.device.identity != "offline-demo"
        ):
            raise Review("没有销量排序入口，请核对快驴版本")
        if line is not None and ("销量" in frame.page.texts or line.get("fill_missing")):
            self._ranked_query = query
            return self._ranked(frame, line, prefer_grade=prefer_grade)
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

    def _visual_selection(self, frame: Frame, product: Product, safe_top: float) -> VisualSelection | None:
        if not self._best_effort or any(n.text.startswith("月售") for n in frame.nodes):
            return None
        from .visual_cards import screen_text, visual_cards

        cards = visual_cards(screen_text(self.device, frame), frame.width, allow_ungraded=True)
        rows = [y for card in cards for current, y in card.rows
                if current == product and safe_top < y < frame.height * .89]
        if len(rows) > 1:
            raise Review("截图中有多个相同规格，无法唯一定位加号")
        return VisualSelection(frame, rows[0]) if rows else None

    def _select(self, query: str, product: Product) -> Selection | VisualSelection:
        frame = self._read()
        self._validate_results(frame, query)
        matches = []
        for spot in _locations(frame):
            current = Product.from_card(spot, allow_multi=self._best_effort)
            if current and current.sku == product.sku:
                if self._ranked_query and current.sales != product.sales:
                    continue
                if (
                    current.price != product.price
                    or current.size != product.size
                    or current.unit != product.unit
                    or current.sales != product.sales
                    or current.quality != product.quality
                ):
                    raise Review("价格或规格已变更，请重新预览")
                matches.append(spot)
        if len(matches) == 1:
            return Selection(frame, matches[0])
        if not matches and self._ranked_query:
            safe_top = _result_header(frame).bounds[3] + frame.width * .09
            if selection := self._visual_selection(frame, product, safe_top):
                return selection
        raise Review("商品缺货、重名或已移出可见区域，请重新预览")

    def locate_addition(self, query: str, product: Product, *, expected_count=None):
        """只定位和二次核实，不执行加购。"""
        selection = None
        if self._ranked_query:
            for _ in range(_MAX_RESULT_SCREENS + 1):
                frame = self._read()
                self._validate_results(frame, query)
                bottom = _result_header(frame).bounds[3]
                # 吸顶筛选栏会盖住靠得太近的加号，给整个按钮留出空间。
                safe_top = bottom + frame.width * 0.09
                if any(
                    Product.from_card(s, allow_multi=self._best_effort) == product
                    and safe_top < frame.nodes[s.spec_index].center[1] < frame.height * 0.89
                    for s in _locations(frame)
                ):
                    break
                if selection := self._visual_selection(frame, product, safe_top):
                    break
                self.device.scroll(forward=False)
            else:
                raise Review("无法重新定位已核价的商品")
        selection = selection or self._select(query, product)
        point = selection.plus(self.device)
        # 滚动、弹窗和异步刷新都可能使加号移位。二次定位必须一致。
        checked = self._select(query, product)
        if checked.plus(self.device) != point or not checked.frame.contains(point):
            raise Review("加号位置发生变化，请重新预览")
        if expected_count is not None and checked.quantity(self.device, point) != expected_count:
            raise Review("商品页当前份数已变化，未点击加购")
        if expected_count is not None and isinstance(checked,Selection):
            limit=row_limit(checked.frame,checked.location.spec_index)
            if limit is not None and expected_count>=limit:
                raise Review("本规格已达到当前可购上限，停止加购")
        return point

    def add_one(self, query: str, product: Product, reserve: Callable[[], None], *, expected_count=None) -> None:
        """写入意图在最后一次读屏后提交。出现异常时调用方只做核对。"""
        point=self.locate_addition(query,product,expected_count=expected_count)
        callback = getattr(self, "on_verified_selection", None)
        if callback:
            callback(query, product)
            # 截图期间可能刷新，写入前重新确认加号和数量。
            point = self.locate_addition(query,product,expected_count=expected_count)
        reserve()
        if expected_count is None:
            self._verified = False
        self.device.tap(point)
        if expected_count is not None:
            problem = ""
            for _ in range(4):
                try:
                    after = self._select(query, product)
                    if after.quantity(self.device, after.plus(self.device)) == expected_count + 1:
                        return
                except Review as exc:
                    problem = str(exc)
                self.device.settle()
            raise Review("加购后未能在商品页核对新增份数" + (f" · {problem}" if problem else ""))

    def add_many(self, query: str, product: Product, reserve: Callable[[], None], *, expected_count: int, count: int) -> None:
        """持久化整批意图后连点；每次仍核验页面与加号，最后统一核验数量。"""
        if type(count) is not int or count < 1:
            raise Review("批量加购份数无效")
        point = self.locate_addition(query, product, expected_count=expected_count)
        callback = getattr(self, "on_verified_selection", None)
        if callback:
            callback(query, product)
            point = self.locate_addition(query, product, expected_count=expected_count)
        selected = self._select(query, product)
        if selected.plus(self.device) != point or not selected.frame.contains(point):
            raise Review("批量加购前页面或加号发生变化")
        if product.stock_limit is not None and expected_count + count > product.stock_limit:
            raise Review("批量加购超过已核实的可购上限")
        if isinstance(selected, Selection):
            limit = row_limit(selected.frame, selected.location.spec_index)
            if limit is not None and expected_count + count > limit:
                raise Review("批量加购超过当前可购上限")
        reserve()
        for index in range(count):
            cancellation.check()
            if index:
                current = self._select(query, product)
                if current.plus(self.device) != point or not current.frame.contains(point):
                    raise Review("批量加购期间页面或加号发生变化，请核对购物车")
                if isinstance(current, Selection):
                    limit = row_limit(current.frame, current.location.spec_index)
                    if limit is not None and expected_count + count > limit:
                        raise Review("批量加购期间库存变化，请核对购物车")
            self.device.tap(point)
        for _ in range(4):
            try:
                after = self._select(query, product)
                if after.quantity(self.device, after.plus(self.device)) == expected_count + count:
                    return
            except Review:
                pass
            self.device.settle()
        raise Review("批量加购后无法核对全部份数，请回读购物车")

"""逐屏枚举可操作按钮。模型只选择本屏编号，不提供坐标。"""

from __future__ import annotations

from dataclasses import dataclass
import re

from ..cart_screen import is_cart
from ..checkout import require
from ..device import Review
from ..mobile import active_layer, failed_search, _home_search_controls, _is_home, _query_visible, _search_inputs, _tab_point
from ..packing import clean
from ..stores import store_check
from .intent import query
from .identity import observed_title_index
from .observation import capture, safe_frame

UNSAFE = re.compile(r"支付|付款|结算|下单|购买|收货|退款|售后|退货|删除|清空|加购|发货|确认|加入|[+＋]")
SPEC = {"选规格", "规格", "更多规格", "全部规格", "展开规格", "选择规格", "收起", "收起规格"}
SUPPLIERS = {"其他供应商", "其他报价", "更多报价", "更多商家", "其他商家"}
SORT = {"综合排序", "销量", "销量优先", "按销量", "价格"}
DISMISS = {"关闭", "关闭弹窗", "关闭广告", "我知道了", "知道了", "取消", "暂不", "暂不领取",
           "稍后再说", "暂不更新", "不用了", "跳过", "×", "✕", "✖"}
CLOSE_ID = re.compile(r"(?:dialog|popup|modal).*close|close.*(?:dialog|popup|modal)", re.I)
SALES = {"销量", "销量优先", "按销量", "按销量排序", "销量从高到低", "销量排行", "销量排序"}


class StaleNavigation(Review):
    """尚未执行手势，当前控件和原观察不再一致。"""


@dataclass(frozen=True)
class Button:
    kind: str
    label: str
    point: tuple
    node: object = None
    candidate: str = ""

    def describe(self, index):
        item = {"id": index, "label": self.label, "center": list(self.point)}
        if self.candidate:
            item["candidate_id"] = self.candidate
        return item


def _point_safe(frame, node):
    x, y = node.center
    require(node.enabled and frame.contains(node.center) and not UNSAFE.search(node.text),
            "目标控件无效或涉及交易，拒绝点击")
    for other in frame.nodes:
        left, top, right, bottom = other.bounds
        if left <= x <= right and top <= y <= bottom and UNSAFE.search(other.text):
            raise Review("目标被交易控件遮挡，拒绝点击")


def _front_cart(frame):
    back = [node.text for node in frame.nodes[:2]] == ["\ue005","\ue058"]
    return is_cart(frame) and "综合排序" not in frame.page.texts and (
        back or any(node[2] == "综合排序" for node in frame.page.tree))


def _header(frame):
    # 快驴虚拟列表把滚过顶栏的规格和价格也放在相同的 y 区间。顶栏由
    # 返回、关键词和清除三个相邻节点组成，先定位前景，不能拿背后的标价当关键词。
    if len(frame.nodes)>=3 and frame.nodes[0].text=="\ue005" and frame.nodes[2].text=="\ue000":
        back, field, clear = frame.nodes[:3]
        y = field.center[1]
        if (field.text and not "\ue000" <= field.text[0] <= "\uf8ff" and field.enabled and
                .015*frame.height < y < .09*frame.height and
                max(abs(back.center[1]-y), abs(clear.center[1]-y)) < .02*frame.height and
                back.center[0] < .10*frame.width < field.center[0] < clear.center[0] < frame.width and
                back.bounds[2] <= field.bounds[0] and field.bounds[2] <= clear.bounds[0]+3):
            return field
        return None
    if any(n.text=="\ue051" and n.center[1]<.10*frame.height for n in frame.nodes):
        return None
    nodes = [n for n in frame.nodes if n.text and .10 * frame.width < n.center[0] < .83 * frame.width
             and .015 * frame.height < n.center[1] < .09 * frame.height and not "\ue000" <= n.text[0] <= "\uf8ff"
             and n.text not in {"全部", "快递发货", "筛选", "综合排序", "销量", "价格"}]
    return nodes[0] if len(nodes) == 1 else None


def result_matches(frame, term):
    inputs = [n for n in _search_inputs(frame) if n.center[1] < .13*frame.height]
    if inputs:
        return len(inputs)==1 and clean(inputs[0].text)==clean(term) and _query_visible(frame,term)
    if frame.nodes and (frame.nodes[0].text=="\ue005" or
                        any(n.text=="\ue051" and n.center[1]<.10*frame.height for n in frame.nodes)):
        header = _header(frame)
        return bool(header and clean(header.text)==clean(term))
    return _query_visible(frame, term)


def related_searches(frame):
    """枚举前景的横向相关搜索词。只向选购员提供页面原文，不自动发起检索。"""
    if not _header(frame):
        return []
    sort_y = next((n.center[1] for n in frame.nodes if n.text=="综合排序"),0)
    rows={}
    for n in frame.nodes:
        x,y=n.center
        text=clean(n.text)
        if not (.17*frame.height<y<min(sort_y,.36*frame.height) and 0<x<frame.width
                and n.enabled and 2<=len(text)<=18 and not UNSAFE.search(text)
                and text not in SORT|SPEC|SUPPLIERS|{"加工方式","筛选","形态","包装方式","品牌","商品分类",
                    "单个规格","品质等级","快递发货","全部","规格重量","净重","冻品大单","产地","配送方式"}
                and re.fullmatch(r"[\u3400-\u9fffA-Za-z0-9（）()· -]+",text)):
            continue
        rows.setdefault(n.bounds[1],[]).append((x,text))
    options=[]
    for values in rows.values():
        if len(values)>=3 and max(x for x,_ in values)-min(x for x,_ in values)>.42*frame.width:
            options.extend(t for _,t in sorted(values))
    return list(dict.fromkeys(options))[:12]


def _owner(seen, idx):
    n = seen.frame.nodes[idx]
    possible = []
    for c in seen.view["cards"]:
        i = observed_title_index(seen, c)
        if i is None or i not in c["evidence"]:
            continue
        x = seen.frame.nodes[i]
        if x.center[1] < n.center[1]:
            possible.append((x.center[1], c["title"]))
    return max(possible)[1] if possible else ""


class Navigator:
    def __init__(self, shop):
        self.shop, self.device = shop, shop.device
        self.identity, self.store = self.device.identity, shop.store
        self.last_query, self.typed = "", ""
        self.search_reloads = 0

    def guard(self, frame):
        frame = active_layer(safe_frame(frame))
        require(self.device.identity == self.identity, "手机连接已变更")
        self.shop._check_context(frame)
        state = store_check(frame.page, self.store)["status"]
        if is_cart(frame) and state != "match":
            address = self.shop._address(frame)
            require(address and address == self.shop._verified_address, "门店地址不明或已改变")
        if state == "unknown" and not is_cart(frame):
            require(self.shop._verified and self.shop.store == self.store, "门店未经核验")
        return frame

    def fresh(self, seen):
        current = self.guard(self.device.capture())
        if not (_is_home(seen.frame) and _is_home(current)):
            # 列表动画可能短暂改变控件布局。只补读一次，前后台、门店及控件仍须逐一通过原校验。
            if (current.nodes != seen.frame.nodes and seen.view["page"] in {"results", "spec", "detail"}
                    and not is_cart(current) and not failed_search(current)):
                self.device.settle()
                current = self.guard(self.device.capture())
            if current.nodes != seen.frame.nodes:
                raise StaleNavigation("页面已刷新，旧观察坐标失效")
        return current

    def buttons(self, seen, visible):
        """使用文字控件、图标位置和核实过的商品行。隐藏背景层及交易动作。"""
        f = seen.frame
        page = seen.view["page"]
        buttons = []
        targets = seen.view.get("targets", {})

        def target(name):
            index = targets.get(name)
            return f.nodes[index] if type(index) is int and 0 <= index < len(f.nodes) else None

        def node_button(node, kind, label=None):
            if not node.enabled or not f.contains(node.center) or UNSAFE.search(node.text):
                return
            try:
                _point_safe(f, node)
            except Review:
                return
            buttons.append(Button(kind, label or node.text, node.center, node))

        if (failure:=failed_search(f)):
            field, reload_button = failure
            node_button(field,"focus","搜索框 · "+field.text)
            if self.last_query and clean(field.text)==clean(self.last_query) and self.search_reloads < 2:
                node_button(reload_button,"reload")
        elif page == "popup":
            hint = target("dismiss")
            for index, n in enumerate(f.nodes):
                anonymous_icon = (n is hint and n.clickable and len(n.text) <= 1
                                  and (not n.text or "\ue000" <= n.text <= "\uf8ff")
                                  and n.bounds[2]-n.bounds[0] <= f.width*.18
                                  and n.bounds[3]-n.bounds[1] <= f.height*.10)
                if n.text in DISMISS or CLOSE_ID.search(n.resource_id) or anonymous_icon:
                    node_button(n, "popup")
            if hint:
                hinted = [b for b in buttons if b.node is hint]
                if hinted:
                    buttons = hinted
            if not buttons and (box := seen.view.get("dismiss_box")):
                x, y, r, b = box
                buttons.append(Button("visual_dismiss", "关闭弹窗", ((x+r)//2, (y+b)//2), box))
        elif is_cart(f):
            if not _front_cart(f):
                for n in f.nodes:
                    if n.text in {"去选购", "继续选购", "去逛逛"} or n.text == "首页" and n.center[1] > .8*f.height:
                        node_button(n, "home")
                if not buttons:
                    try:
                        point = _tab_point(self.device, f, "首页", ("首页", "分类", "订单", "购物车", "我的"))
                        buttons.append(Button("tab", "首页", point))
                    except Review:
                        pass
        elif page == "editor":
            fields = [n for n in _search_inputs(f) if n.focused]
            if len(fields) == 1 and self.typed and clean(fields[0].text) == clean(self.typed):
                for n in f.nodes:
                    if n.text == "搜索" and n.center[0] > fields[0].center[0] and abs(
                            n.center[1] - fields[0].center[1]) < .03*f.height:
                        node_button(n, "submit", f"搜索「{self.typed}」")
                if not buttons and hasattr(self.device, "submit_search"):
                    buttons.append(Button("keyboard", "键盘搜索", fields[0].center))
        elif _is_home(f) or page == "home":
            home_controls = _home_search_controls(f)
            hint = target("search")
            if not home_controls and hint and hint.center[1] < .25*f.height and (
                    hint.kind == "EditText" or re.search(r"搜索|搜商品|search", hint.text + hint.resource_id, re.I)):
                home_controls = [hint]
            for n in home_controls:
                node_button(n, "focus", "搜索商品")
        elif page in {"results", "spec"} and "综合排序" in f.page.texts:
            field = _header(f)
            hint = target("search")
            if not field and hint and hint.kind == "EditText" and hint.center[1] < .13*f.height:
                field = hint
            if field:
                node_button(field, "focus", "搜索框 · " + field.text)
            titles = {i for c in seen.view["cards"] if (i := observed_title_index(seen, c)) in c["evidence"]}
            expansions = {i for c in seen.view["cards"] for k in ("spec", "suppliers")
                          if (i := c.get("actions", {}).get(k)) is not None and i in c["evidence"]}
            sort_anchor = next((n for n in f.nodes if n.text == "综合排序"), None)
            for index, n in enumerate(f.nodes):
                if (n.text in SORT | SALES and sort_anchor and n.center[1] < .55*f.height and
                        abs(n.center[1] - sort_anchor.center[1]) < .035*f.height):
                    node_button(n, "sort")
                elif ((n.text in SPEC | SUPPLIERS or index in expansions and
                        re.search(r"规格|包装|商家|供应商|报价", n.text)) and
                        .10*f.height < n.center[1] < .92*f.height):
                    owner = _owner(seen, index)
                    node_button(n, "expand", n.text + (" · " + owner if owner else ""))
                elif (index in titles and .15*f.height < n.center[1] < .88*f.height
                      and len(clean(n.text)) >= 2 and n.text not in SORT | SPEC | SUPPLIERS):
                    node_button(n, "detail", "商品详情 · " + n.text)
                elif n.text in {"购物车", "查看购物车", "\ue012"} and n.center[1] > .7*f.height:
                    node_button(n, "cart", "购物车")
            for key, row in visible.items():
                if row["observation_id"] == seen.id:
                    label = f"＋ {row['title']} · {row['package']} · ¥{row['sale_price']}"
                    buttons.append(Button("plus", label, tuple(row["plus"]), candidate=key))
        result = {}
        for b in buttons:
            if sum(b.point == other.point for other in buttons) == 1:
                result[len(result)+1] = b
        return result

    def allowed(self, seen):
        page = seen.view["page"]
        ops = ["等待"]
        if page in {"results", "spec", "detail", "cart", "home", "unknown"}:
            ops.append("滑动")
        if page in {"results", "spec", "detail", "editor", "popup"} or _front_cart(seen.frame):
            ops.append("返回")
        if page == "editor" and any(n.focused for n in _search_inputs(seen.frame)):
            ops.append("输入文字")
        return ops

    def navigate(self, seen, tool, args, button=None):
        if tool == "点击按钮" and button and button.kind == "visual_dismiss":
            raw, image = capture(self.device)
            frame = self.guard(raw)
            if frame.nodes != seen.frame.nodes or image.crop(button.node).tobytes() != seen.image.crop(button.node).tobytes():
                raise StaleNavigation("弹窗已变化，请重新识别关闭按钮")
            require(not any(UNSAFE.search(n.text) and n.bounds[0] <= button.point[0] <= n.bounds[2]
                            and n.bounds[1] <= button.point[1] <= n.bounds[3] for n in frame.nodes),
                    "关闭目标与交易控件重叠")
            self.device.tap(button.point)
            return "已尝试关闭弹窗，请核实前景"
        if tool=="输入文字" and seen.view["page"]=="editor":
            # 键盘弹出期间图标会移动，文字只发送到同一已聚焦的快驴搜索框。
            frame=self.guard(self.device.capture())
            def focused(f):
                return [(n.text,n.bounds) for n in _search_inputs(f) if n.focused]
            require(len(focused(frame))==1 and focused(frame)==focused(seen.frame),
                    "搜索框焦点或内容已刷新，请重新观察")
        else:
            frame = self.fresh(seen)
        if tool == "等待":
            self.device.settle()
        elif tool == "滑动":
            self.device.scroll(forward=args["direction"] == "上")
        elif tool == "返回":
            self.typed = ""
            self.device.back()
        elif tool == "输入文字":
            text = query(args["text"])
            require(len([n for n in _search_inputs(frame) if n.focused]) == 1, "请先点击搜索框")
            self.last_query = self.typed = ""
            self.device.enter_query(text)
            now = self.guard(self.device.capture())
            fields = [n for n in _search_inputs(now) if n.focused]
            require(len(fields) == 1 and clean(fields[0].text) == clean(text), "搜索词残留或回读不符")
            self.typed = text
            return "已输入并核实搜索词 " + text
        else:
            require(tool == "点击按钮" and button and button.kind != "plus", "目标按钮无效")
            b = button
            if b.kind == "tab":
                require(is_cart(frame) and _tab_point(self.device, frame, "首页",
                        ("首页", "分类", "订单", "购物车", "我的")) == b.point, "底部导航已变化")
            elif b.kind != "keyboard":
                require(b.node in frame.nodes and b.node.center == b.point, "按钮已移动")
                _point_safe(frame, b.node)
            if b.kind in {"submit", "keyboard"}:
                fields = [n for n in _search_inputs(frame) if n.focused]
                require(self.typed and len(fields) == 1 and clean(fields[0].text) == clean(self.typed),
                        "输入框内容变化，不允许提交")
            if b.kind == "focus":
                self.typed = self.last_query = ""
            elif b.kind == "reload":
                target=failed_search(frame)
                require(target and b.node==target[1] and self.search_reloads<2
                        and clean(target[0].text)==clean(self.last_query),"重载目标已失效")
                self.search_reloads += 1
            if b.kind == "keyboard":
                self.device.submit_search()
            else:
                self.device.tap(b.point)
            if b.kind in {"submit", "keyboard"}:
                self.search_reloads = 0
                for _ in range(3):
                    checked = self.guard(self.device.capture())
                    failure=failed_search(checked)
                    if failure and clean(failure[0].text)==clean(self.typed):
                        self.last_query,self.typed=self.typed,""
                        return "快驴搜索服务暂时不可用，尚无可用结果。可点重新加载或编辑关键词。"
                    if (result_matches(checked, self.typed) and "综合排序" in checked.page.texts
                            and not any(n.focused for n in _search_inputs(checked))):
                        self.last_query, self.typed = self.typed, ""
                        return "已核实搜索结果 " + self.last_query
                    self.device.settle()
                raise Review("未核实搜索结果中的关键词，请重新观察")
        return "已执行，请查看新页面"

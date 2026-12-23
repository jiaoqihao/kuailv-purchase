"""只读快驴订单导航。允许查看订单、展开明细、翻页和返回，不开放任何交易操作。"""

from datetime import timedelta
import re

from ..cart_screen import is_cart
from ..checkout import require
from ..device import Review
from ..mobile import active_layer, _is_home, _tab_point
from ..packing import clean
from .identity import norm
from .observation import capture, safe_frame
from .receipts import (END, EXPAND, PAID, STATES, QTY, RECEIPT_HEADERS, TIME, amount,
                       fields, parse_details, time_value)

FORBIDDEN = re.compile(r"支付|付款|结算|下单|购买|再来一单|收货|退款|售后|退货|取消|确认|删除|补款|签收|催单|联系|评价|发票")
OPEN = {"订单", "我的订单", "全部订单", "查看订单", "查看订单详情", "订单详情", "查看全部订单"}
EXPENSES = {"展开优惠", "展开费用", "展开所有优惠", "展开优惠明细", "展开费用明细", "展开商品明细"}
BUSY = {"加载中...", "加载中", "加载中…", "正在加载", "请稍候..."}


def is_detail(frame):
    return any(clean(n.text) in RECEIPT_HEADERS and n.center[1] < .16*frame.height for n in frame.nodes)


def is_listing(frame):
    labels = set(frame.page.texts)
    return (not is_detail(frame) and bool(labels & {"全部订单","我的订单","订单列表"})
            and bool(labels & {"待付款","待支付","待收货","待发货","可通过商品名搜索","暂无订单"}))


def orders(frame):
    """以时间为卡片锚点，读取其上方的件数、金额、状态及门店。"""
    require(is_listing(frame), "请核实快驴全部订单页面")
    nodes = frame.nodes
    result = []
    prev = 0
    for i, node in enumerate(nodes):
        at = clean(node.text)
        if not TIME.fullmatch(at):
            continue
        segment = nodes[prev:i]
        prev = i+1
        counts = [(k,QTY.fullmatch(clean(n.text))) for k,n in enumerate(segment)
                  if QTY.fullmatch(clean(n.text))]
        if not counts:
            continue
        idx, m = counts[-1]
        states = [j for j,n in enumerate(segment[:idx]) if n.text in PAID or n.text in STATES]
        if not states or states[-1] == 0:
            continue
        status = states[-1]
        prior = segment[status-1]
        if abs(prior.center[1]-segment[status].center[1]) > .035*frame.height:
            continue
        values = [clean(n.text)[1:] for n in segment[status+1:idx] if re.fullmatch(
            r"¥\d+(?:\.\d{1,2})?", clean(n.text))]
        if not values:
            continue
        result.append({"store":clean(prior.text), "status":segment[status].text, "count":int(m[1]),
                       "total":values[-1], "at":time_value(at).isoformat(" "), "node":node})
    return result


def _visible_frame(frame):
    return tuple((n.text,n.bounds) for n in frame.nodes)


def _list_entries(entries):
    # 广告、倒计时和背景层会刷新。订单卡片按门店、时间、状态、件数和金额来对齐。
    return tuple((x["store"],x["at"],x["status"],x["count"],x["total"]) for x in entries)


def _transaction_fields(receipt):
    """同一笔详情在相邻页面出现时，截图编号和证据坐标可能不同。"""
    value = {k:v for k,v in receipt.items() if k not in {"screenshots","evidence","list","items"}}
    value["items"] = [{k:v for k,v in row.items() if k!="evidence"} for row in receipt["items"]]
    return value


class ReceiptReader:
    def __init__(self, device, trace, report=None):
        self.device, self.trace = device, trace
        self.identity = device.identity
        self.report = report or (lambda *args: None)

    def _read(self):
        for _ in range(6):
            require(self.device.identity == self.identity, "读取期间手机连接变更")
            frame = safe_frame(self.device.capture(),receipt=True)
            if not set(frame.page.texts) & BUSY:
                return frame
            self.device.settle()
        raise Review("快驴订单页未加载完成")

    def _tap(self, frame, node, *, kind):
        text = clean(node.text)
        require(node.enabled and frame.contains(node.center) and not FORBIDDEN.search(text),
                "只允许打开购买记录和展开订单明细")
        if kind == "expand":
            require(is_detail(frame) and node in fields(frame) and (text in EXPENSES or EXPAND.fullmatch(text)),
                    "不是已核实的订单展开按钮")
        elif kind == "time":
            require(is_listing(frame) and TIME.fullmatch(text) and .15*frame.height < node.center[1] < .93*frame.height,
                    "订单时间控件不完整")
        else:
            require(kind == "orders" and text in OPEN and not is_detail(frame), "不是已核实的订单入口")
        fresh = self._read()
        current = fields(fresh) if kind == "expand" else list(fresh.nodes)
        require(node in current and (kind != "time" or is_listing(fresh)
                and _list_entries(orders(fresh)) == _list_entries(orders(frame))),
                "打开订单前页面已刷新，请重新读取")
        x,y = node.center
        require(not any(n.bounds[0] <= x <= n.bounds[2] and n.bounds[1] <= y <= n.bounds[3]
                and FORBIDDEN.search(n.text) for n in current), "订单控件被交易按钮遮挡")
        self.device.tap(node.center)

    def _open(self):
        for _ in range(8):
            raw = self._read()
            if is_listing(raw) or is_detail(raw):
                return raw
            frame = active_layer(raw)
            if set(frame.page.texts) & {"提交订单", "确认支付", "去支付", "收银台", "支付密码", "确认删除"}:
                raise Review("仍在交易或确认页，请完成付款后从快驴首页重新读取")
            if is_cart(frame) and any(n[2]=="综合排序" for n in frame.page.tree) or (
                    "综合排序" in frame.page.texts or "加入收藏" in frame.page.texts or
                    any(n.kind == "EditText" and n.focused and n.center[1] < .2*frame.height for n in frame.nodes)):
                self.device.back()
                continue
            targets = [n for n in frame.nodes if n.text in OPEN and n.enabled and
                       (n.text != "订单" or n.center[1] > .9*frame.height)]
            if targets:
                priority = ("查看全部订单","全部订单","我的订单","订单","查看订单详情","查看订单","订单详情")
                name = next(k for k in priority if any(n.text == k for n in targets))
                matched = [n for n in targets if n.text == name]
                require(len(matched)==1, "我的订单入口不唯一")
                self._tap(raw,matched[0],kind="orders")
            elif _is_home(frame) or is_cart(frame):
                tabs = ("分类","订单","购物车","我的") if _is_home(frame) else ("首页","分类","订单","购物车","我的")
                point = _tab_point(self.device,frame,"订单",tabs)
                fresh = active_layer(self._read())
                require(_is_home(frame)==_is_home(fresh) and is_cart(frame)==is_cart(fresh) and
                        _tab_point(self.device,fresh,"订单",tabs)==point, "订单底部入口已变化")
                self.device.tap(point)
            elif "支付成功" in frame.page.texts and frame.page.texts.count("返回首页") == 1:
                back = next(n for n in frame.nodes if n.text=="返回首页")
                require(back in self._read().nodes and back.enabled and frame.contains(back.center), "返回入口变化")
                self.device.tap(back.center)
            else:
                raise Review("未找到订单入口。请将快驴停在首页、购物车、全部订单或订单详情后重读")
            self.device.settle()
        raise Review("未能进入我的订单")

    def _top(self, detail):
        last = None
        for _ in range(60):
            f = self._read()
            if detail:
                letters = [clean(n.text) for n in fields(f)]
                if any(t in PAID or t in STATES for t in letters[:8]):
                    return f
            else:
                require(is_listing(f), "订单列表已切换")
                if "常买清单" in f.page.texts or "暂无订单" in f.page.texts:
                    return f
            state = _visible_frame(f)
            if state == last:
                return f
            last = state
            self.device.scroll(forward=False)
        raise Review("订单顶部未确认")

    def detail(self, *, expected=None):
        self._top(True)
        pages, screenshots, expanded = [], [], set()
        for _ in range(100):
            raw, image = capture(self.device,receipt=True)
            require(self.device.identity == self.identity, "订单读取过程中设备发生变化")
            if set(raw.page.texts) & BUSY:
                self.device.settle()
                continue
            fg = fields(raw)
            nodes = [n for n in fg if EXPAND.fullmatch(clean(n.text)) or clean(n.text) in EXPENSES]
            if nodes:
                target = nodes[0]
                require(target.text not in expanded and len(expanded) < 6,"展开未生效，请在手机核实完整订单")
                expanded.add(target.text)
                self._tap(raw, target, kind="expand")
                self.device.settle()
                pages.clear()
                screenshots.clear()
                self._top(True)
                continue
            texts = [clean(n.text) for n in fg]
            require(not pages or [n.text for n in pages[-1]] != [n.text for n in fg], "未读到完整订单底部")
            obs,digest = self.trace.observe("@receipt",image,{"type":"快驴订单详情","fields":texts,
                                          "bounds":[n.bounds for n in fg]},permanent=True)
            screenshots.append({"id":obs, "sha":digest})
            pages.append(fg)
            if set(texts) & END:
                break
            self.device.scroll(forward=True)
        else:
            raise Review("订单详情过长，未读到完整商品明细")
        receipt = parse_details(pages, screenshots, expected_count=expected["count"] if expected else None)
        if expected:
            require(norm(receipt["store"]) == norm(expected["store"])
                    and receipt["placed"][:16] == expected["at"][:16], "详情与列表的收货门店或时间不符")
            if receipt["total"] is not None and amount(receipt["total"]) != amount(expected["total"]):
                receipt["issues"].append("列表显示金额和支付明细不同，请核对多退少补")
            if expected["status"] not in PAID:
                receipt["issues"].append("列表状态尚未核实付款")
            receipt["list"] = {k:v for k,v in expected.items() if k!="node"}
        return receipt

    def read(self, t):
        """从任务日期开始翻查所有可能的同店记录。绝不点击再次购买、评价或确认收货。"""
        require(t.get("declared"), "请先声明本单已完成付款")
        start = time_value(t["created"]) - timedelta(minutes=1)
        end = time_value(t["declared"]) + timedelta(minutes=1)
        page = self._open()
        found, scanned, errors = {}, set(), []
        if is_detail(page):
            current = self.detail()
            if norm(current["store"]) == norm(t["store"]):
                found[current["reference"]] = current
            self.device.back()
            try:
                page = self._open()
            except Review:
                if not found:
                    raise
                return list(found.values()), ["已读取当前详情，返回全部订单失败，请核对拆单与分批付款"]
            if not is_listing(page):
                require(found, "订单详情门店不符或没有返回订单列表")
                return list(found.values()), ["仅能打开当前详情，请核对是否存在拆单或分批付款"]
        self._top(False)
        last = None
        page_index = 0
        for _ in range(80):
            f = self._read()
            entries = orders(f)
            fingerprint = _visible_frame(f)
            if fingerprint == last:
                break
            last = fingerprint
            for index, slot in enumerate(entries):
                if norm(slot["store"]) != norm(t["store"]) or not start <= time_value(slot["at"]) <= end:
                    continue
                # 同时同价同件数的两笔订单也可能分页显示。仅跳过原屏的同一行。
                location = (page_index, _list_entries(entries), index)
                if location in scanned:
                    continue
                if not .15*f.height < slot["node"].center[1] < .93*f.height:
                    continue
                if slot["status"] not in PAID:
                    errors.append(f"{slot['at']} · {slot['status']}，不可用作付款凭据")
                    scanned.add(location)
                    continue
                self.report(5, f"正在读取 {slot['at']} 的快驴订单详情 · {slot['count']} 件")
                self._tap(f,slot["node"],kind="time")
                self.device.settle()
                require(is_detail(self._read()), "时间入口未能打开订单详情")
                try:
                    receipt = self.detail(expected=slot)
                except (Review, ValueError) as exc:
                    errors.append(f"{slot['at']} · {exc}")
                else:
                    ref = receipt["reference"]
                    if ref in found:
                        require(_transaction_fields(found[ref]) == _transaction_fields(receipt),
                                "同一订单的成交详情已变化，请重新读取并核对")
                    found[ref] = receipt
                require(is_detail(self._read()), "订单详情已离开，暂停核对")
                self.device.back()
                self.device.settle()
                fresh = self._read()
                require(is_listing(fresh), "未能安全返回全部订单")
                scanned.add(location)
                if _list_entries(orders(fresh)) != _list_entries(entries):
                    break
            else:
                if (entries and all(time_value(e["at"]) < start for e in entries)
                    or {"没有更多了", "暂无订单", "没有更多订单"} & set(f.page.texts)):
                    break
                self.device.scroll(forward=True)
                page_index += 1
                continue
            last = None
        else:
            errors.append("未达到任务开始日期，列表可能仍有拆单")
        return list(found.values()), errors

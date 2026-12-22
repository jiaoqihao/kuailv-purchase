"""程序读取的快驴成交凭据。不依赖采购引擎、模型、搜索结果或购物车金额。"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
import json
import re

from ..checkout import require
from ..device import Review
from ..packing import clean
from ..plan import number, private_dir, fingerprint
from .identity import norm, same_title
from .schemas import encode

PAID = {"已付款", "已支付", "支付成功", "待发货", "待收货", "待配送", "配送中", "已发货", "已送达",
        "已收货", "已完成", "交易成功", "备货中", "拣货中", "待送达", "已接单", "商家备货中"}
STATES = {"待付款": "unpaid", "待支付": "unpaid", "支付中": "unpaid", "未付款": "unpaid",
          "已取消": "cancelled", "交易关闭": "cancelled", "已关闭": "cancelled", "已退款": "refunded",
          "退款成功": "refunded", "部分退款": "partial_refund", "已部分退款": "partial_refund",
          "退款中": "after_sale", "售后处理中": "after_sale", "售后中": "after_sale",
          "退款处理中": "after_sale", "退货中": "after_sale"}
EXPAND = re.compile(r"(?:还有|剩余|展开剩余)\s*([0-9]+)\s*(?:个|件)商品|(?:展开|查看)全部商品(?:\s*[(（]\d+[件个][)）])?")
END = {"发票须知", "您可能遇到以下问题", "仍未解决?", "订单信息结束", "没有更多了"}
TIME = re.compile(r"20\d{2}[-./]\d{2}[-./]\d{2} \d{2}:\d{2}(?::\d{2})?")
REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{5,79}")
MONEY = r"([0-9]{1,9}(?:\.[0-9]{1,2})?)"
QTY = re.compile(r"共\s*([1-9]\d{0,4})\s*(?:件|份)(?:[,，].*)?")
MASK = re.compile(r"[\ue000-\uf8ff]")
GROSS = {"商品金额", "商品总额"}
GOODS = {"本单商品支付总额", "商品实付总额", "商品实付金额", "商品实付"}
COSTS = {"运费", "配送费", "实付运费", "实际运费", "包装费", "打包费", "服务费", "其他费用", "附加费"}
DISCOUNTS = {"商品优惠", "订单优惠", "优惠券", "满减优惠", "店铺优惠", "平台优惠", "红包优惠",
             "优惠券抵扣", "运费优惠", "配送费优惠"}
FINAL = {"订单实付金额", "实付款", "实付金额", "合计实付", "实际支付金额", "实付总额", "本单实付", "实付"}
LABELS = GROSS | GOODS | COSTS | DISCOUNTS | FINAL | {"本单共优惠", "平台退款", "需补金额", "本单商品实际总额"}
SPEC = re.compile(r"规格\s*:\s*(.+)")
PRICE = re.compile(r"(?:价格|单价)\s*:\s*¥?\s*"+MONEY+r"(?:\s*[(（].*[)）])?(?:/\S+)?")
NET = re.compile(r"(?:商品净实付|净实付|实付)\s*:?\s*¥\s*"+MONEY)
RECEIPT_HEADERS = {"订单详情", "订单明细", "购买详情"}


def amount(value, *, zero=True):
    """业务金额只读十进制分。拒绝浮点数、空值和隐式舍入。"""
    require(isinstance(value, (Decimal, str, int)) and type(value) is not bool
            and re.fullmatch(MONEY, str(value)), "成交金额缺失、越界或超过两位小数")
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise Review("成交金额无效") from None
    require(result.is_finite() and (result >= 0 if zero else result > 0), "成交金额无效")
    return result


def time_value(value):
    value = clean(value).replace(".", "-").replace("/", "-")
    require(TIME.fullmatch(value), "未读取到完整的订单日期时间")
    return datetime.fromisoformat(value)


def fields(frame):
    """详情覆盖的订单列表也会出现在 XML 中。只截取标题所在的前景。"""
    nodes = list(frame.nodes)
    markers = [i for i, n in enumerate(nodes) if clean(n.text) in RECEIPT_HEADERS
               and n.center[1] < .16 * frame.height]
    require(len(markers) == 1, "订单详情未打开或页面层级含糊")
    stop = markers[0]
    if stop <= 2:
        start = stop + 1
        end = next((i for i in range(start, len(nodes)) if nodes[i].text in
                    {"可通过商品名搜索", "全部订单", "常买清单", "首页"}), len(nodes))
        return nodes[start:end]
    return nodes[:stop]


def stitch(pages):
    """以跨屏连续锚点中部为拼接线。首尾裁切造成的半行不会被重复计入。"""
    result = []
    for i, page in enumerate(pages):
        f = [(clean(n.text), n.bounds[0], n.bounds[1], i, k) for k, n in enumerate(page) if clean(n.text)]
        require(f, "订单详情控件为空")
        if result:
            old, new = [t[0] for t in result], [t[0] for t in f]
            if old[-len(new):] == new:
                continue
            a, b, size = SequenceMatcher(None, old, new, autojunk=False).find_longest_match()
            require(size >= 4 and b <= 8 and len(old)-a-size <= 8, "订单详情跨屏重叠不足，请重新读取")
            shifts = sorted(result[a+j][2]-f[b+j][2] for j in range(size))
            dy = shifts[size//2]
            require(sum(abs(x-dy) <= 12 for x in shifts) >= size*.65 and dy >= 0,
                    "订单详情布局或滚动方向发生变化")
            cut = size//2
            result = result[:a+cut]+f[b+cut:]
        else:
            result = f
    return [(s, page, index) for s, _, _, page, index in result if not MASK.fullmatch(s)]


def _next(labels, key, *, optional=False):
    found = []
    for i, v in enumerate(labels):
        if v == key and i+1 < len(labels):
            found.append(labels[i+1])
        elif v.startswith(key+":"):
            found.append(v[len(key)+1:].strip())
    if not found and optional:
        return ""
    require(len(set(found)) == 1 and found[0], "订单信息缺失或冲突 · " + key)
    return found[0]


def address_for(store):
    path = private_dir() / "addresses.json"
    if not path.is_file():
        return ""
    data = json.loads(path.read_text("utf-8-sig"))
    addresses = {norm(r["address"]) for r in data if norm(r["app"]) == norm(store) and r.get("address")}
    require(len(addresses) <= 1, "本机收货地址配置不唯一")
    return next(iter(addresses), "")


def _summary(labels):
    result = {}
    ordered = sorted(LABELS, key=len, reverse=True)
    for i, t in enumerate(labels):
        for name in ordered:
            if not t.startswith(name):
                continue
            raw = t[len(name):].replace(" ", "").lstrip(":")
            if raw.startswith("+") or (raw and not re.match(r"^-?[¥0-9]",raw)):
                continue
            for part in labels[i+1:i+5]:
                if raw not in {"", "-", "¥", "-¥"}:
                    break
                raw += part.replace(" ", "")
            m = re.fullmatch(r"-?¥?"+MONEY+r"元?", raw)
            require(m, "无法读取订单费用 · " + name)
            require(not raw.startswith("-") or name in DISCOUNTS | {"平台退款"}, "出现未识别的退款或抵扣")
            value = amount(m[1])
            require(name not in result or result[name] == value, "订单费用重复且金额冲突 · " + name)
            result[name] = value
            break
    return result


def _unique(summary, keys):
    found = {summary[k] for k in keys if k in summary}
    require(len(found) <= 1, "同一金额有多个不同的值")
    return next(iter(found), None)


def _items(labels, refs):
    starts = [i for i, s in enumerate(labels) if SPEC.fullmatch(s)]
    require(starts, "订单详情没有商品规格")
    result = []
    for position, i in enumerate(starts, 1):
        end = starts[position]-1 if position < len(starts) else len(labels)
        require(i > 0 and not SPEC.fullmatch(labels[i-1]), "缺少商品名称")
        name = labels[i-1]
        require(not any(t in name for t in ("...", "…")) and not name.startswith(("实付", "价格:", "共 ")),
                "成交商品标题被截断")
        block = labels[i+1:end]
        values = [m[1] for t in block if (m := PRICE.fullmatch(t))]
        nets = [m[1] for t in block if (m := NET.fullmatch(t))]
        quantities = [int(m[1]) for t in block if (m := QTY.fullmatch(t))]
        require(len(quantities) == 1 and len(values) == 1 and len(nets) <= 1, "商品份数、单价或实付证据不完整 · " + name)
        # 只认紧邻本行品名的独立赠品标签，不能按零价或标题中的“赠品”猜测。
        gift = i >= 2 and labels[i-2] == "赠品"
        count, listed = quantities[0], amount(values[0])
        net = amount(nets[0]) if nets else None
        if gift:
            require(listed == 0 and net == 0, "赠品单价和实付必须明确为零 · " + name)
        else:
            require(listed > 0, "成交金额无效，零单价商品缺少赠品标记 · " + name)
        spec = SPEC.fullmatch(labels[i])[1].strip()
        reference = [amount(m[1]) for t in block if (m := re.fullmatch(r"¥"+MONEY,t))]
        supplier = _next(block, "供应商", optional=True) or _next(block,"商家",optional=True)
        actual = [m[1] for t in block if (m := re.fullmatch("实际总额¥"+MONEY,t))]
        weight = [t.removeprefix("实收净重") for t in block if t.startswith("实收净重")]
        ref_price = next((p for p in reference if p >= listed), None) if "折" in labels[max(0,i-2):i] else None
        discount = (ref_price or listed)*count-net if net is not None else None
        evidence_start = i-2 if gift else i-1
        result.append(dict(position=position, name=name, spec=spec, count=count, supplier=supplier,
                           listed=number(listed), reference_price=number(ref_price) if ref_price else "",
                           net=number(net) if net is not None else None,
                           discount=number(discount) if discount is not None and discount >= 0 else None,
                           actual=actual[0] if actual else "", received=weight[0] if weight else "",
                           evidence=refs[evidence_start:i+1+max([k for k,v in enumerate(block)
                                     if QTY.fullmatch(v) or PRICE.fullmatch(v) or NET.fullmatch(v)])+1]))
        if gift:
            result[-1]["gift"] = True
    return result


def parse_details(pages, screenshots=(), *, expected_count=None):
    """还原已加载到末尾的完整订单。缺字段时停止，绝不用推荐金额补空。"""
    entries = stitch(pages)
    labels = [t[0] for t in entries]
    refs = [[page, index] for _,page,index in entries]
    require(not any(EXPAND.fullmatch(t) for t in labels), "订单商品尚未全部展开")
    require(set(labels) & END and "订单信息" in labels and "收货地址" in labels,
            "未读到订单底部、配送信息或订单信息")
    info = labels[labels.index("订单信息"):]
    info = info[:next(i for i,t in enumerate(info) if t in END)]
    ref = _next(info, "订单编号", optional=True) or _next(info, "订单号")
    require(REF.fullmatch(ref), "订单号无效")
    parent = _next(info, "主订单号", optional=True)
    children = [info[i+1] for i,t in enumerate(info[:-1]) if t in {"子订单号","子订单编号"}]
    require(all(REF.fullmatch(v) for v in children + ([parent] if parent else [])), "子订单号无效")
    placed = time_value(_next(info,"下单时间")).isoformat(" ")
    paid_at = _next(info,"支付时间",optional=True) or _next(info,"付款时间",optional=True)
    paid_at = time_value(paid_at).isoformat(" ") if paid_at else ""
    p = labels.index("收货地址")
    require(p+2 < len(labels), "收货信息不完整")
    store = labels[p+1]
    address = labels[p+3] if "*" in labels[p+2] and p+3 < len(labels) else labels[p+2]
    require(address and address not in {"配送单类型","订单信息","配送信息"}, "未识别收货地址")
    summary_at = next((i for i,t in enumerate(labels[:p]) if t in GROSS | GOODS), None)
    require(summary_at and summary_at < p, "商品金额或配送信息缺失")
    sales = labels[:summary_at]
    statuses = [s for s in sales[:10] if s in PAID or s in STATES]
    require(statuses, "订单交易状态未识别")
    status = statuses[0]
    state = STATES.get(status, "paid" if status in PAID else "unknown")
    alerts = [s for s in labels[:p] if s in STATES]
    if alerts:
        state = STATES[alerts[0]]
    goods = _items(sales, refs)
    require(not expected_count or sum(item["count"] for item in goods) == expected_count,
            "订单列表总件数与明细不符")
    summary = _summary(labels[summary_at:p])
    subtotal = _unique(summary, GOODS)
    freight = _unique(summary, {"实付运费", "实际运费"})
    if freight is None:
        freight = (_unique(summary, {"运费","配送费"}) or Decimal(0))-sum(
            summary.get(k,0) for k in ("运费优惠","配送费优惠"))
    require(freight >= 0, "运费优惠不符")
    fees = {k: number(v) for k, v in summary.items() if k in COSTS-{"配送费","运费","实付运费","实际运费"}}
    channel = _next(info, "结算渠道", optional=True) or _next(info, "支付渠道", optional=True)
    payments = re.findall(r"¥\s*"+MONEY,channel)
    channel_total = sum((amount(x) for x in payments), Decimal()) if payments else None
    final = _unique(summary, FINAL)
    issues = []
    if final is not None and channel_total is not None and final != channel_total:
        issues.append("支付渠道扣款与订单实付不一致")
    if final is None:
        final = channel_total
    if final is None or final <= 0:
        issues.append("缺少最终付款金额证据")
    if not (paid_at or channel_total is not None or status in {"已付款","已支付","支付成功"} and final is not None):
        issues.append("未读到已付款证据")
    if summary.get("平台退款") or any("退款" in s for s in labels[:p] if s not in {"申请退款"}):
        if state == "paid":
            state = "partial_refund"
        issues.append("存在退款，需核清最终成交明细")
    if summary.get("需补金额") or "去补款" in labels[:p]:
        issues.append("存在未核清的补款")
    if any(x["actual"] or x["received"] for x in goods):
        issues.append("存在多退少补或称重变化，需核实最终明细")
    if state != "paid":
        issues.append("交易状态不可回填 · " + status)
    if subtotal is None:
        issues.append("缺少实付商品小计")
    if final is not None and subtotal is not None and subtotal+freight+sum(map(amount,fees.values())) != final:
        issues.append("商品、运费及其他费用与最终实付不平")
    order_discount = sum((v for k,v in summary.items() if k in DISCOUNTS-{"商品优惠","运费优惠","配送费优惠"}),Decimal())
    unallocated = any(x["net"] is None for x in goods) or sum(amount(x["net"]) for x in goods) != subtotal
    if unallocated and not order_discount:
        issues.append("缺少逐行实付或商品合计不平，未读到订单级优惠证据")
    return dict(reference=ref, parent=parent, children=children, store=store, address=address,
                placed=placed, paid_at=paid_at, status=status, state=state, channel=channel,
                payment_type=_next(info,"支付方式",optional=True), items=goods, freight=number(freight), fees=fees,
                total=number(final) if final is not None else None, goods=number(subtotal) if subtotal is not None else None,
                summary={k:number(v) for k,v in summary.items()}, order_discount=number(order_discount),
                needs_allocation=unallocated, issues=issues, screenshots=list(screenshots),
                evidence={"reference":refs[labels.index(ref)] if ref in labels else [],
                          "status":refs[labels.index(status)], "store":refs[p+1], "totals":refs[summary_at:p],
                          "payment":refs[labels.index("订单信息"):labels.index("订单信息")+len(info)]})


def receipt_hash(receipt):
    return fingerprint(json.loads(encode(receipt)))


def match(t, saved, receipt, *, address=None):
    """门店/地址和时间是边界。商品、数量、金额仅做匹配佐证。"""
    if address is None:
        address = address_for(t["store"])
    same_store = norm(t["store"]) == norm(receipt["store"])
    same_address = bool(address and norm(address) == norm(receipt["address"]))
    start, end = time_value(t["created"])-timedelta(minutes=1), time_value(t["declared"])+timedelta(minutes=1)
    placed = time_value(receipt["placed"])
    paid = time_value(receipt["paid_at"]) if receipt["paid_at"] else None
    in_time = start <= (paid or placed) <= end and placed <= end and (not paid or paid >= placed)
    reasons = list(receipt["issues"])
    if not same_store or address and not same_address:
        reasons.append("收货门店或地址不符")
    if not in_time:
        reasons.append("购买时间不在本次采购期间")
    packs = saved.get("packs", [])
    overlap = sum(any(same_title(p["name"], x["name"]) for p in packs)
                  for x in receipt["items"] if not x.get("gift"))
    count = sum(p["count"] for p in packs)
    actual = sum(x["count"] for x in receipt["items"])
    same_total = (saved["doc"].get("basis") != "demand" and receipt["goods"] is not None
                  and saved["doc"]["total"] is not None
                  and amount(saved["doc"]["total"]) == amount(receipt["goods"]))
    exact = (not reasons and same_address and paid is not None and same_total and actual == count
             and overlap == len(packs) == len(receipt["items"]) and overlap > 0)
    return {"eligible": not reasons and receipt["state"] == "paid", "reasons":reasons, "exact":exact,
            "address":same_address, "time":in_time, "overlap":overlap, "count":actual, "expected":count,
            "same_total":same_total}

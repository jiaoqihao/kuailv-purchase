"""正式支付和发货之间只传递逐项核验后的实付数据。"""

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
import re

from .android import PACKAGE
from .device import Review
from .packing import clean, sku_for
from .plan import number
from .stores import store_check


@dataclass(frozen=True)
class Item:
    name: str
    supplier: str
    spec: str
    count: int
    price: Decimal
    code: str
    quality: str = ""

    @property
    def sku(self):
        return sku_for(self.name, self.supplier, self.spec)


@dataclass(frozen=True)
class Receipt:
    reference: str
    amounts: dict[str, Decimal]
    freight: Decimal
    total: Decimal


def require(ok, message):
    if not ok:
        raise Review(message)


def shipment(order, day, lines, items, receipt):
    expected = {i.sku for i in items}
    require(
        receipt.reference and len(expected) == len(items) and set(receipt.amounts) == expected,
        "支付单号或商品明细不完整，不能发货",
    )
    require(
        receipt.freight >= 0 and sum(receipt.amounts.values()) + receipt.freight == receipt.total,
        "实付商品与运费之和不等于付款金额",
    )
    amounts = {}
    for item in items:
        value = receipt.amounts[item.sku]
        require(0 < value <= item.price * item.count, "商品实付金额无效或高于核定价")
        amounts[item.code] = amounts.get(item.code, Decimal(0)) + value
    require(
        len(lines) == len(amounts) and {line["item_code"] for line in lines} == set(amounts),
        "付款明细无法与原单品项一一对应",
    )
    return dict(
        order=order,
        day=day,
        paid=True,
        receipt=receipt.reference,
        lines=invoice_rows(lines, amounts, items),
        freight=number(receipt.freight),
        total=number(receipt.total),
    )


def cart_shipment(order, day, lines, items, cart):
    """不构造付款凭据。购物车逐包核价，运费和真实扣款均不参与回填。"""
    expected = {item.sku: item for item in items}
    require(items and len(expected) == len(items), "商品明细重复")
    amounts = {}
    seen = set()
    for row in cart.rows:
        if row.sku not in expected:
            continue
        item = expected[row.sku]
        require(row.sku not in seen and row.count == item.count > 0, "购物车份数与采购方案不一致")
        require(row.price is not None and row.price == item.price > 0, "购物车包价缺失或变化，请核实")
        seen.add(row.sku)
        amounts[item.code] = amounts.get(item.code, Decimal(0)) + row.price * row.count
    require(seen == set(expected), "购物车未找到本单全部商品，不能回填")
    require(
        len(amounts) == len(lines) and set(amounts) == {line["item_code"] for line in lines},
        "原单明细与购物车不能一一对应",
    )
    return dict(
        order=order,
        day=day,
        paid=False,
        basis="cart",
        lines=invoice_rows(lines, amounts, items),
        total=number(sum(amounts.values())),
    )


def invoice_rows(lines, amounts, items):
    rows = []
    for line in lines:
        code, qty = line["item_code"], Decimal(line["supplied"])
        ordered = Decimal(line["qty"])
        require(ordered > 0 and qty > 0, "订货量与发货量必须为正数")
        packs = line.get("nearest_packs") or []
        if abs(qty - ordered) * 5 > ordered:
            expected = {i.sku: i.count for i in items if i.code == code}
            require(packs and len(packs) == len(expected) and
                    {p["sku"]: p["count"] for p in packs} == expected and
                    all(Decimal(p["size"]) > 0 and p["count"] > 0 for p in packs) and
                    sum(Decimal(p["size"]) * p["count"] for p in packs) == qty,
                    "超出 ±20% 的发货量与已核实的最近整包方案不符")
        amount = amounts[code]
        unit = (amount / qty).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        require(
            (unit * qty).quantize(Decimal(".01"), rounding=ROUND_HALF_UP) == amount,
            "含税单价精度不足，无法还原商品金额",
        )
        rows.append(
            dict(
                code=code,
                name=line["name"],
                unit=line["unit"],
                ordered=line["qty"],
                qty=number(qty),
                nearestPacks=[dict(size=p["size"], count=p["count"]) for p in packs],
                price=number(unit),
                amount=number(amount),
            )
        )
    return rows


def field(labels, name):
    values = []
    for i, text in enumerate(labels):
        if text.rstrip(":") == name and i + 1 < len(labels):
            values.append(labels[i + 1])
        elif text.startswith(name + ":"):
            values.append(text[len(name) + 1 :].strip())
    require(len(values) == 1, "无法唯一核对" + name)
    return values[0]


def money(value):
    value = value.removeprefix("¥").strip()
    require(re.fullmatch(r"[0-9]{1,8}(?:\.\d{1,2})?", value), "金额无法精确读取")
    return Decimal(value)


def summary(frame, store, items, paid=False):
    require(
        frame.page.package == PACKAGE and store_check(frame.page, store)["status"] == "match",
        "结算门店名称与订单不一致或不可见",
    )
    labels = [clean(n.text) for n in frame.nodes]
    require(("支付成功" if paid else "确认订单") in labels, "未识别到完整的结算或支付成功页面")
    require(
        field(labels, "支付方式") in ("快驴余额", "快驴余额免密支付", "余额免密支付"),
        "支付方式不是已配置的快驴余额",
    )
    amounts = {}
    # 每一行都必须有完整的商品、供应商、包装、份数和实付，不能按订单总额均摊。
    positions = []
    for item in items:
        for i, label in enumerate(labels):
            if label == clean(item.name) and clean(item.spec) in labels[i + 1 : i + 6]:
                positions.append((i, item))
    require(len(positions) == len(items), "结算页未完整列出本单商品或存在重复商品")
    positions.sort(key=lambda x: x[0])
    for j, (start, item) in enumerate(positions):
        part = labels[start : positions[j + 1][0] if j + 1 < len(positions) else len(labels)]
        require(
            clean(item.supplier) in part or "供应商:" + clean(item.supplier) in part, "结算页供应商不符"
        )
        require(field(part, "数量") == str(item.count), "结算份数与购物车不符")
        value = money(field(part, "商品实付"))
        require(0 < value <= item.price * item.count, "商品实付金额超过比价结果")
        amounts[item.sku] = value
    fee = money(field(labels, "运费"))
    total = money(field(labels, "实付金额" if paid else "应付金额"))
    require(len(amounts) == len(items) and sum(amounts.values()) + fee == total, "结算总额或运费不符")
    ref = field(labels, "订单号") if paid else ""
    if paid:
        require(re.fullmatch(r"[a-zA-Z0-9_-]{4,80}", ref), "无法核验快驴订单号")
    return Receipt(ref, amounts, fee, total)


def checkout(device, store, items, reserve, *, max_total, approve):
    """仅在使用正式配置或隔离的模拟设备时由采购流程调用。不会处理验证码和密码。"""

    def read():
        f = device.capture()
        require(
            f.page.package == PACKAGE
            and not any(
                any(
                    w in n.text
                    for w in ("验证码", "密码", "安全验证", "余额不足", "网络异常", "网络不太给力")
                )
                for n in f.nodes
            ),
            "支付验证、网络或余额异常，已停止操作",
        )
        return f

    def tap(frame, label):
        controls = [n for n in frame.nodes if n.text == label and n.enabled and frame.contains(n.center)]
        require(len(controls) == 1, "无法唯一定位" + label)
        require(read().nodes == frame.nodes, "支付前页面发生变化，已停止")
        device.tap(controls[0].center)

    def wait(labels):
        for _ in range(20):
            f = read()
            if any(n.text in labels for n in f.nodes):
                return f
            device.settle()
        raise Review("未取得支付或结算页面，请核对快驴订单，禁止重复支付")

    cart = read()
    gap = next((n.text for n in cart.nodes if "还差" in n.text and "起送" in n.text), "")
    require(not gap, gap + "，未结算，不自动凑单")
    buttons = [n.text for n in cart.nodes if re.fullmatch(r"去结算(?:\s*\(\d+\))?", clean(n.text))]
    require(len(buttons) == 1, "无法确认唯一的结算按钮")
    quantity = re.search(r"\d+", clean(buttons[0]))
    if quantity:
        require(int(quantity[0]) in {len(items), sum(i.count for i in items)}, "勾选件数与采购清单不符")
    tap(cart, buttons[0])
    confirm = wait({"确认订单"})
    quote = summary(confirm, store, items)
    require(0 < quote.total <= max_total, "应付金额超过本机设置的单笔限额")
    approve(quote)
    confirm = read()
    require(summary(confirm, store, items) == quote, "核对后商品、数量或金额变化，未提交订单")
    reserve()
    tap(confirm, "提交订单")
    result = wait({"支付成功", "确认支付"})
    if "支付成功" not in result.page.texts:
        labels = [clean(n.text) for n in result.nodes]
        require(
            field(labels, "支付方式") in ("快驴余额", "快驴余额免密支付", "余额免密支付")
            and money(field(labels, "应付金额")) == quote.total
            and store_check(result.page, store)["status"] == "match",
            "支付方式、门店或金额变化",
        )
        tap(result, "确认支付")
        result = wait({"支付成功"})
    receipt = summary(result, store, items, paid=True)
    require(
        (quote.amounts, quote.freight, quote.total) == (receipt.amounts, receipt.freight, receipt.total),
        "付款凭据与结算明细不同，请先核对",
    )
    return receipt

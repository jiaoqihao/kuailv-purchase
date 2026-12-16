"""在虚拟手机中模拟余额结算，所有按钮均指向内存状态。"""

from decimal import Decimal
from xml.etree import ElementTree as ET

from .android import parse_screen
from .device import Frame
from .simulation import VirtualDevice


class RehearsalPhone(VirtualDevice):
    def __init__(self):
        super().__init__()
        self.catalog["小白菜"] = [p for p in self.catalog["小白菜"] if p.spec == "3斤"]

    def capture(self):
        if self.state == "cart":
            frame = super().capture()
            if self.counts:
                self._targets[920, 2137] = ("checkout",)
            return frame
        if self.state not in ("checkout", "cashier", "paid"):
            return super().capture()
        self._root = ET.Element("hierarchy", rotation="0")
        self._targets = {}
        paid = self.state == "paid"
        self._node("支付成功" if paid else "确认订单", 20, 90)
        self._node("当前门店：" + self.current, 20, 155)
        self._node("支付方式：快驴余额免密支付", 20, 220)
        y = 285
        total = Decimal("2.50")
        for choices in self.catalog.values():
            for p in choices:
                count = self.counts[p.sku]
                if count:
                    for text in [
                        p.name,
                        p.spec,
                        p.supplier,
                        "数量：" + str(count),
                        "商品实付：" + str(p.price * count),
                    ]:
                        self._node(text, 20, y)
                        y += 65
                    total += p.price * count
        self._node("运费：2.50", 20, y)
        self._node(("实付金额：" if paid else "应付金额：") + str(total), 20, y + 65)
        if paid:
            self._node("订单号：SIM-PAID-001", 20, y + 130)
        elif self.state == "checkout":
            self._node("提交订单", 700, 2040, 260, ("cashier",))
        else:
            self._node("确认支付", 700, 2040, 260, ("paid",))
        return Frame(parse_screen(ET.tostring(self._root, encoding="unicode")), self.width, self.height)

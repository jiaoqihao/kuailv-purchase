"""在虚拟手机中模拟余额结算，所有按钮均指向内存状态。"""

from decimal import Decimal
from xml.etree import ElementTree as ET

from .android import parse_screen
from .device import Frame
from .simulation import VirtualDevice
from .history import stamp
from .plan import number


class RehearsalPhone(VirtualDevice):
    def __init__(self):
        super().__init__()
        self.catalog["小白菜"] = [p for p in self.catalog["小白菜"] if p.spec == "3斤"]

    def capture(self):
        if self.state in {"records","detail"}:
            return self._record()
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
            self._node("查看订单", 440, y + 220, 250, ("records",))
            if not hasattr(self,"paid_time"):
                self.paid_time=stamp()
                self.bought=[(p,self.counts[p.sku]) for choices in self.catalog.values()
                             for p in choices if self.counts[p.sku]]
        elif self.state == "checkout":
            self._node("提交订单", 700, 2040, 260, ("cashier",))
        else:
            self._node("确认支付", 700, 2040, 260, ("paid",))
        return Frame(parse_screen(ET.tostring(self._root, encoding="unicode")), self.width, self.height)

    def _record(self):
        self._root=ET.Element("hierarchy",rotation="0")
        self._targets={}
        goods=sum(p.price*n for p,n in self.bought)
        total=number(goods+Decimal("2.5"))
        if self.state=="records":
            self._node("全部订单",130,110)
            self._node("待支付",90,230)
            self._node("常买清单",90,310)
            self._node("上午达",40,440)
            self._node(self.current,300,440)
            self._node("已完成",740,440)
            self._node("¥"+total,720,610)
            self._node(f"共{sum(n for _,n in self.bought)}件",760,695)
            self._node(self.paid_time,580,780,445,("detail",))
            self._node("没有更多了",200,1100)
        else:
            self._node("订单详情",330,90)
            labels=["上午达","已完成","配送方式","次日送达"]
            for p,n in self.bought:
                labels.extend([p.name,"规格:"+p.spec,"价格:¥"+number(p.price),"供应商:"+p.supplier,
                               "实付 ¥"+number(p.price*n),f"共{n}件"])
            labels.extend(["商品金额","¥"+number(goods),"本单商品支付总额","¥"+number(goods),
                "运费","¥2.5","配送信息","收货地址",self.current,"***","演练地址","订单信息","订单编号",
                "SIM-PAID-001","下单时间",self.paid_time,"支付时间",self.paid_time,
                "支付方式","余额支付","结算渠道","余额:¥"+total,"发票须知"])
            for i,label in enumerate(labels):
                self._node(label,170,180+i*51,700)
        return Frame(parse_screen(ET.tostring(self._root,encoding="unicode")),self.width,self.height)

    def back(self):
        if self.state=="detail":
            self.state="records"
            return
        super().back()

    def image(self):
        if self.state!="detail":
            return super().image()
        from PIL import Image, ImageDraw
        image=Image.new("RGB",(self.width,self.height),"white")
        draw=ImageDraw.Draw(image)
        for n in self.capture().nodes:
            draw.text(n.center,n.text.encode("ascii","replace").decode("ascii"),fill="black")
        return image

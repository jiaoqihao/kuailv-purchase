"""离线快驴订单页面。金额、包装和数量均来自测试成交行。"""

from decimal import Decimal

from PIL import Image
from purchase.android import Node, PACKAGE, Screen
from purchase.device import Frame
from purchase.history import stamp
from purchase.plan import number
from purchase.agent.receipts import fields, parse_details


def node(t, y, x=160, width=250):
    return Node(t,(x,y,x+width,y+40),"TextView",clickable=True)


def screen(nodes):
    return Frame(Screen(PACKAGE,tuple(n.text for n in nodes),len(nodes),tuple(nodes)),1080,2340)


def receipt_frame(items, ref="KL99000001", store="演练东店", status="已完成", at=None, freight="0",
                  goods=None, total=None, extras=(), paid_time=True, address="示例地址", channel=True):
    at = at or stamp()
    labels = ["上午达",status,"送达时间","签收方式","非当面签收"]
    subtotal = Decimal()
    for item in items:
        price = item.get("listed") or number(Decimal(item["net"])/item["count"])
        labels.extend([item["name"],"规格: "+item["spec"],"价格: ¥"+price])
        if item.get("supplier"):
            labels.append("供应商:"+item["supplier"])
        if item.get("net") is not None:
            labels.append("实付 ¥"+item["net"])
            subtotal += Decimal(item["net"])
        labels.append(f"共 {item['count']} 件")
    goods = goods or number(subtotal)
    total = total or number(Decimal(goods)+Decimal(freight))
    labels.extend(["申请售后","再次购买","确认收货","商品金额","¥",number(subtotal),
                   *extras,"本单商品支付总额","¥"+goods,"运费","¥"+freight,"配送信息","收货地址",
                   store,"***",address,"订单信息","订单编号",ref,"下单门店",store,"下单时间",at])
    if paid_time:
        labels.extend(["支付时间",at])
    if channel:
        labels.extend(["支付方式","先款后货","结算渠道","余额:￥"+total])
    labels.extend(["发票须知","您可能遇到以下问题","退货/售后"])
    return screen([node(t,234+i*35) for i,t in enumerate(labels)]+[node("订单详情",100),
                  node("全部订单",300),node("确认收货",854),node("待支付",380)])


def receipt(items, trace=None, **kw):
    f = receipt_frame(items, **kw)
    obs, digest = "offline", "0"*64
    if trace:
        obs,digest = trace.observe("@receipt", Image.new("RGB",(1080,2340),"white"),
                                   {"fields":[n.text for n in fields(f)]},permanent=True)
    return parse_details([fields(f)], [{"id":obs,"sha":digest}])


class ReceiptPhone:
    identity = "receipt-fixture"

    def __init__(self, items, at, store="演练东店", *, expanded=False):
        self.at, self.store, self.items = at,store,items
        self.expanded, self.view, self.actions = expanded,"success",[]

    def capture(self):
        if self.view=="success":
            return screen([node("支付成功",200),node("查看订单",850),node("再次购买",950)])
        if self.view=="list":
            return screen([node("全部订单",155),node("待支付",260),node("常买清单",330),node("上午达",465,40),
               node(self.store,465,300),node("已完成",465,810),node("¥12.50",608,840),
               node("共2件",665,830),node(self.at,760,680),node("确认收货",860,840),
               node("再次购买",860,430),node("没有更多了",1340)])
        f = receipt_frame(self.items,store=self.store,at=self.at)
        if not self.expanded:
            return screen([node("已完成",265),node("还有1个商品",840),node("确认收货",1020),node("订单详情",115)])
        return f

    def image(self):
        return Image.new("RGB",(1080,2340),"white")

    def tap(self,point):
        value, = [n.text for n in self.capture().nodes if n.center==point]
        self.actions.append(value)
        if value=="查看订单":
            self.view="list"
        elif value==self.at:
            self.view="detail"
        elif value=="还有1个商品":
            self.expanded=True
        else:
            raise AssertionError("未授权的点击")

    def scroll(self, *, forward):
        raise AssertionError("不应滚动")

    def settle(self):
        pass

    def back(self):
        assert self.view=="detail"
        self.view="list"

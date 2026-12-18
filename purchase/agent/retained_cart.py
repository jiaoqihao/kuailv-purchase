"""真机对照测试保留初始购物车。复用程序采购的定位、加购和账本，仅核对本轮增量。"""
from collections import Counter
from decimal import Decimal
import json

from ..cart_screen import CartRow, CartView
from ..checkout import require
from ..ledger import request_hash
from ..packing import sku_for
from .cart import read_cart, rows_data
from .checkpoint import event
from .identity import matches_row


def contents(rows):
    values = {r.sku:(r.price,r.count) for r in rows}
    require(len(values)==len(rows) and all(price and price>0 and count>0 for price,count in values.values()),
            "购物车有重复、缺价或数量异常的商品")
    return values


def check_same(expected, actual):
    require(contents(expected)==contents(actual), "原车、单价或本次测试增量发生变化，请核对")


def normalize(view, cards):
    normalized=[]
    for row in view.rows:
        found = [v for v in cards.values() if matches_row(v,row,clicked=True)
                 and row.price==Decimal(v["sale_price"])]
        require(len(found)<=1,"该商品无法区分供应商，已阻止继续操作")
        if found:
            item=found[0]
            row=CartRow(item["title"],item["supplier"],item["package"],row.count,row.price)
        normalized.append(row)
    contents(normalized)
    return CartView(view.store,tuple(normalized))


class RetainedCart:
    def __init__(self, db, source, baseline):
        self.db,self.source,self.baseline=db,source,list(baseline)
        self.cards={}
        self.line_keys={}
        self.before={}

    def intent(self,key,line,product,option,query,count):
        """与原程序账本的 reserve 在同一事务里保存原商品属性，崩溃恢复时无需重新猜测。"""
        require(self.line_keys[key]==line["item_code"], "品项标识已变")
        card=dict(title=product.name,supplier=product.supplier,package=product.spec,
                  sale_price=str(product.price),purchase_label=product.purchase_label,
                  quality=product.quality,query=query,sales=product.sales)
        require(not any(matches_row(card,row,clicked=True) for row in self.baseline),"原购物车已有同款")
        self.cards[product.sku]=card
        event(self.db,self.source,"程序加购意图",
              dict(key=key,card=card,sku=product.sku,before=count,after=count+1,option=option.info()),line["item_code"])

    def open(self,workflow,lines):
        self.line_keys=dict(zip(workflow.order_keys,[line["item_code"] for line in lines],strict=True))
        require(len(self.line_keys)==len(lines),"品项标识冲突")
        self.before={}
        for code,raw in self.db.execute("""SELECT code,data FROM agent_events WHERE source=?
                     AND event='程序加购意图' ORDER BY id""",(self.source,)):
            info=json.loads(raw)
            key,s,c=info["key"],info["sku"],info["card"]
            require(self.line_keys.get(key)==code and s==sku_for(c["title"],c["supplier"],c["package"]),
                    "已有操作不属于当前测试文件")
            require(info["before"]==self.before.get(s,0) and info["after"]==info["before"]+1,
                    "既有加购次序发生变化")
            self.before[s]=info["after"]
            self.cards[s]=c
        actual=normalize(read_cart(workflow.order_shop),self.cards)
        expected=self.baseline[:]
        counts=Counter()
        for key,line in zip(workflow.order_keys,lines):
            state=workflow.ledger.verify(key,request_hash({"app":workflow.order_shop.store},line),
                                         actual.quantities,order_keys=workflow.order_keys)
            if state:
                counts.update(state.confirmed)
        require(dict(counts)==self.before,"加购写入与防重账本不一致")
        for s,n in counts.items():
            card=self.cards[s]
            expected.append(CartRow(card["title"],card["supplier"],card["package"],n,Decimal(card["sale_price"])))
        check_same(expected,actual.rows)
        with self.db:
            event(self.db,self.source,"保留原车",dict(original=rows_data(CartView(actual.store,tuple(self.baseline))),
                  current=rows_data(actual)))
        return actual

    def finish(self, workflow):
        actual=normalize(read_cart(workflow.order_shop), self.cards)
        check_same(workflow.order_cart.rows,actual.rows)
        with self.db:
            event(self.db,self.source,"完整购物车",dict(rows=rows_data(actual)))
        return actual

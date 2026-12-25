import json
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from portable_skill import cart, settle
from portable_skill.phone import screen_cards
from purchase.android import Node, PACKAGE, Screen
from purchase.agent.checkpoint import bind_task, order_source
from purchase.cart_screen import CartRow, CartView
from purchase.device import Frame, Review
from purchase.ledger import Ledger, request_hash
from purchase.plan import fingerprint, open_db
from purchase import snapshots


def results(*cards):
    labels = [("综合排序",100,320),("销量",354,320),("价格",545,320),("筛选",945,320)]
    for start, title, sale, spec, total, seller in cards:
        labels.extend([(title,590,start),(sale,430,start+70),(spec,380,start+170),
                       ("¥",435,start+170),("1.25",495,start+170),("/斤",570,start+170),
                       (total,680,start+170),(seller,480,start+240),("进店",630,start+240)])
    nodes=tuple(Node(name,(x-25,y-15,x+25,y+15),"TextView") for name,x,y in labels)
    return Frame(Screen(PACKAGE,tuple(x[0] for x in labels),len(nodes),nodes),1080,2340)


class SkillTest(unittest.TestCase):
    def test_cart_displays_parallel_weight_and_count_with_comma(self):
        self.assertEqual(cart.package_label("40斤, 360枚"),cart.package_label("40斤/360枚"))
        self.assertNotEqual(cart.package_label("40斤, 360枚"),cart.package_label("40斤/350枚"))

    def test_offer_uses_package_total_and_scopes_supplier_to_each_result(self):
        frame=results((490,"实心芹菜 优质","月售2000+","5斤","共¥6.08","示例绿园"),
                      (900,"快递2-4日达·芹菜 优质","月售1万+","5斤","共¥5.10","示例供货"))
        values=screen_cards(frame)
        self.assertEqual(len(values),2)
        card,=values[0][1]
        self.assertEqual((card.price,card.supplier,card.sales),(Decimal("6.08"),"示例绿园",2000))
        self.assertEqual(values[1][1],[])

    def test_payment_pack_equivalences_use_the_receipt_pack(self):
        self.assertEqual(settle.receipt_size({"spec":"40斤/箱(360枚)"},{"unit":"件","spec":"360枚/件"},False)[0],1)
        self.assertEqual(settle.receipt_size({"spec":"3斤/只"},{"unit":"斤"},False)[0],3)
        self.assertEqual(settle.receipt_size({"spec":"220g/瓶"},{"unit":"盒","spec":"80g/盒，一箱12盒"},True)[0],
                         Fraction(11,4))
        with self.assertRaises(Review):
            settle.receipt_size({"name":"示例商品","spec":"125g/盒"},{"unit":"包","spec":""},False)

    def test_unchanged_cart_requires_two_checks_before_resetting_failed_click(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            with closing(open_db(root/"local.sqlite3")) as db:
                from purchase.agent.checkpoint import initialize
                initialize(db);snapshots.initialize(db);cart.initialize(db)
                store={"app":"示例门店","key":"sample-store"}
                line={"order_id":"SAMPLE001","item_code":"01","qty":"3","unit":"斤","spec":"",
                      "name":"菠菜","query":"菠菜","category":"员工餐","order_date":"2026-06-10 09:00:00"}
                source=order_source(line["order_id"])
                bind_task(db,source,store,line["order_id"],[line],"program",snapshots.signature(store,[line]))
                db.execute("INSERT INTO usb_orders VALUES(?,?,?)",(source,"示例地址","[]"));db.commit()
                device=Mock();host=SimpleNamespace(db=db,device=lambda:device)
                session=cart.OrderSession(host,line["order_id"])
                key=session.key("01");request=request_hash(store,line)
                quote={"id":"sample","query":"菠菜","category":"","title":"菠菜 普通","spec":"3斤","price":"5.90",
                       "sales":2000,"sales_text":"月售2000+","supplier":"示例供货","size_per_sale":"3","limit":None}
                db.execute("INSERT INTO usb_quotes VALUES(?,?,?,?)",("sample",source,"01",json.dumps(quote)));db.commit()
                snapshots.claim_build(db,store["app"],source,line["order_id"]);db.commit()
                planned=session._plan("01",[{"id":"sample","count":1}])
                bundle=session._bundle(planned)
                sku=bundle.packs[0].product.sku
                Ledger(db).reserve(key,request,bundle,sku,{},None)
                empty=CartView(store["app"])
                occupied=CartView(store["app"],(CartRow("菠菜 普通","示例供货","3斤",1,Decimal("5.90")),))
                with patch.object(session,"cart_readback",side_effect=[(empty,{}),(occupied,{sku:1})]):
                    with self.assertRaises(Review):session.resolve_noop()
                self.assertEqual(Ledger(db).get(key).pending,sku)
                with patch.object(session,"cart_readback",side_effect=[(empty,{}),(empty,{})]) as reads:
                    session.resolve_noop()
                self.assertEqual(reads.call_count,2)
                self.assertEqual(Ledger(db).get(key).pending,"")
                self.assertFalse(Ledger(db).get(key).done)

    def test_draft_resume_requires_both_a_preclick_failure_and_remote_pending_state(self):
        with closing(open_db(":memory:")) as db:
            from purchase.agent.checkpoint import initialize, transition
            from purchase.agent.schemas import Phase
            initialize(db);snapshots.initialize(db)
            order="SAMPLE002";source=order_source(order)
            store={"app":"示例门店","key":"sample"}
            lines=[{"item_code":"01","qty":"1","unit":"斤","name":"样例","order_date":"2026-06-10 09:00:00"}]
            bind_task(db,source,store,order,lines,"program",snapshots.signature(store,lines))
            with db:
                db.execute("INSERT INTO purchase_runs(source,stage) VALUES(?,'cart_filling')",(source,))
                transition(db,source,Phase.UNKNOWN,"提交响应中断")
            host=SimpleNamespace(db=db,root=Path("."),session=Mock())
            with self.assertRaises(Review):settle.resume_draft(host,order,"proof",lambda *_:None)
            host.session.inspect_state.assert_not_called()
            with db:transition(db,source,Phase.UNKNOWN,"发货按钮未提交，读回中断")
            with patch.object(settle.rec,"shipping_document",return_value={"digest":"proof"}), \
                    patch.object(settle,"run_paid",return_value=("done","确认")) as did_run:
                host.session.inspect_state.return_value="已发货"
                with self.assertRaises(Review):settle.resume_draft(host,order,"proof",lambda *_:None)
                did_run.assert_not_called()
                host.session.inspect_state.return_value="待发货"
                self.assertEqual(settle.resume_draft(host,order,"proof",lambda *_:None)[0],"done")
                did_run.assert_called_once()

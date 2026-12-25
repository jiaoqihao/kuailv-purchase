import json
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from portable_skill import buy, cart, settle
from portable_skill.phone import OfferRow, screen_cards
from purchase.android import Node, PACKAGE, Screen
from purchase.agent.checkpoint import bind_task, order_source
from purchase.cart_screen import CartRow, CartView
from purchase.device import Frame, Review
from purchase.ledger import Ledger, request_hash
from purchase.mobile import active_layer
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

    def test_volume_and_meat_card_keep_own_package_total(self):
        frame=results((490,"鲜带皮五花肉", "月售2000+","3斤","共¥29.90","示例供货"),
                      (900,"桃果汁1L", "月售300+","1L×4瓶","共¥32.80","示例果汁"))
        nodes=list(frame.nodes)
        index=next(i for i,n in enumerate(nodes) if n.text=="月售2000+")
        nodes.insert(index,Node("含肉率≥60%",(370,519,530,549),"TextView"))
        index=next(i for i,n in enumerate(nodes) if n.text=="共¥29.90")
        nodes[index]=Node("¥9.97/斤, 共¥29.90",(650,690,805,720),"TextView")
        frame=Frame(Screen(PACKAGE,tuple(n.text for n in nodes),len(nodes),tuple(nodes)),1080,2340)
        parsed=screen_cards(frame)
        self.assertEqual([(rows[0].title,rows[0].spec,rows[0].price) for _,rows,_ in parsed],
                         [("鲜带皮五花肉","3斤",Decimal("29.90")),("桃果汁1L","1L×4瓶",Decimal("32.80"))])

    def test_picker_takes_priority_over_old_cart_and_search(self):
        labels=[("综合排序",530),("\ue058",136),("旧店地址",136),("\ue059",136),("管理",136),
                ("\ue005",142),("选择收货地址",142),("\ue01c",450),("新门店",440)]
        nodes=tuple(Node(t,(30,y-8,110,y+8),"TextView") for t,y in labels)
        frame=Frame(Screen(PACKAGE,tuple(n.text for n in nodes),len(nodes),nodes),1080,2340)
        self.assertEqual([n.text for n in active_layer(frame).nodes], ["\ue005","选择收货地址","\ue01c","新门店"])

    def test_price_selection_uses_exact_high_selling_combination_and_rejects_large_overage(self):
        def offer(key,size,price,sales,limit=100):
            return dict(id=key,title="示例"+key,supplier="供货商",spec=f"{size}斤",price=str(price),
                        sales=sales,recent="",size_per_sale=str(size),remaining=limit)
        rows=[offer("a",3,7,3500,1),offer("b",2,5,3000),offer("c",5,7,35),offer("d",20,8,3500)]
        self.assertCountEqual(buy.best_selection(rows,Fraction(5),"斤"),[{"id":"a","count":1},{"id":"b","count":1}])
        self.assertEqual(buy.best_selection(rows[-1:],Fraction(5),"斤"),[])
        self.assertFalse(buy.compatible_name({}, {"query":"香蕉","name":"香蕉"},"[三全]脆皮香蕉300g"))
        self.assertFalse(buy.compatible_name({}, {"query":"莲藕","name":"莲藕"},"[映之荷]清水莲藕片1kg"))

    def test_order_carton_quote_and_compact_paid_map_respect_actual_pack(self):
        carton={"unit":"箱","spec":"320g*12包/箱"}
        self.assertEqual(cart.package_size(OfferRow("南瓜饼","320g",Decimal("5"),"月售100+","","",0,None),carton),Fraction(1,12))
        preview={"actual":[{"key":"paid/1","item":{"count":2},"net":"4.53","needsAllocation":False},
                           {"key":"paid/2","item":{"count":5},"net":"49","needsAllocation":False}]}
        self.assertEqual(settle.receipt_map(preview,{"paid/1":"A","paid/2":None}),
                         {"paid/1":{"exclude":False,"allocations":[{"code":"A","count":"2","amount":"4.53"}]},
                          "paid/2":{"exclude":True,"allocations":[]}})
        with self.assertRaises(Review):
            settle.receipt_map(preview,{"other/2":None})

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

    def test_top_up_retained_sku_tracks_only_new_sale_units(self):
        with closing(open_db(":memory:")) as db:
            from purchase.agent.checkpoint import initialize
            initialize(db);snapshots.initialize(db);cart.initialize(db)
            store={"app":"示例门店","key":"sample"}
            line={"order_id":"SAMPLE003","item_code":"A","qty":"6","unit":"斤","spec":"", "name":"菠菜",
                  "query":"菠菜","category":"员工餐","order_date":"2026-06-10 09:00:00"}
            source=order_source(line["order_id"])
            original=CartRow("菠菜 普通","","3斤",1,Decimal("5.90"))
            with db:
                bind_task(db,source,store,line["order_id"],[line],"program",snapshots.signature(store,[line]))
                db.execute("INSERT INTO usb_orders VALUES(?,?,?)",(source,"示例地址",json.dumps(
                    [{"name":original.name,"supplier":"","spec":"3斤","count":1,"price":"5.90"}])))
                snapshots.claim_build(db,store["app"],source,line["order_id"])
                quote={"id":"sample","query":"菠菜","category":"","title":"菠菜 普通","spec":"3斤","price":"5.90",
                       "sales":2000,"sales_text":"月售2000+","supplier":"供货商","size_per_sale":"3","limit":2}
                db.execute("INSERT INTO usb_quotes VALUES(?,?,?,?)",("sample",source,"A",json.dumps(quote)))
            session=cart.OrderSession(SimpleNamespace(db=db,device=Mock()),line["order_id"])
            session.retain([(original.sku,"A",Fraction(3))])
            result_row=CartRow(original.name,"","3斤",2,original.price)
            with patch.object(session,"resume_visible_quote",return_value=True), \
                 patch.object(session.shop,"point",return_value=(1000,800)) as point:
                result=session.add("A",[{"id":"sample","count":1}])
            self.assertTrue(result["done"])
            self.assertEqual([args.args[2] for args in point.call_args_list],[1,2])
            self.assertEqual(sum(session.ledger.get(session.key("A")).confirmed.values()),1)
            self.assertEqual(session._cart_quantities([result_row],session._planned_entries()),session.quantities())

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

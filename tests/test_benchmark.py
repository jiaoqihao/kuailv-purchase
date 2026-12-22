"""对照测试只修改隔离手机，校验订单边界、原有商品、API 计量及结果不明时的只读处理。"""

from dataclasses import replace
from decimal import Decimal
import json
import sqlite3
from unittest import TestCase
from unittest.mock import Mock, MagicMock, patch
from purchase import advisor
from purchase.agent.benchmark import execute, meter
from purchase.agent.cart import read_cart
from purchase.agent.checkpoint import order_source
from purchase.agent.recordbook import overlaps
from purchase.agent.retained_cart import RetainedCart
from purchase.agent.trace import read_list
from purchase.cart_screen import CartRow
from purchase.device import Review
from purchase.mobile import MobileShop
from tests import test_direct, test_pipeline
from tests.test_vision import answer


class BatchAuditTests(TestCase):
    def test_confirmed_batch_span_is_counted_without_inventing_click_records(self):
        from purchase.agent.checkpoint import confirmed_spans
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("create table agent_writes(source,code,data,before_qty,after_qty,status)")
        db.executemany("insert into agent_writes values(?,?,?,?,?,?)", [
            ("s","x",'{"card":{"candidate_id":"a"}}',0,2,"confirmed"),
            ("s","x",'{"card":{"candidate_id":"a"}}',2,3,"confirmed"),
            ("s","x",'{"card":{"candidate_id":"a"}}',3,5,"unknown")])
        spans = confirmed_spans(db,"s","x")
        self.assertEqual([n for _,n in spans], [2,1])
        self.assertEqual(len(spans),2)


class CartAddressTests(TestCase):
    def setUp(self):
        from purchase.android import Node, Screen, PACKAGE
        from purchase.device import Frame
        labels = ("管理","没有更多了","去结算")
        nodes = tuple(Node(t, (20, i*600+50, 220, i*600+100),"TextView") for i,t in enumerate(labels))
        frame = Frame(Screen(PACKAGE,labels,3,nodes),1080,2300)
        shop = self.shop = Mock(store="门店", _verified_address="已核对地址甲")
        shop._state.return_value = "unknown"
        shop._read.return_value = frame
        shop._ensure_store.return_value = frame

    def test_waits_in_place_for_missing_header(self):
        self.shop._address.side_effect = ["",self.shop._verified_address]
        with patch("purchase.agent.cart.cart_rows",return_value=[]):
            self.assertEqual(read_cart(self.shop).rows,())
        self.shop.device.scroll.assert_called_once_with(forward=False)
        self.shop.device.settle.assert_called_once()
        self.shop.device.tap.assert_not_called()

    def test_changed_address_never_retried_and_missing_address_bounded(self):
        for values,reads in ((["地址乙","已核对地址甲"],1),(["","",""],3)):
            self.shop._address.reset_mock()
            self.shop._address.side_effect = values
            with self.assertRaisesRegex(Review,"地址不能核对"):
                read_cart(self.shop)
            self.assertEqual(self.shop._address.call_count,reads)
            self.shop.device.tap.assert_not_called()


class BenchmarkTests(TestCase):
    def setUp(self):
        case=self.case=test_direct.DirectTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.phone.state="home"
        case.store.update(app=case.phone.current,configured=False)
        self.product=replace(case.winner,name="原有商品 普通",supplier="原有商店",price=Decimal("82.10"))
        product=self.product
        case.phone.catalog["原有商品"]=[product]
        case.phone.counts[product.sku]=1
        self.baseline=[CartRow(product.name,product.supplier,product.spec,1,product.price)]
        self.source=order_source("EXAMPLE")

    def run_program(self):
        return execute(self.case.pipe,self.case.plan,"program",self.baseline,reporter=lambda *_:None)

    def test_real_program_path_keeps_others_and_rejects_a_third_run(self):
        with patch.object(MobileShop,"prepare_cart",side_effect=AssertionError("不得清车")), \
             patch("purchase.pipeline.checkout",side_effect=AssertionError("不得下单")):
            result=self.run_program()
        self.assertTrue(result["complete"])
        self.assertEqual((result["verified"],result["subtotal"],result["quantity"]),(1,"5.23",1))
        self.assertEqual(result["metrics"]["total"]["tokens"],0)
        self.assertEqual(len(result["current"]),2)
        self.assertFalse(result["payment"] or result["shipping"])
        self.assertEqual(self.case.phone.counts[self.product.sku],1)
        self.case.pipe.session.ship.assert_not_called()
        self.assertFalse(self.case.pipe.db.execute("SELECT 1 FROM manual_carts").fetchone())
        with self.assertRaisesRegex(Review,"已完成"):
            self.run_program()
        with self.assertRaisesRegex(Review,"原车"):
            retained=RetainedCart(self.case.pipe.db,self.source,[])
            retained.open(self.case.pipe.workflow,self.case.store["lines"])

    def test_changed_baseline_blocks_before_any_write(self):
        self.case.phone.counts[self.product.sku]=2
        with patch.object(MobileShop,"add_one",side_effect=AssertionError("不准加购")):
            with self.assertRaisesRegex(Review,"原车"):
                self.run_program()
        self.assertEqual(self.case.phone.counts[self.product.sku],2)

    def test_program_usage_is_scoped_and_invalid_response_is_charged(self):
        db=self.case.pipe.db
        opener=MagicMock()
        response=opener.open.return_value.__enter__.return_value
        response.read.side_effect=[json.dumps(answer(v)).encode() for v in (dict(query="菠菜"),"bad",dict(query="苋菜"))]
        with patch("purchase.advisor.request.build_opener",return_value=opener):
            with advisor.monitor(db,self.source,"one"):
                self.assertEqual(advisor.suggest("FAKE","菠菜","菠菜"),"菠菜")
                with self.assertRaises(Review):
                    advisor.suggest("FAKE","菠菜","菠菜")
            advisor.suggest("FAKE","苋菜","苋菜")
        entries=read_list(db,"agent_usage",self.source)
        self.assertNotIn("FAKE",str(entries))
        result=meter([x["data"] for x in entries])
        self.assertEqual((result["calls"],result["tokens"],result["errors"],result["cached"]),(2,1100,1,600))
        self.assertGreater(Decimal(result["cost"]),0)

    def test_balance_lost_response_query_only(self):
        case=test_pipeline.TestPipeline()
        self.addCleanup(case.doCleanups)
        p,plan=case.payment_setup()
        p.session.ship.side_effect=ValueError("响应丢失")
        self.assertIn("响应丢失",p.process(plan,lambda *_:None)[1])
        p.mode="direct"
        p.session.status=Mock(return_value="pending")
        with self.assertRaisesRegex(Review,"尚未核实"):
            p.paid_job("FAKE",lambda *_:None)
        p.session.status.return_value="shipped"
        self.assertEqual(p.paid_job("FAKE",lambda *_:None)[0],"done")
        self.assertEqual(p.paid_job("FAKE",lambda *_:None)[0],"done")
        p.session.ship.assert_called_once()
        self.assertEqual(p.session.status.call_count,2)
        self.assertEqual(p.phone.trace.count(("paid",)),1)

    def test_no_duplicate_master_and_child_or_overlapping_groups(self):
        a=dict(reference="master",children=["a","b"],parent="")
        b=dict(reference="b",children=[],parent="master")
        self.assertTrue(overlaps(a,b))
        self.assertTrue(overlaps(b,a))
        self.assertTrue(overlaps(a,dict(reference="other",children=["b"])))
        self.assertFalse(overlaps(b,dict(b,reference="a")))

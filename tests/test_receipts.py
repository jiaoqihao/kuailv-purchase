import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from purchase import snapshots
from purchase.agent.checkpoint import initialize,bind_task,order_source,transition,task
from purchase.agent.receipt_reader import ReceiptReader
from purchase.agent.receipts import fields, parse_details, match, amount
from purchase.agent.recordbook import declare, archive, choose_receipts, load_receipts, verify_screens
from purchase.agent.schemas import Phase,encode
from purchase.agent.trace import Trace
from purchase.agent.reconciliation import approve, edit, latest
from purchase.agent.settlement import request_shipping, run_paid
from purchase.device import Review
from purchase.history import stamp
from tests.receipt_fixtures import receipt_frame,receipt,ReceiptPhone,screen

ITEMS = [dict(name="豆皮",spec="250g/袋",count=2,net="12.50",listed="6.25")]


class SharedPaidFlowTests(TestCase):
    def test_both_engines_open_realistic_details_and_never_call_model_or_reuse_cart_totals(self):
        for engine in ("program","agent"):
            with self.subTest(engine=engine), TemporaryDirectory() as folder:
                root=Path(folder)
                db=sqlite3.connect(root/"local.sqlite3")
                try:
                    self.check_flow(root,db,engine)
                finally:
                    db.close()

    def check_flow(self,root,db,engine):
        snapshots.initialize(db)
        initialize(db)
        order="T-SHARED"
        source=order_source(order)
        line=dict(item_code="01",order_id=order,name="豆皮",qty="0.5",unit="kg",order_date=stamp(),category="员工餐")
        store=dict(app="演练东店",key="test",org="测试",warehouse="主仓",lines=[line])
        sig=snapshots.signature(store,[line])
        saved=dict(signature=sig,doc=dict(order=order,total="6.99",basis="cart",paid=False,day=line["order_date"][:10]),
                   packs=[dict(code="01",spec="250g/袋",count=1,name="豆皮",supplier="",price="6.99",amount="6.99")])
        bind_task(db,source,store,order,[line],engine,sig)
        with db:
            transition(db,source,Phase.PAYMENT)
            snapshots.publish(db,source,store,order,encode(saved))
        def ticket():
            return db.execute("SELECT ticket FROM manual_carts WHERE source=?",(source,)).fetchone()[0]
        declare(db,order,ticket())
        at=task(db,source)["declared"]
        phone=ReceiptPhone(ITEMS,at)
        session=Mock()
        host=SimpleNamespace(root=root,db=db,mode="direct",on_engine=Mock(),session=session,
                             device=lambda:phone,export_day=Mock(return_value=dict(stores=[store])))
        def run():
            return run_paid(host,order,lambda *_:None)[0]
        with patch("purchase.agent.model.Model.ask",side_effect=AssertionError), \
             patch("purchase.advisor.audit",side_effect=AssertionError):
            self.assertEqual(run(),"awaiting_confirmation")
            self.assertEqual(phone.actions,["查看订单",at,"还有1个商品"])
            self.assertFalse(session.mock_calls)
            host.on_engine.assert_called_once_with(engine)
            edit(db,order,ticket(),refs=["KL99000001"])
            version=latest(db,source)
            self.assertEqual(version["data"]["problems"],[])
            approve(db,order,ticket(),version["version"],version["digest"])
            self.assertEqual(run(),"awaiting_confirmation")
            self.assertFalse(session.mock_calls)
            request_shipping(db,order,ticket(),version["version"],version["digest"])
            self.assertEqual(run(),"done")
            self.assertEqual(run(),"done")
            session.ship.assert_called_once()
            doc=session.ship.call_args.args[0]
            self.assertEqual((doc["basis"],doc["receipt"],doc["total"]),("receipt","KL99000001","12.5"))
            self.assertEqual((doc["lines"][0]["qty"],doc["lines"][0]["price"]),("0.5","25"))
            self.assertEqual(phone.actions,["查看订单",at,"还有1个商品"])


class RecordTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        db = self.db = sqlite3.connect(self.root/"local.sqlite3")
        self.addCleanup(db.close)
        snapshots.initialize(db)
        initialize(db)
        self.store = {"app":"演练东店","key":"test","org":"测试","warehouse":"主仓"}
        self.line = dict(item_code="01",order_id="A-123",name="豆皮",qty="0.5",unit="kg",order_date=stamp(),category="员工餐")
        self.source = order_source("A-123")
        self.trace = Trace(self.root,db,self.source)
        self.sig = snapshots.signature(self.store,[self.line])
        self.saved = dict(signature=self.sig,doc=dict(order="A-123",total="12.5",basis="cart",paid=False,day=stamp()[:10]),
                          packs=[dict(code="01",spec="250g/袋",count=2,name="豆皮",supplier="",price="6.25",amount="12.5")])
        bind_task(db,self.source,self.store,"A-123",[self.line],"program",self.sig)
        with db:
            transition(db,self.source,Phase.PAYMENT)
            snapshots.publish(db,self.source,self.store,"A-123",encode(self.saved))
        self.ticket = db.execute("SELECT ticket FROM manual_carts").fetchone()[0]

    def test_full_read_expands_list_no_model_no_trade(self):
        declare(self.db,"A-123",self.ticket)
        t=task(self.db,self.source)
        phone=ReceiptPhone(ITEMS,t["declared"])
        with patch("purchase.agent.model.Model.ask",side_effect=AssertionError):
            purchases,warnings=ReceiptReader(phone,self.trace).read(t)
        self.assertEqual(phone.actions,["查看订单",t["declared"],"还有1个商品"])
        self.assertEqual(warnings,[])
        self.assertEqual(archive(self.db,self.source,purchases)[0],Phase.SELECT)
        self.assertEqual(snapshots.pending_order(self.db,self.store["app"]),"A-123")
        self.assertTrue(task(self.db,self.source)["takeover"])
        with self.assertRaises(Review):
            declare(self.db,"A-123",self.ticket)
        record, = purchases
        verify_screens(self.db,self.source,record,self.trace)
        self.assertEqual(record["items"][0]["net"],"12.5")
        self.assertEqual(record["items"][0]["count"],2)
        self.assertEqual(self.db.execute("SELECT stage FROM purchase_runs").fetchone()[0],"cart_ready")
        self.assertEqual(record["state"],"paid")

    def test_read_real_shape_multiscreen_stitch_skips_background(self):
        at="2026-03-01 23:59:00"
        page=fields(receipt_frame(ITEMS,at=at,paid_time=False))
        r=parse_details([page[:13],page[6:24],page[17:]],expected_count=2)
        self.assertEqual(r["paid_at"],"")
        self.assertEqual(r["issues"],[])
        self.assertEqual(r["placed"],at)
        self.assertEqual(len(r["items"]),1)
        t=dict(store="演练东店",created="2026-03-01 23:58:00",declared="2026-03-02 00:05:00")
        self.assertTrue(match(t,self.saved,r,address="示例地址")["eligible"])
        self.assertFalse(match(t,self.saved,r,address="示例地址")["exact"])
        self.assertFalse(match(t,self.saved,r,address="不同地址")["eligible"])
        self.assertFalse(match(dict(t,store="另一店"),self.saved,r)["eligible"])
        self.assertFalse(match(dict(t,created="2026-03-02 00:04:00"),self.saved,r)["eligible"])
        with self.assertRaises(Review):
            parse_details([page[:8],page[20:]])
        with self.assertRaises(Review):
            parse_details([page],expected_count=3)

    def test_identical_time_total_store_and_count_on_separate_pages(self):
        """不同订单可以有完全相同的卡片信息，跨页的重叠卡片也只能记一次。"""
        declare(self.db,"A-123",self.ticket)
        t=task(self.db,self.source)

        class PagedPhone(ReceiptPhone):
            page=0
            refs=("KL99000001","KL99000002")
            changed=False
            def capture(self):
                if self.view=="detail":
                    rows=([dict(self.items[0],name="另一款同价商品")]
                          if self.changed and self.page else self.items)
                    return receipt_frame(rows,at=self.at,ref=self.refs[self.page])
                frame=super().capture()
                if self.view=="list":
                    hidden="没有更多了" if self.page==0 else "常买清单"
                    return screen([n for n in frame.nodes if n.text!=hidden])
                return frame

            def scroll(self,*,forward):
                assert forward and self.view=="list" and self.page==0
                self.page+=1

        for second in ("KL99000002","KL99000001"):
            with self.subTest(second=second):
                phone=PagedPhone(ITEMS,t["declared"],expanded=True)
                phone.refs=("KL99000001",second)
                with patch("purchase.agent.model.Model.ask",side_effect=AssertionError):
                    found,warnings=ReceiptReader(phone,self.trace).read(t)
                self.assertEqual(warnings,[])
                self.assertCountEqual([r["reference"] for r in found],set(phone.refs))
                self.assertEqual(phone.actions,["查看订单",t["declared"],t["declared"]])
        phone=PagedPhone(ITEMS,t["declared"],expanded=True)
        phone.refs=("KL99000001","KL99000001")
        phone.changed=True
        with self.assertRaisesRegex(Review,"成交详情已变化"):
            ReceiptReader(phone,self.trace).read(t)
        self.assertEqual(phone.actions,["查看订单",t["declared"],t["declared"]])

    def test_reject_unpaid_refunds_cancelled_and_missing_amount(self):
        for status in ["待付款","待支付","已取消","已退款","部分退款","售后处理中","退款中"]:
            with self.subTest(status=status):
                self.assertTrue(receipt(ITEMS,status=status)["issues"])
        self.assertTrue(receipt(ITEMS,channel=False)["issues"])
        self.assertTrue(receipt(ITEMS,total="11.5")["issues"])
        self.assertTrue(receipt(ITEMS,extras=["平台退款","-¥0.50","需补金额","¥0.12"])["issues"])
        for bad in ["1e3","-0.01","NaN","1.0001",1.2,True]:
            with self.assertRaises(Review):
                amount(bad)

    def test_does_not_select_latest_supports_split_and_detects_tampering(self):
        declare(self.db,"A-123",self.ticket)
        data=[receipt(ITEMS,self.trace,ref=ref) for ref in ["ORDER01","ORDER02"]]
        archive(self.db,self.source,data)
        self.assertFalse(load_receipts(self.db,self.source,selected_only=True))
        with self.db:
            choose_receipts(self.db,self.source,["ORDER01","ORDER02"])
        self.assertEqual(len(load_receipts(self.db,self.source,selected_only=True)),2)
        with self.db:
            self.db.execute("UPDATE agent_receipt_items SET data='{}'")
        with self.assertRaises(Review):
            load_receipts(self.db,self.source)

    def test_changed_preview_and_wrong_reference_rejected(self):
        declare(self.db,"A-123",self.ticket)
        doc=receipt(ITEMS,self.trace)
        archive(self.db,self.source,[doc])
        with self.assertRaises(Review):
            choose_receipts(self.db,self.source,["OTHER01"])
        with self.db:
            self.db.execute("UPDATE manual_carts SET payload=?", (json.dumps(dict(self.saved,other=1)),))
        with self.assertRaises(Review):
            choose_receipts(self.db,self.source,[doc["reference"]])

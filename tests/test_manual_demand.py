"""人工采购只记录商龙需求。付款后复用原程序读取、分配和提交防重。"""
from unittest import TestCase
from unittest.mock import patch

from purchase.agent.checkpoint import task, order_source
from purchase.agent.reconciliation import edit, approve, latest
from purchase.agent.settlement import request_shipping
from purchase.snapshots import ManualCarts, claim_build
from tests import test_direct
from tests.receipt_fixtures import ReceiptPhone


class DemandTests(TestCase):
    def setUp(self):
        case = self.case = test_direct.DirectTests("test_cart_mismatch")
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.host=case.pipe
        self.host.auto_purchase=False
        self.host.purchase_engine="agent"
        self.host.advisor_key=""
        case.store["app"]="演练东店"
        case.line.update(name="员工餐-豆皮",qty="2",unit="斤")
        self.order=case.line["order_id"]
        self.source=order_source(self.order)
        self.db=self.host.db
        self.carts=ManualCarts(self.host.root)
        for name in ("purchase.agent.model.Model.ask","purchase.advisor.ask",
                     "purchase.pipeline.Pipeline.purchase","purchase.agent.pipeline.AgentPipeline.purchase"):
            self.enterContext(patch(name,side_effect=AssertionError(name)))

    def read(self):
        with patch.object(self.host,"device",side_effect=AssertionError("不得连接手机")), \
             patch("purchase.pipeline.fetch_today",return_value="fake"), \
             patch("purchase.pipeline.prepare",return_value=self.case.plan):
            return self.host.run(lambda *_:None)

    def ticket(self):
        return self.carts.pending()[0]["ticket"]

    def test_manual_demand_to_paid_receipt(self):
        self.assertEqual(self.read()[0],"awaiting_confirmation")
        before,=self.carts.pending()
        self.assertTrue(before["demandOnly"])
        self.assertEqual(before["demand"],[self.case.line])
        self.assertIsNone(before["total"])
        self.assertFalse(before["packs"])
        self.assertFalse(self.case.phone.trace)
        for table in ("cart_progress","cart_builds","agent_writes","agent_usage"):
            self.assertEqual(self.db.execute("select count(*) from "+table).fetchone()[0],0)
        self.assertEqual(self.read()[0],"awaiting_confirmation")
        self.assertEqual(self.ticket(),before["ticket"])
        self.host.auto_purchase=True
        self.host.purchase_engine="program"
        self.assertEqual(self.read()[0],"awaiting_confirmation")
        self.assertTrue(self.carts.pending()[0]["demandOnly"])
        self.assertTrue(self.carts.confirm(self.order,self.ticket()))
        with self.assertRaises(ValueError):
            self.carts.confirm(self.order,before["ticket"])
        at=task(self.db,self.source)["declared"]
        self.host.phone=ReceiptPhone([dict(name="豆皮",spec="250g/袋",count=2,net="12.50",listed="6.25")],at)
        def paid():
            return self.host.paid_job(self.order,lambda *_:None)[0]
        self.assertEqual(paid(),"awaiting_confirmation")
        self.assertEqual(self.host.phone.actions,["查看订单",at,"还有1个商品"])
        entry,=self.carts.pending()
        self.assertTrue(entry["receipts"][0]["match"]["eligible"])
        self.assertFalse(entry["receipts"][0]["match"]["exact"])
        edit(self.db,self.order,self.ticket(),refs=["KL99000001"])
        current=latest(self.db,self.source)
        self.assertEqual(current["data"]["problems"],[])
        self.assertEqual(current["data"]["actual"][0]["changes"],[])
        v,h=current["version"],current["digest"]
        approve(self.db,self.order,self.ticket(),v,h)
        self.host.session.ship.assert_not_called()
        request_shipping(self.db,self.order,self.ticket(),v,h)
        self.assertEqual(paid(),"done")
        self.assertEqual(paid(),"done")
        self.host.session.ship.assert_called_once()
        doc=self.host.session.ship.call_args.args[0]
        self.assertEqual((doc["basis"],doc["total"],doc["lines"][0]["qty"]),("receipt","12.5","1"))

    def test_unmapped_store_never_opens_phone(self):
        self.case.store["app"]=""
        self.assertEqual(self.read()[0],"review")
        self.assertFalse(self.carts.pending())

    def test_partial_purchase_remains_protected(self):
        with self.db:
            claim_build(self.db,self.case.store["app"],self.source,self.order)
        self.assertEqual(self.read()[0],"review")
        self.assertFalse(self.carts.pending())
        self.assertEqual(self.db.execute("SELECT source FROM cart_builds").fetchone()[0],self.source)
        self.assertFalse(task(self.db,self.source))

    def test_demand_change_cannot_overwrite_pending(self):
        self.assertEqual(self.read()[0],"awaiting_confirmation")
        self.case.line["qty"]="6"
        self.assertEqual(self.read()[0],"review")
        self.assertEqual(self.carts.pending()[0]["demand"][0]["qty"],"2")

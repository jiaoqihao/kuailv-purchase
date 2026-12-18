from unittest import TestCase
from unittest.mock import patch
from threading import Event

import workbench
from purchase import cancellation
from purchase.agent.checkpoint import order_source, task
from purchase.device import Review
from purchase.ledger import source_key
from purchase.scanner import Scanner
from tests import test_direct


class WithdrawalTests(TestCase):
    def setUp(self):
        case = self.case = test_direct.DirectTests("test_cart_mismatch")
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.p = case.pipe
        self.enterContext(patch.object(workbench,"DATA",self.p.root))
        self.enterContext(patch("purchase.advisor.environment_key",return_value=""))
        self.home = workbench.Home("interactive",None,None)
        self.addCleanup(self.home.scanner.close)
        self.order = case.line["order_id"]

    def scan(self,report=lambda *_:None):
        return self.p.process(self.case.plan, report)

    def pending(self):
        return self.home.carts.pending()[0]

    def test_withdraw_pending_keep_items_skip_until_explicit_retry(self):
        self.assertEqual(self.scan()[0],"awaiting_confirmation")
        before = list(self.case.phone.trace)
        request = dict(order=self.order,ticket=self.pending()["ticket"])
        self.home.dispatch("withdraw-purchase", request)
        self.assertFalse(self.home.carts.pending())
        self.assertFalse(task(self.p.db,order_source(self.order)))
        self.assertFalse(self.p.db.execute("select 1 from cart_builds").fetchone())
        with self.assertRaises(Review):
            self.home.dispatch("withdraw-purchase",request)
        with self.assertRaises(ValueError):
            self.home.dispatch("manual-paid",request)
        with cancellation.Control().scope():
            self.assertEqual(self.scan()[0],"empty")
        self.assertEqual(before,self.case.phone.trace)
        self.assertEqual(self.case.phone.counts,{self.case.winner.sku:1})
        record,=self.home.dispatch("records",{})["current"]
        self.assertEqual(record["state"],"withdrawn")
        self.assertTrue(record["retry"])
        self.assertIsNotNone(task(self.p.db,order_source(record["archive"])))
        with cancellation.Control((self.order,record["archive"])).scope():
            self.assertEqual(self.scan()[0],"awaiting_confirmation")
        self.assertNotEqual(self.pending()["ticket"],request["ticket"])
        self.assertFalse(cancellation.blocked(self.p.db))
        self.assertFalse(self.home.dispatch("records",{})["records"][0]["retry"])
        self.p.session.ship.assert_not_called()

    def test_paid_order_cannot_be_withdrawn_even_with_fresh_ticket(self):
        self.scan()
        self.home.carts.confirm(self.order,self.pending()["ticket"])
        fresh=self.pending()
        self.assertFalse(fresh["canWithdraw"])
        with self.assertRaises(Review):
            cancellation.withdraw(self.p.root,self.order,ticket=fresh["ticket"])
        self.assertEqual(self.pending()["ticket"],fresh["ticket"])
        self.assertFalse(cancellation.blocked(self.p.db))

    def test_withdraw_during_same_store_wait_does_not_clear_cart_for_next_order(self):
        self.case.store["lines"].append(dict(self.case.line,order_id="NEXT"))
        def withdraw(released):
            self.assertFalse(released())
            self.home.dispatch("withdraw-purchase",dict(order=self.order,ticket=self.pending()["ticket"]))
            self.assertTrue(released())
        self.p.wait_for_payment=withdraw
        with cancellation.Control().scope():
            result=self.scan()
        self.assertEqual(result[0],"withdrawn",result)
        self.assertEqual(self.case.phone.counts,{self.case.winner.sku:1})
        self.assertFalse(self.home.carts.pending())
        self.assertIsNone(task(self.p.db,order_source("NEXT")))
        rows=self.home.dispatch("records",{})["current"]
        self.assertEqual([r["state"] for r in rows],["withdrawn","skipped"])

    def test_withdraw_older_payment_card_without_agent_task(self):
        self.scan()
        with self.p.db:
            self.p.db.execute("DELETE FROM agent_tasks")
        request = dict(order=self.order,ticket=self.pending()["ticket"])
        self.home.dispatch("withdraw-purchase", request)
        self.assertEqual(self.scan()[0],"empty")
        self.assertFalse(self.home.carts.pending())
        self.assertEqual(self.case.phone.counts,{self.case.winner.sku:1})

    def test_stop_program_after_first_add(self):
        self.case.line["qty"]="15"
        ctl=cancellation.Control()
        original_tap = self.case.phone.tap
        def interrupt(point):
            original_tap(point)
            if sum(self.case.phone.counts.values()) == 1:
                ctl.stop(ctl.token)
        with ctl.scope(), patch.object(self.case.phone, "tap", side_effect=interrupt):
            result=self.scan()
        self.assertEqual(result[0],"withdrawn",result)
        self.assertEqual(self.case.phone.counts,{self.case.winner.sku:1})
        self.assertFalse(self.home.carts.pending())
        self.assertIn(self.order,cancellation.blocked(self.p.db))
        self.assertEqual(self.p.db.execute("SELECT count(*) FROM cart_batch_intents").fetchone()[0], 1)
        self.assertFalse(self.p.db.execute("SELECT 1 FROM cart_batch_intents b JOIN cart_progress p ON p.source=b.source WHERE p.source=?",
                                          (source_key("", self.case.store["key"], self.case.line),)).fetchone())

    def test_stop_agent_during_decision(self):
        self.p.purchase_engine="agent"
        self.p.advisor_key="testing"
        ctl=cancellation.Control()
        def choose(*args):
            ctl.stop(ctl.token)
            self.p.device()
            self.fail("停止后不应访问设备")
        with ctl.scope(), patch("purchase.pipeline.Model.test"), \
                patch("purchase.agent.pipeline.AgentPipeline.purchase",side_effect=choose):
            self.assertEqual(self.scan()[0],"withdrawn")
        self.assertFalse(self.home.carts.pending())
        self.assertIn(self.order,cancellation.blocked(self.p.db))

    def test_scan_token_rotates_and_stops_before_next_step(self):
        entered,release=Event(),Event()
        class Runner:
            def run(inner,report):
                cancellation.current().focus("EXAMPLE")
                entered.set()
                release.wait(4)
                report(3,"不应继续")
                return "done","不应执行"
            def close(inner):
                pass
        scan=Scanner(Runner,interactive=True)
        self.addCleanup(scan.close)
        try:
            old=scan.start()["cancelToken"]
            self.assertTrue(entered.wait(2))
            with self.assertRaises(ValueError):
                scan.stop_purchase(old)
            now=scan.status()
            self.assertEqual(now["activeOrder"],"EXAMPLE")
            self.assertTrue(scan.stop_purchase(now["cancelToken"])["cancelling"])
        finally:
            release.set()
        with scan.lock:
            self.assertTrue(scan.lock.wait_for(lambda:not scan.status()["running"],3))
        self.assertEqual(scan.status()["result"],"withdrawn")
        self.assertNotIn("cancelToken",scan.status())

"""在临时数据库、虚拟手机和回环工作台上注入中断。"""
import json
from http.client import HTTPConnection
from threading import Event, Thread
from unittest import TestCase
from unittest.mock import Mock, patch

import workbench
from purchase import cancellation
from purchase.agent import checkpoint
from purchase.agent.schemas import Phase
from purchase.device import Review
from purchase.scanner import Scanner
from tests import test_direct
from tests.receipt_fixtures import ReceiptPhone


class WorkbenchRecoveryTests(TestCase):
    def setUp(self):
        case = self.case = test_direct.DirectTests("test_cart_mismatch")
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.pipe = case.pipe
        self.db = self.pipe.db
        self.enterContext(patch.object(workbench, "DATA", self.pipe.root))
        self.enterContext(patch("purchase.advisor.environment_key", return_value=""))
        self.enterContext(patch.object(workbench.model_key, "windows_supported", return_value=False))
        self.home = workbench.Home("interactive", None, None)
        self.addCleanup(self.home.scanner.close)
        self.order = case.line["order_id"]

    def status(self):
        return self.home.dispatch("status", {})

    def interrupted(self):
        self.case.store["lines"].append(dict(self.case.line, name="紫甘蓝", query="紫甘蓝",
                                              item_code="02", row=3))
        def interrupt(stage, message):
            if "标价合计" in message:
                raise Review("模拟结束前中断")
        self.assertEqual(self.pipe.process(self.case.plan, interrupt)[0], "review")
        entry, = self.status()["interruptedBuilds"]
        self.assertEqual(entry["order"], self.order)
        return dict(order=entry["order"], ticket=entry["ticket"])

    def test_pause_when_click_is_in_flight_does_not_withdraw_or_lose_intent(self):
        self.case.line.update(qty="15")
        control = cancellation.Control()
        self.home.scanner.control = control
        tap = self.case.phone.tap

        def pause(point):
            tap(point)
            if sum(self.case.phone.counts.values()) == 1:
                self.home.dispatch("pause-purchase", dict(token=control.token))

        with patch.object(self.case.phone, "tap", side_effect=pause), control.scope():
            result = self.pipe.process(self.case.plan, lambda *_: None)
        self.assertEqual(result[0], "paused")
        self.assertEqual(sum(self.case.phone.counts.values()), 1)
        self.assertFalse(cancellation.blocked(self.db))
        self.assertEqual(self.db.execute("SELECT count(*) FROM cart_batch_intents").fetchone()[0], 1)
        self.assertEqual(self.status()["interruptedBuilds"][0]["order"], self.order)
        self.assertFalse(self.home.carts.pending())
        self.pipe.session.ship.assert_not_called()

    def test_takeover_during_add_then_one_click_uses_paid_quantities(self):
        self.case.line.update(name="大土豆", qty="15")
        self.case.store["lines"].append(dict(self.case.line, order_id="NEXT", row=3))
        source = checkpoint.order_source(self.order)
        control = self.home.scanner.control = cancellation.Control()
        self.pipe.workflow.batch_enabled = False
        tap = self.case.phone.tap

        def take_over(point):
            tap(point)
            if self.case.phone.counts:
                with self.home.command_lock:
                    state = self.home.dispatch("takeover-purchase", {"token": control.token})
                self.assertTrue(state["takingOver"])

        with patch.object(self.case.phone, "tap", side_effect=take_over), control.scope():
            result = self.pipe.process(self.case.plan, lambda *_: None)
        self.assertEqual(result[0], "taken_over", result)
        self.home.scanner.control = None
        self.assertEqual(self.case.phone.counts, {self.case.winner.sku: 1})
        self.assertFalse(checkpoint.task(self.db, checkpoint.order_source("NEXT")))
        self.assertFalse(self.status()["interruptedBuilds"])
        entry, = self.status()["manualCarts"]
        self.assertTrue(entry["demandOnly"] and entry["takeover"])
        self.assertEqual(entry["demand"], [self.case.line])
        self.assertFalse(entry["packs"])
        self.assertFalse(checkpoint.task(self.db, source)["declared"])
        self.pipe.session.ship.assert_not_called()

        request = {"order": self.order, "ticket": entry["ticket"]}
        with patch.object(self.home.scanner, "queue_writeback") as queue:
            self.home.dispatch("one-click-backfill", request)
            with self.assertRaises(ValueError):
                self.home.dispatch("one-click-backfill", request)
        queue.assert_called_once_with(self.order)
        paid_at = checkpoint.task(self.db, source)["declared"]
        self.pipe.phone = ReceiptPhone([dict(name="大土豆", spec="5斤", count=2, net="12.50")],
                                       paid_at, store=entry["store"])
        with patch("purchase.agent.receipts.address_for", return_value="示例地址"):
            for _ in range(2):
                self.assertEqual(self.pipe.paid_job(self.order, lambda *_: None)[0], "done")
        self.pipe.session.ship.assert_called_once()
        shipped = self.pipe.session.ship.call_args.args[0]
        self.assertEqual((shipped["lines"][0]["qty"], shipped["total"]), ("10", "12.5"))

    def test_takeover_after_cart_is_published_rotates_payment_ticket(self):
        control = self.home.scanner.control = cancellation.Control()
        old = []

        def take_over(stage, message):
            if stage == 5 and self.home.carts.pending():
                old.append(self.home.carts.pending()[0]["ticket"])
                self.home.dispatch("takeover-purchase", {"token": control.token})

        with control.scope():
            self.assertEqual(self.pipe.process(self.case.plan, take_over)[0], "taken_over")
        entry, = self.home.carts.pending()
        self.assertTrue(entry["demandOnly"] and entry["takeover"])
        self.assertEqual(len(old), 1)
        with self.assertRaises(ValueError):
            self.home.carts.confirm(self.order, old[0], one_click=True)

    def test_takeover_during_agent_preflight_publishes_original_without_using_phone(self):
        self.case.store["app"] = "演练东店"
        self.pipe.purchase_engine = "agent"
        self.pipe.advisor_key = "fixture-key"
        control = self.home.scanner.control = cancellation.Control()
        source = checkpoint.order_source(self.order)

        def take_over():
            self.assertIsNone(checkpoint.task(self.db, source))
            self.home.dispatch("takeover-purchase", {"token": control.token})

        with patch("purchase.agent.model.Model.test", side_effect=take_over), control.scope():
            result = self.pipe.process(self.case.plan, lambda *_: None)
        self.assertEqual(result[0], "taken_over", result)
        entry, = self.home.carts.pending()
        self.assertTrue(entry["demandOnly"] and entry["takeover"])
        self.assertEqual(entry["demand"], [self.case.line])
        self.assertFalse(self.case.phone.trace)

    def test_manual_shortcut_works_without_agent_key_and_keeps_automatic_setting(self):
        self.home.dispatch("purchase-engine", {"purchase_engine": "agent"})
        self.case.store["app"] = "演练东店"
        scanner = self.home.scanner
        with patch("purchase.pipeline.fetch_today", return_value="fixture"), \
             patch("purchase.pipeline.prepare", return_value=self.case.plan), \
             patch("purchase.pipeline.Pipeline.device", side_effect=AssertionError("不得连接手机")) as device:
            with self.assertRaisesRegex(ValueError, "API Key"):
                self.home.dispatch("start", {"auto_purchase": True})
            started = self.home.dispatch("start-manual-purchase", {})
            self.assertFalse(started["running_auto_purchase"])
            with scanner.lock:
                self.assertTrue(scanner.lock.wait_for(lambda: not scanner.state["running"], timeout=5))
        device.assert_not_called()
        state = self.status()
        self.assertTrue(state["auto_purchase"])
        self.assertEqual(state["purchase_engine"], "agent")
        self.assertEqual(state["result"], "awaiting_confirmation")
        self.assertTrue(state["manualCarts"][0]["demandOnly"])

    def test_transfer_goes_directly_to_payment_without_touching_phone(self):
        req = self.interrupted()
        trace = list(self.case.phone.trace)
        with self.assertRaises(Review):
            self.home.dispatch("review-build", dict(req, ticket="stale"))
        state = self.home.dispatch("review-build", req)
        self.assertFalse(state["interruptedBuilds"])
        c, = state["manualCarts"]
        self.assertIsNone(c["total"])
        self.assertEqual((c["phase"], len(c["reviews"])), (Phase.PAYMENT, 2))
        self.assertTrue(c["differences"]["cartUnverified"])
        with self.assertRaises(Review):
            self.home.dispatch("review-build", req)
        self.assertNotIn("declared", c)
        self.assertEqual(trace, self.case.phone.trace)
        self.pipe.session.ship.assert_not_called()

    def test_resume_targets_one_order_and_keeps_prior_quantity(self):
        req = self.interrupted()
        self.case.store["lines"].insert(0, dict(self.case.line, order_id="NEXT", row=8))
        prior = self.case.phone.counts.copy()
        target = req["order"], req["ticket"]
        with cancellation.Control(resume_build=target).scope():
            self.assertEqual(self.pipe.process(self.case.plan, lambda *_: None)[0], "awaiting_confirmation")
        self.assertEqual(prior, self.case.phone.counts)
        self.assertNotIn(("clear",), self.case.phone.trace)
        self.assertIsNone(checkpoint.task(self.db, checkpoint.order_source("NEXT")))
        self.assertEqual([r["order_id"] for r in self.home.history.records()["current"]], [self.order])
        with self.assertRaises(Review):
            self.home.dispatch("resume-build", req)
        self.pipe.session.ship.assert_not_called()

    def test_recover_only_when_idle_and_same_version(self):
        req = self.interrupted()
        with self.home.scanner.lock:
            self.home.scanner.state.update(running=True)
            self.assertEqual(self.status()["interruptedBuilds"], [])
            with self.assertRaises(ValueError):
                self.home.dispatch("review-build", req)
            self.home.scanner.state.update(running=False)
        with patch.object(self.home.scanner, "start") as submit:
            self.home.dispatch("resume-build", req)
            submit.assert_called_once_with(expected_auto=True, resume_build=(self.order, req["ticket"]))
        with self.db:
            checkpoint.event(self.db, checkpoint.order_source(self.order), "模拟进度改变", {})
        with self.assertRaises(Review):
            self.home.dispatch("review-build", req)

    def test_malformed_cart_is_isolated_and_never_returns_a_payment_ticket(self):
        self.pipe.process(self.case.plan, lambda *_: None)
        with self.db:
            self.db.execute("INSERT INTO manual_carts VALUES('bad','bad','west','never','{','2020',NULL)")
        bad, good = self.status()["manualCarts"]
        self.assertIn("readError", bad)
        self.assertNotIn("ticket", bad)
        self.assertEqual(good["order"], self.order)
        self.assertEqual(good["phase"], Phase.PAYMENT)
        self.assertEqual(self.pipe.process(self.case.plan, lambda *_: None)[0], "awaiting_confirmation")
        self.assertEqual(self.status()["manualCarts"][1]["ticket"], good["ticket"])

    def test_only_this_order_is_locked_while_queued_or_being_read(self):
        self.pipe.process(self.case.plan, lambda *_: None)
        c, = self.status()["manualCarts"]
        self.home.carts.confirm(self.order, c["ticket"])
        scan = self.home.scanner
        with scan.lock:
            scan.state.update(running=True)
            scan.active_writeback = "OTHER"
            c, = self.status()["manualCarts"]
            self.assertFalse(c["processing"])
            scan.queue_writeback(self.order)
            self.assertTrue(self.status()["manualCarts"][0]["processing"])
            scan.active_writeback = scan.writebacks.popleft()
            scan.queue_writeback(self.order)
            self.assertFalse(scan.writebacks)
            with self.assertRaisesRegex(ValueError, "处理中"):
                self.home.dispatch("reread", dict(order=self.order, ticket=c["ticket"]))
            scan.active_writeback = None
            scan.state.update(running=False)
        after, = self.status()["manualCarts"]
        self.assertFalse(after["processing"])
        self.assertEqual(c["ticket"], after["ticket"])

    def test_partial_http_request_does_not_stop_status_or_duplicate_commands(self):
        with workbench.HomeServer(("127.0.0.1", 0), workbench.Handler) as http:
            http.desk = self.home
            thread = Thread(target=http.serve_forever, kwargs={"poll_interval":0.02}, daemon=True)
            thread.start()
            slow = HTTPConnection(*http.server_address, timeout=2)
            status = HTTPConnection(*http.server_address, timeout=2)
            headers = {"X-Desk": self.home.token}
            try:
                slow.request("POST", "/status", b"{", headers | {"Content-Length":"2"})
                with self.home.command_lock:
                    status.request("POST", "/status", "{}", headers)
                    response = status.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertFalse(json.loads(response.read())["running"])
                    with self.assertRaisesRegex(ValueError, "正在处理"):
                        self.home.dispatch("start", {})
                slow.send(b"}")
                self.assertEqual(slow.getresponse().status, 200)
            finally:
                slow.close()
                status.close()
                http.shutdown()
                thread.join(2)


class ModelWaitTests(TestCase):
    def test_stalled_response_is_bounded_and_late_content_is_ignored(self):
        from purchase.advisor import read_model
        release, done = Event(), Event()
        def stall(limit):
            release.wait(3)
            done.set()
            return b'{"late":true}'
        with patch("purchase.advisor.request.build_opener") as build:
            response = build.return_value.open.return_value.__enter__.return_value
            response.read.side_effect = stall
            try:
                with self.assertRaises(TimeoutError):
                    read_model(Mock(), .05, 16)
            finally:
                release.set()
            self.assertTrue(done.wait(1))
            response.read.side_effect = None
            response.read.return_value = b'{"fresh":true}'
            self.assertEqual(read_model(Mock(), 1, 16), {"fresh": True})

    def test_pause_during_model_wait_does_not_use_late_result(self):
        from purchase.advisor import read_model
        control = cancellation.Control()
        control.focus("A")
        release = Event()
        def pause(limit):
            control.stop(control.token, preserve=True)
            release.wait(2)
            return b"{}"
        with patch("purchase.advisor.request.build_opener") as build:
            build.return_value.open.return_value.__enter__.return_value.read.side_effect = pause
            try:
                with control.scope(), self.assertRaises(cancellation.Interrupted):
                    read_model(Mock(), 5, 16)
            finally:
                release.set()
            build.return_value.open.assert_called_once()


class QueueRecoveryTests(TestCase):
    def test_same_store_wait_releases_thread_without_permitting_next_cart(self):
        scanner = Scanner(Mock(), interactive=True)
        self.addCleanup(scanner.close)
        scanner.PAYMENT_IDLE_SECONDS = 0
        runner = Mock()
        with self.assertRaisesRegex(ValueError, "同店前单"):
            scanner.wait_for_payment(lambda: False, runner)
        runner.paid_job.assert_not_called()

    def test_nested_payment_and_exception_release_only_that_order(self):
        runner = Mock()
        scanner = Scanner(lambda: runner, interactive=True)
        self.addCleanup(scanner.close)
        entered, release = Event(), Event()
        def read(order, report):
            entered.set()
            release.wait(3)
            raise Review("模拟手机离线")
        runner.paid_job.side_effect = read
        def run(report):
            runner.wait_for_payment(entered.is_set)
            return "review", "需重读"
        runner.run.side_effect = run
        try:
            with scanner.lock:
                scanner.start()
                scanner.queue_writeback("FIRST")
            self.assertTrue(entered.wait(2))
            self.assertEqual(scanner.status()["writebackOrders"], ["FIRST"])
            scanner.queue_writeback("FIRST")
        finally:
            release.set()
        with scanner.lock:
            self.assertTrue(scanner.lock.wait_for(lambda: not scanner.state["running"], timeout=2))
        self.assertEqual(scanner.status()["writebackOrders"], [])
        self.assertEqual(runner.paid_job.call_count, 1)

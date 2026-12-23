"""工作台回填入口在临时账本上运行。只检查入队，不启动采购线程或连接设备。"""
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Condition
from unittest import TestCase
from unittest.mock import Mock, patch

import workbench
from purchase import snapshots
from purchase.agent.audit import decide
from purchase.agent.checkpoint import bind_task, order_source, task, transition
from purchase.agent.schemas import Phase, encode
from purchase.history import stamp


class WorkbenchBackfillTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(workbench, "DATA", root))
        self.enterContext(patch("purchase.advisor.environment_key", return_value=""))
        self.enterContext(patch.object(workbench.Config, "local", return_value=workbench.Config()))
        scanner = Mock(lock=Condition(), control=None)
        scanner.status.return_value = {}
        self.queue = scanner.queue_writeback
        self.enterContext(patch.object(workbench, "Scanner", return_value=scanner))
        self.home = workbench.Home("interactive", None, None)
        # 用另一个连接核对持久化结果，避免把事务内可见误当作已提交。
        self.db = sqlite3.connect(self.home.carts.path)
        self.addCleanup(self.db.close)
        self.order = "TEST-001"
        self.source = order_source(self.order)
        store = dict(app="演练东店", key="test", org="演练", warehouse="主仓")
        line = dict(item_code="01", order_id=self.order, name="豆皮", qty="2", unit="斤",
                    order_date=stamp(), category="员工餐")
        signature = snapshots.signature(store, [line])
        bind_task(self.db, self.source, store, self.order, [line], "agent", signature)
        review = dict(code="01", original=line, status="品牌替代", accepted=False, manual=False)
        doc = dict(order=self.order, day=line["order_date"][:10], paid=False, basis="cart", total="12")
        payload = encode(dict(signature=signature, doc=doc, original=[line], packs=[], reviews={"01": review}))
        with self.db:
            transition(self.db, self.source, Phase.REVIEW)
            snapshots.publish(self.db, self.source, store, self.order, payload)

    def pending(self):
        cart, = self.home.carts.pending()
        return cart

    def dispatch(self, action, **fields):
        return self.home.dispatch(action, dict(order=self.order, ticket=self.pending()["ticket"]) | fields)

    def prepare_payment(self):
        # 其余测试直接准备已复核的快照，独立验证付款处理和防重。
        phase = decide(self.db, self.source, self.pending()["ticket"], "accept", "01")
        self.assertEqual(phase, Phase.PAYMENT)

    def test_review_line_advances_pending_cart(self):
        state = self.dispatch("review-line", op="accept", code="01")
        cart, = state["manualCarts"]
        self.assertTrue(cart["reviews"][0]["accepted"])
        self.assertEqual(cart["phase"], Phase.PAYMENT)
        self.queue.assert_not_called()

    def test_startup_advances_old_unreviewed_cart_without_declaring_payment(self):
        before = self.pending()
        carts = snapshots.ManualCarts(self.home.carts.path.parent)
        current, = carts.pending()
        self.assertEqual(current["phase"], Phase.PAYMENT)
        self.assertFalse(current["reviews"][0]["accepted"])
        self.assertFalse(current["takeover"])
        self.assertNotEqual(current["ticket"], before["ticket"])
        self.assertFalse(self.payment_events())
        self.queue.assert_not_called()

    def payment_events(self):
        return [row[0] for row in self.db.execute(
            """SELECT event FROM agent_events WHERE source=?
               AND event IN ('人工付款声明','一键回填申请') ORDER BY id""", (self.source,))]

    def test_one_click_commits_before_queue_and_rejects_replay(self):
        self.prepare_payment()
        ticket = self.pending()["ticket"]
        expected = ["人工付款声明", "一键回填申请"]
        self.queue.side_effect = lambda order: self.assertEqual(self.payment_events(), expected)
        state = self.dispatch("one-click-backfill")
        cart, = state["manualCarts"]
        self.assertEqual(cart["phase"], Phase.READING)
        self.assertTrue(cart["declared"])
        self.assertNotEqual(cart["ticket"], ticket)
        with self.assertRaises((ValueError, RuntimeError)):
            self.dispatch("one-click-backfill", ticket=ticket)
        self.queue.assert_called_once_with(self.order)
        self.assertEqual(self.payment_events(), expected)

    def test_failed_request_rolls_back_declaration_and_ticket(self):
        self.prepare_payment()
        before = self.pending()
        self.db.execute("""CREATE TRIGGER reject_request BEFORE INSERT ON agent_events
            WHEN NEW.event='一键回填申请' BEGIN SELECT RAISE(ABORT, '模拟写入失败'); END""")
        with self.assertRaises((sqlite3.IntegrityError, RuntimeError, ValueError)):
            self.dispatch("one-click-backfill")
        self.assertEqual(self.pending(), before)
        self.assertIsNone(task(self.db, self.source)["declared"])
        self.assertEqual(self.payment_events(), [])
        self.queue.assert_not_called()

    def test_unreviewed_cart_cannot_request_backfill(self):
        before = self.pending()
        for action in ("one-click-backfill", "auto-fill"):
            with self.subTest(action=action), self.assertRaises((ValueError, RuntimeError)):
                self.dispatch(action)
        self.assertEqual(self.pending(), before)
        self.assertEqual(self.payment_events(), [])
        self.queue.assert_not_called()

    def test_legacy_shipped_cart_only_acknowledges(self):
        self.prepare_payment()
        with self.db:
            self.db.execute("UPDATE purchase_runs SET stage='cart_shipped' WHERE source=?", (self.source,))
        self.assertTrue(self.pending()["legacy"])
        self.dispatch("one-click-backfill")
        self.assertTrue(snapshots.confirmed(self.db, self.source))
        self.assertEqual(self.payment_events(), [])
        self.queue.assert_not_called()

    def test_explicit_auto_fill_authorizes_old_declaration_once(self):
        self.prepare_payment()
        self.dispatch("manual-paid")
        self.assertEqual(self.payment_events(), ["人工付款声明"])
        self.queue.reset_mock()
        with self.assertRaises((ValueError, RuntimeError)):
            self.dispatch("auto-fill")
        with self.db:
            transition(self.db, self.source, Phase.SELECT)
        ticket = self.pending()["ticket"]
        self.dispatch("auto-fill")
        self.assertNotEqual(self.pending()["ticket"], ticket)
        with self.assertRaises((ValueError, RuntimeError)):
            self.dispatch("auto-fill", ticket=ticket)
        self.assertEqual(self.payment_events(), ["人工付款声明", "一键回填申请"])
        self.queue.assert_called_once_with(self.order)

    def test_auto_fill_cannot_restart_shipping(self):
        self.prepare_payment()
        self.dispatch("manual-paid")
        self.queue.reset_mock()
        with self.db:
            transition(self.db, self.source, Phase.VERIFIED)
            self.db.execute("UPDATE purchase_runs SET stage='cart_filling' WHERE source=?", (self.source,))
        before = self.pending()
        with self.assertRaises((ValueError, RuntimeError)):
            self.dispatch("auto-fill")
        self.assertEqual(self.pending(), before)
        self.assertEqual(self.payment_events(), ["人工付款声明"])
        self.queue.assert_not_called()

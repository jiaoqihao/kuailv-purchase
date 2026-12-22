"""隔离的一键回填流程。手机数据来自测试凭据，商龙及模型只使用模拟接口。"""

from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from purchase import snapshots
from purchase.agent.checkpoint import bind_task, order_source, task, transition
from purchase.agent.reconciliation import edit, latest
from purchase.agent.recordbook import begin_reread, load_receipts, request_auto_fill
from purchase.agent.schemas import Phase, encode
from purchase.agent.settlement import run_paid
from purchase.agent.trace import Trace
from purchase.device import Review
from purchase.history import stamp
from tests.receipt_fixtures import receipt


class AutoflowSafetyTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("purchase.agent.receipts.address_for", return_value="示例地址"))
        self.reader = self.enterContext(patch("purchase.agent.recordbook.ReceiptReader.read"))
        self.model = self.enterContext(patch("purchase.agent.autoflow._model")).return_value
        self.carts = snapshots.ManualCarts(root)
        self.db = sqlite3.connect(self.carts.path)
        self.addCleanup(self.db.close)
        self.order = "OFFLINE-001"
        self.source = order_source(self.order)
        self.trace = Trace(root, self.db, self.source)
        line = dict(item_code="01", order_id=self.order, name="豆皮", qty="2", unit="袋",
                    order_date=stamp(), category="员工餐")
        store = dict(app="演练东店", key="test", org="演练", warehouse="主仓", lines=[line])
        signature = snapshots.signature(store, [line])
        pack = dict(code="01", spec="250g/袋", count=2, name="豆皮", supplier="", price="6.25", amount="12.5")
        doc = dict(order=self.order, day=line["order_date"][:10], basis="cart", paid=False, total="12.5")
        bind_task(self.db, self.source, store, self.order, [line], "agent", signature)
        with self.db:
            transition(self.db, self.source, Phase.PAYMENT)
            snapshots.publish(self.db, self.source, store, self.order,
                              encode(dict(signature=signature, doc=doc, packs=[pack], original=[line])))
        self.assertTrue(self.carts.confirm(self.order, self.ticket(), one_click=True))
        self.host = SimpleNamespace(
            root=root, db=self.db, mode="direct", on_engine=Mock(), session=Mock(),
            device=Mock(return_value=SimpleNamespace(identity="offline")),
            export_day=Mock(return_value=dict(stores=[store])),
        )

    def ticket(self):
        cart, = self.carts.pending()
        return cart["ticket"]

    def deal(self, ref="KL99000001", name="豆皮", store="演练东店", spec="250g/袋"):
        item = dict(name=name, spec=spec, count=2, net="12.50", listed="6.25")
        return receipt([item], self.trace, ref=ref, at=task(self.db, self.source)["declared"], store=store)

    def execute(self):
        return run_paid(self.host, self.order, lambda *_: None)[0]

    def assert_paused_before_shipping(self):
        try:
            self.assertIn(self.execute(), ("awaiting_confirmation", "review"))
        except Review:
            pass  # 扫描线程会将需要复核的异常显示给采购员。
        self.host.export_day.assert_not_called()
        self.assertFalse(self.host.session.mock_calls)
        self.assertFalse(snapshots.confirmed(self.db, self.source))
        self.assertEqual(self.db.execute(
            "SELECT stage FROM purchase_runs WHERE source=?", (self.source,)
        ).fetchone(), ("cart_ready",))

    def test_single_receipt_ships_once_even_when_worker_runs_twice(self):
        self.reader.return_value = ([self.deal()], [])
        self.assertEqual(self.execute(), "done")
        self.assertEqual(self.execute(), "done")
        self.reader.assert_called_once()
        self.host.session.ship.assert_called_once()
        doc, = self.host.session.ship.call_args.args
        self.assertEqual((doc["references"], doc["total"]), (["KL99000001"], "12.5"))
        self.assertTrue(snapshots.confirmed(self.db, self.source))

    def test_two_independent_matching_orders_are_not_merged_or_guessed(self):
        self.reader.return_value = ([self.deal(), self.deal("KL99000002")], [])
        self.assert_paused_before_shipping()
        self.assertFalse(load_receipts(self.db, self.source, selected_only=True))
        self.assertEqual(task(self.db, self.source)["phase"], Phase.SELECT)
        # 采购员指定成交单后仍须重新授权，不能把另一张同店交易也带上。
        edit(self.db, self.order, self.ticket(), refs=["KL99000002"])
        self.assert_paused_before_shipping()
        request_auto_fill(self.db, self.order, self.ticket())
        self.assertEqual(self.execute(), "done")
        self.host.session.ship.assert_called_once()
        doc, = self.host.session.ship.call_args.args
        self.assertEqual((doc["references"], doc["total"]), (["KL99000002"], "12.5"))

    def test_all_actual_items_excluded_cannot_auto_ship_an_empty_order(self):
        self.reader.return_value = ([self.deal(name="猪肉")], [])
        result = dict(matches=[dict(key="KL99000001/1", code=None)], unpurchased=["01"])
        self.model.ask.side_effect = lambda role, fields, **opts: opts["validate"](result)
        self.assert_paused_before_shipping()

    def test_pack_and_bag_equivalence_needs_explicit_operator_review(self):
        self.reader.return_value = ([self.deal(spec="250g/包")], [])
        result = dict(matches=[dict(key="KL99000001/1", code="01")], unpurchased=[])
        self.model.ask.side_effect = lambda role, fields, **opts: opts["validate"](result)
        self.assert_paused_before_shipping()
        current = latest(self.db, self.source)
        self.assertIsNone(current["confirmed"])
        self.assertTrue(any("确认包装对应" in msg for msg in current["data"]["problems"]))
        edits = current["data"]["edits"]
        allocation, = edits["KL99000001/1"]["allocations"]
        self.assertFalse(allocation["equivalent"])
        # 在隔离账本模拟人工核实每包确为一袋，修改后须重新授权。
        allocation["equivalent"] = True
        edit(self.db, self.order, self.ticket(), edits=edits, version=current["version"])
        self.assert_paused_before_shipping()
        request_auto_fill(self.db, self.order, self.ticket())
        self.assertEqual(self.execute(), "done")
        self.host.session.ship.assert_called_once()
        doc, = self.host.session.ship.call_args.args
        self.assertEqual((doc["lines"][0]["qty"], doc["lines"][0]["unit"]), ("2", "袋"))

    def test_no_eligible_receipt_keeps_selection_available(self):
        self.reader.return_value = ([self.deal(store="演练西店")], [])
        self.assert_paused_before_shipping()
        self.assertEqual(task(self.db, self.source)["phase"], Phase.SELECT)
        self.assertFalse(load_receipts(self.db, self.source, selected_only=True))

    def test_reread_does_not_reuse_one_click_permission(self):
        self.reader.return_value = ([], [])
        self.assertEqual(self.execute(), "review")
        self.assertEqual(task(self.db, self.source)["phase"], Phase.PAUSE)
        begin_reread(self.db, self.order, self.ticket())
        self.reader.return_value = ([self.deal()], [])
        self.assert_paused_before_shipping()
        self.assertEqual(task(self.db, self.source)["phase"], Phase.SELECT)
        self.assertEqual(len(load_receipts(self.db, self.source)), 1)
        request_auto_fill(self.db, self.order, self.ticket())
        self.assertEqual(self.execute(), "done")
        self.host.session.ship.assert_called_once()

    def test_lost_shipping_response_is_queried_without_second_submission(self):
        self.reader.return_value = ([self.deal()], [])
        self.host.session.ship.side_effect = TimeoutError("模拟丢失提交响应")
        with self.assertRaises(TimeoutError):
            self.execute()
        self.assertEqual(task(self.db, self.source)["phase"], Phase.UNKNOWN)
        self.host.session.status.return_value = "shipped"
        self.assertEqual(self.execute(), "done")
        self.host.session.ship.assert_called_once()
        self.host.session.status.assert_called_once()
        self.reader.assert_called_once()

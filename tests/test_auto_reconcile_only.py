"""临时账本上的「仅自动对账」。只使用合成成交凭据，禁止访问手机、模型接口或商龙。"""

from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from purchase import snapshots
from purchase.agent.checkpoint import bind_task, order_source, task, transition
from purchase.agent.model import Config
from purchase.agent.receipt_matching import pending
from purchase.agent.reconciliation import approve, edit, latest
from purchase.agent.recordbook import archive, request_auto_fill
from purchase.agent.schemas import Phase, encode
from purchase.agent.settlement import run_paid
from purchase.agent.trace import Trace
from purchase.device import Review
from purchase.history import stamp
from tests.receipt_fixtures import receipt


class AutoReconcileOnlyTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("purchase.agent.receipts.address_for", return_value="示例地址"))
        self.model = self.enterContext(patch("purchase.agent.model.Model"))
        self.ask = self.model.return_value.ask
        self.ask.side_effect = self.answer
        self.carts = snapshots.ManualCarts(root)
        self.db = sqlite3.connect(self.carts.path)
        self.addCleanup(self.db.close)
        self.order = "PREVIEW-001"
        self.source = order_source(self.order)
        self.host = SimpleNamespace(
            root=root, db=self.db, mode="direct", on_engine=Mock(), model_config=Config(),
            advisor_key="", session=Mock(), device=Mock(side_effect=AssertionError("不能重读手机")),
            export_day=Mock(side_effect=AssertionError("不能访问商龙")),
        )

        at = stamp()
        lines = [dict(item_code=code, name=name, qty="2", unit="斤", spec="鲜品",
                      order_date=at, order_id=self.order, category="员工餐")
                 for code, name in (("01", "沙地红薯"), ("02", "油麦菜"), ("03", "生姜"))]
        store = dict(app="演练东店", key="test", org="演练", warehouse="主仓", lines=lines)
        signature = snapshots.signature(store, lines)
        bind_task(self.db, self.source, store, self.order, lines, "agent", signature)
        doc = dict(order=self.order, day=at[:10], basis="cart", total="17", paid=False)
        with self.db:
            transition(self.db, self.source, Phase.PAYMENT)
            snapshots.publish(self.db, self.source, store, self.order,
                              encode(dict(signature=signature, doc=doc, packs=[])))
        self.carts.confirm(self.order, self.ticket())
        items = [dict(name=name, spec="2斤", count=1, net=net)
                 for name, net in (("小蜜薯(红薯)", "8"), ("莜麦菜", "6"), ("仔姜", "3"), ("香蕉", "5"))]
        deal = receipt(items, Trace(root, self.db, self.source), ref="TEST0001",
                       at=task(self.db, self.source)["declared"])
        archive(self.db, self.source, [deal])
        edit(self.db, self.order, self.ticket(), refs=["TEST0001"])
        current = latest(self.db, self.source)
        edits = current["data"]["edits"]
        edits["TEST0001/3"]["allocations"] = [dict(code="03", count="1", amount="3", equivalent=False)]
        edits["TEST0001/4"]["exclude"] = True
        edit(self.db, self.order, self.ticket(), edits=edits, version=current["version"])
        self.before = latest(self.db, self.source)

    def ticket(self):
        return self.carts.pending()[0]["ticket"]

    def answer(self, role, fields, **options):
        self.assertEqual(role, "receiptmatch")
        row, = fields["成交明细"]
        self.assertEqual((row["key"], row["name"]), ("R1", "莜麦菜"))
        return options["validate"]({"matches": [dict(key=row["key"], code="02")]})

    def preview(self):
        request_auto_fill(self.db, self.order, self.ticket(), preview=True)
        return self.execute()

    def execute(self):
        return run_paid(self.host, self.order, lambda *_: None)[0]

    def assert_no_shipping(self):
        self.host.device.assert_not_called()
        self.host.export_day.assert_not_called()
        self.assertFalse(self.host.session.mock_calls)
        self.assertFalse(snapshots.confirmed(self.db, self.source))
        row = self.db.execute("SELECT stage FROM purchase_runs WHERE source=?", (self.source,)).fetchone()
        self.assertEqual(row, ("cart_ready",))

    def assert_preview(self):
        self.assert_no_shipping()
        self.assertEqual(task(self.db, self.source)["phase"], Phase.DIFFERENCES)
        current = latest(self.db, self.source)
        self.assertIsNone(current["confirmed"])
        data = current["data"]
        self.assertEqual(data["problems"], [])
        self.assertEqual((data["total"], data["excluded"]), ("17", "5"))
        for key in ("TEST0001/3", "TEST0001/4"):
            self.assertEqual(data["edits"][key], self.before["data"]["edits"][key])
        return current

    def test_model_only_receives_pending_rows_and_preview_never_confirms(self):
        self.host.advisor_key = "offline-placeholder"
        self.assertEqual(self.preview(), "awaiting_confirmation")
        current = self.assert_preview()
        self.assertEqual(self.execute(), "awaiting_confirmation")
        self.assertEqual(self.assert_preview(), current)
        self.ask.assert_called_once()

    def test_missing_key_preserves_local_progress_and_requires_explicit_retry(self):
        with self.assertRaisesRegex(Review, "API Key"):
            self.preview()
        self.model.assert_not_called()
        partial = latest(self.db, self.source)
        self.assertGreater(partial["version"], self.before["version"])
        self.assertIsNone(partial["confirmed"])
        self.assertEqual([r["key"] for r in pending(partial["data"])], ["TEST0001/2"])
        self.assertEqual(partial["data"]["edits"]["TEST0001/1"]["allocations"][0]["code"], "01")
        self.assert_no_shipping()
        self.host.advisor_key = "offline-placeholder"
        self.assertEqual(self.execute(), "awaiting_confirmation")
        self.model.assert_not_called()
        self.assertEqual(self.preview(), "awaiting_confirmation")
        self.assert_preview()
        self.ask.assert_called_once()

    def test_preview_replaces_prior_pending_submission_authorization(self):
        self.host.advisor_key = "offline-placeholder"
        request_auto_fill(self.db, self.order, self.ticket())
        self.assertEqual(self.preview(), "awaiting_confirmation")
        self.assert_preview()
        self.assertEqual(self.execute(), "awaiting_confirmation")
        self.assert_preview()
        self.ask.assert_called_once()

    def test_complete_local_preview_needs_no_key(self):
        edits = self.before["data"]["edits"]
        edits["TEST0001/2"]["allocations"] = [dict(code="02", count="1", amount="6")]
        edit(self.db, self.order, self.ticket(), edits=edits, version=self.before["version"])
        self.assertEqual(self.preview(), "awaiting_confirmation")
        self.assert_preview()
        self.model.assert_not_called()

    def test_expired_ticket_and_confirmed_version_cannot_be_reprocessed(self):
        self.host.advisor_key = "offline-placeholder"
        old = self.ticket()
        self.preview()
        current = self.assert_preview()
        with self.assertRaises(Review):
            request_auto_fill(self.db, self.order, old, preview=True)
        approve(self.db, self.order, self.ticket(), current["version"], current["digest"])
        with self.assertRaises(Review):
            request_auto_fill(self.db, self.order, self.ticket(), preview=True)
        self.assertEqual(task(self.db, self.source)["phase"], Phase.VERIFIED)
        self.assertEqual(self.execute(), "awaiting_confirmation")
        self.assert_no_shipping()

    def test_model_cannot_overwrite_a_concurrent_manual_edit(self):
        def delayed_answer(role, fields, **options):
            current = latest(self.db, self.source)
            edits = current["data"]["edits"]
            edits["TEST0001/2"]["exclude"] = True
            edit(self.db, self.order, self.ticket(), edits=edits, version=current["version"])
            return self.answer(role, fields, **options)

        self.host.advisor_key = "offline-placeholder"
        self.ask.side_effect = delayed_answer
        with self.assertRaises(Review):
            self.preview()
        current = latest(self.db, self.source)
        self.assertIsNone(current["confirmed"])
        self.assertEqual(current["data"]["edits"]["TEST0001/2"], dict(exclude=True, allocations=[]))
        self.assert_no_shipping()

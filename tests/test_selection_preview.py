"""重读后在工作台手动选单，只试算，不访问手机、真实模型或商龙。"""
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import workbench
from purchase import snapshots
from purchase.agent.checkpoint import bind_task, order_source, task
from purchase.agent.model import Config
from purchase.agent.receipt_matching import pending
from purchase.agent.reconciliation import latest, edit
from purchase.agent.recordbook import archive, begin_reread
from purchase.agent.schemas import Phase, encode
from purchase.agent.settlement import run_paid
from purchase.agent.trace import Trace
from purchase.device import Review
from purchase.history import stamp
from tests.receipt_fixtures import receipt


class SelectionPreviewTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(workbench, "DATA", root))
        self.enterContext(patch("purchase.agent.receipts.address_for", return_value="示例地址"))
        self.enterContext(patch("purchase.advisor.environment_key", return_value=""))
        self.enterContext(patch.object(workbench.Config, "local", return_value=Config()))
        self.scanner = self.enterContext(patch.object(workbench, "Scanner")).return_value
        self.scanner.status.return_value = {"running": True}
        self.home = workbench.Home("interactive", None, None)
        self.home.api_key = ""
        db = self.db = sqlite3.connect(self.home.carts.path)
        self.addCleanup(db.close)
        self.order = "RESELECT-01"
        self.source = order_source(self.order)
        self.host = SimpleNamespace(db=db, mode="direct", on_engine=Mock(), session=Mock(),
                                    export_day=Mock(side_effect=AssertionError("禁止访问商龙")),
                                    device=Mock(side_effect=AssertionError("禁止重读手机")))
        self.model = self.enterContext(patch("purchase.agent.autoflow._model"))
        store = dict(app="演练东店", key="offline", org="演练", warehouse="测试仓")
        lines = [dict(item_code=code, order_id=self.order, order_date=stamp(), name=name,
                      unit=unit, qty=qty, category="员工餐")
                 for code, name, unit, qty in [
                     ("01", "员工餐-嫩豆腐", "斤", "2"), ("02", "绢豆腐（盒）", "盒", "5"),
                     ("03", "（补货）甲牌白醋500ml", "瓶", "12"), ("04", "水芹", "斤", "5"),
                     ("05", "客用餐-娃娃菜", "斤", "3"), ("06", "方腿", "斤", "3")]]
        bind_task(db, self.source, store, self.order, lines, "agent", snapshots.signature(store, lines))
        snapshots.publish_demand(db, self.source, store, self.order, lines)
        self.home.carts.confirm(self.order, self.ticket(), one_click=True)
        archive(db, self.source, [], ["读取失败"])
        begin_reread(db, self.order, self.ticket())
        self.add_write("02", "内酯豆腐350g")
        self.add_write("01", "内酯豆腐350g", status="unknown")
        self.add_write("04", "小香芹", difference="品种替代")
        self.add_write("06", "替代肉制品", store="演练西店")
        items = [dict(name=name, spec=spec, count=count, net=net) for name, spec, count, net in [
            ("内酯豆腐350g", "350g/盒", 5, "6"), ("水豆腐(嫩豆腐)", "2斤/袋", 1, "3"),
            ("[甲牌]白醋500ml", "6000ml/箱(12瓶)", 1, "24"), ("本地水芹 普通", "5斤/袋", 1, "11"),
            ("小娃娃菜-黄色(自加工) 优质", "1斤/袋", 2, "4"), ("小娃娃菜3棵袋装 普通", "1斤/袋", 1, "2"),
            ("替代肉制品", "1.8kg/根", 1, "18")]]
        self.trace = Trace(root, db, self.source)
        self.items = items
        self.proof = receipt(items, self.trace, at=task(db, self.source)["declared"])
        archive(db, self.source, [self.proof])

    def add_write(self, code, title, *, status="confirmed", difference="同品异名", store="演练东店"):
        with self.db:
            entry = dict(order=self.order, store=store, card=dict(title=title),
                         choice=dict(difference=difference))
            self.db.execute("INSERT INTO agent_writes VALUES(?,?,?,?,?,?,?,?,?)",
                            (code+title+status, self.source, code, "sku", 0, 1, status, stamp(), encode(entry)))

    def ticket(self):
        return self.home.carts.pending()[0]["ticket"]

    def select(self, ticket=None):
        state = self.home.dispatch("choose-receipts", dict(order=self.order, ticket=ticket or self.ticket(),
                                                           references=[self.proof["reference"]]))
        return state["manualCarts"][0]

    def verify_preview(self):
        self.assertIsNone(latest(self.db, self.source)["confirmed"])
        self.assertEqual(task(self.db, self.source)["phase"], Phase.DIFFERENCES)
        self.assertEqual(self.db.execute("SELECT stage FROM purchase_runs").fetchone(), ("cart_ready",))
        self.assertFalse(self.host.session.mock_calls)
        self.host.export_day.assert_not_called()
        self.host.device.assert_not_called()

    def test_no_key_still_prefills_first_version_without_queue(self):
        old = self.ticket()
        current = self.select()["reconciliation"]
        self.assertEqual(current["version"], 1)
        data = current["data"]
        self.assertEqual([r["item"]["name"] for r in pending(data)], ["替代肉制品"])
        self.assertEqual([line["qty"] for line in data["lines"]], ["2", "5", "12", "5", "3", "0"])
        self.assertEqual(data["total"], "50")
        with self.assertRaises(Review):
            self.select(old)
        self.scanner.queue_writeback.assert_not_called()
        self.model.assert_not_called()
        self.verify_preview()

    def test_model_only_sees_unmatched_rows_and_cannot_reuse_one_click(self):
        self.home.api_key = "mock"
        self.assertTrue(self.select()["matching"])
        self.scanner.queue_writeback.assert_called_once_with(self.order)
        def answer(role, fields, **kwargs):
            self.assertEqual([r["name"] for r in fields["成交明细"]], ["替代肉制品"])
            return kwargs["validate"]({"matches": [{"key": "R1", "code": "06"}]})
        self.model.return_value.ask.side_effect = answer
        for _ in range(2):
            self.assertEqual(run_paid(self.host, self.order, lambda *_: None)[0], "awaiting_confirmation")
        self.model.return_value.ask.assert_called_once()
        data = latest(self.db, self.source)["data"]
        self.assertEqual((data["total"], data["problems"]), ("68", []))
        self.assertEqual(data["lines"][-1]["qty"], "3.6")
        self.verify_preview()

    def test_failed_model_keeps_local_results_and_allows_edit(self):
        self.home.api_key = "mock"
        before = self.select()["reconciliation"]
        self.model.side_effect = Review("模型不可用")
        with self.assertRaisesRegex(Review, "模型不可用"):
            run_paid(self.host, self.order, lambda *_: None)
        self.assertEqual(latest(self.db, self.source), before)
        self.assertFalse(self.home.carts.pending()[0]["matching"])
        self.verify_preview()

    def reread(self):
        begin_reread(self.db, self.order, self.ticket())
        new = receipt(self.items, self.trace, at=task(self.db, self.source)["declared"])
        self.assertNotEqual(new["screenshots"], self.proof["screenshots"])
        archive(self.db, self.source, [new])

    def test_reselect_keeps_exclusions_and_split_for_identical_receipt(self):
        current = self.select()["reconciliation"]
        changes = current["data"]["edits"]
        changes[self.proof["reference"]+"/7"]["exclude"] = True
        changes[self.proof["reference"]+"/5"]["allocations"] = [
            dict(code="05", amount="2", count="1"), dict(code="04", amount="2", count="1")]
        edit(self.db, self.order, self.ticket(), edits=changes, version=current["version"])
        saved = latest(self.db, self.source)["data"]["edits"]
        self.home.api_key = "mock"
        self.assertEqual(self.select()["reconciliation"]["data"]["edits"], saved)
        self.reread()
        self.assertEqual(self.select()["reconciliation"]["data"]["edits"], saved)
        self.scanner.queue_writeback.assert_not_called()
        self.verify_preview()

    def test_changed_receipt_must_not_inherit_an_old_exclusion(self):
        current = self.select()["reconciliation"]
        changes = current["data"]["edits"]
        changes[self.proof["reference"]+"/7"]["exclude"] = True
        edit(self.db, self.order, self.ticket(), edits=changes, version=current["version"])
        self.items[-1]["name"] = "全新商品"
        self.reread()
        row, = pending(self.select()["reconciliation"]["data"])
        self.assertEqual(row["item"]["name"], "全新商品")
        self.verify_preview()

    def test_two_confirmed_codes_for_one_title_remain_unassigned(self):
        self.add_write("01", "内酯豆腐350g")
        data = self.select()["reconciliation"]["data"]
        self.assertEqual([r["item"]["name"] for r in pending(data)], ["内酯豆腐350g", "替代肉制品"])
        self.verify_preview()

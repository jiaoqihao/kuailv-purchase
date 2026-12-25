"""离线验证末次整车核验失败及采购员明确接管。"""
import sqlite3
from unittest import TestCase
from unittest.mock import Mock, patch

from purchase import cancellation, snapshots
from purchase.agent import checkpoint
from purchase.agent.audit import publish_cart_review
from purchase.agent.cart import cart_rows, read_cart
from purchase.agent.pipeline import AgentPipeline
from purchase.agent.receipts import match
from purchase.agent.recordbook import declare
from purchase.agent.schemas import Phase
from purchase.android import Node, PACKAGE, Screen
from purchase.device import Frame, Review
from purchase.history import stamp
from tests import test_agent_cart


class CartContinuityTests(TestCase):
    def setUp(self):
        p = self.p = test_agent_cart.TransactionTests()
        self.addCleanup(p.doCleanups)
        p.setUp()
        p.add()
        p.h.observe()
        p.add()
        self.view = p.order.read()
        p.host.phone = p.phone
        self.model = self.enterContext(patch("purchase.agent.pipeline.Model"))
        self.agent = AgentPipeline(p.host, p.source, Mock())
        self.carts = snapshots.ManualCarts(p.root)

    def run_order(self, *reads):
        p = self.p
        with patch("purchase.agent.cart._read_cart", side_effect=reads) as read:
            result = self.agent.purchase({"batch": "batch"}, p.store, [p.row])
        self.assertEqual(read.call_count, len(reads))
        return result

    def test_selection_reads_live_cart_before_payment_without_model_review(self):
        p = self.p
        before = dict(p.phone.counts)
        data = self.run_order(self.view, self.view)
        self.assertNotIn("cartUnverified", data["differences"])
        self.assertEqual(data["packs"][0]["count"], 2)
        self.assertEqual(data["doc"]["total"], "6.5")
        self.assertFalse(data["doc"]["paid"])
        row = data["reviews"]["01"]
        self.assertEqual(row["selected"]["candidate_id"], p.key)
        self.assertTrue(row["verified"])
        self.assertFalse(row["manual"])
        self.assertEqual(len(data["differences"]["existing"]), 1)
        self.model.return_value.ask.assert_not_called()
        self.assertEqual(dict(p.phone.counts), before)
        self.assertEqual(p.db.execute("SELECT status FROM agent_writes").fetchall(),
                         [("confirmed",), ("confirmed",)])
        pending, = self.carts.pending()
        self.assertEqual(pending["phase"], Phase.PAYMENT)
        self.assertFalse(pending["takeover"])
        with self.assertRaisesRegex(Review, "禁止重新加购"):
            p.fresh_order().open()
        ticket = pending["ticket"]
        t = checkpoint.task(p.db, p.source)
        self.assertFalse(t["takeover"])
        self.assertIsNone(t["declared"])
        self.assertFalse(p.db.execute("SELECT 1 FROM agent_events WHERE event IN "
                                      "('一键回填申请','商龙提交意图')").fetchone())
        self.assertTrue(declare(p.db, "A1", ticket))
        t = checkpoint.task(p.db, p.source)
        receipt = dict(address="演练地址", store=t["store"], placed=t["declared"], paid_at=t["declared"],
                       state="paid", goods="6.5", items=[dict(name=data["packs"][0]["name"], count=2)], issues=[])
        checked = match(t, data, receipt, address="演练地址")
        self.assertTrue(checked["eligible"])
        self.assertTrue(checked["same_total"] and checked["exact"])

    def test_initial_read_cannot_publish_incomplete_cart(self):
        error = Review("购物车商品包装与数量无法唯一关联")
        with self.assertRaisesRegex(Review, "包装与数量"):
            self.run_order(error, error)
        self.assertEqual(self.carts.pending(), [])
        self.assertTrue(snapshots.building_order(self.p.db, self.p.store["app"]))

    def test_conflicting_store_during_retry_stops_without_publishing(self):
        with self.assertRaisesRegex(Review, "门店"):
            self.run_order(Review("购物车底部缺少结束标记"), Review("购物车门店或页面变化"))
        self.assertEqual(self.carts.pending(), [])

    def test_uncertain_click_keeps_resume_until_explicit_manual_request(self):
        p = self.p
        with p.db:
            checkpoint.transition(p.db, p.source, Phase.AUDIT)
            p.db.execute("""INSERT INTO agent_writes SELECT 'uncertain',source,code,sku,2,3,'unknown',at,data
                          FROM agent_writes LIMIT 1""")
        with self.assertRaisesRegex(Review, "点击"):
            publish_cart_review(p.db, p.source, p.store, [p.row], "包装不明")
        self.assertTrue(snapshots.building_order(p.db, p.store["app"]))
        self.assertEqual(self.carts.pending(), [])
        data = publish_cart_review(p.db, p.source, p.store, [p.row], "人工转入", manual=True)
        self.assertIn("上次点击", data["reviews"]["01"]["reason"])
        self.assertEqual(self.carts.pending()[0]["phase"], Phase.PAYMENT)
        self.assertEqual(p.db.execute("SELECT status FROM agent_writes WHERE id='uncertain'").fetchone(),
                         ("unknown",))
        with self.assertRaises(Review):
            publish_cart_review(p.db, p.source, p.store, [p.row], "重复请求", manual=True)

    def test_cancel_and_changed_order_do_not_publish(self):
        p = self.p
        control = cancellation.Control()
        control.stop(control.token)
        with control.scope(), self.assertRaises(cancellation.Interrupted):
            publish_cart_review(p.db, p.source, p.store, [p.row], "人工转入", manual=True)
        with self.assertRaises(Review):
            publish_cart_review(p.db, p.source, p.store, [dict(p.row, qty="9")], "人工转入", manual=True)
        self.assertEqual(self.carts.pending(), [])


class CartReadTests(TestCase):
    def test_unchanged_cart_page_needs_an_independent_matching_total(self):
        for total, expected in (("共3件商品", 3), ("共4件商品", None), ("", None)):
            with self.subTest(total=total):
                labels = ["管理", "明天上午达", "西红柿", "5斤", "¥9.2", "3", "去结算"]
                if total:
                    labels += [total]
                nodes = tuple(Node(label, (10, y, 90, y+20), "EditText" if label == "3" else "TextView")
                              for label, y in zip(labels, (110, 215, 385, 440, 490, 505, 2240, 2300)))
                frame = Frame(Screen(PACKAGE, tuple(labels), len(nodes), nodes), 1080, 2340)
                shop = Mock(store="门店")
                shop._read.return_value = shop._cart_page.return_value = shop._ensure_store.return_value = frame
                shop._state.return_value = "match"
                if expected is not None:
                    self.assertEqual(read_cart(shop).rows[0].count, expected)
                else:
                    with self.assertRaisesRegex(Review, "底部缺少结束标记"):
                        read_cart(shop)

    def test_ambiguous_packaging_reports_position_and_candidates(self):
        labels = ["甜菜", "2斤", "香菜", "1斤", "4"]
        nodes = [Node(v, (0, 0, 1, 1), "EditText" if v == "4" else "TextView") for v in labels]
        with self.assertRaisesRegex(Review, "第 1 个数量框.*甜菜 2斤.*香菜 1斤"):
            cart_rows(nodes)

    def test_one_transient_retry_reuses_the_same_store(self):
        shop = Mock()
        view = object()
        with patch("purchase.agent.cart._read_cart", side_effect=[
                Review("购物车商品包装与数量无法唯一关联"), view]) as read:
            self.assertIs(read_cart(shop, switch=True), view)
        self.assertEqual([c.kwargs for c in read.call_args_list], [{"switch": True}, {"switch": False}])
        shop.device.settle.assert_called_once_with()

    def test_explicit_program_recovery_records_history_and_waits_for_payment(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        snapshots.initialize(db)
        checkpoint.initialize(db)
        source = checkpoint.order_source("A1")
        store = dict(key="东", app="演练东店")
        line = dict(item_code="01", name="青菜", unit="斤", qty="2", order_id="A1", order_date=stamp())
        checkpoint.bind_task(db, source, store, "A1", [line], "program", snapshots.signature(store, [line]))
        with db:
            checkpoint.event(db, source, "程序选品",
                             dict(selection=dict(title="小青菜", packs=[dict(spec="1斤", count=2)])), "01")
        data = publish_cart_review(db, source, store, [line], "车未读完", manual=True)
        self.assertIn("小青菜", data["reviews"]["01"]["evidence"])
        self.assertEqual(checkpoint.task(db, source)["phase"], Phase.PAYMENT)
        self.assertIsNone(data["doc"]["total"])

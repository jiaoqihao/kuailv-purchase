from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from types import SimpleNamespace

from PIL import Image

from purchase.agent.catalog import Catalog
from purchase.agent.cart import ItemCart, OrderCart
from purchase.agent.checkpoint import bind_task, order_source
from purchase.agent.harness import Harness
from purchase.agent.navigation import Navigator
from purchase.agent.observation import Observer
from purchase.agent.recovery import Budget, WriteUncertain
from purchase.agent.model import Config
from purchase.agent.trace import Trace
from purchase.agent.stock import actual_for, combined, remaining, stock_limit
from purchase.device import Review
from purchase.packing import Product
from purchase.pipeline import Pipeline, today
from purchase.plan import bind, fingerprint
from purchase.simulation import VirtualDevice
from purchase.snapshots import signature
from purchase.mobile import MobileShop
from purchase.cart_screen import CartRow, CartView
from purchase.agent.pipeline import read_final_cart


class CartPhone(VirtualDevice):
    def image(self):
        return Image.new("RGB", (1080, 2340), "white")


class FinalCartReadTests(TestCase):
    def test_cart_group_price_is_not_confused_with_per_bottle_price(self):
        from purchase.agent.cart import cart_rows
        from purchase.android import Node
        labels = ["[海天]特级金标生抽500ml", "2瓶", "|", "¥9.05/瓶", "¥", "18.1", "/组", "6"]
        nodes = [Node(v, (0, 0, 1, 1), "EditText" if v == "6" else "TextView") for v in labels]
        row, = cart_rows(nodes)
        self.assertEqual((row.price, row.count), (Decimal("18.1"), 6))

    def test_missing_group_price_is_not_replaced_by_per_bottle_price(self):
        from purchase.agent.cart import cart_rows
        from purchase.android import Node
        labels = ["生抽", "2瓶", "|", "¥9.05/瓶", "6"]
        nodes = [Node(v, (0, 0, 1, 1), "EditText" if v == "6" else "TextView") for v in labels]
        row, = cart_rows(nodes)
        self.assertIsNone(row.price)
    def test_missing_price_is_retried_without_reusing_old_price(self):
        row = CartRow("生抽", "甲", "12瓶", 1, Decimal("75.84"))
        missing = CartView("东店", (CartRow("生抽", "甲", "12瓶", 1, None),))
        cart = Mock()
        cart.current = CartView("东店", (row,))
        cart.read.side_effect = [missing, missing]
        self.assertIsNone(read_final_cart(cart).rows[0].price)
        self.assertEqual(cart.read.call_count, 2)

    def test_retry_rejects_changed_quantity(self):
        row = CartRow("生抽", "甲", "12瓶", 1, Decimal("75.84"))
        missing = CartView("东店", (CartRow("生抽", "甲", "12瓶", 1, None),))
        changed = CartView("东店", (CartRow("生抽", "甲", "12瓶", 2, Decimal("75.84")),))
        cart = Mock()
        cart.current = CartView("东店", (row,))
        cart.read.side_effect = [missing, changed]
        with self.assertRaisesRegex(Review, "数量发生变化"):
            read_final_cart(cart)


class CardModel:
    def __init__(self, phone):
        self.phone = phone

    def ask(self, role, data, **kw):
        nodes = data["nodes"]
        product = self.phone.catalog[self.phone.query][0]
        return kw["validate"]({"page": "results", "cards": [
            {"title": product.name, "package": product.spec, "sale_price": str(product.price),
             "supplier": product.supplier, "monthly_sales": "月售2000+", "quality": "普通",
             "stock": "available", "evidence": [x[0] for x in nodes],
             "box": [50, 350, 1080, 1400], "quantity": self.phone.counts[product.sku]}]})


class TransactionTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.host = Pipeline(self.root, self.root, None, mode="direct")
        self.addCleanup(self.host.close)
        self.db = self.host.db
        self.phone = CartPhone()
        self.phone.current = self.phone.stores[0]
        self.product = Product("示例甜菜", "供应甲", "2斤", Decimal(2), "斤", Decimal("3.25"), quality="普通")
        self.extra = Product("原有商品", "乙", "1斤", Decimal(1), "斤", Decimal("1.12"))
        self.phone.catalog = {"甜菜": [self.product], "原有商品": [self.extra]}
        self.phone.counts[self.extra.sku] = 1
        self.row = dict(name="甜菜", item_code="01", qty="4", unit="斤", order_id="A1",
                        order_date=today(), row=2, duplicate=False, category="员工餐")
        self.source = order_source("A1")
        self.store = dict(key=fingerprint("store"), warehouse="主仓", app=self.phone.current,
                          org="测试机构", lines=[self.row])
        bind(self.db, self.store["key"], self.store["app"])
        self.task = bind_task(self.db, self.source, self.store, "A1", [self.row], "agent",
                              signature(self.store, [self.row]))
        self.shop = MobileShop(self.phone, self.phone.current)
        self.order = self.fresh_order()
        self.order.open()
        self.catalog = Catalog(self.db, self.source, self.row)
        self.cart = ItemCart(self.order, self.catalog, lambda *_: None)
        self.phone.state, self.phone.query = "results", "甜菜"
        self.h = Harness(Observer(self.phone, self.store["app"], CardModel(self.phone),
                            Trace(self.root, self.db, self.source)), Navigator(self.shop),
                            Budget(Config()), self.row, [], catalog=self.catalog, cart=self.cart)
        self.h.nav.last_query = self.phone.query
        self.h.search_verified = True
        self.h.observe()
        self.key, = self.catalog.cards
        self.selection = dict(candidate_id=self.key, count=2, reason="单价已核实", difference="完全符合")

    def fresh_order(self):
        return OrderCart(self.db, self.source, self.shop, self.store, [self.row], "batch")

    def test_unreadable_quantity_before_click_allows_other_candidate(self):
        seen = self.h.seen
        candidate = self.key
        button = SimpleNamespace(kind="plus", candidate=candidate, point=(1, 2))
        self.h.search_verified = True
        self.h.catalog.selected = {"candidate_id": candidate, "count": 1}
        with patch.object(self.h.catalog, "locate", return_value={"plus": (1, 2)}), \
             patch.object(self.h.cart, "add", side_effect=Review("商品页未能核对该规格的已加购份数")):
            with self.assertRaisesRegex(Review, "尚未点击"):
                self.h._plus(seen, button, "operation-not-written", {})
        self.assertIsNone(self.h.catalog.selected)
        self.assertIn(candidate, self.h.catalog.unreadable)
        self.assertFalse(self.db.execute("SELECT 1 FROM agent_writes WHERE id=?", ("operation-not-written",)).fetchone())

    def test_unreadable_quantity_does_not_unlock_existing_purchase(self):
        seen = self.h.seen
        candidate = self.key
        button = SimpleNamespace(kind="plus", candidate=candidate, point=(1, 2))
        self.h.search_verified = True
        self.h.catalog.selected = {"candidate_id": candidate, "count": 1}
        self.h.catalog.locked_id = candidate
        with patch.object(self.h.catalog, "locate", return_value={"plus": (1, 2)}), \
             patch.object(self.h.cart, "add", side_effect=Review("商品页未能核对该规格的已加购份数")):
            with self.assertRaisesRegex(Review, "商品页未能核对"):
                self.h._plus(seen, button, "existing-operation", {})
        self.assertEqual(self.h.catalog.locked_id, candidate)
        self.assertNotIn(candidate, self.h.catalog.unreadable)

    def test_retry_remembers_only_feasible_search_leads_without_price_or_button(self):
        from purchase.agent.orchestrator import recent_options
        self.assertEqual(recent_options(self.catalog), [
            {"search":"甜菜", "title":self.product.name, "package":"2斤",
             "enough":True, "within":True, "note":""}])
        self.catalog.blocked.add(self.key)
        self.assertEqual(recent_options(self.catalog), [])
        self.catalog.blocked.clear()
        self.catalog.cards[self.key]["stock"]="sold_out"
        self.assertEqual(recent_options(self.catalog), [])

    def add(self):
        button, = (b["id"] for b in self.h.seen.view["buttons"] if b.get("candidate_id") == self.key)
        return self.h.call(dict(tool="点击按钮", args={"button": button}, observation_id=self.h.seen.id,
                                selection=self.selection))

    def test_preserves_baseline_and_does_not_repeat(self):
        self.assertEqual(self.add()["verified"], 1)
        self.h.observe()
        self.assertEqual(self.add()["verified"], 2)
        self.h.observe()
        with self.assertRaisesRegex(Review, "计划数量"):
            self.add()
        order = self.fresh_order()
        self.assertEqual(order.open().quantities, {self.product.sku:2, self.extra.sku:1})
        self.assertFalse(order.differences(order.read())["changed"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM agent_writes WHERE status='confirmed'").fetchone()[0], 2)
        self.assertEqual(len([e for e in self.phone.trace if e[0]=="plus"]), 2)
        self.assertNotIn(("clear",), self.phone.trace)

    def test_batch_add_verifies_all_once_and_preserves_original_cart(self):
        self.h.batch_enabled = True
        self.assertEqual(self.add()["verified"], 2)
        self.assertEqual(self.phone.counts[self.extra.sku], 1)
        self.assertEqual(self.db.execute("SELECT before_qty,after_qty,status FROM agent_writes").fetchone(),
                         (0, 2, "confirmed"))
        self.assertEqual(len([e for e in self.phone.trace if e[0] == "plus"]), 2)

    def test_batch_partial_failure_never_replays(self):
        self.h.batch_enabled = True
        tap = self.phone.tap
        def interrupt(point):
            tap(point)
            if self.phone.counts.get(self.product.sku):
                raise Review("连接中断")
        with patch.object(self.phone, "tap", side_effect=interrupt):
            with self.assertRaises(WriteUncertain):
                self.add()
        with self.assertRaises(WriteUncertain):
            self.fresh_order().open()
        self.assertEqual(self.phone.counts[self.product.sku], 1)
        self.assertEqual(self.db.execute("SELECT status FROM agent_writes").fetchone()[0], "unknown")

    def test_batch_stops_if_page_changes_after_first_tap(self):
        self.h.batch_enabled = True
        tap = self.phone.tap
        def change(point):
            tap(point)
            if self.phone.counts.get(self.product.sku):
                self.phone.state = "home"
        with patch.object(self.phone, "tap", side_effect=change):
            with self.assertRaises(WriteUncertain):
                self.add()
        self.assertEqual(self.phone.counts[self.product.sku], 1)
        self.assertEqual(self.db.execute("SELECT status FROM agent_writes").fetchone()[0], "unknown")

    def test_batch_stops_if_stock_limit_drops_after_first_tap(self):
        from purchase.agent.identity import substantiate
        self.h.batch_enabled = True
        seen = []
        def changing(*args, **kwargs):
            card = substantiate(*args, **kwargs)
            seen.append(True)
            if len(seen) > 1:
                card["stock_evidence"] = {"limit": 1}
            return card
        with patch("purchase.agent.cart.substantiate", side_effect=changing):
            with self.assertRaises(WriteUncertain):
                self.add()
        self.assertEqual(self.phone.counts[self.product.sku], 1)
        self.assertEqual(self.db.execute("SELECT status FROM agent_writes").fetchone()[0], "unknown")

    def test_correction_refuses_to_reverse_entire_batch_for_one_removed_unit(self):
        card = self.catalog.cards[self.key]
        self.catalog.selected = {"count": 2}
        with self.db:
            self.db.execute("INSERT INTO agent_writes VALUES(?,?,?,?,?,?,?,?,?)",
                            ("batch", self.source, "01", self.product.sku, 1, 3, "confirmed", "now", "{}"))
        with self.assertRaisesRegex(Review, "误加证据"):
            self.cart._correct(self.order, self.h, self.h.seen, card, "correction")
        self.assertEqual(self.db.execute("SELECT status FROM agent_writes WHERE id='batch'").fetchone()[0], "confirmed")

    def test_response_lost_after_write_and_reconnect(self):
        tap = self.phone.tap
        def lose(point):
            tap(point)
            if self.phone.counts.get(self.product.sku):
                raise Review("断连")
        with patch.object(self.phone, "tap", side_effect=lose):
            with self.assertRaises(WriteUncertain):
                self.add()
        self.assertEqual(self.phone.counts[self.product.sku], 1)
        fresh = self.fresh_order()
        self.assertEqual(fresh.open().quantities[self.product.sku], 1)
        self.assertFalse(fresh.ledger.get(fresh.keys["01"]).pending)
        self.assertEqual(len([e for e in self.phone.trace if e[0]=="plus"]), 1)

    def test_no_increment_never_retries(self):
        with patch.object(self.phone, "tap") as tap:
            with self.assertRaises(WriteUncertain):
                self.add()
            self.assertEqual(sum(1 for c in tap.call_args_list if c.args[0][0] > 900), 1)
        with self.assertRaisesRegex(WriteUncertain, "禁止重复"):
            self.fresh_order().open()

    def test_takeover_blocks_and_no_extra_deletion(self):
        with self.assertRaisesRegex(Review, "误加证据"):
            self.cart._correct(self.order, self.h, self.h.seen, self.catalog.cards[self.key], "test")
        with self.db:
            self.db.execute("UPDATE agent_tasks SET takeover=1")
        with self.assertRaisesRegex(Review, "接管"):
            self.add()
        self.assertEqual(self.phone.counts, {self.extra.sku: 1})

    def test_delayed_effect_reconciled(self):
        real = self.phone.tap
        def delayed(point):
            if point[0] > 900:
                return
            real(point)
            self.phone.counts[self.product.sku] = 1
        with patch.object(self.phone, "tap", side_effect=delayed):
            self.assertEqual(self.add()["verified"], 1)
        self.assertEqual(self.db.execute("SELECT status FROM agent_writes").fetchone()[0], "confirmed")

    def test_limit_is_local_to_spec_and_not_promo(self):
        nodes = {56:("1kg",[345,1840,455,1892]),59:("仅剩3袋",[836,1784,1018,1834]),
                 60:("特价限1袋",[840,1790,1010,1836]),61:("限购2袋",[820,1950,1000,2012]),
                 62:("剩余9袋",[110,1784,320,1834])}
        self.assertEqual(stock_limit(nodes,56,1080), {"node":59,"limit":3,"text":"仅剩3袋"})
        del nodes[59]
        self.assertIsNone(stock_limit(nodes,56,1080))

    def test_stock_shortage_seals_one_and_restarts_only_the_balance(self):
        original = self.phone._node
        def limited(text,*args,**kw):
            if text=="＋":
                original("仅剩1袋",846,660,165)
            original(text,*args,**kw)
        with patch.object(self.phone, "_node", side_effect=limited):
            self.h.observe()
            self.selection["count"] = 1
            self.assertEqual(self.h.comparison["quotes"][0]["target_count"], 2)
            result = self.add()
            self.assertTrue(result["replan"])
            self.assertFalse(result["done"])
        order = self.fresh_order()
        view = order.open()
        self.assertTrue(order.needs_more("01"))
        self.assertFalse(actual_for(order,"01",view)[1])
        rest = remaining(order,"01")
        self.assertEqual(rest["qty"],"2")
        other = Product("甜菜新包装","供应乙","2斤",Decimal(2),"斤",Decimal("4.16"),quality="普通")
        self.phone.catalog["新包装"] = [other]
        self.phone.query, self.phone.state = "新包装","results"
        self.catalog = Catalog(self.db, self.source, rest)
        self.h.catalog = self.catalog
        self.h.cart = ItemCart(order, self.catalog, lambda *_: None)
        self.assertIn(self.key,self.catalog.blocked)
        self.assertFalse(self.catalog.locked_id)
        self.h.nav.last_query = self.phone.query
        self.h.observe()
        self.key, = self.catalog.visible
        self.selection["candidate_id"] = self.key
        self.assertTrue(self.add()["done"])
        fresh = self.fresh_order()
        actual = fresh.open()
        self.assertTrue(actual_for(fresh,"01",actual)[1])
        self.assertFalse(fresh.needs_more("01"))
        self.assertEqual(combined(fresh,"01")["total"],"7.41")
        self.assertEqual(combined(fresh,"01")["actual"],"4")
        self.assertEqual(actual.quantities, {self.product.sku:1, other.sku:1, self.extra.sku:1})
        self.assertEqual(len([e for e in self.phone.trace if e[0]=="plus"]), 2)

    def test_batch_stock_shortage_counts_units_in_confirmed_span(self):
        self.row["qty"] = "6"
        from purchase.ledger import request_hash
        self.cart.request = request_hash(self.store, self.row)
        self.h.batch_enabled = True
        original = self.phone._node
        def limited(text, *args, **kw):
            if text == "＋":
                original("仅剩2袋", 846, 660, 165)
            original(text, *args, **kw)
        with patch.object(self.phone, "_node", side_effect=limited):
            self.h.observe()
            self.selection["count"] = 2
            self.assertEqual(self.h.comparison["quotes"][0]["target_count"], 3)
            result = self.add()
            self.assertTrue(result["replan"])
            self.assertEqual(self.db.execute("SELECT before_qty,after_qty FROM agent_writes WHERE status='confirmed'").fetchone(), (0, 2))
            self.assertEqual(remaining(self.order, "01")["qty"], "2")

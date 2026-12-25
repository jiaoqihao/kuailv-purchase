from decimal import Decimal
from unittest import TestCase
from unittest.mock import Mock, patch

from purchase.agent.cart import CartRow, CartView, ItemCart, split_unavailable
from purchase.agent.catalog import Catalog
from purchase.agent.fast_buy import FastBuyer
from purchase.agent.harness import Harness
from purchase.agent.model import Config
from purchase.agent.navigation import Navigator
from purchase.agent.observation import Observer
from purchase.agent.pipeline import AgentPipeline, read_final_cart
from purchase.agent.pricing import quote
from purchase.agent.recovery import Budget
from purchase.agent.stock import retire_unavailable
from purchase.agent.trace import Trace
from purchase.android import Node
from purchase.device import Review
from purchase.packing import Product
from tests.test_agent_cart import CartPhone
from tests import test_agent_cart
from tests.test_identity import offer


class RankedPhone(CartPhone):
    sorted = False
    popup = False

    def _results(self):
        super()._results()
        self._node("销量", 285, 362, 108, ("sort",), selected=str(self.sorted).lower())
        self._insert_before_background()
        if self.popup:
            self._node("关闭弹窗", 921, 260, 120, ("dismiss",))
            self._insert_before_background()

    def _insert_before_background(self):
        newest = self._root[-1]
        self._root.remove(newest)
        index = next(i for i, node in enumerate(self._root) if node.attrib["text"] == "首页")
        self._root.insert(index, newest)

    def tap(self, point):
        action = self._targets.get(point)
        if action == ("sort",):
            self.trace.append(action)
            self.sorted = self.popup = True
        elif action == ("dismiss",):
            self.trace.append(action)
            self.popup = False
        else:
            super().tap(point)
            if action == ("editor",):
                self.sorted = False


class WindowedPhone(RankedPhone):
    offset = 0

    def _results(self):
        products = self.catalog[self.query]
        self.catalog[self.query] = products[self.offset:self.offset+3]
        try:
            super()._results()
        finally:
            self.catalog[self.query] = products

    def scroll(self, *, forward):
        if self.state == "results":
            self.offset = min(len(self.catalog[self.query])-3, max(0, self.offset + (1 if forward else -1)))
        super().scroll(forward=forward)


class MatchModel:
    config = Config()

    def __init__(self, accepted=lambda _: True):
        self.calls = []
        self.accepted = accepted

    def begin(self, code):
        pass

    def ask(self, role, data, *, validate, **kwargs):
        assert role == "match", role
        self.calls.append(data)
        return validate({"eligible": [card["candidate_id"] for card in data["candidates"]
                                      if self.accepted(card["title"])]})


class FastBuyTests(TestCase):
    def fixture(self, phone):
        prior = test_agent_cart.TransactionTests()
        self.addCleanup(prior.doCleanups)
        prior.setUp()
        phone.current = prior.phone.current
        phone.counts[prior.extra.sku] = 1
        prior.order.shop.device = phone
        prior.host.phone = phone
        return prior

    def test_round_up_weight_but_do_not_guess_quantity_from_gift(self):
        line = dict(name="甜菜", qty="5", unit="斤", spec="")
        candidate = dict(offer("甜菜", "3斤", "12"), candidate_id="sweet")
        candidate["promotion"] = "买1份送2斤同款"
        option = quote(line, candidate, fast=True)
        self.assertEqual((option["count"], option["actual"], option["total"]), (2, "6", "24"))
        line.update(qty="1", unit="盒", spec="500g/盒")
        with self.assertRaises(Review):
            quote(line, offer("甜菜", "1kg/盒", "12"), fast=True)

    def test_fast_path_sorts_recovers_popup_and_buys_lowest_total(self):
        phone = RankedPhone()
        prior = self.fixture(phone)
        cheap = Product("甜菜丙", "供应丙", "6斤", Decimal(6), "斤", Decimal("18"), sales=1000)
        expensive = Product("甜菜丁", "供应丁", "4斤", Decimal(4), "斤", Decimal("10"), sales=2000)
        phone.catalog = {"甜菜": [expensive, cheap], "原有商品": [prior.extra]}
        row = dict(prior.row, qty="5")
        prior.order.lines[prior.row["item_code"]] = row
        model = MatchModel()
        catalog = Catalog(prior.db, prior.source, row)
        cart = ItemCart(prior.order, catalog, lambda *_: None)
        nav = Navigator(prior.order.shop)
        harness = Harness(Observer(phone, nav.store, model, Trace(prior.root, prior.db, prior.source)),
                          nav, Budget(Config()), dict(row, spec=""), [], catalog=catalog, cart=cart)
        harness.fast = harness.batch_enabled = True
        result = FastBuyer(model, harness).run(["甜菜"])
        self.assertTrue(result["done"])
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(phone.counts[cheap.sku], 1)
        self.assertEqual(phone.counts[expensive.sku], 0)
        self.assertEqual(phone.counts[prior.extra.sku], 1)
        self.assertLess(phone.trace.index(("dismiss",)), phone.trace.index(("plus", cheap.sku)))

    def test_workbench_extends_to_ten_only_when_first_five_fail(self):
        for eligible_after in (0, 5):
            with self.subTest(eligible_after=eligible_after):
                phone = WindowedPhone()
                prior = self.fixture(phone)
                products = [Product(f"甜菜{i}款", f"商户{i}", "4斤", Decimal(4), "斤",
                                    Decimal(30-i), sales=2000-i) for i in range(11)]
                phone.catalog = {"甜菜": products, "原有商品": [prior.extra]}
                model = MatchModel(lambda name: int(name[2:-1]) >= eligible_after)
                with patch("purchase.agent.pipeline.Model", return_value=model):
                    agent = AgentPipeline(prior.host, prior.source, Mock())
                    data = agent.purchase({"batch": "batch"}, prior.store, [prior.row])
                expected = products[4 if eligible_after == 0 else 9]
                self.assertTrue(data["packs"], data["reviews"]["01"]["reason"])
                self.assertEqual(data["packs"][0]["name"], expected.name)
                self.assertEqual([len(call["candidates"]) for call in model.calls],
                                 [5] if not eligible_after else [5, 5])
                self.assertEqual(phone.counts[expected.sku], 1)
                self.assertEqual(phone.counts[products[10].sku], 0)

    def test_workbench_replaces_confirmed_out_of_stock_cart_item_before_handoff(self):
        phone = RankedPhone()
        prior = self.fixture(phone)
        cheap, spare = [Product(f"甜菜{label}", label, "4斤", Decimal(4), "斤", Decimal(price), sales=sales)
                        for label, price, sales in (("甲", 10, 2000), ("乙", 12, 1000))]
        phone.catalog = {"甜菜": [cheap, spare], "原有商品": [prior.extra]}
        calls = []

        def read(cart):
            calls.append(True)
            if len(calls) == 1:
                self.assertEqual(phone.counts.pop(cheap.sku), 1)
                phone.state = "cart"
                gone = CartRow(cheap.name, cheap.supplier, cheap.spec, 0)
                return CartView(cart.shop.store, tuple(cart.baseline), (gone,))
            return read_final_cart(cart)

        with (patch("purchase.agent.pipeline.Model", return_value=MatchModel()),
              patch("purchase.agent.pipeline.read_final_cart", side_effect=read)):
            agent = AgentPipeline(prior.host, prior.source, Mock())
            data = agent.purchase({"batch": "batch"}, prior.store, [prior.row])
        self.assertEqual([pack["name"] for pack in data["packs"]], [spare.name], data["reviews"]["01"]["reason"])
        self.assertEqual(phone.counts[spare.sku], 1)
        self.assertEqual(phone.counts[cheap.sku], 0)
        self.assertEqual(phone.counts[prior.extra.sku], 1)

    def test_only_explicitly_unavailable_cart_row_is_retired(self):
        prior = test_agent_cart.TransactionTests()
        self.addCleanup(prior.doCleanups)
        prior.setUp()
        prior.add()
        prior.h.observe()
        prior.add()
        original, = prior.order.baseline
        view = CartView(prior.shop.store, (original,))
        self.assertFalse(retire_unavailable(prior.order, view))
        gone = CartRow(prior.product.name, prior.product.supplier, prior.product.spec, 0)
        marked = CartView(view.store, view.rows, (gone,))
        self.assertEqual(retire_unavailable(prior.order, marked), ("01",))
        self.assertIsNone(prior.order.ledger.get(prior.order.keys["01"]))
        self.assertEqual(prior.order.current.quantities, {original.sku: original.count})
        self.assertEqual(prior.db.execute("SELECT DISTINCT status FROM agent_writes").fetchall(), [("unavailable",)])

    def test_unavailable_section_separates_confirmed_spec_from_paid_rows(self):
        labels = ("原有商品", "1斤", "数量:1", "失效商品(1)", "甜菜", "2斤", "已售罄")
        nodes = tuple(Node(text, (20, i * 50, 200, i * 50 + 45), "TextView") for i, text in enumerate(labels))
        active, unavailable = split_unavailable(nodes)
        self.assertEqual(tuple(n.text for n in active), labels[:3])
        self.assertEqual((unavailable[0].name, unavailable[0].spec), ("甜菜", "2斤"))

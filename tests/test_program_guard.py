"""离线程序采购。模拟搜索及回读，不连接手机或真实订单。"""
from decimal import Decimal
from dataclasses import replace
from types import SimpleNamespace
from unittest import TestCase

from purchase.autocart import CartWorkflow
from purchase.cards import pack_measurement
from purchase.cart_screen import CartRow, CartView
from purchase.device import Review
from purchase.packing import Product, matches
from purchase.plan import open_db
from purchase.product_rules import RICE


def product(title, spec="25kg/袋", price="100", **kwargs):
    size, unit, _ = pack_measurement(spec, allow_multi=True)
    return Product(title, "演练店", spec, size, unit, Decimal(price), **kwargs)


class ProgramGuard(TestCase):
    def setUp(self):
        self.db = open_db(":memory:")
        self.addCleanup(self.db.close)
        self.device = SimpleNamespace(identity="模拟手机")
        self.workflow = CartWorkflow(self.db, lambda: self.device)
        self.line = dict(name="员工餐-" + "/".join(RICE) + "25kg", category="员工餐",
                         original_query="/".join(RICE) + "25kg", query="其他米", spec="25kg/袋",
                         unit="袋", qty="1", duplicate=False, best_effort=True, item_code="090010017")
        self.store = dict(key="test", app="模拟门店", org="新区万枫综合体", lines=[self.line])
        self.plan = {"batch": "TEST"}
        self.queries, self.added, self.catalog = [], [], {}
        self.shop = SimpleNamespace(store=self.store["app"], device=self.device, evidence={},
                                    grade_filtered=False, search=self.search, same_product=matches,
                                    cart=self.cart, add_one=self.add_one)
        self.workflow.order_shop = self.shop
        self.workflow.order_cart = self.cart()

    def search(self, query, *, line=None, prefer_grade=True):
        self.queries.append(query)
        return self.catalog.get(query, [])

    def cart(self, *args, **kwargs):
        return CartView(self.store["app"], tuple(CartRow(p.name, p.supplier, p.spec, 1, p.price)
                                                  for p in self.added))

    def add_one(self, query, item, reserve, **kwargs):
        self.assertEqual(query, self.queries[-1])
        self.assertIn(item, self.catalog[query])
        reserve()
        self.added.append(item)

    def buy(self):
        return self.workflow.add_order_line(self.plan, self.store, self.line, lambda *args: None)

    def test_both_rice_queries_use_cheapest_full_pack_not_prior_badge_or_sales(self):
        cheap = product("[皇家粮仓]金丰年珍珠米25kg", "50斤", "99", sales=2)
        bought = product("[悦享]东北大米25kg", price="101", quality="普通", sales=500,
                         bought=True, purchase_label="最近买过")
        self.catalog = {RICE[0]: [cheap], RICE[1]: [bought]}
        self.buy()
        self.assertEqual(self.queries, [*RICE, RICE[0]])
        self.assertEqual(self.added, [cheap])
        self.assertEqual(self.line["query"], "其他米")
        self.buy()
        self.assertEqual(self.added, [cheap])

    def test_invalid_rice_or_stock_never_falls_back_to_generic_rice(self):
        self.catalog = {RICE[0]: [product(RICE[0], "10kg/袋"), product(RICE[0], "25kg/箱"),
                                  product(RICE[0], "12.5kg×2袋")],
                        RICE[1]: [product(RICE[1], stock_limit=0), product("第三款东北大米25kg")],
                        "东北大米25kg": [product("第三款东北大米25kg")]}
        self.shop.same_product = lambda *args: True
        with self.assertRaisesRegex(Review, "指定大米"):
            self.buy()
        self.assertEqual(self.queries, list(RICE))
        self.assertEqual(self.added, [])

    def test_available_second_brand_and_program_preview_reverify_before_click(self):
        a, b = product(RICE[0], stock_limit=0), product(RICE[1], price="110")
        self.catalog = {RICE[0]: [a], RICE[1]: [b]}
        result = self.workflow.preview(self.plan, self.store, self.line, automatic=True)
        self.assertEqual(result["options"][0]["title"], RICE[1])
        self.catalog[RICE[0]] = [replace(a, stock_limit=1)]
        with self.assertRaisesRegex(Review, "价格"):
            self.workflow.step(self.plan, self.store, self.line, result["ticket"], result["selected"])
        self.assertEqual(self.added, [])

    def test_celery_wrong_alias_filtered_even_when_model_says_same_product(self):
        self.line.update(name="员工餐-水芹", query="小香芹", original_query="水芹", item_code="0201",
                         spec="", unit="斤", qty="3")
        self.shop.same_product = lambda *args: True
        correct = product("本地水芹 普通", "3斤", "12")
        self.catalog["水芹"] = [product(s, "3斤", "5") for s in ("小香芹", "西芹", "水芹饺子")] + [correct]
        self.buy()
        self.assertEqual(self.queries, ["水芹"])
        self.assertEqual(self.added, [correct])

    def test_other_store_and_manual_preview_retain_their_choices(self):
        other = product("其他东北大米25kg", quality="普通")
        self.catalog["其他米"] = self.catalog["东北大米25kg"] = [other]
        draft = self.workflow.preview(self.plan, self.store, self.line)
        self.assertEqual(draft["options"][0]["title"], other.name)
        self.assertFalse(self.added)
        self.store["org"] = "其他门店"
        self.buy()
        self.assertEqual(self.added, [other])

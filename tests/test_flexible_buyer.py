"""用模拟报价核对按个需求、包装换算、复购和指定商品，禁止复用历史价格。"""
import sqlite3
from unittest import TestCase
from unittest.mock import Mock, patch

from purchase.agent.catalog import Catalog
from purchase.agent.checkpoint import initialize
from purchase.agent.intent import understand
from purchase.agent.pricing import calculate, explore, quote
from purchase.agent.receipt_matching import local_matches, validate_mapping
from purchase.agent.reconciliation import mapped_size
from purchase.device import Review
from purchase.product_rules import RICE
from tests.test_identity import offer, seen_offer


def card(name="老面圆馒头", spec="1kg/袋", price="4.28", key="x"):
    return dict(offer(name, spec, price), candidate_id=key, observation_id="current")


class FlexTests(TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        initialize(self.db)
        self.line = dict(item_code="X", name="大馒头", unit="个", qty="10", spec="")
        self.catalog = Catalog(self.db, "order", self.line)
        self.catalog.store = {"org":"北京鸟巢综合体"}
        self.catalog.memory = []
        self.catalog.visible = self.catalog.cards = {"x":card()}
        self.args = dict(candidate_id="x",count=1,reason="单个通常约100克",difference="完全符合")

    def test_estimate_is_scoped_to_observed_candidate_and_checked_count(self):
        c = self.catalog
        result = c.compare()
        self.assertFalse(result["quotes"])
        self.assertEqual(result["estimate_options"][0]["pack_price"], "4.28")
        for overrides in ({}, {"count":10,"estimated_size":"1"}, {"estimated_size":"3.5"},
                          {"estimated_size":"10","candidate_id":"other"}, {"estimated_size":"99"}):
            with self.assertRaises(Review):
                c.choose(self.args | overrides)
        self.assertEqual(self.db.execute("select count(*) from agent_decisions").fetchone()[0], 0)
        result = c.choose(dict(self.args, estimated_size="10"))
        self.assertEqual((result["size"],result["count"],result["total"]), ("10",1,"4.28"))
        self.assertTrue(result["estimated"])
        self.assertEqual(result["difference"], "包装替代")
        self.assertIn("估算", result["warning"])
        c.visible = {}
        self.assertFalse(c.compare().get("estimate_options"))
        with self.assertRaises(Review):
            c.choose(dict(self.args,estimated_size="10"))

    def test_sold_out_or_conflicting_evidence_cannot_be_estimated(self):
        for product in (dict(card(),stock="sold_out"), card(spec="1kg×10袋"), card(spec="10个/袋"),
                        card("馒头(20个装)"), card("馒头买一送一个10个装"), card("馒头(8-10个装)"),
                        dict(card("每袋20个"),piece_labels=["单包10个"])):
            with self.subTest(product=product["title"]),self.assertRaises(Review):
                quote(self.line,product,estimate="10")

    def test_individual_bag_label_and_previous_payment(self):
        explicit = quote(self.line,card("老面馒头(10个装)", "1kg"))
        self.assertEqual(explicit["count"],1)
        self.assertNotIn("estimated",explicit)
        approx = quote(self.line, dict(card(), piece_labels=["单包约10个"]))
        self.assertTrue(approx["estimated"])
        memory = [{"repeat":dict(product="老面圆馒头",spec="1kg/袋",supplier="",size="10",
                                 corrected=True, unit="个")}]
        item = quote(dict(self.line,qty="20"),card(spec="2斤",price="5.1"),memory=memory)
        self.assertTrue(item["estimated"])
        self.assertEqual((item["count"],item["total"],item["repeat_source"]),(2,"10.2","同店人工换购"))
        with self.assertRaises(Review):
            quote(self.line,card("不同品牌馒头"),memory=memory)
        with self.assertRaises(Review):
            quote(self.line,card(spec="2kg"),memory=memory)

    def test_bag_without_weight_needs_count_or_history(self):
        for spec in ("1袋", "1包"):
            item = dict(name="老面圆馒头", spec=spec)
            product = card(spec=spec)
            with self.assertRaises(Review):
                quote(self.line, product, estimate="10")
            with self.assertRaises(Review):
                mapped_size(item, self.line, False)
            self.assertEqual(mapped_size(item, self.line, False, pieces="8")[0], 8)
            memory = [{"repeat":dict(product=item["name"], spec=spec, supplier="", size="10",
                                     corrected=True, unit="个")}]
            self.assertEqual(quote(self.line, product, memory=memory)["count"], 1)
            direct = quote(self.line, dict(product, piece_labels=["每袋5个"]), memory=memory)
            self.assertEqual(direct["count"], 2)
            self.assertNotIn("estimated", direct)

    def test_new_evidence_before_first_click_replaces_estimate(self):
        c = self.catalog
        c.cards = {}
        def observe(labels):
            with patch("purchase.piece_counts.pack_labels", return_value=labels):
                c.collect(seen_offer(offer("老面圆馒头", "1kg/袋")), "馒头")
            return c.compare()
        key = observe([])["estimate_options"][0]["candidate_id"]
        selection = c.choose(dict(self.args, candidate_id=key, estimated_size="10"))
        self.assertEqual(selection["count"], 1)
        current = observe(["每袋5个"])
        self.assertIsNone(c.selected)
        self.assertEqual(current["quotes"][0]["count"], 2)
        c.selected, c.locked_id = selection, key
        self.assertTrue(c.compare()["quotes"][0]["blocked"])

    def test_real_pack_count_is_required_after_estimate(self):
        item = {"name":"老面圆馒头","spec":"1kg/袋"}
        with self.assertRaises(Review):
            mapped_size(item,self.line,False)
        self.assertEqual(mapped_size(item,self.line,False,pieces="8")[0],8)
        actual = dict(key="KL/1",net="4.28",mapped=dict(exclude=False,allocations=[]),item=item)
        data = dict(actual=[actual], original={"X":self.line}, recommendations=[dict(name=item["name"],code="X")])
        self.assertEqual(local_matches(data)[0], {"KL/1":"X"})
        proof = {"matches":[{"code":"X","key":"R1"}]}
        self.assertEqual(validate_mapping(proof,data,{"R1":actual}), {"KL/1":"X"})

    def test_case_units_and_regions_in_search_and_receipts(self):
        oil=dict(name="三全酥脆油条800g",unit="箱",qty="1",spec="800g/袋，一箱6袋")
        for pack in ("0.8kg×6袋","4800g/箱(6袋)","4800g/组(6袋)"):
            self.assertEqual(quote(oil,card("三全酥脆油条800g",pack,"66.59"))["count"],1)
        shrimp=dict(name="冻基围虾70/80",unit="件",qty="1",spec="苏州8kg/箱(16盒)，北京0.5kg/盒10盒/件")
        self.assertEqual(quote(shrimp,card("基围虾","5kg/箱(10盒)"),store=self.catalog.store)["size"],"1")
        for pack in ("1斤", "0.5kg/盒"):
            each=quote(shrimp,card("基围虾70-80只/kg0.5kg/盒【净重0.4kg】",pack,"17.90"),store=self.catalog.store)
            self.assertEqual((each["count"], each["actual"], each["total"]), (10,"1","179"))
        self.assertEqual(quote(oil,card("三全酥脆油条800g","0.8kg×3袋","37.5"))["count"],2)
        single = quote(oil,card("酥脆油条800g/袋","0.8kg","11.58"))
        self.assertEqual((single["size"],single["count"],single["actual"],single["total"]),("1/6",6,"1","69.48"))
        for pack in ("5kg/箱(8盒)","4kg/件(8盒)","5kg/箱(8袋)","5kg"):
            with self.assertRaises(Review):
                quote(shrimp,card("基围虾",pack),store=self.catalog.store)

    def test_water_celery_and_fixed_rice_beat_previous_purchases(self):
        with self.assertRaises(Review):
            quote(dict(self.line,name="水芹",qty="5",unit="斤"), card("小香芹","5斤"))
        c=self.catalog
        c.store={"org":"新区万枫综合体"}
        c.line.update(item_code="090010017",name="/".join(RICE)+"25kg",qty="3",unit="袋",spec="25kg/袋")
        c.cards = c.visible = {"x":card("[皇家粮仓]金丰年珍珠米25kg","50斤","108"),
                              "z":card("其他东北大米25kg","25kg/袋","60","z"),
                              "w":card("悦享东北大米","20kg","60","w")}
        first = explore(c,{RICE[0]},set(),set(),5)
        self.assertTrue(first["quotes"][0]["blocked"])
        self.assertEqual(set(first["excluded"]), {"z","w"})
        c.cards["y"] = card("[悦享]东北大米25kg","25kg/袋","97","y")
        next_price = explore(c,set(RICE),set(),set(),5)
        self.assertEqual([q["candidate_id"] for q in next_price["quotes"] if not q["blocked"]],["y"])
        with self.assertRaises(Review):
            c.choose(dict(self.args,count=3))
        self.assertEqual(c.choose(dict(self.args,candidate_id="y",count=3))["total"],"291")

    def test_repeat_priority_and_search_fallback(self):
        memory = [{"repeat":dict(product="[谷麦星]老面圆馒头 1kg",spec="1kg/袋",supplier="",size="10",
                                 corrected=True, unit="个")}]
        model = Mock()
        model.ask.return_value = {"queries":["馒头","老面馒头"]}
        intent = understand(model,self.line,memory)
        self.assertEqual(intent["queries"][:2],["谷麦星老面圆馒头","馒头"])
        products = [card("其他馒头(10个装)"),card("[谷麦星]老面圆馒头 1kg","1kg","4.28","y")]
        quotes, errors = calculate(self.line,products,memory=memory)
        self.assertFalse(errors)
        self.assertEqual(quotes[0]["candidate_id"],"y")
        self.assertEqual(quotes[0]["purchase_label"],"")

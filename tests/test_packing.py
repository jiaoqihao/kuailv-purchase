import unittest
from dataclasses import replace
from decimal import Decimal as D

from purchase.cards import locate_cards
from purchase.packing import Product, choices, suggestion


class PackingTests(unittest.TestCase):
    def setUp(self):
        self.line = {"query": "小白菜", "qty": "15", "unit": "斤"}
        self.five = Product("小白菜 普通", "甲店", "5斤", D(5), "斤", D("9.30"))
        self.ten = replace(self.five, spec="5kg", size=D(5), unit="kg", price=D("18.50"))

    def test_mixed_weights_and_exact_combination(self):
        (option,) = choices(self.line, [self.five, self.ten])
        self.assertEqual(option.total, D("27.80"))
        self.assertEqual(option.quantities, {self.five.sku: 1, self.ten.sku: 1})
        self.assertEqual(option, choices(self.line, [self.ten, self.five])[0])

    def test_non_greedy_pack_combination(self):
        item = replace(self.five, spec="6斤", size=D(6), price=D(8))
        order = {**self.line, "qty": "10"}
        (option,) = choices(order, [item, self.five])
        self.assertEqual(option.quantities, {self.five.sku: 2})

    def test_never_combine_product_vendor_or_incompatible_count_units(self):
        line = {**self.line, "qty": "15"}
        for altered in [
            replace(self.ten, supplier="乙店"),
            replace(self.ten, name="小白菜 优质"),
            replace(self.ten, unit="箱"),
            replace(self.ten, supplier=""),
        ]:
            with self.subTest(product=altered):
                (first,) = choices(line, [self.five, altered])
                self.assertEqual(first.quantities, {self.five.sku: 3})
        self.assertFalse(choices(line, [self.ten]))
        self.assertFalse(choices(line, [self.five, self.five]))
        self.assertFalse(choices({**line, "unit": "箱"}, [self.five, self.ten]))

    def test_no_auto_selection_for_ambiguous_name_or_explicit_spec(self):
        for changes in [{"query": "奶白菜"}, {"spec": "有机"}]:
            line = {**self.line, **changes}
            result = choices(line, [self.five])
            self.assertIsNone(suggestion(line, result)[0])

    def test_historical_option_at_exact_threshold(self):
        fresh = replace(self.five, price=D("10"))
        for old_price, accepted in [("10.50", True), ("10.501", False)]:
            old = replace(fresh, bought=True, supplier="乙店", price=D(old_price))
            options = choices(self.line, [fresh, old])
            chosen, reason = suggestion(self.line, options)
            if accepted:
                self.assertEqual(chosen, options[1].signature)
            else:
                self.assertIsNone(chosen)
                self.assertIn("超过", reason)

    def test_labels_around_title_and_inactive_background(self):
        texts = (
            "综合排序",
            "筛选",
            "",
            "最近买过",
            "小白菜 普通",
            "月售100+",
            "3斤",
            "¥",
            "1.66",
            "/斤",
            "共¥4.98",
            "－",
            "1",
            "＋",
            "示例店",
            "进店",
            "首页",
            "小白菜 普通",
            "月售100+",
            "5斤",
            "¥3",
            "其他店",
            "进店",
        )
        (loc,) = locate_cards(texts)
        self.assertTrue(loc.card.bought)
        self.assertEqual(texts[loc.spec_index], "3斤")
        self.assertEqual(loc.supplier, "示例店")
        self.assertIsNone(Product.from_card(locate_cards(texts[:11] + ("售罄",) + texts[11:])[0]))

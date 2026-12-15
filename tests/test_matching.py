import unittest
from dataclasses import replace
from decimal import Decimal as D, localcontext

from purchase.matching import Offer, compare, recommend


class MatchingTests(unittest.TestCase):
    def setUp(self):
        self.new = Offer("new", "小白菜", "斤", D("2"), D("5.00"), approved=True)
        self.old = Offer("old", "小白菜", "g", D("500"), D("2.60"), True, True)

    def test_weight_uses_order_unit(self):
        for unit, size in [("克", "500"), (" G ", "500"), ("公斤", "0.5"),
                           ("千克", "0.5"), ("KG", "0.5"), ("市斤", "1")]:
            with self.subTest(unit=unit):
                offer = replace(self.old, unit=unit, size=D(size))
                result, = compare(D("2.5"), "kg", [offer])
                self.assertEqual((result.packs, result.unit_price, result.total),
                                 (5, D("5.20"), D("13.00")))
                self.assertEqual(recommend([result]), result)

    def test_same_count_unit_only(self):
        for unit in ["件", "箱", "袋", "瓶", "个"]:
            with self.subTest(unit=unit):
                good, bad = compare(D("10"), unit, [
                    self.new, replace(self.old, unit=unit, size=D("5"))
                ])
                self.assertEqual((good.packs, good.total), (2, D("5.20")))
                self.assertIsNone(bad.packs)
                self.assertIn("单位", bad.reason)
        for unit in ["", "不详", "约500g"]:
            result, = compare(D("10"), unit, [replace(self.new, unit=unit)])
            self.assertTrue(result.reason)

    def test_nonintegral_packs_never_rounded(self):
        for quantity in [D("5"), D("4.000000000000000000000000000001")]:
            with self.subTest(quantity=quantity):
                result, = compare(quantity, "斤", [self.new])
                self.assertEqual(result.unit_price, D("2.5"))
                self.assertIsNone(result.total)
                self.assertIsNone(result.packs)
                self.assertIn("整包", result.reason)
                self.assertIsNone(recommend([result], "lowest"))

    def test_reject_invalid_values(self):
        for bad in [D("0"), D("-1"), D("NaN"), D("Infinity"), 0.1]:
            with self.subTest(value=bad):
                with self.assertRaises(ValueError):
                    compare(bad, "斤", [self.new])
                for offer in [replace(self.new, size=bad), replace(self.new, price=bad)]:
                    self.assertIsNone(recommend(compare(D(10), "斤", [offer]), "lowest"))

    def test_approval_and_stock(self):
        for bad in [replace(self.new, approved=False), replace(self.new, available=False),
                    replace(self.new, sku=" "), replace(self.new, title="")]:
            quotes = compare(D("10"), "斤", [bad, self.old])
            self.assertEqual(quotes[0].offer, self.old)
            self.assertTrue(quotes[1].reason)
            self.assertEqual(recommend(quotes, "lowest"), quotes[0])
        self.assertIsNone(recommend(compare(D("10"), "斤", [self.new, self.new])))
        self.assertIsNone(recommend([]))
        with self.assertRaises(ValueError):
            recommend([], "typo")

    def test_conflict_and_new_only(self):
        quotes = compare(D("10"), "斤", [self.old, self.new])
        self.assertEqual([q.offer for q in quotes], [self.new, self.old])
        self.assertIsNone(recommend(quotes))
        self.assertEqual(recommend(quotes[::-1], "lowest"), quotes[0])
        self.assertEqual(recommend(quotes, "history5"), quotes[1])
        both_new = compare(D("10"), "斤", [self.new, replace(self.old, bought=False)])
        self.assertIsNone(recommend(both_new))
        self.assertIsNone(recommend(both_new, "history5"))
        self.assertEqual(recommend(both_new[:1]), both_new[0])

    def test_price_tie_prefers_history(self):
        old = replace(self.old, price=D("2.50"))
        quotes = compare(D("10"), "斤", [self.new, old])
        self.assertEqual(quotes[0].offer, old)
        for policy in ["review", "lowest", "history5"]:
            self.assertEqual(recommend(quotes, policy), quotes[0])

    def test_exact_five_percent_limit(self):
        at_limit = replace(self.old, price=D("2.625"))
        over_limit = replace(self.old, price=D("2.625000000000000000000000000001"))
        with localcontext() as ctx:
            ctx.prec = 4
            quotes = compare(D("10"), "斤", [self.new, at_limit])
            self.assertEqual(recommend(quotes, "history5").offer, at_limit)
            quotes = compare(D("10"), "斤", [self.new, over_limit])
            self.assertIsNone(recommend(quotes, "history5"))

    def test_recurring_unit_price_does_not_decide_tie(self):
        a = replace(self.new, size=D("3"), price=D("1"))
        b = replace(self.old, unit="斤", size=D("3"),
                    price=D("1.00000000000000000000000000001"))
        quotes = compare(D("6"), "斤", [b, a])
        self.assertEqual(quotes[0].offer, a)
        self.assertIsNone(recommend(quotes))


if __name__ == "__main__":
    unittest.main()

from decimal import Decimal
from fractions import Fraction
import sqlite3
from unittest import TestCase

from purchase.agent.catalog import Catalog
from purchase.agent.checkpoint import initialize
from purchase.agent.packaging import parse_package, supplied
from purchase.agent.pricing import calculate, nearest, quote
from purchase.device import Review
from tests.test_identity import offer, seen_offer


# 昨日工作台固定回放。商品和数字只在验收数据中出现。
CASES = [
    ("玉米", "10", "斤", "玉米(带壳玉米) 普通", "5斤", "7.45", 2, "14.9", "完全符合"),
    ("小葱", "0.5", "斤", "白头香葱水洗(自加工) 优质", "1斤", "5.08", 1, "5.08", "数量偏差"),
    ("皇家粮仓金丰年珍珠米/悦享东北大米25kg", "1", "袋", "[快驴·云羚]经典东北长粒香米25kg", "50斤", "119.9", 1, "119.9", "品牌替代"),
    ("大土豆", "10", "斤", "黄心土豆3两起(自加工) 普通", "10斤", "7.9", 1, "7.9", "同品异名"),
    ("肉包（早餐用）（包）", "6", "包", "[尚凤斋]手工老面小笼包30g鲜肉包子", "1kg", "16.49", 6, "98.94", "包装替代"),
    ("小馒头", "6", "袋", "[福年来]小馒头/奶香小馒头", "1kg×6袋", "80.3", 1, "80.3", "包装替代"),
    ("包菜", "6", "斤", "甘蓝圆白菜 普通", "5斤", "4.2", 1, "4.2", "同品异名"),
    ("冬瓜", "25", "斤", "冬瓜(不切块整个)", "15斤", "9.75", 2, "19.5", "数量偏差"),
    ("长豆角", "10", "斤", "长豆角(豇豆)优质", "5斤", "23.75", 2, "47.5", "等级变化"),
    ("螺丝椒", "5", "斤", "螺丝椒龙椒 普通", "5斤", "9.4", 1, "9.4", "同品异名"),
]


def history():
    for i, (name, demand, unit, title, spec, price, count, amount, diff) in enumerate(CASES, 1):
        code = f"T{i:02}"
        line = dict(name=name, item_code=code, qty=demand, unit=unit, category="员工餐",
                    spec={3: "25kg/袋", 6: "48个/袋"}.get(i, ""))
        yield line, offer(title, spec, price, supplier=f"商家{i}"), count, amount, diff


class AgentPricingTests(TestCase):
    def test_title_per_bag_weight_combines_with_sale_count_only_when_unambiguous(self):
        line = {"qty": "6", "unit": "斤", "name": "外婆菜", "spec": ""}
        card = dict(offer(title="[玉峰青竹]湘西外婆菜200g/袋", pack="5袋", price="20"), candidate_id="a")
        result = quote(line, card)
        self.assertEqual((result["size"], result["count"], result["actual"]), ("2", 3, "6"))
        self.assertIn("标题明确", result["warning"])
        for title in ("外婆菜约200g/袋", "外婆菜100-200g/袋", "外婆菜200g/袋或250g/袋", "外婆菜200g", "外婆菜200g/盒"):
            with self.subTest(title=title), self.assertRaises(Review):
                quote(line, dict(card, title=title))

    def test_conversion_and_parallel_descriptions(self):
        for raw, count, target in [
            ("5斤", 2, {"斤": 10}), ("50斤/袋", 1, {"kg": 25, "袋": 1}),
            ("1kg/包", 6, {"包": 6, "kg": 6}), ("1kg×6袋/箱", 1, {"kg": 6, "袋": 6, "箱": 1}),
            ("48个×6袋/箱", 1, {"个": 288, "袋": 6}), ("500g×10包/箱", 2, {"包": 20, "kg": 10}),
            ("15斤/份", 2, {"斤": 30}), ("40斤/360枚", 1, {"枚": 360, "kg": 20}),
            ("30g鲜肉包，1kg/包", 2, {"kg": 2, "包": 2}), ("250ml×6瓶×4组/箱", 1, {"瓶": 24, "升": 6}),
            ("800g/袋(2盒)", 2, {"g": 1600, "袋": 2, "盒": 4})]:
            for unit, expected in target.items():
                self.assertEqual(parse_package(raw).convert(unit, count), expected, raw+unit)
        with self.assertRaises(Review):
            parse_package("1kg×6袋").convert("个")
        with self.assertRaises(Review):
            supplied(parse_package("1kg"), {"unit": "包"}, 2)
        for bad in ("1-3kg", "5斤/10kg", "1kg×0袋", "100g×6.5件", "约8斤", "10元"):
            with self.assertRaises(Review):
                parse_package(bad)

    def test_single_stick_weight_is_not_an_extra_package(self):
        for raw in ("1.8kg/根", "1.8 公斤／根", "1800g/根", "3.6斤/根"):
            with self.subTest(raw=raw):
                pack = parse_package(raw)
                self.assertEqual(pack.source, raw)
                self.assertEqual(pack.convert("斤"), Fraction(18, 5))
                self.assertEqual(pack.convert("克", 2), 3600)
                self.assertEqual(pack.convert("根", 2), 2)
        for raw in ("约1.8kg/根", "约每份1.8kg/根", "1-2kg/根", "0kg/根", "1.8L/根",
                    "1kg×2根/根", "2袋/根", "1kg/根/袋", "500g香肠，1kg/根"):
            with self.subTest(raw=raw), self.assertRaises(Review):
                parse_package(raw)

    def test_nearest_larger_tie_and_price_guard(self):
        self.assertEqual(nearest(5, Fraction(2)), 3)
        self.assertEqual(nearest(1, Fraction(3)), 1)
        line = {"qty": "5", "unit": "斤"}
        q, excluded = calculate(line, [dict(offer(pack="2斤", price="3"), candidate_id="a"),
                                     dict(offer(pack="4斤", price="4"), candidate_id="b"),
                                     dict(offer(pack="1斤", price="1"), candidate_id="c", promotion="限购3份")])
        self.assertEqual(q[0]["difference_to_lowest"], "5")
        self.assertIn("c", excluded)
        self.assertEqual(q[0]["delta_percent"], "20")
        with self.assertRaises(Review):
            quote(line, dict(offer(), stock="sold_out"))

    def test_ten_cases_use_observed_ids_and_calculated_quotes(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        initialize(db)
        items = []
        for line, card, count, amount, diff in history():
            with self.subTest(name=line["item_code"]):
                catalog = Catalog(db, "fixed", line)
                seen = seen_offer(card)
                catalog.collect(seen, line["name"])
                key, = catalog.cards
                args = dict(candidate_id=key, count=count, reason="历史回放选择", difference=diff)
                with self.assertRaises(Review):
                    catalog.choose(args)
                result = catalog.compare()
                self.assertEqual(result["quotes"][0]["total"], amount)
                for bad in (dict(args, candidate_id="fake"), dict(args, count=count+1)):
                    with self.assertRaises(Review):
                        catalog.choose(bad)
                chosen = catalog.choose(args)
                items.append(chosen)
        self.assertEqual(len({i["candidate_id"] for i in items}), 10)
        self.assertEqual(sum(i["count"] for i in items), 18)
        self.assertEqual(sum(Decimal(i["total"]) for i in items), Decimal("407.62"))
        self.assertEqual(items[5]["unit_price"], "13.383333")
        self.assertEqual(items[1]["delta_percent"], "100")

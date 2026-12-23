from decimal import Decimal
from fractions import Fraction
import sqlite3
from unittest import TestCase

from purchase.agent.catalog import Catalog
from purchase.agent.checkpoint import initialize
from purchase.agent.packaging import parse_package, supplied
from purchase.agent.pricing import calculate, nearest, quote
from purchase.agent.reconciliation import mapped_size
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
    def test_grouped_fish_matches_case_using_both_bag_count_and_net_weight(self):
        line = dict(name="巴沙鱼片1kg", qty="1", unit="箱", spec="1kg/袋，一箱10袋")
        title = "免浆巴沙鱼片(去皮)1kg"
        spec = "2kg/组(2袋)"
        product = dict(offer(title,spec,"29.8"), candidate_id="fish")
        option = quote(line, product)
        self.assertEqual((option["count"],option["actual"],option["total"]), (5,"1","149"))
        self.assertEqual(mapped_size({"name":title,"spec":spec},line,False)[0], Fraction(1,5))
        for mismatched in ("2kg/组","2kg/组(4袋)","2.5kg/组(2袋)"):
            with self.subTest(spec=mismatched), self.assertRaises(Review):
                mapped_size({"name":title,"spec":mismatched},line,False)

    def test_same_melon_quantity_uses_cheaper_pack_and_banana_stays_at_five_jin(self):
        melon = dict(name="客用餐-哈密瓜", qty="20", unit="斤", spec="")
        cards = [dict(offer("西州蜜优质", pack, price, supplier="席间蔬菜"), candidate_id=pack)
                 for pack,price in (("4斤","15.76"),("10斤","34.9"),("20斤","65.8"))]
        quotes, _ = calculate(melon, cards)
        self.assertEqual([(q["package"], q["total"]) for q in quotes if not q["blocked"]], [("20斤","65.8")])
        banana = dict(name="客用餐-香蕉", qty="5", unit="斤", spec="")
        cards = [dict(offer("国产香蕉", pack, price, supplier=supplier, sales=sales), candidate_id=supplier)
                 for pack, price, supplier, sales in (
                     ("5斤","19.84","甲","月售30"), ("5斤","19.84","乙","月售300"),
                     ("10斤","30","丙","月售500"))]
        quotes, _ = calculate(banana, cards)
        self.assertEqual([q["supplier"] for q in quotes if not q["blocked"]], ["乙","甲"])
        tomato = dict(name="员工餐-番茄", qty="13", unit="斤", spec="")
        tomato_quote = quote(tomato, dict(offer("西红柿 普通","5斤","9.2"), candidate_id="tomato"))
        self.assertEqual((tomato_quote["count"],tomato_quote["actual"]), (3,"15"))

    def test_hot_dog_ten_bag_option_is_a_carton_equivalent(self):
        line = dict(name="（补货）蛮香阁热狗香肠（早餐用）", qty="1", unit="箱", spec="10袋/箱")
        title = "[蛮香阁]原味热狗香肠"
        carton = dict(offer(title, "1.8kg×10袋", "210", supplier="自营"), candidate_id="carton",
                      stock_evidence={"limit":9, "text":"仅剩9箱"})
        two_bags = dict(offer(title, "1.8kg×2袋", "41", supplier="自营"), candidate_id="two")
        unknown = dict(offer(title, "1.8kg", "16.2", supplier="自营"), candidate_id="unknown")
        quotes, excluded = calculate(line, [carton, two_bags, unknown])
        self.assertEqual({q["candidate_id"]:(q["count"], q["actual"], q["total"]) for q in quotes},
                         {"carton":(1, "1", "210"), "two":(5, "1", "205")})
        self.assertIn("未明示袋数", excluded["unknown"])
        self.assertEqual(mapped_size({"name":title, "spec":"1.8kg×2袋"}, line, False)[0], Fraction(1, 5))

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

    def test_single_bag_uses_unambiguous_title_net_weight_in_purchase_and_receipt(self):
        line = {"qty": "5", "unit": "斤", "name": "客用餐-红豆", "spec": ""}
        card = dict(offer(title="东北小红豆（红小豆）2.5kg", pack="1袋", price="26"), candidate_id="a")
        self.assertEqual(quote(line, card)["actual"], "5")
        self.assertEqual(mapped_size({"name": card["title"], "spec": "1袋"}, line, False)[0], 5)
        for title, pack in (("小红豆500g", "5袋"), ("小红豆约500g", "1袋"),
                            ("小红豆450–500g", "1袋"), ("小红豆500g或600g", "1袋")):
            with self.subTest(title=title, pack=pack), self.assertRaises(Review):
                quote(line, dict(card, title=title, package=pack))

    def test_grade_then_familiar_at_comparable_price_then_cheapest(self):
        line = {"qty": "5", "unit": "斤", "category": "客用餐"}
        cards = [dict(offer(pack="5斤", price=price), candidate_id=key, quality=grade,
                      purchase_label=label) for key, grade, price, label in (
            ("regular", "普通", "8", ""), ("new", "优质", "10", ""),
            ("too_expensive", "优质", "11", "最近买过"), ("familiar", "优质", "10.5", "买过"))]
        quotes, _ = calculate(line, cards)
        self.assertEqual([q["candidate_id"] for q in quotes], ["familiar", "new", "too_expensive", "regular"])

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

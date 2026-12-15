import unittest
from decimal import Decimal as D

from purchase.cards import read_cards
from purchase.matching import compare


class CardTests(unittest.TestCase):
    def test_expanded_packs_share_one_supplier_only(self):
        five, ten, other = read_cards((
            "综合排序", "销量", "价格", "筛选", "\ue00a", "小白菜 普通", "普通", "瑕疵率<7%",
            "月售2000+", "长28cm以上", "5斤", "¥", "1.86", "/斤", "共¥9.3",
            "10斤", "¥", "1.85", "/斤", "共¥18.5", "示例供应商甲", "进店", "\ue008", "收起",
            "小白菜 普通", "普通", "月售800+", "3斤", "¥", "1.66", "/斤", "共¥4.98",
            "示例供应商丙", "进店", "\ue008", "首页",
        ))
        self.assertEqual(five.title, ten.title)
        self.assertEqual(five.title, "小白菜 普通（示例供应商甲）")
        self.assertEqual(other.title, "小白菜 普通（示例供应商丙）")
        self.assertEqual((five.spec, five.price, five.size), ("5斤", D("9.3"), D("5")))
        self.assertEqual((ten.spec, ten.price, ten.size), ("10斤", D("18.5"), D("10")))
        self.assertEqual(other.price, D("4.98"))
        quotes = compare(D("10"), "斤", [
            five.as_offer("five", approved=True), ten.as_offer("ten", approved=True)
        ])
        self.assertEqual([(q.offer.sku, q.packs, q.total) for q in quotes],
                         [("ten", 1, D("18.5")), ("five", 2, D("18.6"))])

    def test_no_supplier_leak_when_expanded_card_has_no_shop_label(self):
        first, second, other = read_cards((
            "综合排序", "筛选", "小白菜 普通", "月售100+", "5斤", "¥9.3", "10斤", "¥18.5",
            "小白菜 优质", "月售300+", "1斤", "¥2", "另一家供应商", "进店",
        ))
        self.assertEqual(first.title, "小白菜 普通")
        self.assertEqual(second.title, first.title)
        self.assertIn("另一家供应商", other.title)

    def test_search_overlay(self):
        cards = read_cards((
            "小白菜", "全部", "商品分类", "综合排序", "销量", "价格", "筛选", "\ue00a",
            "小白菜 普通", "普通", "瑕疵率<7%", "月售2000+", "长28cm以上",
            "¥", "1.85-1.86", "/斤", "选规格", "示例供应商甲", "进店", "\ue008",
            "小白菜 普通", "普通", "瑕疵率<7%", "月售5000+", "长25-28cm",
            "¥", "1.85-2.1", "/斤", "选规格", "示例供应商乙", "进店", "\ue008",
            "小白菜 普通", "普通", "大小不均", "瑕疵率<5%", "月售800+", "长28cm以上",
            "3斤", "¥", "1.66", "/斤", "共¥4.98", "同品3斤低价", "示例供应商丙",
            "进店", "\ue008", "全部规格", "快菜 奶白菜 毛毛菜", "月售300+", "非水洗",
            "帮我挑", "首页", "常买清单", "小白菜 其他", "月售100+", "20斤", "¥", "10",
        ))
        first, second, third = cards
        self.assertEqual([item.spec for item in cards], ["1.85-1.86/斤", "1.85-2.1/斤", "3斤"])
        self.assertTrue(all(item.title.startswith("小白菜 普通") for item in cards))
        self.assertIn("示例供应商甲", first.title)
        self.assertIn("示例供应商乙", second.title)
        self.assertIn("示例供应商丙", third.title)
        self.assertFalse(any(item.bought for item in cards))
        for item in (first, second):
            self.assertIsNone(item.price)
            self.assertIsNone(item.size)
            self.assertIn("请点选规格", item.reason)
            with self.assertRaises(ValueError):
                item.as_offer("x", approved=True)
        self.assertEqual((third.price, third.size, third.unit), (D("4.98"), D(3), "斤"))
        self.assertFalse(third.as_offer("x").approved)

    def test_stop_at_background_or_repeated_search_header(self):
        for boundary in [("首页",), ("常买清单",), ("帮我挑",), ("综合排序", "销量", "价格", "筛选")]:
            with self.subTest(boundary=boundary):
                item, = read_cards((
                    "香蕉", "月售50+", "1斤", "¥4", "综合排序", "销量", "价格", "筛选",
                    "苹果", "月售1万+", "1斤", "¥3", *boundary,
                    "牛奶", "我买过", "月售500+", "6瓶", "￥30",
                ))
                self.assertEqual(item.title, "苹果")
                self.assertFalse(item.bought)

    def test_observed_list(self):
        cards = read_cards((
            "同行都在买", "小娃娃菜 普通", "月售300+", "5斤", "¥", "1.4", "/斤", "共¥7",
            "红小米椒 优质", "销量第1·小米椒其他", "月售8000+", "1斤", "¥", "3.3", "/斤",
            "[安井]红糖发糕", "月售100+", "400g×16袋", "¥", "73", "¥11.41/kg",
            "鲜鸡蛋 红壳黄心 中码 箱装", "200+门店常回购", "月售2000+", "40斤/360枚",
            "¥", "180.98", "¥4.52/斤", "1件满折后¥179.17",
        ))
        leaf, pepper, cake, eggs = cards
        self.assertEqual([c.price for c in cards], [D(7), D("3.3"), D(73), D("180.98")])
        self.assertEqual((leaf.title, leaf.spec, leaf.size, leaf.unit),
                         ("小娃娃菜 普通", "5斤", D(5), "斤"))
        self.assertFalse(leaf.as_offer("item").approved)
        offer = leaf.as_offer("item", approved=True)
        quote, = compare(D("10"), "斤", [offer])
        self.assertEqual((quote.packs, quote.total, quote.reason), (2, D("14"), ""))
        self.assertEqual(pepper.title, "红小米椒 优质")
        self.assertFalse(pepper.reason)
        self.assertFalse(any(c.bought for c in cards))
        for item in (cake, eggs):
            self.assertIn("复核", item.reason)
            with self.assertRaises(ValueError):
                item.as_offer("item", approved=True)

    def test_exact_history_badge_only(self):
        a, b, c = read_cards((
            "牛奶", "超60%门店常回购", "月售500+", "6瓶", "￥30",
            "水果黄瓜", "我买过", "月售1万+", "500g", "¥4.50", "¥9/kg",
            "小白菜", "月售2.5万+", "买过", "1 KG", "¥6/kg",
        ))
        self.assertFalse(a.bought)
        self.assertTrue(b.as_offer("green").bought)
        self.assertTrue(c.bought)
        self.assertEqual((c.price, c.unit), (D(6), "kg"))
        self.assertEqual((a.size, a.unit, a.price), (D(6), "瓶", D(30)))
        self.assertEqual((b.price, b.size, b.unit), (D("4.50"), D("500"), "g"))

    def test_no_total_no_guess_no_discount(self):
        for tail in [("¥", "1.4", "/斤"), ("¥1.4/斤", "折后¥6.5"), ("¥", "0"),
                     ("¥", "1.4", "/斤", "共¥0"), ("满折后¥6",), ()]:
            with self.subTest(tail=tail):
                item, = read_cards(("小白菜", "月售123+", "5斤", *tail))
                self.assertTrue(item.reason)
                self.assertIsNone(item.price)
                with self.assertRaises(ValueError):
                    item.as_offer("x", approved=True)

    def test_incomplete_cards_and_non_products(self):
        self.assertEqual(read_cards((
            "月售500+", "1斤", "¥3", "同行都在买", "月售1+", "1斤", "¥2",
            "联系人示例", "月售2+", "1箱", "¥3", "某市某区某路88号", "月售1+", "1斤", "¥3",
            "示例 138****0000", "月售20+", "1斤", "¥1",
            "苹果", "500g", "¥5", "小葱", "月售50+",
        )), [])

    def test_no_price_leak_from_adjacent_item(self):
        a, b = read_cards(("苹果", "月售50+", "1斤", "香蕉", "月售2+", "500g", "¥3.50"))
        self.assertIsNone(a.price)
        self.assertEqual(b.price, D("3.50"))
        with self.assertRaises(ValueError):
            b.as_offer(" ")


if __name__ == "__main__":
    unittest.main()

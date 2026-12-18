import unittest
from dataclasses import replace
from decimal import Decimal as D

from purchase.cards import locate_cards
from purchase.packing import Product, automatic_choice, choices, matches, suggestion
from purchase.visual_cards import visual_cards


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

    def test_whole_corn_card_badges_and_top_five(self):
        line = {"query": "玉米", "qty": "10", "unit": "斤", "category": "员工餐"}
        cards = [
            ("甜玉米/台玉米带壳（自加工）", 4000, ("不区分", "销量第1·玉米其他"), "17.5"),
            ("甜玉米带壳", 1000, ("不区分",), "16.7"),
            ("甜玉米带壳", 900, ("不区分", "超低客诉·口碑好货"), "15.5"),
            ("玉米（带壳玉米）", 500, ("7cm以上",), "15.2"),
            ("新鲜玉米（带壳）部分缺粒瘪粒介意勿拍", 400, ("长14-17cm", "基地直采"), "15.9"),
            ("甜玉米带壳", 300, ("长14-17cm",), "10"),
        ]
        labels = ["综合排序", "筛选"]
        for i, (name, sales, badges, price) in enumerate(cards, 1):
            labels.extend((f"{name} 普通", "普通", f"月售{sales}+", *badges,
                           "10斤", f"¥{price}", f"示例店{i}", "进店"))
        products = [Product.from_card(card) for card in locate_cards(tuple(labels))]
        self.assertEqual([product.sales for product in products], [4000, 1000, 900, 500, 400, 300])
        options = choices(line, products, round_up=True)
        self.assertEqual([option.packs[0].product.sales for option in options], [500, 900, 400, 1000, 4000])
        self.assertEqual(options[0].total, D("15.20"))
        for title in ("玉米粒 普通", "玉米淀粉 普通", "玉米笋 普通", "甜玉米带壳 优质"):
            self.assertFalse(matches(line, title, title.split()[-1]))

    def test_scallion_quality_and_size_badges_are_distinct_from_the_title(self):
        line = {"query": "小葱", "qty": "0.5", "unit": "斤", "category": "客用餐"}
        labels = ("白头香葱水洗（自加工） 优质", "优质", "未知产地标签", "白头", "瑕疵率<5%", "月售1.1万+",
                  "带根", "中&细", "粗细不均", "回购率超70%同类品", "0.5斤", "¥2.54", "自营")
        product = Product.from_card(locate_cards(labels)[0])
        self.assertTrue(matches(line, product.name, product.quality))
        (offer,) = choices(line, [product], round_up=True)
        self.assertEqual((product.sales, offer.total), (11000, D("2.54")))
        self.assertFalse(matches(line, "大葱 优质", "优质"))
        self.assertFalse(matches(line, "香葱 普通", "普通"))

    def test_explicit_bag_count_uses_the_whole_bag_price(self):
        line = {"query": "小馒头", "qty": "6", "unit": "袋", "category": "客用餐", "spec": "48个/袋"}
        labels = ("小馒头 优质", "优质", "月售500+", "48个×1袋", "¥12/袋", "示例商户", "进店")
        (card,) = locate_cards(labels)
        product = Product.from_card(card)
        (option,) = choices(line, [product, replace(product, spec="24个/袋", sales=800)], round_up=True)
        self.assertEqual(option.quantities, {product.sku: 6})
        self.assertEqual(option.total, D(72))

    def test_an_order_can_allow_ungraded_without_weakening_the_pack_requirement(self):
        line = {"query": "小馒头", "qty": "6", "unit": "袋", "category": "客用餐", "spec": "48个/袋"}
        texts = ("小馒头", "月售60+", "单包约48个", "非真空", "¥", "9.5-42", "选规格", "示例商户", "进店")
        (card,) = locate_cards(texts)
        self.assertEqual(texts[card.spec_index], "选规格")
        self.assertFalse(matches(line, card.name, card.card.quality))
        approved = dict(line, allow_ungraded=True)
        self.assertTrue(matches(approved, card.name, card.card.quality))
        self.assertFalse(matches(approved, card.name, "普通"))
        labels = ("小馒头", "月售60+", "48个×6袋", "¥42", "示例商户", "进店")
        (expanded,) = locate_cards(labels)
        product = Product.from_card(expanded)
        (offer,) = choices(approved, [product], round_up=True)
        self.assertEqual((offer.supplied("袋"), offer.total), (6, D(42)))
        self.assertEqual(choices(dict(approved, spec="24个/袋"), [product], round_up=True), [])

    def test_best_effort_prefers_an_exact_pack_and_accepts_a_verified_alternative(self):
        line = {"query": "小馒头", "qty": "6", "unit": "袋", "category": "客用餐",
                "spec": "48个/袋", "best_effort": True}
        exact = Product("小馒头 普通", "甲", "48个/袋", D(1), "袋", D(12), sales=100, quality="普通")
        alternative = Product("小馒头 优质", "乙", "500g", D(500), "g", D(8), sales=200, quality="优质")
        (preferred,) = choices(line, [alternative, exact], round_up=True)
        self.assertEqual(preferred.quantities, {exact.sku: 6})
        (fallback,) = choices(line, [alternative], round_up=True)
        self.assertEqual((fallback.supplied_for(line), fallback.total), (6, D(48)))
        self.assertFalse(choices(line, [replace(alternative, name="花卷 优质")], round_up=True))

    def test_best_effort_selects_one_pack_size_even_when_two_sizes_could_mix(self):
        line = dict(self.line, qty="8", category="员工餐", best_effort=True)
        five = replace(self.five, sales=200, quality="普通")
        three = replace(five, spec="3斤", size=D(3), price=D(6))
        (option,) = choices(line, [five, three], round_up=True)
        self.assertEqual(option.quantities, {three.sku: 3})

    def test_best_effort_prefers_quality_but_accepts_ungraded_or_other_quality(self):
        line = dict(self.line, qty="5", category="客用餐", best_effort=True)
        preferred = replace(self.five, quality="优质", supplier="甲", sales=200, price=D("12"))
        ungraded = replace(self.five, quality="", supplier="乙", sales=300, price=D("9"))
        other = replace(self.five, quality="普通", supplier="丙", sales=250, price=D("10"))
        options = choices(line, [ungraded, other, preferred], round_up=True)
        self.assertEqual(options[0].packs[0].product.quality, "优质")
        self.assertEqual(choices(line, [ungraded], round_up=True)[0].packs[0].product.quality, "")
        self.assertEqual(choices(line, [other], round_up=True)[0].packs[0].product.quality, "普通")

    def test_branded_condiments_and_explicit_per_bag_weight(self):
        line = {"query": "海天上等蚝油700g", "category": "客用餐", "best_effort": True}
        self.assertTrue(matches(line, "[海天]上等蚝油700g", ""))
        self.assertFalse(matches(line, "[海天]上等蚝油1kg", ""))
        self.assertFalse(matches(line, "[其他]上等蚝油700g", ""))
        dish = {"query": "外婆菜", "qty": "6", "unit": "斤", "category": "员工餐", "best_effort": True}
        self.assertTrue(matches(dish, "湘西外婆菜200g/袋", ""))
        self.assertFalse(matches(dish, "湘西外婆菜肉末200g/袋", ""))
        product = Product("湘西外婆菜200g/袋", "甲", "10袋", D(10), "袋", D(15), sales=300)
        self.assertEqual(product.size_for(dish), 4)
        self.assertIsNone(replace(product, name="湘西外婆菜200g/袋或250g/袋").size_for(dish))
        self.assertEqual(choices(dish, [product], round_up=True)[0].quantities[product.sku], 2)

    def test_ocr_ungraded_bottles_and_single_bag_require_bound_price_and_seller(self):
        words = [(346,470,"[海天]上等蚝油700g"),(346,530,"月售800+"),
                 (346,620,"12瓶¥63.24"),(600,620,"¥5.27/瓶"),(346,720,"示例商户进店")]
        (card,) = visual_cards(words, 1080, allow_ungraded=True)
        self.assertEqual((card.products[0].spec, card.products[0].price), ("12瓶", D("63.24")))
        single = [(346,470,"湘西外婆菜200g/袋"),(346,530,"月售300+"),
                  (346,620,"1袋¥1.73"),(346,720,"示例商户进店")]
        (card,) = visual_cards(single, 1080, allow_ungraded=True)
        self.assertEqual((card.products[0].spec, card.products[0].price), ("1袋", D("1.73")))
        (card,) = visual_cards(words[:-1], 1080, allow_ungraded=True)
        self.assertEqual(card.products, ())

    def test_best_effort_prefers_the_requested_rice_weight_in_equivalent_units(self):
        line = {"query": "大米", "qty": "1", "unit": "袋", "category": "员工餐",
                "spec": "25kg/袋", "best_effort": True}
        requested = Product("大米", "甲", "50斤", D(50), "斤", D(100), sales=200)
        smaller = replace(requested, supplier="乙", spec="20斤", size=D(20), price=D(75), sales=300)
        (option,) = choices(line, [smaller, requested], round_up=True)
        self.assertEqual(option.quantities, {requested.sku: 1})

    def test_rice_cards_read_the_bag_price_and_skip_grouped_suppliers(self):
        labels = ("综合排序", "销量", "价格", "[射阳大米]射阳大米「蟹田稻」25kg", "月售30+", "软",
                  "50斤", "¥104.62", "¥2.09/斤", "全部4个供应商报价", "[农垦]南粳5055大米25kg", "月售100+",
                  "软", "50斤", "¥119.9", "¥2.4/斤", "五常市优米君直营店", "进店")
        grouped, available = locate_cards(labels)
        self.assertEqual(grouped.supplier, "")
        product = Product.from_card(available)
        self.assertEqual((product.supplier, product.price), ("五常市优米君直营店", D("119.9")))
        line = {"query": "大米", "category": "员工餐", "best_effort": True}
        self.assertTrue(matches(line, product.name, ""))
        self.assertFalse(matches(line, "东北糯米大米25kg", ""))

    def test_self_sold_long_grain_rice_can_be_picked_after_the_service_badge(self):
        name = "[快驴·云羚]经典东北长粒香米25kg 劲道不回生 性价比高"
        labels = (name, "月售1万+", "有嚼劲", "700+门店常回购", "50斤", "¥", "119.9", "¥2.4/斤",
                  "3件满折后¥118.71", "不满意免费退", "自营", "满3件9.9折")
        (card,) = locate_cards(labels)
        product = Product.from_card(card)
        line = {"query": "大米", "category": "员工餐", "best_effort": True}
        self.assertTrue(matches(line, product.name, product.quality))
        self.assertEqual((product.supplier, product.price), ("自营", D("119.9")))
        (after_add,) = locate_cards(labels[:8] + ("1",) + labels[8:])
        self.assertEqual(Product.from_card(after_add), product)

    def test_ranked_cards_can_distinguish_the_same_cart_description_by_sales(self):
        line = {**self.line, "category": "员工餐", "qty": "10"}
        higher = replace(self.five, quality="普通", sales=1000, price=D("9"))
        lower = replace(higher, sales=800, price=D("8"))
        options = choices(line, [higher, lower], round_up=True)
        self.assertEqual([option.packs[0].product.sales for option in options], [800, 1000])
        with self.assertRaisesRegex(ValueError, "同销量"):
            choices(line, [higher, replace(lower, sales=1000)], round_up=True)

    def test_ocr_accepts_an_explicit_quality_on_a_separate_line(self):
        words = [(346, 470, "小香葱(高品质)"), (346, 530, "优质"), (346, 596, "优质|白头|瑕疵率<5%"),
                 (347, 662, "月售20+|长26-30cm"), (348, 752, "1斤¥6/斤"), (620, 750, "共¥6"),
                 (356, 830, "示例商户进店")]
        (card,) = visual_cards(words, 1080)
        (product,) = card.products
        self.assertEqual((product.name, product.quality, product.sales, product.price),
                         ("小香葱(高品质) 优质", "优质", 20, D(6)))

    def test_ocr_checks_the_displayed_bag_price_against_the_same_rows_rate(self):
        words = [(349, 775, "[农垦]南梗5055大米25kg"), (348, 845, "月售100+|软"),
                 (348, 941, "50斤¥119·9"), (599, 940, "¥2.4/斤"), (356, 1031, "五常市优米君直营店进店>")]
        (card,) = visual_cards(words, 1080, allow_ungraded=True)
        ((product, row),) = card.rows
        self.assertEqual((product.spec, product.price, row), ("50斤", D("119.9"), 941))
        words[-2] = (599, 940, "¥2.5/斤")
        self.assertFalse(visual_cards(words, 1080, allow_ungraded=True)[0].rows)

    def test_corn_expanded_card_preserves_promoted_packs_and_hidden_supplier(self):
        line = {"query": "玉米", "qty": "10", "unit": "斤", "category": "员工餐"}
        labels = (
            "甜玉米/台玉米带壳（自加工） 普通", "普通", "月售4000+", "不区分",
            "3斤", "¥1.88/斤", "共¥5.64", "自营", "特价限20袋",
            "5斤", "¥1.85/斤", "共¥9.25", "自营", "特价限20袋", "收起",
            "甜玉米带壳 普通", "普通", "月售1000+", "不区分",
            "10斤", "¥1.52/斤", "共¥15.19", "秒杀限5袋", "收起",
        )
        first, second, unnamed = locate_cards(labels)
        self.assertEqual([(card.card.spec, card.supplier) for card in (first, second)], [("3斤", "自营"), ("5斤", "自营")])
        self.assertIsNone(Product.from_card(unnamed))
        self.assertEqual(labels[unnamed.end_index], "收起")
        products = [Product.from_card(first), Product.from_card(second), Product.from_card(unnamed, compare_only=True)]
        options = choices(line, products, round_up=True)
        self.assertEqual(options[0].total, D("15.19"))
        self.assertEqual(options[1].total, D("18.50"))
        selected, message = automatic_choice(line, options)
        self.assertIsNone(selected)
        self.assertIn("未展示商户", message)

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

"""购物车满赠提示不能变成购买份数或拼屏商品。"""
from decimal import Decimal
from unittest import TestCase
from unittest.mock import Mock

from purchase.agent.cart import cart_rows
from purchase.android import Node, PACKAGE, Screen
from purchase.cart_screen import _cart_gifts, _without_cart_gifts, cart_view, read_full_cart
from purchase.device import Frame, Review


def text(value, y=1515, kind="TextView"):
    return Node(value, (168, y, 873, y + 48), kind)


def reward(*parts):
    return (text("满赠", 1401), text("已满49元已获得以下赠品，再买14.68元可获得[松茸蚝油625gx2]", 1401),
            text("去凑单", 1401), text("\ue008", 1401), text("已获赠品"),
            *map(text, parts), text("\ue008"))


def frame(nodes):
    return Frame(Screen(PACKAGE, tuple(n.text for n in nodes), len(nodes), nodes), 1080, 2340)


GIFT = reward("[海天]松茸蚝油625g 625g/瓶", "x1")
PEPPER = (text("螺丝椒 普通", 1100), text("3斤", 1170), text("¥7.14/袋", 1260),
          text("2", 1260, "EditText"))
SAUCE = (text("[海天]金标生抽500ml", 1608), text("12瓶", 1680), text("|", 1680),
         text("¥6.19/瓶", 1680), text("\ue007", 1680), text("仅剩3箱", 1680),
         text("¥", 1743), text("74.32", 1743), text("/箱", 1743), text("1", 1743, "EditText"))


class GiftCartTests(TestCase):
    def test_conditional_reward_is_not_a_cart_item_or_acquired_gift(self):
        offer = (text("满赠", 1401), text("满20元可获得以下赠品，还差10.25元", 1401),
                 text("去凑单", 1401), text("\ue008", 1401), text("凑单可赠"),
                 text("生鲜面条0.5kg/袋"), text("x1"), text("\ue008"))
        self.assertEqual(cart_rows(PEPPER + offer + SAUCE), cart_rows(PEPPER + SAUCE))
        self.assertEqual(_cart_gifts(offer)[1], ())

    def test_real_gift_before_eighth_purchased_item(self):
        before = tuple(n for i in range(6) for n in
                       (text("其他商品" + str(i)), text("1斤"), text("¥2/袋"), text("1", 1500, "EditText")))
        rows = cart_rows(before + PEPPER + GIFT + SAUCE)
        self.assertEqual(len(rows), 8)
        self.assertEqual([(r.name, r.spec, r.count, r.price) for r in rows[-2:]], [
            ("螺丝椒 普通", "3斤", 2, Decimal("7.14")),
            ("[海天]金标生抽500ml", "12瓶", 1, Decimal("74.32"))])

    def test_split_gift_and_end_of_list_keep_paid_product_of_same_name(self):
        paid = (text("[海天]松茸蚝油625g", 1608), text("625g/瓶", 1680), text("¥8/瓶", 1743),
                text("2", 1743, "EditText"))
        for parts in (("625g/瓶", "×1"), ("625g/瓶x2",), ("625g/瓶", "x", "1")):
            gift = reward("[海天]松茸蚝油625g", *parts)
            self.assertEqual(cart_rows(gift + paid + gift), cart_rows(paid))

    def test_gift_needs_static_same_line_tag_and_quantity(self):
        for row in ((text("满赠"), text("普通商品625g"), text("x1")),
                    (text("已获赠品"), text("普通商品625g"), text("x1", 1670)),
                    (text("已获赠品"), text("普通商品625g"), text("¥8/瓶"), text("x1")),
                    (text("已获赠品"), text("普通商品625g"), text("1", 1515, "EditText")),
                    (text("赠品装蚝油"), text("1瓶"), text("x1"))):
            self.assertEqual(_without_cart_gifts(row), row)
        with self.assertRaisesRegex(Review, "读到 0 个规格"):
            cart_rows(PEPPER + (text("无标识商品"), text("x1")) + SAUCE)
        with self.assertRaisesRegex(Review, "读到 2 个规格"):
            cart_rows(PEPPER + GIFT + (text("未读完商品"), text("2袋")) + SAUCE)

    def test_full_cart_preserves_totals_and_page_overlap(self):
        header = (text("购物车", 40), text("管理", 80))
        vendor = (text("供应商：甲店", 120),)
        end = (text("猜你喜欢", 1950),)
        complete = header + vendor + PEPPER + GIFT + SAUCE
        view = cart_view(frame(complete + (text("共3件商品"),) + end), "演练店")
        self.assertEqual([r.count for r in view.rows], [2, 1])
        with self.assertRaisesRegex(Review, "总件数"):
            cart_view(frame(complete + (text("共4件商品"),) + end), "演练店")
        head, tail = frame(header + vendor + PEPPER + GIFT), frame(header + PEPPER + GIFT + SAUCE + end)
        self.assertEqual(read_full_cart(head, "演练店", (), Mock(side_effect=[head, tail, head])), view)

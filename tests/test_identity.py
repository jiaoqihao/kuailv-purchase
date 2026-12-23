from dataclasses import replace
from decimal import Decimal
import sqlite3
from unittest import TestCase
from PIL import Image

from purchase.agent.catalog import Catalog
from purchase.agent.cart import current_offer
from purchase.agent.checkpoint import initialize
from purchase.agent.identity import identifier, matches_row, same_product, same_title, substantiate
from purchase.agent.observation import Observation
from purchase.android import PACKAGE, Node, Screen
from purchase.cart_screen import CartRow
from purchase.device import Frame, Review


def offer(title="青苹果", pack="5斤", price="11.99", supplier="甲店", sales="月售100+", quantity=0):
    return dict(title=title, package=pack, sale_price=price, supplier=supplier, monthly_sales=sales,
                stock="available", quality="优质", evidence=list(range(6)), promotion="", quantity=quantity,
                box=[0, 290, 1080, 1300], actions={}, index=0, product_id="", spec_id="")


def seen_offer(card, offset=0, price=None):
    def node(label, x, y):
        return Node(label, (x, y+offset, x+50, y+offset+40), "TextView")
    nodes = (node(card["title"], 350, 500), node(card["monthly_sales"], 320, 640),
             node(card["package"], 380, 810), node("共¥"+(price or card["sale_price"]), 660, 811),
             node(card["supplier"], 400, 1020), node("＋", 920, 810))
    return Observation("obs" + str(offset), "digest", Frame(Screen(PACKAGE, tuple(n.text for n in nodes),
        len(nodes), nodes), 1080, 2340), Image.new("RGB", (1080, 2340)),
        dict(page="results", cards=[card], targets={}))


class IdentityTests(TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        initialize(self.db)
        self.catalog = Catalog(self.db, "order", {"item_code": "item"})

    def test_stable_id_and_sales_ambiguity(self):
        a, b = offer(), offer(sales="月售200+")
        self.assertNotEqual(identifier("o", "c", a), identifier("o", "c", b))
        self.assertFalse(same_product(a, b))
        for v in (a, b):
            v.update(product_id="P123", spec_id="S5")
        self.assertTrue(same_product(a, b))
        with self.assertRaisesRegex(Review, "编号"):
            substantiate(seen_offer(a), a)
        self.assertFalse(same_product(a, dict(b, supplier="乙")))
        self.assertFalse(same_product(a, dict(b, spec_id="S6")))

    def test_relocated_unique_and_stale_reference(self):
        a = seen_offer(offer())
        b = seen_offer(offer(), 80)
        self.catalog.collect(a, "苹果")
        key, = self.catalog.cards
        self.catalog.collect(b, "青苹果")
        self.assertEqual(len(self.catalog.cards), 1)
        self.assertEqual(self.catalog.locate(key, b)["plus"], [945, 910])
        self.assertEqual(len(self.catalog.cards[key]["observations"]), 2)
        for bad in ("invented", "P999"):
            with self.assertRaises(Review):
                self.catalog.locate(bad, b)
        with self.assertRaises(Review):
            self.catalog.locate(key, a)
        c = seen_offer(offer(price="13"))
        self.catalog.selected = {"candidate_id": key}
        self.catalog.collect(c, "苹果")
        self.assertIsNone(self.catalog.selected)
        self.assertEqual(self.catalog.cards[key]["sale_price"], "13")
        c.view["cards"][0]["stock"] = "sold_out"
        self.catalog.collect(c, "苹果")
        self.assertFalse(self.catalog.short())

    def test_same_card_title_and_tag_are_separated_using_its_sales_row(self):
        card = offer(title="脐橙", pack="20斤", price="81.33", supplier="自营", sales="月售1000+")
        seen = seen_offer(card)
        original = seen.frame.nodes
        tag = Node("脐橙", (880, 640, 965, 680), "TextView")
        other_title = Node("脐橙", (345, 1050, 450, 1100), "TextView")
        other_sales = Node("月售30+", (345, 1120, 495, 1160), "TextView")
        nodes = (*original, tag, other_title, other_sales)
        seen.frame = replace(seen.frame, page=replace(seen.frame.page, nodes=nodes))
        card["evidence"] = list(range(len(original) + 1))
        self.assertEqual(substantiate(seen, card)["title_index"], 0)
        with self.assertRaisesRegex(Review, "标题未唯一定位"):
            substantiate(seen, dict(card, evidence=[1, 2, 3, 4, 5, 6]))
        with self.assertRaisesRegex(Review, "唯一的包装行"):
            substantiate(seen, dict(card, monthly_sales="月售30+", evidence=[2, 3, 4, 5, 7, 8]))

    def test_control_reorder_no_grade_and_missing_supplier(self):
        c = dict(offer(supplier=""), quality="")
        o = seen_offer(c)
        o.frame = replace(o.frame, page=replace(o.frame.page, nodes=tuple(reversed(o.frame.nodes))))
        self.assertEqual(substantiate(o, c)["sale_price"], "11.99")
        for k in (dict(c, sale_price="8.8"), dict(c, product_id="9"),
                  dict(c, title="青苹…"), dict(c, stock="sold_out"), dict(c, supplier="虚构")):
            with self.assertRaises(Review):
                substantiate(o, k)

    def test_post_click_can_recheck_same_offer_when_supplier_collapses(self):
        original = offer(title="西红柿原包小果 普通", supplier="好菜源", price="9.2")
        verified = substantiate(seen_offer(original), original)
        after = seen_offer(dict(original, supplier=""))
        self.assertEqual(current_offer(after, verified, after_click=True)["supplier"], "好菜源")
        with self.assertRaisesRegex(Review, "商户没有观察证据"):
            current_offer(after, verified)
        changed = seen_offer(dict(original, supplier=""), price="9.8")
        with self.assertRaisesRegex(Review, "整包价"):
            current_offer(changed, verified, after_click=True)
        after.image.paste("white", (0, 500, 250, 700))
        with self.assertRaisesRegex(Review, "商品图"):
            current_offer(after, verified, after_click=True)

    def test_never_infer_from_name_alone(self):
        a = offer(title="[品牌·甲]青苹果")
        row = CartRow("[甲]青苹果", "", "5斤", 2, Decimal("11.99"))
        self.assertTrue(same_title(a["title"], "青苹果"))
        self.assertFalse(matches_row(a, row))
        self.assertTrue(matches_row(a, row, clicked=True))
        self.assertFalse(matches_row(a, replace(row, price=Decimal("9")), clicked=True))
        self.assertFalse(matches_row(a, replace(row, supplier="乙店"), clicked=True))
        self.assertFalse(matches_row(a, replace(row, spec="6斤"), clicked=True))

    def test_cart_display_packaging_name_requires_matching_receipt_evidence(self):
        card = offer(title="油菜(中颗) 普通", pack="3斤", price="12.66", supplier="")
        row = CartRow("油菜原包 普通", "", "3斤", 2, Decimal("12.66"))
        self.assertTrue(matches_row(card, row, clicked=True))
        self.assertFalse(matches_row(card, row))
        for changed in (replace(row, name="油菜原包 优质"), replace(row, name="小白菜原包 普通"),
                        replace(row, price=Decimal("10")), replace(row, spec="4斤")):
            self.assertFalse(matches_row(card, changed, clicked=True))

    def test_exclude_unavailable_reference_and_ambiguity(self):
        seen = seen_offer(offer())
        seen.view["cards"].append(offer())
        self.catalog.collect(seen, "同名")
        self.assertFalse(self.catalog.short())
        card = offer()
        s = seen_offer(card)
        s.frame = replace(s.frame, page=replace(s.frame.page, nodes=s.frame.nodes+(
            Node("共¥11.99", (720, 810, 770, 852), "TextView"),)))
        with self.assertRaises(Review):
            substantiate(s, card)

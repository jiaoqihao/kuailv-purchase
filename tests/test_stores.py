import json
import unittest

from purchase.android import PACKAGE, Node, Screen
from purchase.stores import store_check


def page(*labels: str) -> Screen:
    nodes = tuple(Node(text, (0, 0, 100, 30), "TextView") for text in labels)
    return Screen(PACKAGE, labels, len(labels), nodes)


class StoreCheckTests(unittest.TestCase):
    def test_binding_and_package_required(self):
        self.assertEqual(store_check(page("当前门店：甲店"), "　")["status"], "unbound")
        other = Screen(PACKAGE + ".other", ("当前门店：甲店",), 1)
        self.assertEqual(store_check(other, "甲店")["status"], "unknown")

    def test_exact_current_name(self):
        for label in ("当前门店：甲店（新区）", " 当前店铺 : 甲店(新区) "):
            with self.subTest(label=label):
                result = store_check(page("购物车", label, label), "甲店（新区）")
                self.assertEqual(result["status"], "match")
                self.assertEqual(set(result), {"status", "message"})
        text_only = Screen(PACKAGE, ("当前店铺：甲店",), 1)
        self.assertEqual(store_check(text_only, "甲店")["status"], "match")

    def test_selection_overrides_previous_cart(self):
        for title in ("选择收货地址", "请选择门店", "选择 店铺", "切换收货地址"):
            with self.subTest(title=title):
                overlay = page("购物车", "当前门店：甲店", "去结算", title, "甲店", "乙店", "丙店")
                self.assertEqual(store_check(overlay, "甲店")["status"], "selection")
        nodes_only = Screen(PACKAGE, ("当前门店：甲店",), 2, page("选择收货地址").nodes)
        self.assertEqual(store_check(nodes_only, "甲店")["status"], "selection")

    def test_no_match_from_products_addresses_or_partial_labels(self):
        for labels in [
            ("商品详情", "甲店", "月售500+", "¥18"),
            ("推荐商品", "甲店专用", "本品适用当前门店：甲店"),
            ("配送至：甲店", "当前地址：甲店", "甲店", "购物车"),
            ("当前门店：", "甲店"),
            ("当前店铺：甲店…",),
            ("当前门店：未选择",),
            ("当前门店：甲店\n收货人 张某",),
            (),
        ]:
            with self.subTest(labels=labels):
                self.assertEqual(store_check(page(*labels), "甲店")["status"], "unknown")
        hint = Screen(PACKAGE, ("当前门店：甲店",), 2, page("推荐商品").nodes)
        self.assertEqual(store_check(hint, "甲店")["status"], "unknown")

    def test_conflicting_or_longer_name(self):
        for labels in [("当前门店：甲店新区分店",), ("当前店铺：乙店",), ("当前门店：甲店", "当前店铺：乙店")]:
            with self.subTest(labels=labels):
                self.assertEqual(store_check(page(*labels), "甲店")["status"], "conflict")

    def test_never_echo_names_or_contacts(self):
        address = "测试路123号 13800138000"
        for labels in [("当前门店：" + address,), ("选择收货地址", address), ("当前门店：甲店",)]:
            result = store_check(page(*labels), "甲店")
            public = json.dumps(result, ensure_ascii=False)
            for private in ("测试路", "13800138000", "甲店"):
                self.assertNotIn(private, public)
        self.assertEqual(store_check(page("当前门店：" + address), address)["status"], "unknown")


if __name__ == "__main__":
    unittest.main()

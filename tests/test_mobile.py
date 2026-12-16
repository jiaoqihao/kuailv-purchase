import unittest
from dataclasses import replace
from io import BytesIO
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from purchase import android
from purchase.android import Node, Screen, PACKAGE
from purchase.cart_screen import cart_view, read_full_cart
from purchase.device import Frame, Review, UsbDevice
from purchase.mobile import MobileShop
from purchase.plus import plus_centers
from purchase.simulation import VirtualDevice
from purchase.stores import picker_target


def frame(*labels):
    nodes = tuple(
        Node(text, (80, 100 + i * 60, 375, 148 + i * 60), "TextView") for i, text in enumerate(labels)
    )
    return Frame(Screen(PACKAGE, labels, len(nodes), nodes), 1080, 2340)


def symbol(width, row, kind="plus", xs=(0.93,)):
    image = Image.new("RGB", (width, width * 2), "white")
    draw = ImageDraw.Draw(image)
    r = round(width * 0.032)
    for x in xs:
        cx = round(width * x)
        color = (255, 76, 28) if kind != "gray" else (150, 150, 150)
        draw.ellipse((cx - r, row - r, cx + r, row + r), fill=color)
        if kind == "plain":
            continue
        draw.line((cx - r // 2, row, cx + r // 2, row), fill="white", width=max(3, r // 7))
        if kind != "minus":
            draw.line((cx, row - r // 2, cx, row + r // 2), fill="white", width=max(3, r // 7))
    return image


class ImageTests(unittest.TestCase):
    def test_plus_on_right_row_at_different_resolutions(self):
        for width in [440, 720, 1080, 1440]:
            with self.subTest(width=width):
                img = symbol(width, 500)
                self.assertEqual(plus_centers(img, 500), [(round(width * 0.93), 500)])
                self.assertFalse(plus_centers(img, 500 + round(width * 0.10)))

    def test_ambiguous_minus_sale_or_disabled_buttons(self):
        for kind in ("minus", "gray", "plain"):
            self.assertFalse(plus_centers(symbol(720, 500, kind), 500))
        self.assertEqual(len(plus_centers(symbol(720, 500, xs=(0.78, 0.93)), 500)), 2)

    def test_visual_fallback_rechecks_geometry_before_reserving(self):
        phone = VirtualDevice()
        shop = MobileShop(phone, phone.stores[0])
        shop.cart(switch=True)
        product = shop.search("小白菜")[0]
        real_capture = phone.capture

        def no_label():
            page = real_capture()
            return replace(
                page, page=replace(page.page, nodes=tuple(n for n in page.nodes if n.text != "＋"))
            )

        phone.capture = no_label
        y = next(n.center[1] for n in no_label().nodes if n.text == "5斤")
        phone.image = Mock(side_effect=[symbol(1080, y), symbol(1080, y, xs=(0.84,))])
        reserve = Mock()
        with self.assertRaisesRegex(Review, "位置"):
            shop.add_one("小白菜", product, reserve)
        reserve.assert_not_called()

    def test_icon_activation_uses_current_position(self):
        phone = VirtualDevice()
        shop = MobileShop(phone, phone.stores[0])
        shop.cart(switch=True)
        product = shop.search("小白菜")[1]
        real_capture = phone.capture

        def no_label():
            page = real_capture()
            return replace(
                page, page=replace(page.page, nodes=tuple(n for n in page.nodes if n.text != "＋"))
            )

        phone.capture = no_label
        y = next(n.center[1] for n in no_label().nodes if n.text == "10斤")
        phone.image = Mock(return_value=symbol(1080, y, xs=(1010 / 1080,)))
        reserve = Mock()
        shop.add_one("小白菜", product, reserve)
        reserve.assert_called_once()
        self.assertEqual(shop.cart().quantities, {product.sku: 1})


class CartReadingTests(unittest.TestCase):
    def test_scrolled_cart_requires_unique_overlap_and_returns_to_top(self):
        header = ("购物车", "管理")
        a = ("玉米", "5斤", "数量：3")
        b = ("小白菜", "10斤", "数量：1")
        c = ("胡萝卜", "2斤", "数量：5")
        head = frame(*header, "供应商：甲店", *a, *b)
        tail = frame(*header, *b, *c, "猜你喜欢", "推荐商品")
        scroll = Mock(side_effect=[head, head, tail, head])
        cart = read_full_cart(tail, "演练店", (), scroll)
        self.assertEqual([r.name for r in cart.rows], ["玉米", "小白菜", "胡萝卜"])
        self.assertEqual([c.args[0] for c in scroll.call_args_list], [False, False, True, False])
        for broken in [
            frame(*header, *c, "猜你喜欢"),
            frame(*header, *b[:-1], "数量：2", *c, "猜你喜欢"),
        ]:
            with self.assertRaisesRegex(Review, "重叠"):
                read_full_cart(head, "演练店", (), Mock(side_effect=[head, broken]))

    def test_reuse_only_the_verified_full_address(self):
        address = "示例街道十号楼二层厨房"
        cart = frame("\ue058", address, "\ue059", "管理", "购物车为空")
        picker = frame("\ue058", address, "\ue059", "管理", "选择收货地址", "\ue01c", "分",
                       "示例门店", "苏州市"+address+"（期望送达时间10:00）", "没有更多了")
        nodes = list(picker.nodes)
        nodes[5] = replace(nodes[5], bounds=(10, 410, 50, 470))
        picker = replace(picker, page=replace(picker.page, nodes=tuple(nodes)))
        phone = Mock()
        shop = MobileShop(phone, "示例门店")
        with patch.object(shop, "_open_picker", return_value=picker) as open_picker, \
                patch.object(shop, "_read", return_value=cart):
            self.assertEqual(shop._ensure_store(cart, False), cart)
            self.assertEqual(shop._ensure_store(cart, False), cart)
            self.assertEqual(open_picker.call_count, 1)
            changed = frame("\ue058", "另一条街道二十号楼二层厨房", "\ue059", "管理", "购物车为空")
            open_picker.side_effect = RuntimeError("重新核实")
            with self.assertRaisesRegex(RuntimeError, "重新核实"):
                shop._ensure_store(changed, False)
            self.assertEqual(open_picker.call_count, 2)

    def test_hidden_vendor_only_uses_unique_order_evidence(self):
        from purchase.packing import sku_for
        from purchase.device import Review
        v=frame("购物车","管理","明天上午达","明天06:00-10:00送达","甘蓝圆白菜 普通",
                "5斤","|","¥0.77/斤","\\ue007","¥","3.85","/袋","1","同行都在买")
        nodes=list(v.nodes)
        nodes[-2]=replace(nodes[-2],kind="EditText")
        v=replace(v,page=replace(v.page,nodes=tuple(nodes)))
        key=sku_for("甘蓝圆白菜 普通","商户甲","5斤")
        other=sku_for("甘蓝圆白菜 普通","商户乙","5斤")
        for proof in [{}, {key:("商户甲","4.00")}, {key:("商户甲","3.85"),other:("商户乙","3.85")}]:
            with self.assertRaises(Review):
                cart_view(v,"甲店",evidence=proof)
        result=cart_view(v,"甲店",evidence={key:("商户甲","3.85")})
        self.assertEqual(result.quantities,{key:1})
        self.assertEqual(str(result.rows[0].price),"3.85")

    def test_empty_with_recommendations(self):
        v = frame(
            "购物车为空，快来选购吧", "去选购", "同行都在买", "供应商：示例甲", "小白菜", "5斤", "×2"
        )
        self.assertEqual(cart_view(v, "甲店").rows, ())

    def test_cart_under_one_supplier(self):
        v = frame(
            "购物车",
            "管理",
            "示例供应商甲",
            "进店",
            "小白菜 普通",
            "规格：10斤",
            "¥18.50",
            "-",
            "1",
            "+",
            "红薯",
            "5斤",
            "×2",
            "共3件商品",
            "去结算",
        )
        rows = cart_view(v, "甲店").rows
        self.assertEqual(
            [(row.name, row.spec, row.count) for row in rows],
            [("小白菜 普通", "10斤", 1), ("红薯", "5斤", 2)],
        )

    def test_incomplete_or_conflicting_cart(self):
        for vals in [
            ("购物车", "管理", "小白菜", "5斤", "数量：2", "猜你喜欢"),
            ("购物车", "管理", "供应商：甲", "小白菜", "5斤", "×1"),
            ("购物车", "管理", "供应商：甲", "小白菜", "5斤", "×2", "共1件商品"),
            ("购物车", "管理", "供应商：甲", "小白菜", "5斤", "×2", "苹果", "5斤", "猜你喜欢"),
            (
                "购物车",
                "管理",
                "供应商：甲",
                "小白菜",
                "5斤",
                "×1",
                "小白菜",
                "5斤",
                "×2",
                "猜你喜欢",
            ),
            ("购物车", "管理", "购物车为空", "小白菜", "5斤", "×1", "猜你喜欢"),
        ]:
            with self.subTest(vals=vals), self.assertRaises(Review):
                cart_view(frame(*vals), "甲店")

    def test_picker_active_marker_must_belong_to_unique_full_name(self):
        phone = VirtualDevice()
        phone.state = "picker"
        page = phone.capture().page
        self.assertTrue(picker_target(page, phone.current)[1])
        self.assertFalse(picker_target(page, phone.stores[0])[1])
        self.assertIsNone(picker_target(page, "示例")[0])
        phone.stores.append(phone.current)
        self.assertIsNone(picker_target(phone.capture().page, phone.current)[0])

    def test_address_modal_cannot_expose_old_cart_as_active(self):
        phone = VirtualDevice()
        phone.state = "picker"
        phone._cart = Mock()
        original = phone.capture

        def stale():
            snap = original()
            if phone.state == "picker":
                nodes = snap.nodes + frame("购物车为空", "当前门店：示例东店").nodes
                return replace(snap, page=replace(snap.page, nodes=nodes))
            return snap

        phone.capture = stale
        with self.assertRaisesRegex(Review, "选中"):
            MobileShop(phone, phone.stores[0]).cart()
        self.assertFalse(phone.trace)

    def test_foreground_and_checkout_interlocks(self):
        device = Mock()
        for snap in [
            frame("确认订单", "提交订单"),
            frame("收银台", "支付订单"),
            Frame(Screen("com.other", (), 0), 1000, 2000),
        ]:
            device.capture.return_value = snap
            with self.subTest(snap=snap), self.assertRaises(Review):
                MobileShop(device, "甲店").cart(switch=True)
        device.tap.assert_not_called()


class UsbAdapterTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.ui = self.api.connect_usb.return_value
        self.ui.window_size.return_value = (1080, 2340)
        self.ui.dump_hierarchy.return_value = (
            '<hierarchy><node package="' + PACKAGE + '" text="演练"/></hierarchy>'
        )
        self.enterContext(patch.dict("sys.modules", {"uiautomator2": self.api}))
        self.enterContext(patch.object(android, "_executable", return_value="adb"))
        self.fg = self.enterContext(patch.object(android, "_check_foreground"))
        self.read = self.enterContext(patch.object(android, "_read", return_value=b"unit-usb-id\n"))
        self.enterContext(patch("purchase.device.time.sleep"))
        self.device = UsbDevice()

    def test_usb_only_tap_sent_once_and_bound_to_selected_device(self):
        self.device.tap((91, 431))
        self.read.assert_called_with("adb", "-s", "unit-usb-id", "shell", "input", "tap", "91", "431")
        self.assertEqual(self.device.capture().page.package, PACKAGE)
        self.read.return_value = b"other-usb-id"
        with self.assertRaises(Review):
            self.device.tap((91, 431))
        calls = [c for c in self.read.call_args_list if "tap" in c.args]
        self.assertEqual(len(calls), 1)

    def test_screen_geometry_and_input(self):
        self.ui.return_value.count = 1
        self.ui.return_value.info = {"password": False}
        self.device.enter_query("红千禧果（小番茄）")
        self.ui.return_value.set_text.assert_called_once_with("红千禧果（小番茄）", timeout=2)
        self.ui.return_value.info = {"password": True}
        with self.assertRaises(Review):
            self.device.enter_query("番茄")
        self.ui.window_size.return_value = (2340, 1080)
        with self.assertRaises(Review):
            self.device.capture()
        with self.assertRaises(Review):
            self.device.tap((1080, 99))

    def test_screenshot_is_converted_to_rgb_in_memory(self):
        buf = BytesIO()
        Image.new("RGBA", (1080, 2340)).save(buf, "PNG")
        self.read.side_effect = [b"unit-usb-id", buf.getvalue(), b"unit-usb-id"]
        self.assertEqual(self.device.image().mode, "RGB")

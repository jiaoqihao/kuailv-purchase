"""同一款商品从搜索到回读的故障注入和重启测试，均在模拟手机上操作。"""

from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest

from purchase.autocart import CartWorkflow, device_lock
from purchase.device import Review
from purchase.plan import bind, open_db
from purchase.simulation import VirtualDevice, sample_plan
from workbench import Desk


class Fixture(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.phone = VirtualDevice()
        self.plan = sample_plan()
        self.store = self.plan["stores"][0]
        self.line = self.store["lines"][0]
        self.phone.current = self.store["app"]
        self.restart()

    def restart(self):
        self.db = open_db(self.directory / "demo.sqlite3")
        self.addCleanup(self.db.close)
        self.workflow = CartWorkflow(self.db, lambda: self.phone)

    def preview(self):
        return self.workflow.preview(self.plan, self.store, self.line)

    def step(self, draft, selected=None):
        return self.workflow.step(
            self.plan, self.store, self.line, draft["ticket"], selected or draft["selected"]
        )

    def pluses(self):
        return [t for t in self.phone.trace if t[0] == "plus"]


class RealFlowWithFakeUsb(Fixture):
    def test_combo_and_order_overlap_after_restart(self):
        draft = self.preview()
        self.assertFalse(self.pluses())
        self.assertTrue(any(t[0] == "expand" for t in self.phone.trace))
        option = draft["options"][1]
        self.assertEqual(option["total"], "27.8")
        part = self.step(draft, option["id"])
        self.assertEqual(part["status"], "next")
        self.assertEqual([r["confirmed"] for r in part["receipt"]], [1, 0])
        self.restart()
        draft = self.preview()
        self.assertEqual(draft["selected"], option["id"])
        self.assertEqual(len(draft["options"]), 1)
        result = self.step(draft)
        self.assertEqual(result["status"], "done")
        self.assertEqual([r["confirmed"] for r in result["receipt"]], [1, 1])
        self.assertEqual(len(self.pluses()), 2)
        self.plan["batch"] = "changed-export"
        self.line["row"] = 999
        self.assertEqual(self.preview()["status"], "already")
        self.line["qty"] = "20"
        with self.assertRaisesRegex(Review, "改变"):
            self.preview()
        self.assertEqual(len(self.pluses()), 2)

    def test_each_tap_must_match_confirmed_counts(self):
        draft = self.preview()
        selected = draft["selected"]
        for count in range(1, 6):
            draft = self.step(draft, selected)
            self.assertEqual(draft["receipt"][0]["confirmed"], count)
            self.assertEqual(draft["status"], "done" if count == 5 else "next")
        self.phone.counts.clear()
        with self.assertRaisesRegex(Review, "数量不符"):
            self.preview()
        self.assertEqual(len(self.pluses()), 5)

    def test_same_sku_preexisting_even_if_other_pack_selected(self):
        self.phone.counts[self.phone.catalog["小白菜"][0].sku] = 2
        with self.assertRaisesRegex(Review, "已有"):
            self.preview()
        self.assertEqual(sum(self.phone.counts.values()), 2)
        self.assertFalse(self.pluses())

    def test_unrelated_cart_goods_preserved(self):
        existing = self.phone.catalog["番茄"][0].sku
        self.phone.counts[existing] = 6
        draft = self.preview()
        self.step(draft)
        self.assertEqual(self.phone.counts[existing], 6)
        self.assertEqual(sum(self.phone.counts.values()), 7)

    def test_preexisting_after_review(self):
        draft = self.preview()
        self.phone.counts[self.phone.catalog["小白菜"][-1].sku] = 1
        with self.assertRaisesRegex(Review, "已有"):
            self.step(draft)
        self.assertFalse(self.pluses())

    def test_unbound_and_duplicate_do_not_touch_phone(self):
        self.store["app"] = ""
        with self.assertRaisesRegex(Review, "绑定"):
            self.preview()
        self.store["app"] = self.phone.current
        self.line["duplicate"] = True
        with self.assertRaisesRegex(Review, "多行"):
            self.preview()
        self.assertFalse(self.phone.trace)

    def test_wrong_store_during_execution_never_switches_back_silently(self):
        draft = self.preview()
        self.phone.current = self.phone.stores[1]
        with self.assertRaisesRegex(Review, "门店"):
            self.step(draft)
        self.assertFalse(self.pluses())

    def test_price_changed_on_another_supplier_requires_new_comparison(self):
        draft = self.preview()
        items = self.phone.catalog["小白菜"]
        items[0] = replace(items[0], price=Decimal("7.50"))
        with self.assertRaisesRegex(Review, "价格"):
            self.step(draft)
        self.assertFalse(self.pluses())

    def test_one_use_ticket_and_no_arbitrary_selection(self):
        draft = self.preview()
        with self.assertRaisesRegex(Review, "方案"):
            self.step(draft, "fake")
        with self.assertRaisesRegex(Review, "预览"):
            self.step(draft)
        draft = self.preview()
        with patch("purchase.autocart.time.monotonic", return_value=10**14):
            with self.assertRaisesRegex(Review, "过期"):
                self.step(draft)
        self.assertFalse(self.pluses())

    def test_changed_device_and_updated_binding(self):
        draft = self.preview()
        self.phone.identity = "another-phone"
        with self.assertRaisesRegex(Review, "手机"):
            self.step(draft)
        draft = self.preview()
        self.store["app"] = self.phone.stores[1]
        with self.assertRaisesRegex(Review, "门店"):
            self.step(draft)
        self.assertFalse(self.pluses())

    def test_partial_amount_is_not_read_as_success(self):
        old = self.phone.tap

        def double(point):
            old(point)
            if self.phone.trace[-1][0] == "plus":
                self.phone.counts[self.phone.trace[-1][1]] += 1

        self.phone.tap = double
        with self.assertRaisesRegex(Review, "不符"):
            self.step(self.preview())
        self.restart()
        with self.assertRaisesRegex(Review, "不符"):
            self.preview()
        self.assertEqual(len(self.pluses()), 1)

    def test_uncertain_tap_not_replayed_even_on_zero_count(self):
        old = self.phone.tap

        def timeout(point):
            if self.phone._targets[point][0] == "plus":
                raise RuntimeError("timeout")
            old(point)

        self.phone.tap = timeout
        with self.assertRaisesRegex(Review, "待核对"):
            self.step(self.preview())
        self.restart()
        self.phone.tap = old
        with self.assertRaisesRegex(Review, "待核对"):
            self.preview()
        self.assertFalse(self.pluses())

    def test_lost_response_with_late_success_can_be_reconciled(self):
        old = self.phone.tap

        def timeout(point):
            old(point)
            if self.phone.trace[-1][0] == "plus":
                raise RuntimeError("lost acknowledgement")

        self.phone.tap = timeout
        draft = self.preview()
        result = self.step(draft)
        self.assertEqual(result["receipt"][0]["confirmed"], 1)
        self.assertEqual(len(self.pluses()), 1)

    def test_disconnect_recovery_after_successful_tap(self):
        old = self.phone.capture

        def disconnect():
            if self.pluses():
                raise RuntimeError("断连")
            return old()

        self.phone.capture = disconnect
        with self.assertRaisesRegex(RuntimeError, "断连"):
            self.step(self.preview())
        self.phone.capture = old
        self.restart()
        draft = self.preview()
        self.assertEqual(draft["receipt"][0]["confirmed"], 1)
        self.assertEqual(len(self.pluses()), 1)
        self.assertEqual(self.step(draft)["receipt"][0]["confirmed"], 2)
        self.assertEqual(len(self.pluses()), 2)

    def test_serialization_between_desks(self):
        lock = self.directory / "device.sqlite3"
        self.workflow.lock_path = lock
        bind(self.db, self.store["key"], self.store["app"])
        with device_lock(lock):
            with self.assertRaisesRegex(Review, "另一个工作台"):
                self.preview()
        draft = self.preview()
        bind(self.db, self.store["key"], "其他店")
        with self.assertRaisesRegex(Review, "绑定"):
            self.step(draft)
        self.assertFalse(self.pluses())


class WorkbenchContracts(unittest.TestCase):
    def setUp(self):
        self.db = open_db(":memory:")
        self.addCleanup(self.db.close)
        self.store = sample_plan()["stores"][0]

    def test_demo_isolated_from_live_paths_and_manipulated_coordinates(self):
        with patch("workbench.UsbDevice", side_effect=AssertionError("demo opened USB")), patch(
            "workbench.fetch_today", side_effect=AssertionError("demo fetched orders")
        ):
            desk = Desk(self.db, demo_only=True)
            self.addCleanup(desk.demo_db.close)
            params = {
                "batch": desk.sample["batch"],
                "store": self.store["key"],
                "app": self.store["app"],
                "row": 2,
                "mode": "demo",
            }
            with self.assertRaises(ValueError):
                desk.dispatch("cart/preview", {**params, "mode": "usb"})
            for action in ("phone", "download", "bind", "files"):
                with self.assertRaises(ValueError):
                    desk.dispatch(action, params)
            draft = desk.dispatch("cart/preview", params)
            payload = {
                **params,
                "selection": draft["selected"],
                "ticket": draft["ticket"],
                "x": 1,
                "y": 1,
                "count": 99,
                "qty": 5000,
            }
            result = desk.dispatch("cart/step", payload)
            self.assertEqual(result["receipt"][0]["confirmed"], 1)
            self.assertEqual(desk.dispatch("cart/step", payload)["status"], "review")
            self.assertEqual(sum(desk.virtual.counts.values()), 1)
            self.assertIsNone(
                self.db.execute(
                    "SELECT name FROM sqlite_master WHERE name='cart_progress'"
                ).fetchone()
            )
            for key, value in [
                ("store", "bad"),
                ("app", "bad"),
                ("batch", "bad"),
                ("row", 6),
                ("row", True),
            ]:
                with self.subTest(key=key), self.assertRaises(ValueError):
                    desk.dispatch("cart/preview", {**params, key: value})

import json
from datetime import datetime, timedelta, timezone
from collections import Counter
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from purchase.cards import locate_cards
from purchase.checkout import Item, Receipt, shipment
from purchase.device import Review
from purchase.packing import Product, automatic_choice, choices
from purchase.pipeline import Pipeline, today
from purchase.plan import fingerprint
from purchase.scanner import Scanner
from purchase.simulation import VirtualDevice
from purchase.rehearsal_phone import RehearsalPhone
from purchase.stores import match_store


class TestPipeline(unittest.TestCase):
    def pipeline(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        p = Pipeline(root, root, None)
        self.addCleanup(p.close)
        return p

    def test_all_five_stores_three_categories_and_retry(self):
        # 实机搜索结果仅保留商品区，按匿名门店序号重放，所有点击都在 VirtualDevice。
        data = json.loads(Path(__file__).with_name("market.json").read_text(encoding="utf8"))
        p = self.pipeline()
        phone = p.phone = VirtualDevice()
        # 合并展开前后的同屏商品，虚拟视口容纳所有已读取的规格。
        phone.height = 3000
        phone.stores = [f"示例第{i}店" for i in range(1, 6)]
        phone.current = phone.stores[-1]
        phone.carts = {s: Counter() for s in phone.stores}
        for i, store in enumerate(phone.stores, 1):
            lines = []
            phone.catalog = {}
            for case in data:
                if i not in case["shops"]:
                    continue
                name = case["query"]
                products = [
                    item for loc in locate_cards(case["labels"]) if (item := Product.from_card(loc))
                ]
                self.assertGreaterEqual(len(products), 2)
                # 旧快照中缺失等级的商品在虚拟场景明确设为普通，真机不推断等级。
                phone.catalog[name] = [replace(p, quality=p.quality or "普通") for p in products]
                lines.append(
                    dict(
                        category="员工餐",
                        query=name,
                        name=name,
                        unit="斤",
                        qty=case["qty"],
                        order_id=f"order{i}",
                        item_code=name,
                        row=len(lines) + 2,
                        order_date=today(),
                        spec="",
                        duplicate=False,
                    )
                )
            self.assertEqual(len(lines), 3)
            plan = dict(
                batch=fingerprint(lines),
                stores=[
                    dict(key=fingerprint(store), app="", org=store, warehouse="演练仓", lines=lines)
                ],
            )
            status = p.process(plan, lambda *args: None)
            self.assertEqual(status[0], "cart", status)
            self.assertEqual(phone.current, store)
            self.assertEqual(len(phone.carts[store]), 3)
            self.assertEqual(sum(phone.carts[store].values()), 4 if i == 5 else 5)
            before = phone.carts[store].copy()
            self.assertEqual(p.process(plan, lambda *args: None)[0], "cart")
            self.assertEqual(before, phone.carts[store])
            costs = [
                sum(prod.price * before[prod.sku] for prod in phone.catalog[q])
                for q in ("黄瓜", "苹果", "鸡蛋")
            ]
            self.assertEqual(
                costs,
                [
                    D(["32.94", "32.94", "32.94", "32.94", "51.8"][i - 1]),
                    D("99.80" if i == 5 else "58"),
                    D("184.9" if i == 5 else "180.78"),
                ],
            )
        self.assertEqual(sum(1 for t in phone.trace if t[0] == "plus"), 24)

    def test_minimum_overage_before_price_and_grade(self):
        row = dict(query="黄瓜", unit="斤", qty="5", category="员工餐")

        def pack(n, price, grade=0):
            return Product(
                "黄瓜",
                "供应商",
                str(n) + "斤",
                D(n),
                "斤",
                D(price),
                grade=grade,
                quality="普通",
                sales=500,
            )

        def select(products):
            options = choices(row, products, round_up=True)
            selected = automatic_choice(row, options)[0]
            return next(x for x in options if x.signature == selected)

        self.assertEqual(select([pack(3, 6)]).packs[0].count, 2)
        self.assertEqual(select([pack(3, 6), pack(7, 3)]).supplied("斤"), 6)
        self.assertEqual(select([pack(3, 6), pack(2, 8)]).supplied("斤"), 5)
        self.assertEqual(select([pack(8, 10)]).supplied("斤"), 8)
        q = Product(
            "黄瓜 优质", "店乙", "5斤", D(5), "斤", D("10.50"), grade=2, quality="优质", sales=500
        )
        self.assertEqual(select([pack(5, 10), q]).total, D("10"))
        self.assertEqual(select([pack(5, 9), q]).total, D(9))

    def test_receipt_excludes_freight_and_uses_actual_quantity(self):
        line = dict(item_code="01", name="黄瓜", unit="斤", qty="5", supplied="6")
        item = Item("黄瓜", "示例", "3斤", 2, D("6"), "01")
        paid = Receipt("sim-1", {item.sku: D("10.50")}, D("3"), D("13.50"))
        doc = shipment("order", today(), [line], [item], paid)
        self.assertEqual(doc["lines"][0]["price"], "1.75")
        self.assertEqual(doc["lines"][0]["qty"], "6")
        with self.assertRaises(Review):
            shipment("order", today(), [line], [item], Receipt("bad", {}, D("0"), D("0")))

    def test_store_matching_requires_unique_text(self):
        self.assertEqual(match_store("滨江大道综合体", "后厨", ["滨江大道店", "东店"]), "滨江大道店")
        self.assertFalse(match_store("滨江大道综合体", "后厨", ["滨江大道店", "滨江大道餐厅"]))
        self.assertFalse(match_store("西区1店", "后厨", ["西区2店"]))
        self.assertEqual(
            match_store("青山湖综合体", "后厨", ["南区青山湖大酒店", "青城店"]), "南区青山湖大酒店"
        )

    def payment_setup(self):
        p = self.pipeline()
        p.mode = "production"
        p.review = Mock()
        p.limit = D("100")
        p.phone = RehearsalPhone()
        p.session.ship = Mock()
        line = dict(
            category="员工餐",
            query="小白菜",
            name="小白菜",
            unit="斤",
            qty="5",
            order_id="FAKE",
            item_code="001",
            row=2,
            order_date=today(),
            spec="",
            duplicate=False,
        )
        store = dict(
            key=fingerprint("simulation"), org="示例东店", warehouse="模拟仓", app="", lines=[line]
        )
        return p, dict(batch="fake", stores=[store])

    def test_unknown_payment_never_replays_or_ships(self):
        p, plan = self.payment_setup()
        original = p.phone.tap

        def lost(point):
            original(point)
            if p.phone.state == "paid":
                raise Review("支付回包丢失")

        p.phone.tap = lost
        self.assertEqual(p.process(plan, lambda *_: None)[0], "review")
        self.assertEqual(p.db.execute("SELECT stage FROM purchase_runs").fetchone()[0], "submitting")
        self.assertIn("阻止重复", p.process(plan, lambda *_: None)[1])
        self.assertEqual(p.phone.trace.count(("paid",)), 1)
        p.session.ship.assert_not_called()

    def test_freight_counts_toward_cap(self):
        p, plan = self.payment_setup()
        p.limit = D("10.00")
        self.assertIn("限额", p.process(plan, lambda *_: None)[1])
        self.assertNotIn(("cashier",), p.phone.trace)
        p.session.ship.assert_not_called()

    def test_hold_paid_order_when_shipment_rejected(self):
        p, plan = self.payment_setup()
        p.session.ship.side_effect = ValueError("超发被拒绝")
        self.assertIn("超发被拒绝", p.process(plan, lambda *_: None)[1])
        self.assertEqual(p.db.execute("SELECT stage FROM purchase_runs").fetchone()[0], "paid")
        doc = p.session.ship.call_args.args[0]
        self.assertEqual(
            (doc["lines"][0]["ordered"], doc["lines"][0]["qty"], doc["lines"][0]["price"]),
            ("5", "6", "1.66"),
        )
        with patch("purchase.pipeline.fetch_today", side_effect=AssertionError("不得重新扫描")):
            with self.assertRaisesRegex(Review, "暂停"):
                p.run(lambda *_: None)
        p.session.ship.assert_called_once()

    def test_cart_mode_cannot_checkout(self):
        p, plan = self.payment_setup()
        p.mode = "cart"
        with patch("purchase.pipeline.checkout", side_effect=AssertionError("禁止结算")):
            self.assertEqual(p.process(plan, lambda *_: None)[0], "cart")
            self.assertEqual(sum(p.phone.counts.values()), 2)
        p.session.ship.assert_not_called()
        self.assertNotIn(("checkout",), p.phone.trace)

    def test_daily_beijing_time_and_validation(self):
        now = datetime(2026, 12, 31, 19, 59, 59, tzinfo=timezone(timedelta(hours=8)))
        s = Scanner(Mock(), now=lambda: now)
        self.addCleanup(s.close)
        self.assertFalse(s.status()["scheduled"])
        self.assertEqual(s.status()["scan_time"], "20:00")
        self.assertEqual(s.schedule("20:00", True)["next"], "2026-12-31 20:00")
        for invalid in ("", None, False, 123, "1:00", "22:60", "24:00", "20:00:30", "18:00 "):
            with self.assertRaises(ValueError):
                s.schedule(invalid, True)
        with self.assertRaises(ValueError):
            s.schedule("20:00", "false")
        self.assertEqual(s.status()["next"], "2026-12-31 20:00")
        self.assertEqual(s.schedule("12:34", True)["next"], "2027-01-01 12:34")
        self.assertEqual(s.schedule("00:00", True)["next"], "2027-01-01 00:00")
        self.assertEqual(s.schedule("00:00", False)["next"], "")

    def test_scheduler_serializes_manual_and_timer(self):
        started, release, twice = Event(), Event(), Event()
        runs = []

        class Runner:
            def run(self, report):
                runs.append(1)
                started.set()
                if len(runs) == 2:
                    twice.set()
                release.wait(2)
                return "empty", "完成"

            def close(self):
                pass

        now = datetime(2026, 12, 16, 19, 59, 58, tzinfo=timezone(timedelta(hours=8)))
        s = Scanner(Runner, now=lambda: now)
        self.addCleanup(s.close)
        s.schedule("20:00", True)
        s.start()
        self.assertTrue(started.wait(2))
        s.start()
        now += timedelta(seconds=3)
        self.assertFalse(twice.wait(0.1))
        release.set()
        # 正在采购时不重复启动，同一时间次日照常执行。
        with s.lock:
            self.assertTrue(s.lock.wait_for(lambda: not s.state["running"], timeout=2))
            self.assertEqual(s.status()["next"], "2026-12-17 20:00")
            now += timedelta(days=1)
            s.lock.notify_all()
        self.assertTrue(twice.wait(2))
        self.assertEqual(s.status()["trigger"], "定时")
        self.assertEqual(s.status()["next"], "2026-12-18 20:00")
        self.assertEqual(s.schedule("21:00", True)["next"], "2026-12-18 21:00")
        s.schedule("20:00", False)
        s.close()
        self.assertEqual(len(runs), 2)

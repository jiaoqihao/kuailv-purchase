from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch
import unittest
from purchase.plan import search_words, fingerprint
from purchase.pipeline import Pipeline, today
from purchase.device import Review
from purchase.packing import Bundle, Pack, Product, choices
from purchase.simulation import VirtualDevice
from purchase.cards import locate_cards
from purchase.checkout import cart_shipment, Item
from purchase.cart_screen import CartRow, CartView
from purchase import advisor
from purchase.history import History
from purchase.snapshots import ManualCarts
from tests.paid_fixture import stage as prepare_deal


class DirectTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.pipe = Pipeline(folder, folder, None, mode="direct")
        self.addCleanup(self.pipe.close)
        self.pipe.session.ship = Mock()
        self.phone = self.pipe.phone = VirtualDevice()
        self.line = dict(
            name="大土豆（测试用）",
            category="员工餐",
            query="大土豆",
            item_code="01",
            qty="5",
            unit="斤",
            order_id="EXAMPLE",
            order_date=today(),
            spec="",
            row=2,
            duplicate=False,
        )
        self.store = dict(
            org="示例东店", warehouse="演练仓库", key=fingerprint("sample"), app="", lines=[self.line]
        )
        self.plan = dict(batch="sample", stores=[self.store])
        self.pipe.export_day = Mock(return_value=self.plan)
        self.winner = Product(
            "(大菜园)黄心土豆大 普通",
            "示例甲",
            "5斤",
            D(5),
            "斤",
            D("5.23"),
            sales=17000,
            quality="普通",
        )
        self.phone.catalog = {
            "大土豆": [
                self.winner,
                replace(self.winner, supplier="乙", price=D("5.25")),
                replace(self.winner, supplier="丙", sales=6000, price=D("5.25")),
                replace(
                    self.winner, supplier="丁", sales=6000, price=D("19.50"), spec="20斤", size=D(20)
                ),
                replace(self.winner, supplier="戊", sales=6000, price=D("5.24")),
                replace(self.winner, supplier="己", sales=5000, price=D("1.25")),
            ]
        }

    def process_and_confirm(self):
        result=self.pipe.process(self.plan,lambda *_:None)
        if result[0]=="awaiting_confirmation":
            order=self.line["order_id"]
            prepare_deal(self.pipe,order)
            return self.pipe.paid_job(order,lambda *_:None)
        return result

    def test_direct_cart_verification_and_no_duplicate(self):
        self.phone.state = "home"
        with patch("purchase.pipeline.checkout", side_effect=AssertionError("不得结算")):
            for _ in range(2):
                status = self.process_and_confirm()
                self.assertEqual(status[0], "done", status)
        self.assertEqual(sum(self.phone.counts.values()), 1)
        self.assertEqual(self.phone.counts[self.winner.sku], 1)
        self.assertEqual(self.phone.trace[0], ("cart",))
        self.pipe.session.ship.assert_called_once()
        doc = self.pipe.session.ship.call_args.args[0]
        self.assertIs(doc["paid"], True)
        self.assertEqual(doc["basis"],"receipt")
        self.assertEqual(doc["receipt"],"KL_EXAMPLE")
        self.assertEqual(doc["lines"][0]["price"], "1.046")
        self.assertEqual(doc["total"], "5.23")
        self.assertNotIn(("checkout",), self.phone.trace)
        records = History(self.pipe.root).records()
        self.assertEqual(records["current"][0]["state"], "skipped")
        self.assertEqual(records["records"][0]["state"], "cart_shipped")

    def test_clear_target_only_once_before_new_order(self):
        other, target = self.phone.stores[-1], self.phone.stores[0]
        self.phone.carts[other][self.winner.sku] = 7
        self.phone.carts[target][self.winner.sku] = 3
        self.phone.carts[target][self.phone.catalog["大土豆"][1].sku] = 1
        result = self.pipe.process(self.plan, lambda *_: None)
        self.assertEqual(result[0], "awaiting_confirmation", result)
        self.assertEqual(self.phone.carts[other][self.winner.sku], 7)
        self.assertEqual(self.phone.carts[target], {self.winner.sku: 1})
        self.assertEqual(self.phone.trace.count(("clear",)), 1)
        self.pipe.process(self.plan, lambda *_: None)
        self.assertEqual(self.phone.trace.count(("clear",)), 1)
        self.assertIn("已有本单", self.pipe.workflow.prepare_order(self.plan,self.store,[self.line]))

    def test_multiple_packages_update_order_cart_and_report_after_batch(self):
        self.line["qty"] = "15"
        messages = []
        result = self.pipe.process(self.plan, lambda _, message: messages.append(message))
        self.assertEqual(result[0], "awaiting_confirmation", result)
        self.assertEqual(self.phone.counts[self.winner.sku], 3)
        self.assertEqual(self.pipe.workflow.order_cart.quantities[self.winner.sku], 3)
        self.assertTrue(any("已加 3/3 份" in message for message in messages))
        self.assertFalse(any("已加 1/3 份" in message for message in messages))

    def test_large_batch_is_capped_and_counts_remain_correct(self):
        self.line["qty"] = "55"
        messages = []
        result = self.pipe.process(self.plan, lambda _, message: messages.append(message))
        self.assertEqual(result[0], "awaiting_confirmation", result)
        self.assertEqual(self.pipe.workflow.order_cart.quantities[self.winner.sku], 11)
        self.assertTrue(any("已加 10/11 份" in message for message in messages))
        self.assertTrue(any("已加 11/11 份" in message for message in messages))

    def test_mismatched_delete_count_does_not_delete(self):
        from purchase.mobile import MobileShop
        self.phone.counts[self.winner.sku] = 1
        self.phone.all_selected = True
        original = self.phone._node
        def replace_prompt(text, *args, **kwargs):
            if isinstance(text, str):
                text = text.replace("确认要删除这1种", "确认要删除这2种")
            original(text, *args, **kwargs)
        with patch.object(self.phone, "_node", replace_prompt), self.assertRaisesRegex(Review, "种数"):
            MobileShop(self.phone, self.phone.current).prepare_cart()
        self.assertEqual(self.phone.counts[self.winner.sku], 1)
        self.assertNotIn(("clear",), self.phone.trace)

    def test_interactive_cannot_initiate_payment(self):
        from purchase.scanner import Scanner
        scan = Scanner(lambda: None, payments=True, interactive=True)
        self.addCleanup(scan.close)
        self.assertEqual(scan.status()["payment"], "manual")
        with self.assertRaises(RuntimeError):
            scan.review({})

    def test_payment_button_queues_only_confirmed_order(self):
        import workbench

        self.assertEqual(self.pipe.process(self.plan, lambda *_: None)[0], "awaiting_confirmation")
        self.pipe.session.ship.assert_not_called()
        with patch.object(workbench, "DATA", self.pipe.root):
            home = workbench.Home("interactive", None, None)
        self.addCleanup(home.scanner.close)
        invoked = Event()
        runner = Mock()

        def writeback(report, *, confirmed_order):
            invoked.set()
            return "done", "已发货"

        runner.run.side_effect = writeback
        home.scanner.factory = lambda: runner
        pending, = home.dispatch("status", {})["manualCarts"]
        data = {"order": pending["order"], "ticket": pending["ticket"]}
        with self.assertRaises(ValueError):
            home.dispatch("manual-paid", dict(data, order="OTHER"))
        runner.run.assert_not_called()
        home.dispatch("manual-paid", data)
        self.assertTrue(invoked.wait(5))
        with self.assertRaises(ValueError):
            home.dispatch("manual-paid", data)
        runner.run.assert_called_once_with(home.scanner.report, confirmed_order="EXAMPLE")

    def test_delete_only_target_history_and_keep_dispatch_guard(self):
        self.process_and_confirm()
        history = self.pipe.history
        row = history.records()["current"][0]
        with self.assertRaises(ValueError):
            history.delete("wrong-batch", row["id"])
        history.delete(row["batch"], row["id"])
        self.assertFalse(history.records()["current"])
        self.pipe.process(self.plan, lambda *_: None)
        self.assertEqual(history.records()["current"][0]["state"], "skipped")
        self.pipe.session.ship.assert_called_once()
        with self.assertRaises(ValueError):
            history.delete(row["batch"], row["id"])
        history.begin({"RUN": [(self.store,self.line)]},"demo")
        active = history.records()["current"][0]
        with self.assertRaises(ValueError):
            history.delete(active["batch"], active["id"])

    def test_excluded_warehouse_is_not_autobound(self):
        self.store.update(org="例外机构", warehouse="例外仓库", excluded=True)
        status = self.pipe.process(self.plan, lambda *_: None)
        self.assertIn("人工处理",status[1])
        self.assertFalse(self.phone.trace)
        self.pipe.session.ship.assert_not_called()

    def test_cart_mismatch(self):
        p = self.winner
        item = Item(p.name, p.supplier, p.spec, 1, p.price, "01")
        for price in [None, D("5.24")]:
            row = CartRow(p.name, p.supplier, p.spec, 1, price)
            with self.assertRaises(Review):
                cart_shipment(
                    "EXAMPLE", today(), [dict(self.line, supplied="5")], [item], CartView("店", (row,))
                )

    def test_normalization(self):
        for name in [
            "大土豆（测试用）",
            "大土豆（测试）",
            "大土豆( 测试用 )",
            "【员工餐】大土豆[测试单]",
        ]:
            self.assertEqual(search_words(name), "大土豆")
        self.assertEqual(search_words("黄心土豆（去皮）（测试用）"), "黄心土豆（去皮）")
        self.assertEqual(search_words("客用餐-肉包（早餐用）（包）", "包"), "肉包")
        with patch("purchase.advisor.ask", return_value={"query": "红薯"}):
            self.assertEqual(advisor.suggest("", "大土豆", "大土豆"), "大土豆")

    def test_llm_selects_only_observed_titles_and_respects_quality_and_pack(self):
        from purchase.mobile import MobileShop

        line = dict(self.line, query="大蒜", spec="5斤")
        product = replace(self.winner, name="蒜瓣 普通")
        other = replace(product, name="蒜苗 普通")
        with patch("purchase.advisor.ask", return_value={"matches": [0]}) as ask:
            shop = MobileShop(self.phone, self.phone.current, match_names=lambda q, ns: advisor.match_names("key", q, ns))
            names = [(p.name, p.quality) for p in (product, other)]
            shop._resolve_names(line, names)
            shop._resolve_names(line, names)
        ask.assert_called_once()
        (offer,) = choices(line, [product, other, replace(product, spec="10斤", size=D(10))],
                           round_up=True, same_product=shop.same_product)
        self.assertEqual(offer.packs[0].product, product)
        self.assertFalse(shop.same_product(line, product.name, "优质"))
        for ids in ([2], [True], ["0"]):
            with patch("purchase.advisor.ask", return_value={"matches": ids}), self.assertRaises(Review):
                advisor.match_names("key", line["query"], [product.name])

    def test_mixed_meal_order(self):
        from purchase.plan import category_for, search_words

        self.phone.state = "home"
        base = self.line
        self.store["lines"] = [
            dict(
                base,
                name=name,
                item_code=code,
                row=i + 2,
                category=category_for(name),
                qty="3",
                query=search_words(name),
            )
            for i, (code, name) in enumerate([("A", "员工餐-包菜"), ("B", "客用餐-兰州包菜（牛心菜）")])
        ]
        ordinary = Product(
            "京包菜紧实 普通", "甲商户", "3斤", D(3), "斤", D("3.12"), sales=500, quality="普通"
        )
        beef = Product(
            "牛心菜（流星包） 优质", "乙商户", "3斤", D(3), "斤", D("4.92"), sales=100, quality="优质"
        )
        self.phone.catalog = {
            "包菜": [
                ordinary,
                replace(
                    ordinary,
                    name="甘蓝圆白菜 优质",
                    supplier="丙商户",
                    quality="优质",
                    sales=9000,
                    price=D(1),
                ),
            ],
            "牛心菜": [
                beef,
                replace(
                    beef, name="牛心菜 普通", supplier="丁商户", quality="普通", sales=3000, price=D(1)
                ),
                replace(beef, name="甘蓝圆白菜 优质", supplier="戊商户", sales=6000, price=D(1)),
            ],
        }
        status = self.process_and_confirm()
        self.assertEqual(status[0], "done", status)
        doc = self.pipe.session.ship.call_args.args[0]
        self.assertEqual(
            [(r["name"], r["qty"], r["amount"]) for r in doc["lines"]],
            [("员工餐-包菜", "3", "3.12"), ("客用餐-兰州包菜（牛心菜）", "3", "4.92")],
        )
        self.assertEqual(self.phone.counts, {ordinary.sku: 1, beef.sku: 1})
        self.assertEqual(self.phone.trace.count(("cart",)), 2)

    def test_verified_item_is_added_even_if_another_item_needs_review(self):
        self.phone.state = "home"
        self.store["lines"].append(dict(self.line, name="紫甘蓝", query="紫甘蓝", item_code="02", row=3))
        status = self.pipe.process(self.plan, lambda *_: None)
        self.assertIn("紫甘蓝", status[1])
        self.assertEqual(self.phone.counts, {self.winner.sku: 1})
        self.assertEqual(self.phone.trace.count(("cart",)), 1)
        self.pipe.session.ship.assert_not_called()
        self.assertEqual(ManualCarts(self.pipe.root).pending(), [])
        later = dict(self.line, order_id="LATER")
        plan = dict(self.plan, stores=[dict(self.store, lines=[later])])
        status = self.pipe.process(plan, lambda *_: None)
        self.assertIn("部分加购的订单 EXAMPLE", status[1])
        self.assertEqual(self.phone.counts, {self.winner.sku: 1})
        self.assertEqual(self.phone.trace.count(("cart",)), 1)

    def test_nearest_outside_window_and_roundtrip(self):
        self.line["qty"] = "3"
        self.phone.catalog["大土豆"] = [self.winner]
        self.pipe.advisor_key = "fake-key"
        with patch("purchase.advisor.ask", side_effect=[{"query":"大土豆"}, {"ok": True}]) as ask:
            status = self.process_and_confirm()
        self.assertEqual(status[0], "done", status)
        data = ask.call_args.args[2]
        self.assertEqual((data["nearest"], data["demand"], data["supplied"]), (True, "3", "5"))
        doc = self.pipe.session.ship.call_args.args[0]
        row = doc["lines"][0]
        self.assertEqual((row["ordered"], row["qty"], row["price"]), ("3","5","1.046"))
        self.assertEqual([(p["size"],p["count"]) for p in row["allocations"]], [("5","1")])
        from purchase.checkout import invoice_rows
        item = Item(self.winner.name, self.winner.supplier, self.winner.spec, 1, self.winner.price,"01")
        for proof in ([], [dict(sku=item.sku, count=2, size="5")], [dict(sku=item.sku,count=1,size="7")]):
            with self.assertRaises(Review):
                invoice_rows([dict(self.line, supplied="5", nearest_packs=proof)], {"01":D("5.23")}, [item])

    def test_fallback_nearest_then_larger_then_cheaper(self):
        row = dict(self.line, qty="3")
        def bag(size,price,vendor,sales=200):
            return replace(self.winner, spec=size+"斤", size=D(size), price=D(price),
                           supplier=vendor, sales=sales)
        def select(*bags):
            return choices(row, list(bags), round_up=True)[0]
        self.assertEqual(select(bag("2","1","甲")).supplied("斤"),4)
        self.assertEqual(select(bag("2.2","1","甲"),bag("3.8","8","乙")).supplied("斤"),D("3.8"))
        self.assertEqual(select(bag("2.2","1","甲"),bag("4","1","乙")).supplied("斤"),D("2.2"))
        self.assertEqual(select(bag("3.6","8","甲"),bag("4","1","乙")).supplied("斤"),D("3.6"))
        self.assertEqual(select(bag("2.4","8","甲"),bag("4","1","乙")).supplied("斤"),D("2.4"))
        self.assertEqual(select(bag("5","6","甲"),bag("5","3.85","乙"),bag("10","1","丙")).total,D("3.85"))
        # 第六款即使正好 3 斤也不替换同等级销量前五款。
        top = [bag("5","4",str(i)) for i in range(5)]
        self.assertEqual(select(*top,bag("3","1","己",100)).supplied("斤"),5)

    def test_session_key_and_modes(self):
        import workbench

        with (
            patch.object(workbench, "DATA", self.pipe.root),
            patch("purchase.advisor.environment_key", return_value=""),
        ):
            home = workbench.Home("interactive", None, None)
        self.addCleanup(home.scanner.close)
        secret = "test-only-fixture-key"
        status = home.dispatch("deepseek", dict(op="save", key=secret))
        self.assertTrue(status["configured"])
        self.assertNotIn(secret, home.html() + str(status))
        self.assertFalse(home.dispatch("deepseek", dict(op="clear"))["configured"])
        with self.assertRaises(ValueError):
            home.dispatch("payment", dict(mode="auto"))
        with self.assertRaises(ValueError):
            home.dispatch("payment", dict(mode="auto", amount="100"))
        with self.assertRaises(ValueError):
            home.dispatch("interval", dict(minutes=1))
        with patch("workbench.Pipeline") as factory:
            home.scanner.factory()
            self.assertEqual(factory.call_args.kwargs["mode"], "direct")
        self.assertNotIn('id="payment"', home.html())
        self.assertNotIn("自动付款", home.html())
        self.assertIn('id="scanTime" type="time"', home.html())

    def test_each_new_order_clears_only_once(self):
        self.store["lines"].append(dict(self.line, order_id="EXAMPLE2", row=3))
        carts = ManualCarts(self.pipe.root)

        def wait(released):
            self.assertFalse(released())
            self.assertNotIn(("clear",), self.phone.trace)
            self.pipe.session.ship.assert_not_called()
            first, = carts.pending()
            self.assertEqual(first["order"], "EXAMPLE")
            with self.assertRaises(ValueError):
                carts.confirm("EXAMPLE2", first["ticket"])
            self.assertFalse(released())
            carts.confirm(first["order"], first["ticket"])
            self.assertFalse(released())
            prepare_deal(self.pipe,first["order"],declare=False)
            self.assertFalse(released())
            self.assertEqual(self.pipe.paid_job(first["order"],lambda *_:None)[0],"done")
            self.assertTrue(released())
            with self.assertRaises(ValueError):
                carts.confirm(first["order"], first["ticket"])

        self.pipe.wait_for_payment = wait
        result = self.pipe.process(self.plan, lambda *_: None)
        self.assertEqual(result[0], "awaiting_confirmation", result)
        self.assertEqual(self.phone.trace.count(("clear",)), 1)
        self.assertEqual(self.phone.counts, {self.winner.sku: 1})
        self.pipe.session.ship.assert_called_once()
        second, = carts.pending()
        self.assertEqual(second["order"], "EXAMPLE2")
        prepare_deal(self.pipe,second["order"])
        self.assertEqual(self.pipe.process(self.plan, lambda *_: None, confirmed_order="EXAMPLE2")[0], "done")
        self.assertEqual(self.pipe.session.ship.call_count, 2)

    def test_payment_clears_phone_during_audit_and_writeback_uses_real_order(self):
        carts = ManualCarts(self.pipe.root)
        self.pipe.advisor_key = "fixture"

        def audit(key, lines, items, snapshot):
            self.assertFalse(carts.pending())
            self.assertEqual(snapshot.rows[0].price, D("5.23"))
            self.phone.counts.clear()
            self.phone.capture = Mock(side_effect=AssertionError("付款后禁止读取购物车"))

        def report(stage, message):
            if "可以人工付款" in message:
                self.pipe.session.ship.assert_not_called()
                saved, = carts.pending()
                self.assertEqual(saved["total"], "5.23")
                self.assertEqual(saved["packs"][0]["amount"], "5.23")
                self.assertEqual(saved["packs"][0]["spec"], "5斤")
                carts.confirm(saved["order"], saved["ticket"])

        with patch("purchase.advisor.suggest", return_value="大土豆"), patch(
            "purchase.advisor.audit", side_effect=audit
        ):
            result = self.pipe.process(self.plan, report)
        self.assertEqual(result[0], "awaiting_confirmation", result)
        self.pipe.session.ship.assert_not_called()
        prepare_deal(self.pipe,"EXAMPLE",[dict(name=self.winner.name,spec="5斤",supplier=self.winner.supplier,
                     count=2,listed="5.23",net="9.79")],declare=False)
        self.assertEqual(self.pipe.paid_job("EXAMPLE",lambda *_:None)[0],"done")
        self.assertFalse(carts.pending())
        doc = self.pipe.session.ship.call_args.args[0]
        self.assertEqual((doc["lines"][0]["qty"],doc["total"]), ("10","9.79"))
        self.assertTrue(doc["paid"])
        self.assertTrue(carts.annotate(self.pipe.history.records())["current"][0]["manualConfirmed"])

    def test_restart_before_ship_uses_snapshot_and_rejects_changed_order(self):
        def stop(stage, message):
            if "可以人工付款" in message:
                self.phone.counts.clear()
                raise Review("中断测试")
        result = self.pipe.process(self.plan, stop)
        self.assertIn("中断测试", result[1])
        self.pipe.session.ship.assert_not_called()
        root = self.pipe.root
        restart = Pipeline(root, root, None, mode="direct")
        self.addCleanup(restart.close)
        restart.session.ship = Mock()
        restart.device = Mock(side_effect=AssertionError("不应接触手机"))
        self.line["qty"] = "4"
        self.assertIn("快照不一致", restart.process(self.plan, lambda *_: None)[1])
        restart.session.ship.assert_not_called()
        self.line["qty"] = "5"
        self.assertEqual(restart.process(self.plan, lambda *_: None)[0], "awaiting_confirmation")
        restart.session.ship.assert_not_called()
        carts = ManualCarts(root)
        pending, = carts.pending()
        self.assertTrue(carts.confirm(pending["order"], pending["ticket"]))
        prepare_deal(restart,"EXAMPLE",declare=False,read=False)
        restart.export_day=Mock(return_value=self.plan)
        with patch("purchase.pipeline.fetch_today",side_effect=AssertionError("不能改查当天")):
            for _ in range(2):
                self.assertEqual(restart.run(lambda *_: None, confirmed_order="EXAMPLE")[0], "done")
        restart.session.ship.assert_called_once()
        self.assertEqual(restart.session.ship.call_args.args[0]["total"], "5.23")

    def test_unknown_dispatch_not_retried_after_manual_payment(self):
        self.pipe.session.ship.side_effect = Review("未知")
        self.assertEqual(self.pipe.process(self.plan, lambda *_: None)[0], "awaiting_confirmation")
        self.pipe.session.ship.assert_not_called()
        carts = ManualCarts(self.pipe.root)
        pending, = carts.pending()
        prepare_deal(self.pipe,"EXAMPLE")
        with self.assertRaisesRegex(Review,"未知"):
            self.pipe.paid_job("EXAMPLE",lambda *_:None)
        self.pipe.session.status=Mock(side_effect=["unknown","shipped"])
        with self.assertRaisesRegex(Review,"尚未核实"):
            self.pipe.paid_job("EXAMPLE",lambda *_:None)
        self.assertEqual(self.pipe.paid_job("EXAMPLE",lambda *_:None)[0],"done")
        self.assertEqual(self.pipe.session.status.call_count,2)
        self.pipe.session.ship.assert_called_once()

    def test_deleted_history_empty_cart_and_switch_to_auto_do_not_release_store(self):
        self.assertEqual(self.process_and_confirm()[0], "done")
        # 旧版已发货的订单可能还没有人工付款确认。
        with self.pipe.db:
            self.pipe.db.execute("UPDATE manual_carts SET confirmed=NULL WHERE order_id='EXAMPLE'")
        self.phone.counts.clear()
        first, = self.pipe.history.records()["current"]
        self.pipe.history.delete(first["batch"], first["id"])
        self.store.update(org="另一机构共用该快驴门店", key=fingerprint("other"))
        self.line["order_id"] = "SECOND"
        restart = Pipeline(self.pipe.root, self.pipe.root, None, mode="production")
        self.addCleanup(restart.close)
        restart.device = Mock(side_effect=AssertionError("不能清空或切店"))
        result = restart.process(self.plan, lambda *_: None)
        self.assertIn("等待 EXAMPLE 人工付款确认", result[1])

    def test_pending_store_does_not_hold_another_store(self):
        self.store["lines"].append(dict(self.line, order_id="EXAMPLE2", row=3))
        self.plan["stores"].append(dict(self.store, org="示例西店", key=fingerprint("west"),
                                         lines=[dict(self.line, order_id="WEST", row=4)]))
        result = self.pipe.process(self.plan, lambda *_: None)
        self.assertIn("等待 EXAMPLE", result[1])
        self.pipe.session.ship.assert_not_called()
        carts = ManualCarts(self.pipe.root)
        pending = {item["order"]: item for item in carts.pending()}
        self.assertEqual(set(pending), {"EXAMPLE", "WEST"})
        self.assertNotIn(("clear",), self.phone.trace)
        prepare_deal(self.pipe,"WEST")
        self.assertEqual(self.pipe.process(self.plan, lambda *_: None, confirmed_order="WEST")[0], "done")
        self.pipe.session.ship.assert_called_once()
        self.assertEqual(self.pipe.session.ship.call_args.args[0]["order"], "WEST")
        self.assertEqual([item["order"] for item in carts.pending()], ["EXAMPLE"])

    def test_meal_prefix(self):
        from purchase.plan import category_for
        from purchase.packing import matches

        for name in [
            "客用餐-兰州包菜（牛心菜）",
            "客用餐 － 兰州包菜(牛心菜)",
            "【客用餐】兰州包菜（牛心菜）",
        ]:
            self.assertEqual((category_for(name), search_words(name)), ("客用餐", "牛心菜"))
        for name in ["员工餐-包菜", "（员工餐）包菜", "员工餐—包菜（测试用）"]:
            self.assertEqual((category_for(name), search_words(name)), ("员工餐", "包菜"))
        self.assertEqual(category_for("员工餐-客用餐-包菜"), "")
        self.assertEqual(category_for("员工餐-包菜", "客用餐"), "")
        self.assertEqual(category_for("尖货-苹果"), "尖货")
        row = dict(category="客用餐", query="牛心菜")
        self.assertFalse(matches(row, "甘蓝圆白菜 优质", "优质"))
        self.assertTrue(matches(row, "牛心菜（流星包） 优质", "优质"))
        self.assertFalse(matches(row, "牛心菜 普通", "普通"))

    def test_grade_price_and_sales(self):
        p = self.winner
        bad = replace(p, name="黄心土豆大 优质", quality="优质", price=D("0.5"))
        six = replace(p, spec="3斤", size=D("3"), price=D(3), supplier="乙")
        four = replace(p, spec="4斤", size=D("4"), price=D("2"))
        self.assertEqual(choices(self.line, [bad, p, six], round_up=True)[0].supplied("斤"), 6)
        self.assertEqual(
            choices(self.line, [four, replace(six, supplier=p.supplier)], round_up=True)[0].supplied(
                "斤"
            ),
            6,
        )
        self.assertEqual(choices(self.line, [four], round_up=True)[0].supplied("斤"), 4)
        self.assertFalse(choices(self.line, [bad], round_up=True))
        self.assertEqual(
            choices(self.line, [p, replace(six, supplier=p.supplier)], round_up=True)[0].supplied("斤"),
            5,
        )
        labels = (
            "(大菜园)黄心土豆大 普通",
            "普通",
            "瑕疵率<7%",
            "月售1.7万+",
            "新土豆",
            "黄皮黄心土豆",
            "内蒙",
            "含土10%以下",
            "5斤",
            "¥",
            "1.05",
            "/斤",
            "共¥5.23",
            "收起",
        )
        card = Product.from_card(locate_cards(labels)[0])
        self.assertEqual((card.quality, card.sales, card.price), ("普通", 17000, D("5.23")))

    def test_advisor_review_is_visible_and_shipment_still_waits_for_confirmation(self):
        self.pipe.advisor_key = "fixture"
        with patch("purchase.advisor.ask", side_effect=[{"query": "大土豆"}, {"ok": False}]):
            status = self.pipe.process(self.plan, lambda *_: None)
        self.assertEqual(status[0], "awaiting_confirmation")
        carts = ManualCarts(self.pipe.root)
        pending, = carts.pending()
        self.assertIn("DeepSeek", pending["reviewNote"])
        self.pipe.session.ship.assert_not_called()
        prepare_deal(self.pipe,pending["order"])
        status = self.pipe.process(self.plan, lambda *_: None, confirmed_order=pending["order"])
        self.assertEqual(status[0], "done", status)
        self.assertEqual(sum(self.phone.counts.values()), 1)

    def test_pending_click_can_be_recovered_with_later_verified_lines_from_the_same_order(self):
        ledger = self.pipe.workflow.ledger
        first = self.winner
        second = replace(first, name="其他品项")
        counts = {first.sku: 1, second.sku: 1}
        ledger.reserve("first", "ordered", Bundle((Pack(first, 1),)), first.sku, {}, None)
        ledger.reserve("second", "ordered", Bundle((Pack(second, 1),)), second.sku, {first.sku: 1}, None)
        ledger.verify("second", "ordered", counts)
        with self.assertRaisesRegex(Review, "待核对"):
            ledger.verify("first", "ordered", {**counts, "extra": 1}, order_keys=("first", "second"))
        self.assertTrue(ledger.verify("first", "ordered", counts, order_keys=("first", "second")).done)

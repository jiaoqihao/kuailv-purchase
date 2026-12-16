import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from purchase import plan
from purchase.matching import Offer
from purchase.orders import OrderLine


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.db = plan.open_db(":memory:")
        self.addCleanup(self.db.close)
        self.a = OrderLine(2, "总仓", "小白菜", "斤", D("10.0000"), "东店")
        self.b = replace(self.a, row=3, organization="西店")
        self.low = Offer("low", "小白菜", "斤", D(2), D(4), approved=True)
        self.old = Offer("old", "小白菜", "g", D(500), D("2.10"), True, True)

    def prepare(self, *lines, filename="采购.xlsx"):
        with patch.object(plan, "load_orders", return_value=list(lines)) as load:
            result = plan.prepare(self.db, Path(filename))
            load.assert_called_once_with(Path(filename))
        return result

    def test_same_warehouse_different_organizations_and_vice_versa(self):
        c = replace(self.a, row=4, warehouse="分仓")
        plan.bind(self.db, plan.site_key(self.a), "快驴东店")
        plan.bind(self.db, plan.site_key(self.b), "快驴西店")
        stores = self.prepare(self.a, self.b, c)["stores"]
        self.assertEqual(len(stores), 3)
        self.assertEqual({(s["org"], s["warehouse"]): s["app"] for s in stores},
                         {("东店", "总仓"): "快驴东店", ("西店", "总仓"): "快驴西店",
                          ("东店", "分仓"): ""})
        for store in stores:
            line, = store["lines"]
            self.assertFalse(line["duplicate"])
            self.assertEqual(plan.price_preview(line, [self.low])["suggested"], "low")

    def test_configured_orders_share_store_and_exclude_warehouse(self):
        mapping={("甲部门","*"):"酒店", ("乙部门","*"):"酒店", ("甲部门","外地仓"):""}
        with patch.object(plan,"local_stores",return_value=mapping):
            rows=self.prepare(replace(self.a,ordering_org="甲部门"),
                replace(self.a,ordering_org="乙部门",row=3),
                replace(self.a,ordering_org="甲部门",row=4,warehouse="外地仓（总仓）"))["stores"]
        self.assertEqual([s["app"] for s in rows],["酒店","酒店",""])
        self.assertTrue(rows[-1]["excluded"])

    def test_binding_conflict_preserves_previous_assignments(self):
        key_a, key_b = plan.site_key(self.a), plan.site_key(self.b)
        plan.bind(self.db, key_a, " 快驴东店 ")
        plan.bind(self.db, key_b, "快驴西店")
        with self.assertRaises(ValueError):
            plan.bind(self.db, key_b, "快驴东店")
        stores = self.prepare(self.a, self.b)["stores"]
        self.assertEqual({s["key"]: s["app"] for s in stores},
                         {key_a: "快驴东店", key_b: "快驴西店"})

    def test_batch_ignores_filename_row_order_and_decimal_format(self):
        first = self.prepare(self.a, self.b)
        again = self.prepare(replace(self.b, row=2, quantity=D("1E+1")),
                             replace(self.a, row=3, quantity=D("10.0")),
                             filename="再次导出.xlsx")
        self.assertFalse(first["repeat"])
        self.assertTrue(again["repeat"])
        self.assertEqual(again["file"], "再次导出.xlsx")
        self.assertEqual(again["batch"], first["batch"])
        self.assertEqual(again["first"], first["first"])
        for change in ({"quantity": D(11)}, {"unit": "公斤"}, {"organization": "南店"},
                       {"warehouse": "分仓"}, {"name": "大白菜"}):
            with self.subTest(change=change):
                different = self.prepare(replace(self.a, **change), self.b)
                self.assertFalse(different["repeat"])
                self.assertNotEqual(different["batch"], first["batch"])

    def test_duplicate_multiplicity_and_source_rows_preserved(self):
        single = self.prepare(self.a)
        other = replace(self.a, row=4)
        doubled = self.prepare(self.a, other)
        self.assertFalse(doubled["repeat"])
        self.assertNotEqual(single["batch"], doubled["batch"])
        self.assertEqual(doubled["total"], 2)
        lines = doubled["stores"][0]["lines"]
        self.assertEqual([(l["row"], l["qty"]) for l in lines], [(2, "10"), (4, "10")])
        self.assertTrue(all(line["duplicate"] for line in lines))
        self.assertTrue(self.prepare(other, self.a)["repeat"])

    def test_same_name_multiple_rows_require_review(self):
        for unit in ["斤", "公斤"]:
            with self.subTest(unit=unit):
                other = replace(self.a, row=3, quantity=D("4"), unit=unit)
                lines = self.prepare(self.a, other)["stores"][0]["lines"]
                for line in lines:
                    preview = plan.price_preview(line, [self.old, self.low])
                    self.assertIsNone(preview["suggested"])
                    self.assertIn("多行", preview["reason"])

    def test_history_premium_threshold_is_inclusive(self):
        line = self.prepare(self.a)["stores"][0]["lines"][0]
        exact = plan.price_preview(line, [self.old, self.low])
        self.assertEqual(exact["suggested"], "old")
        self.assertEqual([(o["sku"], o["packs"], o["total"]) for o in exact["offers"]],
                         [("low", 5, "20"), ("old", 10, "21")])
        above = plan.price_preview(line, [self.low, replace(self.old, price=D("2.10001"))])
        self.assertIsNone(above["suggested"])
        self.assertIn("5%", above["reason"])
        self.assertIn("人工", above["reason"])

    def test_no_history_or_no_valid_products(self):
        line = self.prepare(self.a)["stores"][0]["lines"][0]
        fresh = plan.price_preview(line, [self.low, replace(self.old, bought=False)])
        self.assertIsNone(fresh["suggested"])
        self.assertIn("人工", fresh["reason"])
        unavailable = plan.price_preview(line, [replace(self.low, approved=False),
                                               replace(self.old, available=False)])
        self.assertIsNone(unavailable["suggested"])
        self.assertTrue(all(q["reason"] for q in unavailable["offers"]))


if __name__ == "__main__":
    unittest.main()

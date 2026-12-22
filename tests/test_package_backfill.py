"""离线核对地区包装、内装和人工核实的馒头个数。"""
from unittest import TestCase

from purchase.agent.reconciliation import reconcile
from purchase.device import Review
from tests.receipt_fixtures import receipt


class PackageBackfillTests(TestCase):
    def setUp(self):
        self.store = dict(org="北京鸟巢综合体", app="北京鸟巢国家会议中心万枫酒店")
        lines = [
            dict(item_code="A", name="员工餐-冻基围虾70/80", qty="1", unit="件",
                 spec="苏州8kg/箱(16盒)，北京0.5kg/盒10盒/件"),
            dict(item_code="B", name="（补货）（北京）三全酥脆油条800g", qty="1", unit="箱",
                 spec="800g/袋，一箱6袋"),
            dict(item_code="C", name="员工餐-大馒头", qty="10", unit="个", spec=""),
        ]
        self.task = dict(original=dict(store=self.store, lines=lines), signature="snapshot")
        self.items = [
            dict(name="[海上鲜]冻 国产基围虾(当季塘虾活冻)60-70只/kg0.5kg/盒【净重0.4kg】",
                 spec="5kg/箱(10盒)", count=1, net="179"),
            dict(name="[三全]酥脆油条餐饮专用800g/袋", spec="4800g/组(6袋)", count=1, net="66.59"),
            dict(name="[谷麦星]老面圆馒头 1kg", spec="1kg/袋", count=1, net="4.28"),
        ]
        self.edits = {
            f"KL99000001/{i}": dict(exclude=False, allocations=[
                dict(code=line["item_code"], count="1", amount=item["net"], equivalent=False)])
            for i, (line, item) in enumerate(zip(lines, self.items), 1)
        }
        self.buns = self.edits["KL99000001/3"]["allocations"][0]

    def preview(self):
        proof = receipt(self.items, store=self.store["app"])
        return reconcile(self.task, dict(packs=[]), [proof], self.edits)

    def test_confirmed_count_persists_and_recalculates(self):
        self.buns["piecesPerPack"] = "10"
        result = self.preview()
        self.assertEqual(result["problems"], [])
        self.assertEqual(result["total"], "249.87")
        self.assertEqual([(r["qty"], r["price"], r["amount"]) for r in result["lines"]],
                         [("1", "179", "179"), ("1", "66.59", "66.59"), ("10", "0.428", "4.28")])
        self.assertEqual(result["edits"], self.edits)
        self.edits = result["edits"]
        self.assertEqual(self.preview()["lines"], result["lines"])

    def test_order_quantity_cannot_prove_pack_count(self):
        result = self.preview()
        self.assertTrue(result["problems"])
        self.assertEqual(result["total"], "245.59")
        self.assertFalse(result["lines"][2]["allocations"])
        self.buns["piecesPerPack"] = "8"
        self.assertEqual(self.preview()["lines"][2]["qty"], "8")

    def test_six_individual_bags_make_one_case_exactly(self):
        self.buns["piecesPerPack"] = "10"
        self.items[1].update(spec="800g/袋", count=6, net="69.48")
        self.edits["KL99000001/2"]["allocations"][0].update(count="6", amount="69.48")
        result = self.preview()
        self.assertEqual(result["problems"], [])
        row = result["lines"][1]
        self.assertEqual(row["allocations"][0]["size"], "1/6")
        self.assertEqual((row["qty"], row["price"], row["amount"]), ("1", "69.48", "69.48"))
        self.assertEqual(self.preview()["lines"], result["lines"])

    def test_reject_bad_count_and_override_of_explicit_pieces(self):
        for spec, count in [("1kg/袋", "0"), ("1kg/袋", "1.5"), ("1kg/袋", "-1"),
                            ("1kg/袋", True), ("1kg/袋(8个)", "10")]:
            with self.subTest(spec=spec, count=count):
                self.items[2]["spec"] = spec
                self.buns["piecesPerPack"] = count
                try:
                    result = self.preview()
                except Review:
                    continue
                self.assertTrue(result["problems"])
                self.assertFalse(result["lines"][2]["allocations"])

    def test_wrong_region_or_inconsistent_inner_pack_blocks_conversion(self):
        self.buns["piecesPerPack"] = "10"
        for i, spec in [(0, "5kg/箱(8盒)"), (0, "4kg/箱(10盒)"),
                        (1, "4800g/组(5袋)"), (1, "4200g/组(6袋)")]:
            with self.subTest(spec=spec):
                original = self.items[i]["spec"]
                self.items[i]["spec"] = spec
                result = self.preview()
                self.assertTrue(result["problems"])
                self.assertFalse(result["lines"][i]["allocations"])
                self.items[i]["spec"] = original
        self.store.update(org="苏州综合体", app="苏州门店")
        result = self.preview()
        self.assertTrue(result["problems"])
        self.assertFalse(result["lines"][0]["allocations"])

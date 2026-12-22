"""验证已付款成交的名称匹配和分配保护，所有品项、数量与价格均为合成样本。"""

from copy import deepcopy
from unittest import TestCase

from purchase.agent.receipt_matching import (
    apply_mapping, local_matches, model_fields, pending, validate_mapping,
)
from purchase.agent.reconciliation import reconcile
from purchase.device import Review
from tests.receipt_fixtures import receipt


class ReceiptMatchingTests(TestCase):
    def setUp(self):
        originals = [
            ("01", "员工餐-沙地红薯", "4", "斤", "中果"),
            ("02", "淮牌精制盐(加碘)500g", "2", "袋", "500g/袋"),
            ("03", "客用餐-嫩芹菜", "3", "斤", "优质"),
            ("04", "客用餐-冬笋", "2", "斤", "鲜品"),
            ("05", "客用餐-水芹", "3", "斤", "普通"),
        ]
        items = [
            ("小蜜薯(红薯)", "3斤", 2, "8"),
            ("[惠美家]精制食用盐500g【加碘】", "500g/袋", 2, "6"),
            ("实心芹菜(自加工) 优质", "2斤", 1, "4"),
            ("新鲜冬笋(去根)", "1kg", 1, "16"),
            ("本地水芹 普通", "2斤", 1, "3"),
            ("矿泉水", "500ml/瓶", 1, "5"),
        ]
        lines = [dict(item_code=c, name=n, qty=q, unit=u, spec=s) for c, n, q, u, s in originals]
        self.task = dict(original=dict(lines=lines), signature="offline")
        self.saved = dict(packs=[dict(code="01", name="红薯", spec="2斤", count=2, price="3")])
        self.deal = receipt([dict(name=n, spec=s, count=q, net=a) for n, s, q, a in items],
                            ref="TEST0001")
        # 模拟先前已人工归属的水芹和已明确排除的非本单商品。
        edits = {
            "TEST0001/5": dict(allocations=[dict(code="05", count="1", amount="3")], exclude=False),
            "TEST0001/6": dict(allocations=[], exclude=True),
        }
        self.data = reconcile(self.task, self.saved, [self.deal], edits)
        self.remaining = {f"R{n}": row for n, row in enumerate(pending(self.data), 1)}

    def test_renamed_goods_match_the_correct_line_and_use_actual_pack_sizes(self):
        original = deepcopy(self.data)
        matches, substitutions = local_matches(self.data)
        self.assertEqual(matches, {
            "TEST0001/1": "01", "TEST0001/2": "02", "TEST0001/3": "03", "TEST0001/4": "04",
        })
        self.assertIn("实心芹菜(自加工) 优质", substitutions)
        self.assertIn("[惠美家]精制食用盐500g【加碘】", substitutions)
        edits = apply_mapping(self.data, matches)
        self.assertEqual(self.data, original)
        updated = reconcile(self.task, self.saved, [self.deal], edits)
        self.assertEqual(updated["problems"], [])
        self.assertEqual(pending(updated), [])
        self.assertEqual((updated["goods"], updated["excluded"], updated["total"]), ("42", "5", "37"))
        amounts = {row["code"]: (row["qty"], row["amount"]) for row in updated["lines"]}
        self.assertEqual(amounts, {
            "01": ("6", "8"), "02": ("2", "6"), "03": ("2", "4"),
            "04": ("2", "16"), "05": ("2", "3"),
        })

    def test_prompt_uses_original_quantity_and_spec_without_reusing_receipt_ids(self):
        fields = model_fields(self.data, self.remaining)
        demands = {row["code"]: row for row in fields["原单需求"]}
        self.assertEqual((demands["01"]["qty"], demands["01"]["assigned"]), ("4", "0"))
        self.assertEqual((demands["05"]["qty"], demands["05"]["assigned"]), ("3", "2"))
        self.assertEqual(demands["02"]["spec"], "500g/袋")
        self.assertEqual(demands["01"]["recommended"], ["红薯"])
        actual = fields["成交明细"]
        self.assertEqual([row["key"] for row in actual], ["R1", "R2", "R3", "R4"])
        self.assertEqual((actual[0]["spec"], actual[0]["count"], actual[0]["amount"]), ("3斤", 2, "8"))
        self.assertNotIn("TEST0001", str(fields))

    def test_ambiguous_product_and_different_products_stay_unassigned(self):
        data = deepcopy(self.data)
        data["original"]["06"] = dict(data["original"]["01"], item_code="06", name="番薯")
        self.assertNotIn("TEST0001/1", local_matches(data)[0])
        for index, name in (
            (0, "红薯粉条"), (0, "红薯淀粉"),
            (1, "[惠美家]精制食用盐500g【未加碘】"), (1, "[惠美家]精制食用盐400g【加碘】"),
            (1, "椒盐"), (2, "西芹"), (2, "水芹菜"), (3, "春笋"), (3, "冬笋干"),
        ):
            with self.subTest(name=name):
                data = deepcopy(self.data)
                item = data["actual"][index]
                item["item"]["name"] = name
                self.assertNotIn(item["key"], local_matches(data)[0])

    def test_marked_weight_must_agree_with_unit_weight_even_for_case_pack(self):
        item = self.data["actual"][1]["item"]
        item["spec"] = "400g/袋"
        self.assertNotIn("TEST0001/2", local_matches(self.data)[0])
        with self.assertRaises(Review):
            apply_mapping(self.data, {"TEST0001/2":"02"})
        item["spec"] = "20kg/箱(40袋)"
        self.assertEqual(local_matches(self.data)[0]["TEST0001/2"], "02")

    def test_local_matches_require_confirmed_net_and_compatible_packaging(self):
        self.data["actual"][0]["net"] = ""
        self.data["actual"][1]["item"]["spec"] = "1瓶"
        self.data["actual"][2]["net"] = None
        self.assertEqual(local_matches(self.data)[0], {"TEST0001/4": "04"})
        for key in ("TEST0001/1", "TEST0001/3"):
            with self.subTest(key=key), self.assertRaises(Review):
                apply_mapping(self.data, {key: "01"})

    def test_wrong_cart_substitution_does_not_override_paid_item_identity(self):
        saved = dict(packs=[dict(name="小香芹", code="05", spec="3斤", count=1)])
        proof = receipt([dict(name="小香芹", spec="3斤", count=1, net="5")])
        data = reconcile(self.task, saved, [proof])
        row, = pending(data)
        self.assertEqual(local_matches(data)[0], {})
        response = {"matches": [{"key": "R1", "code": "05"}]}
        self.assertEqual(validate_mapping(response, data, {"R1": row}), {row["key"]: None})

    def test_case_volume_conflict_leaves_one_row_pending_not_the_whole_batch(self):
        line = dict(item_code="06", name="乙牌白醋500ml", unit="瓶", qty="12", spec="500ml/瓶")
        self.task["original"]["lines"].append(line)
        proof = receipt([dict(name="乙牌白醋500ml", spec="4800ml/箱(12瓶)", count=1, net="7"),
                         dict(name="本地水芹 普通", spec="3斤", count=1, net="6")])
        data = reconcile(self.task, self.saved, [proof])
        rows = dict(zip(["R1","R2"], pending(data)))
        self.assertEqual(len(rows), 2)
        response = {"matches": [{"key":"R1","code":"06"}, {"key":"R2","code":"05"}]}
        result = validate_mapping(response, data, rows)
        self.assertEqual(result, {rows["R1"]["key"]: None, rows["R2"]["key"]: "05"})

    def test_model_null_does_not_exclude_and_existing_choices_are_unchanged(self):
        response = {"matches": [
            {"key": "R3", "code": None}, {"key": "R1", "code": "01"},
            {"key": "R4", "code": "04"}, {"key": "R2", "code": "02"},
        ]}
        mapping = validate_mapping(response, self.data, self.remaining)
        self.assertEqual(mapping["TEST0001/1"], "01")
        self.assertIsNone(mapping["TEST0001/3"])
        edits = apply_mapping(self.data, mapping)
        for key in ("TEST0001/3", "TEST0001/5", "TEST0001/6"):
            self.assertEqual(edits[key], self.data["edits"][key])
        updated = reconcile(self.task, self.saved, [self.deal], edits)
        self.assertEqual([row["key"] for row in pending(updated)], ["TEST0001/3"])
        self.assertEqual(updated["excluded"], "5")

    def test_cannot_override_allocations_or_explicit_exclusions(self):
        for key in ("TEST0001/5", "TEST0001/6", "OTHER/1"):
            with self.subTest(key=key), self.assertRaises(Review):
                apply_mapping(self.data, {key: "01"})
        for code in (None, "01"):
            with self.subTest(code=code), self.assertRaises(Review):
                validate_mapping({"matches": [{"key": "TEST0001/5", "code": code}]},
                                 self.data, {"R1": self.remaining["R1"]})

    def test_model_rejects_missing_code_unknown_references_and_duplicate_rows(self):
        remaining = {k: self.remaining[k] for k in ("R1", "R2")}
        valid = {"key": "R1", "code": "01"}
        for bad in ({"key": "R2"}, {"key": "R2", "code": ""}, {"key": "R2", "code": 1},
                    {"key": "R2", "code": "UNKNOWN"}, {"key": "R9", "code": "02"}, valid):
            with self.subTest(row=bad), self.assertRaises(Review):
                validate_mapping({"matches": [valid, bad]}, self.data, remaining)
        with self.assertRaises(Review):
            validate_mapping({"matches": [valid]}, self.data, remaining)

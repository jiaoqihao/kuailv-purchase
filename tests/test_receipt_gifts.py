"""零元赠品保留在快驴凭据中，不参与商龙数量、价格或优惠分摊。"""
from copy import deepcopy
from unittest import TestCase

from purchase.agent.receipts import fields, parse_details, match
from purchase.agent.receipt_matching import apply_mapping, pending
from purchase.agent.reconciliation import reconcile
from purchase.device import Review
from tests.receipt_fixtures import receipt_frame, node


class GiftTests(TestCase):
    line = dict(item_code="01", name="蚝油", unit="瓶", qty="12")
    task = dict(original=dict(lines=[line]), signature="test", store="演练东店",
                created="2026-03-10 18:00:00", declared="2026-03-10 19:00:00")
    saved = dict(packs=[], doc=dict(basis="demand"))
    paid = dict(name="蚝油", spec="700g/瓶", count=12, listed="5.11", net="61.32")
    gift = dict(name="松茸蚝油", spec="625g/瓶", count=1, listed="0.00", net="0.00")

    def pages(self, extra=None, marker="赠品", **kwargs):
        page = list(fields(receipt_frame([self.paid, extra or self.gift], at="2026-03-10 18:30:00", **kwargs)))
        i = [i for i,n in enumerate(page) if n.text.startswith("规格:")][1]-1
        if marker:
            page[i:i] = [node("取消", 550), node(marker, 570)]
        return [page]

    def test_counts_and_evidence_survive_overlap(self):
        page, = self.pages()
        pos = next(i for i,n in enumerate(page) if n.text=="赠品")
        pages = [page[:pos+3],page[pos-4:]]
        record = parse_details(pages, expected_count=13)
        self.assertEqual(record["issues"], [])
        self.assertEqual(record["goods"], "61.32")
        paid, gift = record["items"]
        self.assertNotIn("gift", paid)
        self.assertTrue(gift["gift"])
        # 重叠区内两屏都有标签，拼接后应仍能回到真正显示标签的控件。
        screen, index = gift["evidence"][0]
        self.assertEqual(pages[screen][index].text, "赠品")
        self.assertEqual((gift["listed"],gift["net"]), ("0","0"))
        with self.assertRaisesRegex(Review, "总件数"):
            parse_details([page],expected_count=12)

    def test_requires_explicit_marker_and_two_zero_amounts(self):
        for marker in ("", "买赠", "赠品优惠"):
            with self.subTest(marker=marker), self.assertRaisesRegex(Review,"零单价"):
                parse_details(self.pages(dict(self.gift,name="赠品装蚝油"),marker))
        for change in ({"net":None},{"net":"0.01"},{"listed":"0.01"}):
            with self.subTest(change=change), self.assertRaisesRegex(Review,"赠品"):
                parse_details(self.pages(dict(self.gift,**change)))

    def test_gift_does_not_increase_paid_quantity_or_match_recommendation(self):
        proof = parse_details(self.pages(dict(self.gift,name="蚝油")))
        result = reconcile(self.task,self.saved,[proof])
        self.assertEqual(result["problems"], [])
        self.assertEqual(pending(result), [])
        self.assertEqual((result["total"],result["lines"][0]["qty"],result["lines"][0]["price"]),
                         ("61.32","12","5.11"))
        gift = result["actual"][1]
        self.assertEqual(gift["mapped"],{"exclude":True,"allocations":[]})
        self.assertEqual(result,reconcile(self.task,self.saved,[proof],result["edits"]))
        with self.assertRaises(Review):
            apply_mapping(result, {gift["key"]:"01"})
        saved = dict(packs=[dict(name="蚝油",count=12)],doc=dict(basis="cart",total="61.32"))
        check = match(self.task,saved,proof,address="示例地址")
        self.assertEqual((check["count"],check["overlap"]),(13,1))

    def test_no_repricing_or_misassignment_on_replay(self):
        proof = parse_details(self.pages())
        key = proof["reference"]+"/2"
        for edit in (dict(exclude=False),dict(exclude=True,allocations=[],net="0.1"),
                     dict(allocations=[dict(code="01",count="1",amount="0")])):
            with self.subTest(edit=edit), self.assertRaisesRegex(Review,"赠品"):
                reconcile(self.task,self.saved,[proof],{key:edit})
        for key in ("net","listed"):
            bad = deepcopy(proof)
            bad["items"][1][key] = "0.01"
            with self.assertRaisesRegex(Review,"赠品"):
                reconcile(self.task,self.saved,[bad])

    def test_discount_only_requires_paid_line(self):
        proof = parse_details(self.pages(goods="60",extras=("订单优惠","¥1.32")))
        self.assertTrue(proof["needs_allocation"])
        key = proof["reference"]+"/1"
        result = reconcile(self.task,self.saved,[proof],{key:dict(net="60")})
        self.assertEqual(result["problems"],[])
        self.assertEqual(result["total"],"60")
        self.assertFalse(result["actual"][1]["needsAllocation"])
        self.assertEqual(result,reconcile(self.task,self.saved,[proof],result["edits"]))

    def test_counted_gift_never_makes_up_a_missing_paid_amount(self):
        proof = parse_details(self.pages(goods="61.33"))
        self.assertTrue(proof["issues"])
        with self.assertRaises(Review):
            reconcile(self.task,self.saved,[proof])

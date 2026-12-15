from dataclasses import replace
from decimal import Decimal
from pathlib import Path
import unittest
from unittest.mock import patch

from purchase import plan
from purchase.orders import OrderLine
from purchase.verify import verify_download
from tests.test_orders import HEADER, LINE, WIDE, WIDE_LINE, _fixture


DAY = "2026-12-15"
IDS = ["000120", "000121"]
HEADINGS = WIDE + ("订货日期", "金额")
ROW = WIDE_LINE + (DAY, "0")


class DownloadVerificationTests(unittest.TestCase):
    def test_equal_sets_with_repeated_order_lines_and_zero_amount(self):
        rows = [
            (*ROW[:-2], DAY + " 08:09:10", "0"),
            (IDS[1], *ROW[1:-2], DAY + "T23:59:59.123", "0"),
            ROW,
        ]
        result = verify_download(_fixture([HEADINGS, *rows]), DAY, IDS[::-1])
        self.assertEqual([line.row for line in result], [2, 3, 4])
        self.assertEqual([line.order_id for line in result], [*IDS, IDS[0]])

    def test_missing_extra_or_replaced_orders_are_rejected_without_raw_ids(self):
        for expected, message in [
            (IDS, "缺少 1 单，多出 0 单"),
            ([IDS[1]], "缺少 1 单，多出 1 单"),
            (["120"], "缺少 1 单，多出 1 单"),
        ]:
            with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, message) as error:
                verify_download(_fixture([HEADINGS, ROW]), DAY, expected)
            for identifier in IDS:
                self.assertNotIn(identifier, str(error.exception))
        with self.assertRaisesRegex(ValueError, "缺少 0 单，多出 1 单"):
            verify_download(_fixture([HEADINGS, ROW, (IDS[1], *ROW[1:])]), DAY, IDS[:1])

    def test_invalid_page_selection_stops_before_file_read(self):
        with patch("purchase.verify.load_orders") as load:
            for ids in ([], [""], [" "], [None], IDS[:1] * 2, [IDS[0], " " + IDS[0]]):
                with self.subTest(ids=ids), self.assertRaisesRegex(ValueError, "网页"):
                    verify_download(Path("未读取.xlsx"), DAY, ids)
            for day in ("20261215", DAY + " 00:00", "2026-02-29", None):
                with self.subTest(expected_day=day), self.assertRaisesRegex(ValueError, "日期"):
                    verify_download(Path("未读取.xlsx"), day, IDS)
            load.assert_not_called()

    def test_every_row_needs_an_exact_valid_date(self):
        for date in (None, "2026-12-14", "2026-02-29", DAY + " 24:00:00", DAY + " 12:60",
                     DAY + " 00:00:61", DAY + "X00:00:00", DAY + " 12:30:00多余内容"):
            with self.subTest(day=date), self.assertRaisesRegex(ValueError, "订货日期"):
                verify_download(_fixture([HEADINGS, ROW, (*ROW[:-2], date, "0")]), DAY, IDS[:1])

    def test_simple_sheet_invalid_quantity_and_unreadable_files(self):
        with self.assertRaisesRegex(ValueError, "宽表"):
            verify_download(_fixture([HEADER, LINE]), DAY, IDS)
        for value in ("0", "-1", "隐私字段"):
            row = list(ROW)
            row[HEADINGS.index("订货数量")] = value
            with self.subTest(quantity=value), self.assertRaisesRegex(ValueError, "订货数量") as error:
                verify_download(_fixture([HEADINGS, row]), DAY, IDS[:1])
            self.assertNotIn("隐私字段", str(error.exception))
        with patch("purchase.verify.load_orders", side_effect=OSError("敏感路径")):
            with self.assertRaisesRegex(ValueError, "读取失败") as error:
                verify_download(Path("未读取.xlsx"), DAY, IDS)
            self.assertNotIn("敏感路径", str(error.exception))


class WideImportTests(unittest.TestCase):
    def setUp(self):
        self.db = plan.open_db(":memory:")
        self.addCleanup(self.db.close)
        self.a = OrderLine(2, "总仓", "番茄", "斤", Decimal("2.000"), "甲店",
                           "订单甲", "0001", "单个", DAY)
        self.b = replace(self.a, row=3, order_id="订单乙")

    def prepare(self, *lines):
        with patch.object(plan, "load_orders", return_value=list(lines)):
            return plan.prepare(self.db, Path("测试.xlsx"))

    def test_simple_sheet_unchanged_fingerprint_and_no_overlap(self):
        simple = replace(self.a, order_id="", item_code="", spec="", order_date="")
        old_hash = plan.fingerprint([(plan.site_key(simple), "番茄", "斤", "2")])
        first = self.prepare(simple)
        self.assertEqual(first["batch"], old_hash)
        self.assertEqual(first["overlap"], 0)
        self.assertTrue(self.prepare(simple)["repeat"])
        self.assertNotEqual(self.prepare(self.a)["batch"], old_hash)

    def test_wide_fingerprint_and_output_include_every_extra_field(self):
        start = self.prepare(self.a)
        line, = start["stores"][0]["lines"]
        for key, value in (("order_id", "订单乙"), ("item_code", "0002"),
                           ("spec", "每包"), ("order_date", "2026-12-16")):
            with self.subTest(key=key):
                self.assertEqual(line[key], getattr(self.a, key))
                changed = self.prepare(replace(self.a, **{key: value}))
                self.assertNotEqual(start["batch"], changed["batch"])
        self.assertTrue(self.prepare(replace(self.a, row=77, quantity=Decimal("2.0")))["repeat"])

    def test_partial_overlap_counts_distinct_orders_and_preserves_all_lines(self):
        first = self.prepare(self.a, self.b)
        self.assertEqual(first["overlap"], 0)
        third = replace(self.a, order_id="订单丙", row=4)
        other = replace(self.b, row=5, item_code="0003")
        partial = self.prepare(self.b, third, other)
        self.assertEqual(partial["overlap"], 1)
        self.assertFalse(partial["repeat"])
        self.assertEqual([x["row"] for x in partial["stores"][0]["lines"]], [3, 4, 5])
        same = self.prepare(other, self.b, third)
        self.assertTrue(same["repeat"])
        self.assertEqual(same["overlap"], 2)
        self.assertEqual(self.prepare(self.a, self.b, third)["overlap"], 3)
        dumped = "\n".join(self.db.iterdump())
        for identifier in ("订单甲", "订单乙", "订单丙"):
            self.assertNotIn(identifier, dumped)

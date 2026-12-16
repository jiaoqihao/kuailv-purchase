import unittest
from decimal import Decimal
from io import BytesIO
from xml.sax.saxutils import escape
from zipfile import ZipFile

from openpyxl.utils import get_column_letter

from purchase.orders import OrderLine, load_orders


HEADER = ("入库仓库", "品项名称", "单位", "订货数量", "收货机构")
LINE = ("总仓", "（补货）冻基围虾70/80", "件", "1.2500", "甲店")
WIDE = ("订单单号", "品项编码", *HEADER)
WIDE_LINE = ("000120", "000072", *LINE)
MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _fixture(*sheets):
    """最小的内存 XLSX，复现导出平台的错误 dimension 和文本型数量。"""
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        archive.writestr("[Content_Types].xml", (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '</Types>'
        ))
        names, targets = [], []
        for i, rows in enumerate(sheets, 1):
            names.append(f'<sheet name="明细{i}" sheetId="{i}" r:id="rId{i}"/>')
            targets.append(f'<Relationship Id="rId{i}" Type="{REL}/worksheet" Target="worksheets/sheet{i}.xml"/>')
            records = []
            for r, row in enumerate(rows, 1):
                cells = []
                for i_col, value in enumerate(row, 1):
                    if value is None:
                        continue
                    col = get_column_letter(i_col)
                    if isinstance(value, tuple):
                        kind, body = value
                    else:
                        kind, body = "inlineStr", f"<is><t>{escape(value)}</t></is>"
                    cells.append(f'<c r="{col}{r}" t="{kind}">{body}</c>')
                records.append(f'<row r="{r}">{"".join(cells)}</row>')
            archive.writestr(f"xl/worksheets/sheet{i}.xml", (
                f'<worksheet xmlns="{MAIN}"><dimension ref="A1"/>'
                f'<sheetData>{"".join(records)}</sheetData></worksheet>'
            ))
        archive.writestr("xl/workbook.xml", (
            f'<workbook xmlns="{MAIN}" xmlns:r="{REL}"><sheets>{"".join(names)}</sheets></workbook>'
        ))
        archive.writestr("xl/_rels/workbook.xml.rels", (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'{"".join(targets)}</Relationships>'
        ))
    stream.seek(0)
    return stream


class OrderImportTests(unittest.TestCase):
    def test_wrong_dimension_duplicate_rows_and_original_name(self):
        lines = load_orders(_fixture([], [HEADER, LINE, (), LINE]))
        self.assertEqual(lines, [
            OrderLine(r, "总仓", "（补货）冻基围虾70/80", "件", Decimal("1.2500"), "甲店")
            for r in (2, 4)
        ])
        self.assertEqual(str(lines[0].quantity), "1.2500")

    def test_reordered_columns_numeric_quantity(self):
        row = (*LINE[:3], ("n", "<v>0.75</v>"), LINE[4])
        result = load_orders(_fixture([HEADER[::-1], row[::-1]]))
        self.assertEqual(result, [OrderLine(2, "总仓", LINE[1], "件", Decimal("0.75"), "甲店")])

    def test_no_partial_output_on_invalid_quantity(self):
        for bad in (None, "0", "-1", "NaN", "Infinity", "1_0", "2斤", ("b", "<v>1</v>")):
            with self.subTest(quantity=bad), self.assertRaisesRegex(ValueError, "第 3 行.*订货数量"):
                load_orders(_fixture([HEADER, LINE, (*LINE[:3], bad, LINE[4])]))

    def test_missing_text_values(self):
        for i in (0, 1, 2, 4):
            with self.subTest(field=HEADER[i]), self.assertRaisesRegex(ValueError, HEADER[i]):
                row = list(LINE)
                row[i] = "  "
                load_orders(_fixture([HEADER, row]))

    def test_reject_formula_even_with_cached_value_and_excel_errors(self):
        for bad, message in [(("n", "<f>1+1</f><v>2</v>"), "公式"), (("e", "<v>#REF!</v>"), "错误值")]:
            with self.subTest(cell=bad), self.assertRaisesRegex(ValueError, "D2.*" + message):
                load_orders(_fixture([HEADER, (*LINE[:3], bad, LINE[4])]))

    def test_invalid_structure(self):
        for sheets, message in [
            ([[]], "没有订货明细"),
            ([[HEADER]], "没有订货明细"),
            ([[HEADER[:-1], LINE]], "表头"),
            ([[HEADER + ("单位",), LINE]], "表头"),
            ([[HEADER, LINE + ("其他",)]], "没有表头"),
            ([[HEADER, LINE], [HEADER, LINE]], "多个非空工作表"),
        ]:
            with self.subTest(sheets=sheets), self.assertRaisesRegex(ValueError, message):
                load_orders(_fixture(*sheets))

    def test_truncated_file(self):
        with self.assertRaisesRegex(ValueError, "XLSX"):
            load_orders(BytesIO(b"PK"))

    def test_wide_export_keeps_codes_and_omits_private_columns(self):
        header = (
            "订单单号", "订单企业", "订货日期", "收货日期", "订货机构", "收货机构",
            "收货人", "联系电话", "联系地址", "收货地址", "快递服务商",
            "入库仓库", "品项编码", "品项名称", "规格", "单位", "税率",
            *(f"其他列{i}" for i in range(12)), "订货数量",
        )
        row = (
            "000120", "企业", "2026-12-15", "2026-12-16", "订货部门", "甲店",
            "某收货人", "隐藏电话", "隐藏地址1", "隐藏地址2", "承运单位",
            "总仓", "000072", LINE[1], "500克/件", "件", "0.03",
            *(None for _ in range(12)), "1.2500",
        )
        result = load_orders(_fixture([header, row]))
        self.assertEqual(result, [
            OrderLine(2, "总仓", LINE[1], "件", Decimal("1.2500"), "甲店",
                      "000120", "000072", "500克/件", "2026-12-15", "订货部门")
        ])
        self.assertNotIn("隐藏", repr(result))

    def test_wide_minimum_columns_and_optional_blanks(self):
        for extra in ((), ("规格", "订货日期")):
            line, = load_orders(_fixture([WIDE + extra, WIDE_LINE]))
            self.assertEqual((line.order_id, line.item_code), ("000120", "000072"))
            self.assertEqual((line.spec, line.order_date), ("", ""))

    def test_wide_numeric_ids_and_excel_date(self):
        row = (("n", "<v>120</v>"), ("n", "<v>72.0</v>"), *LINE, ("n", "<v>46371</v>"))
        line, = load_orders(_fixture([WIDE + ("订货日期",), row]))
        self.assertEqual((line.order_id, line.item_code, line.order_date), ("120", "72", "2026-12-15"))

    def test_wide_required_columns_and_values(self):
        for i, col in enumerate(WIDE):
            with self.subTest(column=col), self.assertRaisesRegex(ValueError, "表头"):
                load_orders(_fixture([WIDE[:i] + WIDE[i+1:], WIDE_LINE]))
            with self.subTest(column=col), self.assertRaisesRegex(ValueError, col):
                load_orders(_fixture([WIDE, WIDE_LINE[:i] + (None,) + WIDE_LINE[i+1:]]))
            with self.subTest(column=col), self.assertRaisesRegex(ValueError, "表头重复"):
                load_orders(_fixture([WIDE + (col,), WIDE_LINE]))

    def test_wide_formula_in_ignored_column_is_rejected(self):
        hidden = ("n", "<f>1+1</f><v>2</v>")
        with self.assertRaisesRegex(ValueError, "H2.*公式"):
            load_orders(_fixture([WIDE + ("联系地址",), WIDE_LINE + (hidden,)]))

"""只读导入餐企订单。每条明细对应源工作簿中的一行。"""

from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
import re
import warnings
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.utils.datetime import from_excel
from openpyxl.utils.exceptions import InvalidFileException


@dataclass(frozen=True)
class OrderLine:
    row: int
    warehouse: str
    name: str
    unit: str
    quantity: Decimal
    organization: str
    order_id: str = ""
    item_code: str = ""
    spec: str = ""
    order_date: str = ""
    ordering_org: str = ""


_HEADERS = ("入库仓库", "品项名称", "单位", "订货数量", "收货机构")
_WIDE_REQUIRED = (*_HEADERS, "订单单号", "品项编码")
_WIDE_COLUMNS = (*_WIDE_REQUIRED, "规格", "订货日期", "订货机构")


def _identifier(value, title: str, location: str) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()  # 文本编码的前导零不可丢失。
    if type(value) in (int, float) and value >= 0 and value.is_integer():
        return str(int(value))
    raise ValueError(f"{location}的{title}必须为非空文本或非负整数")


def _order_date(value, epoch: datetime, location: str) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if type(value) in (int, float):
        try:
            value = from_excel(value, epoch)
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"{location}的订货日期无效") from exc
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        return value.isoformat()
    raise ValueError(f"{location}的订货日期无效")


def _parse_quantity(value, location: str) -> Decimal:
    if isinstance(value, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value.strip()):
        number = Decimal(value.strip())
    elif type(value) in (int, float):
        number = Decimal(str(value))
    else:
        raise ValueError(f"{location}的订货数量必须为正数，实际值为 {value!r}")
    if not number.is_finite() or number <= 0:
        raise ValueError(f"{location}的订货数量必须为正数，实际值为 {value!r}")
    return number


def _read_orders(workbook) -> list[OrderLine]:
    source = None
    lines = []
    for sheet in workbook.worksheets:
        # 原始导出可能将整个工作表的范围错误标记为 A1。
        sheet.reset_dimensions()
        headers = None
        wide = False
        for row, cells in enumerate(sheet.iter_rows(), start=1):
            fields = {}
            nonempty = False
            for column, cell in enumerate(cells):
                if cell.data_type == "f":
                    raise ValueError(f"{sheet.title}!{cell.coordinate} 含公式，请导出原始值")
                if cell.value in (None, ""):
                    continue
                nonempty = True
                # 宽表只提取采购所需列，收货人、电话、地址等不进入明细或错误消息。
                if wide and headers.get(column) not in _WIDE_COLUMNS:
                    continue
                if cell.data_type == "e":
                    raise ValueError(f"{sheet.title}!{cell.coordinate} 含 Excel 错误值")
                fields[column] = cell.value
            if not nonempty:
                continue

            location = f"工作表「{sheet.title}」第 {row} 行"
            if headers is None:
                if source is not None:
                    raise ValueError(f"存在多个非空工作表「{source}」「{sheet.title}」，请单独导出")
                source = sheet.title
                headers = {i: str(value).strip() for i, value in fields.items()}
                labels = list(headers.values())
                wide = set(_WIDE_REQUIRED).issubset(labels)
                if wide:
                    for title in _WIDE_COLUMNS:
                        if labels.count(title) > 1:
                            raise ValueError(f"{location}表头重复：{title}")
                elif sorted(labels) != sorted(_HEADERS):
                    raise ValueError(
                        f"{location}表头不符，简表为 {'、'.join(_HEADERS)}，"
                        "宽表还须包含订单单号和品项编码"
                    )
                continue

            if fields.keys() - headers.keys():
                raise ValueError(f"{location}存在没有表头的数据列")
            values = {headers[i]: value for i, value in fields.items()}
            for title in _HEADERS:
                value = values.get(title)
                if title != "订货数量" and (not isinstance(value, str) or not value.strip()):
                    raise ValueError(f"{location}的{title}必须为非空文本")
            lines.append(OrderLine(
                row=row,
                warehouse=values["入库仓库"].strip(),
                name=values["品项名称"],
                unit=values["单位"].strip(),
                quantity=_parse_quantity(values.get("订货数量"), location),
                organization=values["收货机构"].strip(),
                ordering_org=str(values.get("订货机构", "")).strip(),
                order_id=_identifier(values.get("订单单号"), "订单单号", location) if wide else "",
                item_code=_identifier(values.get("品项编码"), "品项编码", location) if wide else "",
                spec=str(values.get("规格", "")).strip(),
                order_date=_order_date(values.get("订货日期"), workbook.epoch, location),
            ))

    if not lines:
        raise ValueError("工作簿中没有订货明细")
    return lines


def load_orders(path: str | Path) -> list[OrderLine]:
    """校验整个文件后返回明细。任何一行异常都不返回部分订单。"""
    try:
        with warnings.catch_warnings():
            # 平台导出缺少默认样式，不影响读取原始值。
            warnings.filterwarnings("ignore", "Workbook contains no default style", UserWarning)
            workbook = load_workbook(path, read_only=True, data_only=False, keep_links=False)
        with closing(workbook):
            return _read_orders(workbook)
    except (BadZipFile, InvalidFileException) as exc:
        raise ValueError("无法读取订货清单，请提供完整的 XLSX 文件") from exc

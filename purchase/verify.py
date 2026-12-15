"""验收网页勾选订单对应的下载文件，不记录或输出订单号和联系方式。"""

from datetime import datetime
from pathlib import Path
import re

from .orders import OrderLine, load_orders


_DAY = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
_TIME = r"[ T][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?"


def _day(value: str, *, allow_time: bool) -> str:
    pattern = _DAY + (rf"(?:{_TIME})?" if allow_time else "")
    if isinstance(value, str) and re.fullmatch(pattern, value):
        try:
            return datetime.fromisoformat(value).date().isoformat()
        except ValueError:
            pass
    raise ValueError("订货日期无效，请核对日期和时间格式")


def verify_download(path: Path, expected_day: str, expected_ids: list[str]) -> list[OrderLine]:
    """与本次网页选择逐单核对。行数可多于订单数，同一订单的各行都保留。"""
    day = _day(expected_day, allow_time=False)
    if not isinstance(expected_ids, list) or not expected_ids:
        raise ValueError("网页未勾选订单，无法验收下载文件")
    if any(not isinstance(i, str) or not i.strip() for i in expected_ids):
        raise ValueError("网页勾选的订单号无效")
    expected = {i.strip() for i in expected_ids}
    if len(expected) != len(expected_ids):
        raise ValueError("网页勾选的订单号存在重复，请重新核对")

    try:
        lines = load_orders(path)
    except Exception:
        # 文件系统与解析库的异常可能含本机路径、表名或原始单元格值。
        raise ValueError("下载文件读取失败，请检查文件格式、必填列及订货数量") from None

    actual = set()
    for line in lines:
        if not line.order_id or not line.item_code:
            raise ValueError("自动下载验收需要含订单单号和品项编码的宽表，不能使用五列简表")
        if _day(line.order_date, allow_time=True) != day:
            raise ValueError("下载文件中的订货日期与网页选择的日期不一致")
        if not line.quantity.is_finite() or line.quantity <= 0:
            raise ValueError("订货数量必须为正数")
        actual.add(line.order_id)

    if actual != expected:
        raise ValueError(
            f"下载订单与网页勾选不一致，缺少 {len(expected - actual)} 单，"
            f"多出 {len(actual - expected)} 单"
        )
    return lines

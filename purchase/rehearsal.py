"""隔离的餐企订单导出样本。仅写入本次演练临时目录。"""

from openpyxl import Workbook


def workbook(directory, day):
    book = Workbook()
    sheet = book.active
    sheet.append(
        ["订货日期", "收货机构", "入库仓库", "订单单号", "品项编码", "品项名称", "单位", "订货数量"]
    )
    for code, title, qty in [("001", "小白菜", 5), ("002", "番茄", 5)]:
        sheet.append([day, "示例东店", "演练仓库", "SIM001", code, title, "斤", qty])
    book.save(directory / "example.xlsx")
    book.close()

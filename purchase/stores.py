"""只读核对快驴的当前门店。对外仅返回状态和固定提示。"""

import re
import unicodedata

from .android import PACKAGE, Screen


_SELECTION = re.compile(r"(?:选择|切换)(?:收货地址|配送地址|地址|门店|店铺)")
_CURRENT = re.compile(r"当前(?:门店|店铺)[ \t]*:[ \t]*(.+)")
_INCOMPLETE = re.compile(
    r"地址|收货人|联系人|电话|手机|门牌|[路街巷弄]\s*\d|\d+\s*[号室栋幢]|"
    r"(?:\d[\s*-]*){7}|\*{2,}|\.{2,}|未选择|未设置|加载中|^[-—]+$"
)


def _label(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip()


def store_check(page: Screen, expected: str) -> dict:
    """只认同一个控件中明确标注的完整店名。候选店、地址和正文均不作为确认依据。"""
    expected = _label(expected)
    if not expected:
        return {"status": "unbound", "message": "请先绑定该收货机构对应的快驴门店全名。"}
    if page.package != PACKAGE:
        return {"status": "unknown", "message": "无法确认当前页面属于快驴。"}

    visible = {_label(node.text) for node in page.nodes}
    labels = visible.union(_label(text) for text in page.texts)
    # 弹层打开时，底下的购物车仍可能包含旧店名。选择界面优先于所有店名证据。
    if any(_SELECTION.search("".join(text.split())) for text in labels):
        return {"status": "selection", "message": "正在选择地址或门店，请选定后返回快驴再核对。"}

    names = {m[1].strip() for text in labels if (m := _CURRENT.fullmatch(text))}
    if len(names) > 1:
        return {"status": "conflict", "message": "页面显示多个不同的当前门店，请在快驴中核对。"}
    # 有控件坐标时，以可见控件为准，不能只依靠输入提示、描述或多个控件拼接。
    if not names or not any(_CURRENT.fullmatch(text) for text in (visible or labels)):
        return {"status": "unknown", "message": "未发现明确标注的当前门店全名，请在快驴中核对。"}
    name = names.pop()
    if not name or _INCOMPLETE.search(name):
        return {"status": "unknown", "message": "当前门店名称不完整或包含地址等信息，无法确认。"}
    if name != expected:
        return {"status": "conflict", "message": "快驴当前门店与绑定门店不一致，请检查绑定或切换门店。"}
    return {"status": "match", "message": "快驴页面标注的当前门店与绑定门店全名一致。"}

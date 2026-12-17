"""离线快驴页面回放。规格、价格和门店均为示例，不访问手机和网络。"""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
from xml.etree import ElementTree as ET

from .android import PACKAGE, parse_screen
from .device import Frame, Point, Review
from .packing import Product
from .plan import fingerprint, number


def _sample(name, supplier, size, price, bought=False, unit="斤"):
    return Product(name, supplier, f"{size}{unit}", Decimal(size), unit, Decimal(price), bought)


def catalog() -> dict[str, list[Product]]:
    return {
        "小白菜": [
            _sample("小白菜 普通", "示例菜场甲", 5, "9.30"),
            _sample("小白菜 普通", "示例菜场甲", 10, "18.50"),
            _sample("小白菜 普通", "示例菜场乙", 3, "4.98", True),
        ],
        "番茄": [
            _sample("番茄", "示例菜场甲", 5, "12.50"),
            _sample("番茄", "示例菜场乙", 5, "13.00", True),
        ],
        "苹果": [
            _sample("苹果", "示例果园甲", 5, "20.00"),
            _sample("苹果", "示例果园乙", 5, "21.20", True),
        ],
        "菠菜": [_sample("菠菜", "示例菜场甲", 2, "5.90")],
        "大馒头": [_sample("大馒头", "示例面点铺", 5, "6.80", True, "个")],
    }


def sample_plan() -> dict:
    stores = []
    for index, (name, lines) in enumerate(
        [
            (
                "示例东店",
                [("小白菜", 15, "斤"), ("番茄", 5, "斤"), ("苹果", 10, "斤"), ("菠菜", 3, "斤")],
            ),
            ("示例西店", [("大馒头", 10, "个")]),
        ]
    ):
        store: dict = {
            "key": fingerprint(["demo", name]),
            "app": name,
            "org": name,
            "warehouse": "演练仓库",
            "lines": [],
        }
        for i, (product, qty, unit) in enumerate(lines):
            store["lines"].append(
                {
                    "row": index * 4 + i + 2,
                    "name": product,
                    "unit": unit,
                    "qty": str(qty),
                    "query": product,
                    "duplicate": False,
                    "restock": False,
                    "spec": "",
                    "order_id": f"demo-{index}",
                    "item_code": f"item-{i}",
                    "order_date": "",
                }
            )
        stores.append(store)
    return {
        "batch": fingerprint(stores),
        "stores": stores,
        "total": 5,
        "file": "离线演练清单",
        "repeat": False,
        "overlap": 0,
    }


class VirtualDevice:
    """用控件位置驱动页面切换。点击和读回走完整的 XML 解析链路。"""

    identity = "offline-demo"
    width, height = 1080, 2340

    def __init__(self):
        self.stores = [s["app"] for s in sample_plan()["stores"]]
        self.current = self.stores[-1]
        self.carts = {name: Counter() for name in self.stores}
        self.catalog = catalog()
        self.state = "cart"
        self.query = ""
        self.opened = set()
        self.trace = []
        self.all_selected = False
        self._targets = {}

    @property
    def counts(self):
        return self.carts[self.current]

    def _node(self, text, x, y, width=235, action=None, kind="TextView", **attrs):
        bounds = f"[{x},{y}][{x+width},{y+54}]"
        ET.SubElement(
            self._root,
            "node",
            text=str(text),
            bounds=bounds,
            package=PACKAGE,
            attrib={"class": "android.widget." + kind, **attrs},
        )
        if action:
            self._targets[x + width // 2, y + 27] = action

    def _cart(self):
        self._node("购物车", 20, 96)
        self._node("当前门店：" + self.current, 260, 96, 520)
        self._node("\ue059", 810, 96, 66, ("picker",))
        managing = self.state in ("manage", "delete_prompt")
        if managing:
            self._node("退出管理", 900, 96, 130, ("cart",))
        else:
            self._node("管理", 900, 96, 130, ("manage",))
        top = 250
        if not self.counts:
            self._node("购物车为空，快来选购吧", 210, top, 600)
        for products in self.catalog.values():
            for product in products:
                if not self.counts[product.sku]:
                    continue
                self._node("供应商：" + product.supplier, 50, top, 575)
                self._node(product.name, 60, top + 62, 370)
                self._node(product.spec, 440, top + 62)
                self._node("包价"+number(product.price)+"/份",600,top+62)
                self._node("数量：" + str(self.counts[product.sku]), 800, top + 62)
                top += 148
        if managing:
            self._node("全选", 102, 2220, 110, ("select_all",), selected=str(self.all_selected).lower())
            self._node("删除", 849, 2220, 100, ("delete_prompt",))
            if self.state == "delete_prompt":
                self._node(f"确认要删除这{len(self.counts)}种商品么？", 240, 940, 600)
                self._node("取消", 250, 1120, 100, ("manage",))
                self._node("删除", 730, 1120, 100, ("clear",))
            return
        self._node("去选购", 300, top + 115, 260, ("home",))
        self._node("同行都在买", 50, top + 260)
        self._node("去结算", 790, 2110, 260, ("forbidden",))

    def _results(self):
        self._node(self.query, 115, 95, 413, ("editor",))
        self._node("综合排序", 32, 362)
        self._node("筛选", 860, 362, 183)
        top = 486
        groups = {}
        for item in self.catalog.get(self.query, []):
            groups.setdefault(item.family, []).append(item)
        for family, variants in groups.items():
            first = variants[0]
            if first.bought:
                self._node("昨天买过", 320, top, 172)
            self._node(first.name, 510, top, 480)
            self._node(first.quality or {0:"普通",1:"超低客诉·口碑好货",2:"优质"}[first.grade], 345, top + 76)
            self._node(f"月售{first.sales or 2000}+", 345, top + 150)
            top += 240
            if len(variants) > 1 and family not in self.opened:
                rates = [v.price / v.size for v in variants]
                self._node("¥", 345, top, 25)
                self._node(f"{min(rates)}-{max(rates)}", 372, top, 188)
                self._node("/" + first.unit, 600, top, 76)
                self._node("选规格", 890, top, 172, ("expand", family))
                top += 100
            else:
                for product in variants:
                    self._node(product.spec, 345, top, 85)
                    self._node("¥", 435, top, 28)
                    self._node(number(product.price / product.size), 470, top, 109)
                    self._node("/" + product.unit, 590, top, 62)
                    self._node("共¥" + number(product.price), 655, top, 156)
                    if self.counts[product.sku]:
                        self._node("－", 820, top, 49, ("forbidden",))
                        self._node(self.counts[product.sku], 880, top, 58)
                    self._node("＋", 975, top, 70, ("plus", product.sku))
                    top += 100
            self._node(first.supplier, 345, top, 300)
            self._node("进店", 660, top, 130)
            if family in self.opened:
                self._node("收起", 900, top, 152)
            top += 130
        self._node("\ue012", 45, 2110, 110, ("cart",))
        # 真实的搜索浮层下还会返回首页内容，不能把背景推荐并入结果。
        self._node("帮我挑", 900, 2130, 145)
        self._node("首页", 39, 90)
        self._node("常买清单", 100, 1100)
        self._node("推荐菜", 100, 1210)
        self._node("月售200+", 100, 1300)
        self._node("1斤", 100, 1340)
        self._node("¥1", 300, 1340)

    def capture(self) -> Frame:
        self._root = ET.Element("hierarchy", rotation="0")
        self._targets = {}
        if self.state in {"cart", "manage", "delete_prompt"}:
            self._cart()
        elif self.state == "picker":
            self._node("选择收货地址", 100, 90, 500)
            for i, store in enumerate(self.stores):
                y = 300 + i * 418
                self._node("\ue01c" if store == self.current else "\ue01e", 10, y + 55, 75)
                self._node("分", 106, y, 50)
                self._node(store, 170, y, 610, ("choose", store))
            self._node("没有更多了", 350, 1550)
        elif self.state == "home":
            self._node("首页", 35, 105)
            self._node("搜索", 863, 176, 185, ("editor",))
            self._node("购物车", 700, 2270, 120, ("cart",))
        elif self.state == "editor":
            self._node(self.query, 60, 108, 732, kind="EditText", focused="true")
            self._node("搜索", 891, 108, 154, ("results",))
        elif self.state == "results":
            self._results()
        else:
            raise Review("演练页面状态异常")
        return Frame(
            parse_screen(ET.tostring(self._root, encoding="unicode")), self.width, self.height
        )

    def tap(self, point: Point):
        action = self._targets.get(point)
        if not action or action[0] == "forbidden":
            raise AssertionError("演练发现计划外点击")
        self.trace.append(action)
        kind = action[0]
        if kind == "clear":
            assert self.state == "delete_prompt" and self.all_selected
            self.counts.clear()
            self.all_selected = False
            self.state = "cart"
        elif kind == "select_all":
            self.all_selected = not self.all_selected
        elif kind == "plus":
            self.counts[action[1]] += 1
        elif kind == "choose":
            self.current = action[1]
            self.state = "cart"
        elif kind == "expand":
            self.opened.add(action[1])
        else:
            self.state = kind
            if kind == "editor":
                self.query = ""
                self.opened.clear()

    def back(self):
        if self.state != "picker":
            raise AssertionError("演练发现计划外返回操作")
        self.state = "cart"

    def enter_query(self, text: str):
        if self.state != "editor":
            raise AssertionError("搜索框未打开")
        self.query = text
        self.trace.append(("query", text))

    def settle(self):
        pass

    def scroll(self, *, forward: bool):
        # 基础演练数据只有一屏，滑到底时画面保持不变。
        self.trace.append(("scroll", forward))

    def image(self):
        if self.state == "manage":
            from PIL import Image
            return Image.new("RGB", (self.width, self.height), "white")
        raise Review("演练页面没有可识别的加号")

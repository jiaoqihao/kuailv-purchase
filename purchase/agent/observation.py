"""多模态观察。模型返回的候选只是一条线索，操作依据由独立工具复查。"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from hashlib import sha256
import re

from ..android import PACKAGE
from ..checkout import require
from ..device import Frame, Review
from ..mobile import active_layer, failed_search, _is_home, _search_inputs
from ..cart_screen import is_cart
from ..packing import clean
from ..stores import store_check
from ..visual_cards import region_text
from .schemas import encode

SECRET = re.compile(r"验证码|登录密码|支付密码|安全验证|重新登录|输入密码|身份验证|API\s*Key|sk-[a-zA-Z0-9]{14,}", re.I)
TRADE = re.compile(r"提交订单|支付订单|收银台|确认支付|付款码|立即支付|确认订单|确认收货|申请退款|商龙发货|取消订单|确认删除")
PAGE_TYPES = {"home", "editor", "results", "spec", "detail", "cart", "popup", "unknown"}
ATTRS = ("title", "brand", "category", "variety", "processing", "quality", "supplier",
         "monthly_sales", "package", "sale_price", "reference_price", "unit_price",
         "promotion", "stock", "product_id", "spec_id", "appearance", "purchase_label")
ACTIONS = {"detail", "spec", "suppliers", "plus", "minus", "plus_y"}


def safe_frame(frame, *, receipt=False):
    require(frame.page.package == PACKAGE and frame.width < frame.height, "快驴前台应用或方向变化")
    require(not frame.page.sensitive and not any(SECRET.search(t) for t in frame.page.texts),
            "遇到登录、验证或敏感页面，已停止采集")
    if not receipt:
        require(not any(TRADE.search(n.text) for n in frame.nodes), "交易或确认页面不允许智能体操作")
    return frame


def capture(device, *, receipt=False):
    if hasattr(device, "observe"):
        frame, image = device.observe()
    else:
        frame = safe_frame(device.capture(), receipt=receipt)
        image = device.image()
    safe_frame(frame, receipt=receipt)
    require(image.size == (frame.width, frame.height), "控件与截图尺寸不符")
    return frame, image


def controls(frame):
    return [[idx, n.text, list(n.bounds), n.kind, n.clickable, n.enabled, n.selected]
            for idx, n in enumerate(frame.nodes) if frame.contains(n.center)]


def _ref(value, frame, box=None):
    if type(value) is int:
        if 0 <= value < len(frame.nodes):
            return value
        raise Review("引用了未观察到的控件")
    if not isinstance(value, str) or not value:
        return None
    if value.isdecimal() and len(value) <= 4 and int(value) < len(frame.nodes):
        return int(value)
    matches = [i for i, n in enumerate(frame.nodes) if clean(n.text) == clean(value)
               and (not box or box[1] <= n.center[1] <= box[3])]
    return matches[0] if len(matches) == 1 else None


def bounds(value, frame):
    require(isinstance(value, list) and len(value) == 4 and all(type(x) is int for x in value)
            and 0 <= value[0] < value[2] <= frame.width and 0 <= value[1] < value[3] <= frame.height,
            "商品区域越界或缺失")
    return value


def parse_visual(value, frame):
    cards = value.get("cards")
    require(value.get("page") in PAGE_TYPES and isinstance(cards, list) and len(cards) <= 40,
            "观察结果缺少页面类型或商品列表")
    targets = value.get("targets") or {}
    require(isinstance(targets, dict), "页面操作对象无效")
    result = dict(page=value["page"], cards=[], targets={}, problem=str(value.get("problem", ""))[:300])
    if failed_search(frame):
        result.update(page="popup",problem="搜索服务加载失败，没有可购报价。可点本屏的重新加载，持续失败则改词或返回。")
        return result
    if any(n.focused for n in _search_inputs(frame)) and result["page"] != "popup":
        result.update(page="editor", input=next(n.text for n in _search_inputs(frame) if n.focused))
    elif is_cart(frame) and result["page"] != "popup":
        result["page"] = "cart"
    elif {"加入收藏", "购物车", "加入购物车"} <= set(frame.page.texts):
        result["page"] = "detail"
    elif {"销量", "综合排序"} <= set(frame.page.texts) and result["page"] in {"unknown", "detail", "spec"}:
        result["page"] = "results"
    for k in ("search", "sort", "dismiss"):
        if k in targets and (idx := _ref(targets[k], frame)) is not None:
            result["targets"][k] = idx
    for index, raw in enumerate(cards):
        require(isinstance(raw, dict), "商品卡片无效")
        card = {"index": index}
        for name in ATTRS:
            val = raw.get(name)
            require(val is None or type(val) in (str, int, float) and len(str(val)) <= 200,
                    "商品属性类型无效")
            card[name] = "" if val is None else str(val).strip()
        card["box"] = box = bounds(raw.get("box"), frame)
        quantity = raw.get("quantity")
        require(quantity is None or type(quantity) is int and 0 <= quantity <= 9999, "商品份数无效")
        card["quantity"] = quantity
        evidence, actions = raw.get("evidence") or [], raw.get("actions") or {}
        require(isinstance(evidence, list) and len(evidence) < 100 and isinstance(actions, dict),
                "证据格式不正确")
        card["evidence"] = sorted({i for ref in evidence if (i := _ref(ref, frame, box)) is not None})
        # 观察模型可能将末尾等级单独放到了 quality，补回标题时只采用证据中唯一的完整原文。
        if card["title"] and card["quality"]:
            wanted = clean(card["title"] + card["quality"]).replace(" ", "")
            full = [frame.nodes[i].text for i in card["evidence"]
                    if clean(frame.nodes[i].text).replace(" ", "") == wanted]
            if len(full) == 1:
                card["title"] = full[0]
        card["actions"] = {}
        for key, ref in actions.items():
            if key == "plus_y" and type(ref) is int and box[1] <= ref <= box[3]:
                card["actions"][key] = ref
            elif key in ACTIONS - {"plus_y"} and (i := _ref(ref, frame, box)) is not None:
                card["actions"][key] = i
        card["missing"] = [str(s)[:60] for s in raw.get("missing") or []][:10]
        result["cards"].append(card)
    return result


@dataclass
class Observation:
    id: str
    digest: str
    frame: Frame = field(repr=False)
    image: object = field(repr=False)
    view: dict = field(repr=False)
    ocr: list = field(default_factory=list, repr=False)

    def context(self):
        return dict(observation_id=self.id, **self.view)


class Observer:
    def __init__(self, device, store, model, trace):
        self.device, self.store, self.model, self.trace = device, store, model, trace
        self.cache = {}
        self.current = None

    def read(self, code, *, previous=None, goal=None, known=(), region=None, force=False, local_navigation=False):
        self.current = None
        for attempt in range(3):
            raw, image = capture(self.device)
            # 搜索框动画中会先出现历史和推荐流，短暂缺少焦点。此时不把搜索按钮当首页入口。
            if (attempt < 2 and previous and previous.get("button","").startswith(("搜索框 · ", "搜索商品"))
                    and {"历史搜索", "搜索"} <= set(raw.page.texts)
                    and not any(n.focused for n in _search_inputs(raw))):
                self.device.settle()
                continue
            if not any(n.text in {"加载中...", "加载中…", "加载中"} for n in raw.nodes):
                break
            self.device.settle()
        else:
            raise Review("页面仍在加载，请等待或重新进入")
        frame = active_layer(raw)
        state = store_check(frame.page, self.store)["status"]
        require(state not in {"selection", "conflict"}, "快驴门店变化，暂停操作")
        info = dict(width=frame.width, height=frame.height, package=frame.page.package,
                    store=self.store, store_check=state, nodes=controls(frame), previous=previous,
                    requirement=goal, known=known)
        obs, digest = self.trace.observe(code, image, {**info, "tree": raw.page.tree})
        pictures = [image]
        if region is not None:
            x, y, r, b = bounds(region, frame)
            require((r - x) * (b - y) <= frame.width * frame.height * .8, "请缩小检查范围")
            pictures.append(image.crop(region).resize(((r - x) * 2, (b - y) * 2)))
            info["zoom_region"] = region
        local_page = ""
        if local_navigation and not force and region is None and not failed_search(frame):
            if any(n.focused for n in _search_inputs(frame)):
                local_page = "editor"
            elif _is_home(frame):
                local_page = "home"
            elif is_cart(frame) and "综合排序" not in frame.page.texts:
                local_page = "cart"
        key = sha256(encode([digest, info["nodes"], region, local_page]).encode()).hexdigest()
        if local_page:
            view, ocr = parse_visual({"page": local_page, "cards": []}, frame), []
        elif force or key not in self.cache:
            if not frame.nodes or region is not None:
                try:
                    info["ocr"] = region_text(image, region or (0, 0, frame.width, frame.height))
                except Review:
                    info["ocr"] = []
            result = self.model.ask("observer", info, images=pictures,
                                    validate=lambda v: parse_visual(v, frame))
            if len(self.cache) >= 24:
                self.cache.pop(next(iter(self.cache)))
            self.cache[key] = (result, info.get("ocr", []))
        # 候选、操作按钮和已验证搜索词均属于本次观察。缓存只复用原始视觉结果。
        if not local_page:
            view, ocr = deepcopy(self.cache[key])
        self.trace.describe(obs, {**info, "tree": raw.page.tree, "visual": view, "ocr": ocr})
        self.current = Observation(obs, digest, frame, image, view, ocr)
        return self.current

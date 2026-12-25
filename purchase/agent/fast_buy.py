"""按平台销量结果的前五至前十个商品卡选购。"""

from decimal import Decimal
import os

from ..checkout import require
from ..device import Review
from ..mobile import _empty_results
from .checkpoint import event
from .identity import norm, observed_title_index, sku
from .navigation import SALES, StaleNavigation, result_matches


class FastBuyer:
    def __init__(self, model, harness):
        self.model, self.h = model, harness
        self.quick = os.environ.get("KUAILV_FILL_MISSING") == "1"
        self.ranks = {}
        self.opened = set()
        self.inspected = set()
        self.last_frame = ()
        self.reprice = False

    def _action(self, tool, **args):
        self.h.budget.next()
        return self.h.call(dict(observation_id=self.h.seen.id, tool=tool, args=args))

    def _click(self, kind, label=None):
        matches = [i for i, b in self.h.buttons.items() if b.kind == kind and (label is None or b.label in label)]
        if len(matches) == 1:
            self._action("点击按钮", button=matches[0])
            return True
        return False

    def _observe(self):
        h = self.h
        inspected = False
        for _ in range(5):
            h.budget.check()
            seen = h.observe()
            if seen.view["page"] != "popup" or any(b.kind == "reload" for b in h.buttons.values()):
                return seen
            try:
                if self._click("popup") or self._click("visual_dismiss"):
                    continue
                if not inspected:
                    h.inspect = inspected = True
                elif "返回" in seen.view["tools"]:
                    self._action("返回")
            except StaleNavigation:
                continue
        raise Review("未能确认弹窗已关闭")

    def _search(self, term):
        h = self.h
        for _ in range(10):
            seen = self._observe()
            page, tools = seen.view["page"], seen.view["tools"]
            try:
                if h.nav.typed == term and page in {"results", "spec"} and result_matches(seen.frame, term):
                    # 提交后弹窗遮挡时，在关闭后重新核实实际查询。
                    h.nav.last_query, h.nav.typed = term, ""
                    continue
                if term in {h.nav.last_query, h.nav.typed} and _empty_results(seen.frame) and result_matches(seen.frame, term):
                    return False
                if h.search_verified and h.nav.last_query == term:
                    if self.quick:
                        return True
                    sales = [b for b in h.buttons.values() if b.kind == "sort" and b.label in SALES]
                    if len(sales) == 1:
                        h.catalog.current_prices.clear()
                        if not sales[0].node.selected:
                            self._click("sort", SALES)
                        seen = self._observe()
                        require(h.search_verified and h.nav.last_query == term
                                and not any(b.kind == "sort" and b.label == "综合排序" and b.node.selected
                                            for b in h.buttons.values()),
                                "未能核实销量排序后的搜索结果")
                        return not _empty_results(seen.frame)
                if self._click("reload"):
                    continue
                if page == "editor":
                    if h.nav.typed == term:
                        if self._click("submit") or self._click("keyboard"):
                            continue
                    elif "输入文字" in tools:
                        self._action("输入文字", text=term)
                        continue
                elif self._click("focus") or self._click("home") or self._click("tab"):
                    continue
                if page in {"cart", "detail", "spec", "popup", "editor"} and "返回" in tools:
                    self._action("返回")
                elif "滑动" in tools and "下" in seen.view.get("swipe_directions", ("下",)):
                    self._action("滑动", direction="下")
                else:
                    self._action("等待")
            except StaleNavigation:
                continue
            except Review as exc:
                if str(exc) != "未核实搜索结果中的关键词，请重新观察" or h.nav.typed != term:
                    raise
        raise Review("未找到当前采购品项的销量排序入口")

    @staticmethod
    def _group(card):
        return norm(card["title"]), norm(card.get("monthly_sales")).removeprefix("月售")

    def _cards(self, seen):
        located = [(i, c) for c in seen.view["cards"] if (i := observed_title_index(seen, c)) is not None]
        return [c for _, c in sorted(located, key=lambda pair: seen.frame.nodes[pair[0]].center[::-1])]

    def _record(self, seen):
        require(self.h.search_verified, "搜索结果翻页后未能核实商品来源")
        cards = self._cards(seen)
        visible = tuple(dict.fromkeys(self._group(c) for c in cards))
        if self.last_frame and visible and not set(self.last_frame).intersection(visible):
            require(all(key in self.ranks for key in visible), "搜索列表未能核实跨屏顺序")
        for key in visible:
            if len(self.ranks) < 10:
                self.ranks.setdefault(key, len(self.ranks))
        if visible:
            self.last_frame = visible
        return cards, visible

    def _expand(self, seen, cards, limit):
        h = self.h
        quoted = {self._group(h.catalog.cards[q["candidate_id"]]) for q in h.comparison["quotes"]
                  if q["candidate_id"] in h.catalog.visible}
        for card in cards:
            key = self._group(card)
            if self.ranks.get(key, limit) >= limit or card.get("stock") == "sold_out":
                continue
            actions = card.get("actions", {})
            title = observed_title_index(seen, card)
            expand = [seen.frame.nodes[i] for k in ("spec", "suppliers") if (i := actions.get(k)) is not None]
            detail = seen.frame.nodes[title]
            for index, button in h.buttons.items():
                attempt = (key, button.kind)
                if attempt in self.opened:
                    continue
                if (button.kind == "expand" and (button.node in expand or
                        button.label.split(" · ", 1)[-1] == card["title"]) and not button.label.startswith("收起")):
                    pass
                elif not (button.kind == "detail" and button.node == detail and key not in quoted
                          and not expand and card.get("candidate_id")):
                    continue
                self._action("点击按钮", button=index)
                self.opened.add(attempt)
                if button.kind == "detail":
                    h.inspect = True
                    detail_seen = self._observe()
                    if detail_seen.view["page"] == "detail":
                        self._action("返回")
                return True
        return False

    def _scan(self, limit, seen):
        last = None
        for _ in range(9):
            try:
                cards, visible = self._record(seen)
                if self._expand(seen, cards, limit):
                    last = None
                elif self._needs_inspection(cards, limit):
                    self.h.inspect = True
                elif len(self.ranks) >= limit or not visible or visible == last:
                    return seen
                elif "滑动" not in seen.view["tools"]:
                    return seen
                else:
                    last = visible
                    self._action("滑动", direction="上")
            except StaleNavigation:
                pass
            seen = self._observe()
        return seen

    def _needs_inspection(self, cards, limit):
        if self.inspected:
            return False
        missing = {self._group(card) for card in cards if
                   self.ranks.get(self._group(card), limit) < limit and card.get("stock") != "sold_out" and
                   card.get("excluded") not in {"购物车已标记该款缺货", "该规格点击前数量无法核实"} and
                   not card.get("candidate_id") and not card.get("actions", {}).get("spec")}
        self.inspected.update(missing)
        return bool(missing)

    def _choices(self, limit, checked):
        h = self.h
        quotes = [q for q in h.comparison["quotes"] if not q["shortage"] and
                  h.catalog.cards[q["candidate_id"]]["query"] == h.nav.last_query and
                  self.ranks.get(self._group(h.catalog.cards[q["candidate_id"]]), limit) < limit]
        unknown = [q for q in quotes if q["candidate_id"] not in checked]
        if unknown:
            evidence = []
            for q in unknown:
                card = h.catalog.cards[q["candidate_id"]]
                evidence.append({k: card[k] for k in ("candidate_id", "title", "package", "supplier",
                                 "appearance", "processing", "piece_labels", "quality", "descriptions")
                                 if card.get(k)})
            ids = {q["candidate_id"] for q in unknown}

            def validate(value):
                eligible = value.get("eligible")
                require(isinstance(eligible, list) and all(isinstance(k, str) and k in ids for k in eligible),
                        "模型没有返回本批有效候选编号")
                return set(eligible)

            requirement = {k: h.requirement[k] for k in ("name", "spec", "qty", "unit")}
            eligible = self.model.ask("match", dict(original=requirement, candidates=evidence,
                                      allow_substitutes=self.quick),
                                      validate=validate, max_tokens=700)
            checked.update({key: key in eligible for key in ids})
        def rank(offer):
            position = self.ranks[self._group(h.catalog.cards[offer["candidate_id"]])]
            return (position,) if self.quick else (Decimal(offer["total"]), position)
        return sorted((q for q in quotes if checked[q["candidate_id"]]), key=rank)

    def _add(self, offer):
        h, key = self.h, offer["candidate_id"]
        for _ in range(9):
            seen = h.seen or self._observe()
            try:
                buttons = [(i, b) for i, b in h.buttons.items() if b.candidate == key and b.kind in {"plus", "cart_plus"}]
                if len(buttons) == 1:
                    index, button = buttons[0]
                    request = dict(observation_id=seen.id, tool="点击按钮", args={"button": index})
                    if button.kind == "plus":
                        current = h.catalog.visible[key]
                        if current["sale_price"] != offer["pack_price"]:
                            self.reprice = True
                            return None
                        request["selection"] = dict(candidate_id=key, count=offer["count"],
                                                     difference="数量偏差" if Decimal(offer["delta"]) else "完全符合",
                                                     reason=("核实同类商品可购，直接买足" if self.quick else
                                                             "匹配原单品名与规格，按本批足量报价的最低总价加购"))
                    h.budget.next()
                    result = h.call(request)
                    if result.get("done") or result.get("replan"):
                        return result
                    continue
                if key in h.catalog.visible:
                    return None
                if not h.search_verified or "滑动" not in seen.view["tools"]:
                    return None
                rank = self.ranks[self._group(h.catalog.cards[key])]
                visible = [self.ranks[g] for g in (self._group(c) for c in self._cards(seen)) if g in self.ranks]
                self._action("滑动", direction="下" if not visible or rank < min(visible) else "上")
            except StaleNavigation:
                pass
            except Review as exc:
                if (str(exc).startswith(("加购前页面已刷新", "加号被遮挡")) and
                        not h.catalog.locked_id):
                    h.inspect = True
                    h.observer.current = None
                    continue
                if str(exc).startswith(("该规格点击前数量无法核实", "购物车已经有同款",
                                        "已达该规格可购上限", "购物车已标记该款缺货")) and not h.catalog.locked_id:
                    return None
                raise
        return None

    def run(self, queries):
        for term in queries:
            if not self._search(term):
                continue
            self.ranks.clear()
            self.opened.clear()
            self.inspected.clear()
            self.last_frame = ()
            checked = {}
            for scan in ((0, 5, 10) if self.quick else (5, 10)):
                seen = self.h.seen or self._observe()
                limit = scan or 5
                if scan:
                    self._scan(limit, seen)
                else:
                    self._record(seen)
                for _ in range(2):
                    self.reprice = False
                    choices = self._choices(limit, checked)
                    with self.h.db:
                        event(self.h.db, self.h.source, "销量报价", dict(limit=limit, ranked=len(self.ranks),
                              eligible=[q["candidate_id"] for q in choices]), self.h.code)
                    for offer in choices:
                        if sku(self.h.catalog.cards[offer["candidate_id"]]) in self.h.cart.order.current.quantities:
                            continue
                        result = self._add(offer)
                        if result is not None:
                            return result
                        require(not self.h.catalog.locked_id, "已核实部分加购，等待重新定位该商品")
                        if self.reprice:
                            break
                    if not self.reprice:
                        break
            break
        raise Review("销量候选中没有可加购的合格报价或库存不足")

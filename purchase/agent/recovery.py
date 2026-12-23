"""单品预算和无进展检测。异常交给独立恢复上下文。"""

from dataclasses import dataclass, field
import time

from ..device import Review


class BudgetExceeded(Review):
    pass


class WriteUncertain(Review):
    """必须先核账，不能把未确认的写操作当成普通导航错误。"""


@dataclass
class Budget:
    config: object
    start: float = field(default_factory=time.monotonic)
    turns: int = 0
    stale: int = 0
    searches: set = field(default_factory=set)
    failed: set = field(default_factory=set)

    def check(self, *, check_stale=True):
        if time.monotonic() - self.start >= self.config.seconds:
            raise BudgetExceeded("达到单品时间预算")
        if check_stale and self.stale >= self.config.stagnant:
            raise BudgetExceeded("连续操作没有进展，已挂起本行")

    def next(self, *, check_stale=True):
        self.check(check_stale=check_stale)
        if self.turns >= self.config.turns:
            raise BudgetExceeded("达到单品决策轮数")
        self.turns += 1

    def search(self, term, signature):
        if (term, signature) in self.failed:
            raise Review("页面条件未变化，禁止重复失败搜索")
        if term not in self.searches and len(self.searches) >= self.config.searches:
            raise BudgetExceeded("达到不同搜索词预算")
        self.searches.add(term)


def compact(history, keep=6):
    prior = history[:-keep]
    return {"completed_steps": len(prior),
            "confirmed": [e for e in prior if e.get("confirmed")],
            "recent": history[-keep:]}


def edge_direction(seen):
    """仅对已定位且被边缘检查拦下的规格给出手指方向。两侧都有目标时交给模型。"""
    from .identity import norm
    frame = seen.frame
    directions = set()
    for card in seen.view.get("cards", ()):
        if not card.get("excluded", "").startswith("规格行靠近屏幕边缘"):
            continue
        spec = norm(card.get("package"))
        if not spec:
            continue
        rows = [n.center[1] / frame.height for i, n in enumerate(frame.nodes)
                if i in card["evidence"] and norm(n.text) == spec and frame.contains(n.center)]
        if len(rows) == 1:
            if rows[0] <= .10:
                directions.add("下")
            elif rows[0] >= .92:
                directions.add("上")
    return directions.pop() if len(directions) == 1 else ""


class NavigationRecovery:
    """单品内只引导浏览，不复用报价、加购坐标或旧观察。"""

    def __init__(self):
        self.stale = {}
        self.visits = {}
        self.open_detail = None
        self.returned = set()
        self.scrolled = set()

    @staticmethod
    def _state(query, seen, button):
        """只比较当前候选和价格，同卡重新编号或时钟变化不算新进展。"""
        if button.kind != "detail" and not (
            button.kind == "expand" and " · " in button.label and not button.label.startswith("收起")
        ):
            return None
        fields = ("title", "supplier", "package", "sale_price", "stock", "excluded", "candidate_id")
        return (query, button.kind, button.label, tuple(tuple(c.get(k) for k in fields)
                                                       for c in seen.view.get("cards", ())))

    def record(self, query, seen, button, *, stale=False):
        if not button or button.kind not in {"expand", "sort", "detail"}:
            return
        state = self._state(query, seen, button)
        key = state or (query, button.label, button.point)
        if stale:
            self.stale[key] = self.stale.get(key, 0) + 1
        else:
            self.stale.pop(key, None)
            if state:
                self.visits[state] = self.visits.get(state, 0) + 1
            if button.kind == "detail":
                self.open_detail = state

    def prepare(self, query, seen, buttons):
        """按商品和搜索词识别连续失效的目标，跨帧编号变化也不重复点击。"""
        self.open_detail = None
        keep = {}
        for i, button in buttons.items():
            state = self._state(query, seen, button)
            key = state or (query, button.label, button.point)
            if button.kind in {"expand", "sort", "detail"} and self.stale.get(key, 0) >= 2:
                seen.view["navigation"] = "相同控件连续两次刷新失效。已跳过该控件，请滚动、改词或核对其他规格。"
                continue
            if state in self.returned or self.visits.get(state, 0) >= 2:
                seen.view["navigation"] = "已核查该入口，列表报价没有变化。请核实当前报价、滚动或换词搜索。"
                continue
            keep[i] = button
        if not any(b.kind == "plus" for b in keep.values()):
            direction = edge_direction(seen)
            if direction and (query, direction) not in self.scrolled:
                seen.view["navigation"] = f"规格行在屏幕边缘，手指向{direction}滑动，再核对最新报价和加号。"
        return keep

    def recover(self, seen, query, verified, buttons, cmd):
        # 优先使用模型提出的有效动作。只在准备因缺少加号而停止时补一次只读导航。
        if "review" not in cmd or not query or len(self.scrolled) + len(self.returned) >= 4:
            return cmd
        reason = cmd["review"]
        if not any(token in reason for token in ("报价", "按钮", "加号", "加购", "边缘", "不可见", "控件")):
            return cmd
        if any(token in reason for token in ("门店", "支付", "付款", "登录", "授权", "结果不明", "已点击")):
            return cmd
        view = seen.view
        if (view["page"] == "detail" and self.open_detail and self.open_detail[0] == query
                and "返回" in view["tools"] and not buttons and
                {"加入收藏", "购物车", "加入购物车"} <= set(seen.frame.page.texts)):
            key = self.open_detail
            title = key[2].removeprefix("商品详情 · ")
            if key not in self.returned and title and seen.frame.page.texts.count(title) == 1:
                self.returned.add(key)
                return dict(observation_id=seen.id, tool="返回", args={})
        if (verified and view["page"] in {"results", "spec"} and "滑动" in view["tools"]
                and not any(b.kind == "plus" for b in buttons.values())):
            direction = edge_direction(seen)
            if direction and (query, direction) not in self.scrolled:
                self.scrolled.add((query, direction))
                return dict(observation_id=seen.id, tool="滑动", args={"direction": direction})
        return cmd

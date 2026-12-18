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

    def check(self):
        if time.monotonic() - self.start >= self.config.seconds:
            raise BudgetExceeded("达到单品时间预算")
        if self.stale >= self.config.stagnant:
            raise BudgetExceeded("连续操作没有进展，已挂起本行")

    def next(self):
        self.check()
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

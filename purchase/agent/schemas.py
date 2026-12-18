"""工作台、任务调度、对账共享的状态与序列化约定。"""

from enum import StrEnum
import json

ENGINES = {"program": "程序采购", "agent": "智能体采购"}


class Phase(StrEnum):
    QUEUED = "等待采购"
    INTENT = "理解需求"
    SEARCH = "搜索商品"
    CANDIDATES = "收集候选"
    COMPARE = "比价决策"
    ADD = "执行加购"
    AUDIT = "核验购物车"
    REVIEW = "等待人工复查"
    PAYMENT = "等待人工付款"
    READING = "读取购买记录"
    SELECT = "等待选择购买订单"
    MATCH = "对账中"
    DIFFERENCES = "等待确认差异"
    VERIFIED = "成交已核验"
    WRITING = "商龙回填中"
    UNKNOWN = "等待核实发货结果"
    DONE = "已完成"
    PAUSE = "异常挂起"


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                      separators=(",", ":"), default=str)


def engine_name(value):
    if not isinstance(value, str) or value not in ENGINES:
        raise ValueError("请选择程序采购或智能体采购")
    return ENGINES[value]

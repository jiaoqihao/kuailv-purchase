"""用本地一张商龙订单演练真实选品与加购。独立账本，不接入付款、回填或发货。"""

from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3

from ..advisor import environment_key
from ..autocart import device_lock
from ..checkout import require
from ..packing import clean
from ..pipeline import Pipeline
from ..plan import bind, prepare, number
from ..snapshots import signature
from .checkpoint import bind_task, item_state, order_source
from .model import Config
from .pipeline import AgentPipeline
from .trace import read_list
from .cart import rows_data
from .stock import actual_for, combined


def report(stage, message):
    print(f"[{stage}] {message}", flush=True)


def baseline_memory(live_root, store, source):
    """只从同一原单的旧快照取选品经验，不复用价格、份数、确认或写入权限。"""
    path = live_root / "local.sqlite3"
    memory = {}
    if not path.exists():
        return memory
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True)) as db:
        lock = db.execute("SELECT source FROM cart_builds WHERE store=?", (clean(store["app"]),)).fetchone()
        require(not lock or lock[0] == source, "该门店正在处理另一张订单")
        row = db.execute("SELECT source,payload FROM manual_carts WHERE store=? AND confirmed IS NULL",
                         (clean(store["app"]),)).fetchone()
        if not row:
            return memory
        saved = json.loads(row[1])
        require(row[0] == source and saved["signature"] == signature(store, store["lines"]),
                "该门店有另一笔待付款订单或测试单原始需求已改变")
        for line in store["lines"]:
            matches = [p for p in saved["packs"] if p.get("requested") == line["name"]]
            if matches:
                memory[line["item_code"]] = [{
                    "kind": "同单上次推荐，未确认，只供参考。重新搜索比价并核对包装和库存",
                    "title": p["name"], "package": p["spec"], "supplier": p["supplier"]
                } for p in matches]
    return memory


def run(path, root, adb=None, *, execute=False, codes=None, seconds=None, reporter=report):
    from ..plan import open_db
    with closing(open_db(":memory:")) as db:
        plan = prepare(db, path)
    require(len(plan["stores"]) == 1, "测试文件必须为同一门店")
    store, = plan["stores"]
    lines = store["lines"]
    orders = {r["order_id"] for r in lines}
    require(len(orders) == 1 and all(orders) and all(r["item_code"] for r in lines), "需要一张完整原单")
    order, = orders
    source = order_source(order)
    require(store["app"] and not store["excluded"], "测试门店未配置或被排除")
    require(len({r["item_code"] for r in lines}) == len(lines), "原单品项编码重复")
    require(not codes or set(codes) <= {r["item_code"] for r in lines}, "请指定文件中的品项编码")
    reporter(1, f"独立测试 · 尾号 {order[-6:]} · {len(lines)} 项 · 仅选购与加购，保留已有商品")
    if not execute:
        return {"items": len(lines), "executed": False}
    trial = root / "trials" / source
    with device_lock(root / "scan-lock.sqlite3"), device_lock(root / "device-lock.sqlite3"):
        saved = baseline_memory(root, store, source)
        with closing(Pipeline(trial, trial, adb, mode="direct")) as host:
            host.model_config = Config.local()
            if seconds is not None:
                require(1 <= seconds <= 1800, "单品时间预算无效")
                host.model_config = replace(host.model_config, seconds=seconds)
            host.advisor_key = environment_key()
            if not store["configured"]:
                bind(host.db, store["key"], store["app"])
            bind_task(host.db, source, store, order, lines, "agent", signature(store, lines))
            agent = AgentPipeline(host, source, reporter)
            agent.memories = saved
            cart, view, differences = agent.shop(plan, store, lines, only=set(codes or []))
            result = []
            for row in lines:
                code = row["item_code"]
                state = item_state(host.db, source, code)
                choice = combined(cart,code)
                actual,verified = actual_for(cart,code,view)
                result.append(dict(code=code, original=row, selection=choice, verified=verified,
                                   message=state.get("message", ""),
                                   quantity=sum(r.count for r in actual),
                                   amount=number(sum(r.price*r.count for r in actual)) if actual
                                          and all(r.price for r in actual) else None))
            uses = [r["data"] for r in read_list(host.db, "agent_usage", source)]
            confirmed = [r for r in result if r["verified"]]
            summary = dict(order=order, store=store["app"], items=result, verified=len(confirmed),
                           quantity=sum(r["quantity"] for r in confirmed),
                           subtotal=number(sum((Decimal(r["amount"]) for r in confirmed), Decimal(0))),
                           differences=differences, current=rows_data(view),
                           model_calls=len(uses), cost=number(sum((Decimal(r.get("cost") or "0") for r in uses), Decimal(0))))
            summary["complete"] = (len(confirmed) == len(lines) and
                                   not any(v for k, v in differences.items() if k != "existing"))
            (trial/"trial-report.json").write_text(json.dumps(summary, ensure_ascii=False, default=str,
                                                              indent=2), encoding="utf-8")
            reporter(4, f"购物车回读 {summary['verified']}/{len(lines)} 项，共 {summary['quantity']} 份，"
                        f"本单标价 ¥{summary['subtotal']}，模型估算 ¥{summary['cost']}")
            return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--add-to-cart", action="store_true", help="真实逐份加购，不清车、不结算")
    parser.add_argument("--code", action="append", help="仅执行指定品项编码，默认全单")
    parser.add_argument("--seconds", type=int)
    args = parser.parse_args()
    root = Path(os.getenv("LOCALAPPDATA", str(Path.home()))) / "KuailvHelper"
    result = run(args.file, root, execute=args.add_to_cart, codes=args.code, seconds=args.seconds)
    if args.add_to_cart and not result["complete"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()

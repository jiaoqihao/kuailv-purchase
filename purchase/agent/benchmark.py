"""同单双模式对照。分开记账，保留非本轮商品，不进入结算、支付、商龙和业务待付队列。"""
import argparse
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import time

from .. import advisor
from ..autocart import device_lock
from ..cart_screen import CartView
from ..checkout import require
from ..device import Review
from ..history import stamp
from ..pipeline import Pipeline
from ..plan import bind, open_db, prepare, number
from ..snapshots import signature
from .audit import audit, store_reviews
from .cart import rows_data, rows_from
from .checkpoint import bind_task, event, item_state, order_source, task
from .model import Config
from .pipeline import AgentPipeline
from .retained_cart import RetainedCart, check_same, contents
from .schemas import encode
from .stock import actual_for, combined
from .trace import read_list
from .trial import report, baseline_memory


def amounts(rows):
    return sum((p.price*p.count for p in rows),Decimal())


def meter(entries):
    prompt=sum(v["prompt_tokens"] for v in entries)
    output=sum(v["completion_tokens"] for v in entries)
    return dict(calls=len(entries),tokens=prompt+output,input=prompt,output=output,
                cached=sum(v.get("cached_tokens",0) for v in entries),
                unpriced=sum(v.get("cost") is None for v in entries),
                errors=sum(bool(v.get("error")) for v in entries),
                model_seconds=round(sum(v["ms"] for v in entries)/1000,3),
                cost=number(sum((Decimal(v.get("cost") or 0) for v in entries),Decimal())))


@contextmanager
def timer(db,source,section):
    t0=time.monotonic()
    start=stamp()
    ok=False
    try:
        yield
        ok=True
    finally:
        seconds=round(time.monotonic()-t0,3)
        with db:
            event(db,source,"实测计时",dict(section=section,start=start,end=stamp(),seconds=seconds,ok=ok))


def metrics(db,source):
    entries=read_list(db,"agent_usage",source)
    events=read_list(db,"agent_events",source)
    sessions=[v["data"] for v in events if v["event"]=="实测计时"]
    def section(label):
        data=[e["data"] for e in entries if
              {"@review":"review","@preflight":"preflight"}.get(e["code"],"purchase")==label or label=="total"]
        runs=[s for s in sessions if label=="total" or s["section"]==label]
        return dict(meter(data),seconds=round(sum(s["seconds"] for s in runs),3),runs=len(runs))
    data={key:section(key) for key in ("preflight","purchase","review","total")}
    data.update(sessions=sessions,by_item={})
    if sessions:
        data.update(start=sessions[0]["start"],end=sessions[-1]["end"],
                    elapsed=(datetime.fromisoformat(sessions[-1]["end"])-
                             datetime.fromisoformat(sessions[0]["start"])).total_seconds())
    for row in task(db,source)["original"]["lines"]:
        code=row["item_code"]
        timings=[ev["data"]["seconds"] for ev in events if ev["event"]=="单品用时" and ev["code"]==code]
        data["by_item"][code]=dict(meter([e["data"] for e in entries if e["code"]==code]),
                                    seconds=round(sum(timings),2),attempts=len(timings))
    return data


def line_result(line, chosen, rows, verified, message="", *, cards=None):
    amount=amounts(rows)
    packages=[]
    for r in rows:
        c=(cards or {}).get(r.sku,{})
        packages.append(dict(title=r.name,supplier=r.supplier,spec=r.spec,count=r.count,price=number(r.price),
                             amount=number(r.price*r.count),purchase_label=c.get("purchase_label",""),
                             quality=c.get("quality",""),query=c.get("query","")))
    actual=chosen.get("actual") or chosen.get("supplied")
    return dict(code=line["item_code"],original=line,selection=chosen,verified=bool(verified),message=message,
                packages=packages,quantity=sum(r.count for r in rows),amount=number(amount),
                actual=actual if verified else None,delta=number(Decimal(actual)-Decimal(line["qty"]))
                if actual and verified else None)


def agent_round(host,source,plan,store,baseline,reporter):
    db,lines=host.db,store["lines"]
    agent=AgentPipeline(host,source,reporter)
    with timer(db,source,"preflight"):
        agent.model.begin("@preflight")
        agent.model.test()
    with timer(db,source,"purchase"):
        cart,view,diffs=agent.shop(plan,store,lines,expected_baseline=baseline)
    results=[]
    for row in lines:
        code=row["item_code"]
        rows,verified=actual_for(cart,code,view)
        state=item_state(db,source,code)
        results.append(line_result(row,combined(cart,code),rows,verified,
                                   state.get("message",""),cards=cart.all_cards.get(code)))
    problems=[k for k,v in diffs.items() if k!="existing" and v]
    review={}
    if not problems and all(item["verified"] for item in results):
        reporter(4,"已完成实车回读，开始独立看图复核，单独计时")
        with timer(db,source,"review"):
            data=audit(agent,store,lines,cart,view,diffs)
            with db:
                store_reviews(db,source,data)
            review=data["reviews"]
    return results,view,problems,review


def program_round(host,source,plan,store,baseline,reporter):
    db,lines=host.db,store["lines"]
    retained=RetainedCart(db,source,baseline)
    with timer(db,source,"purchase"):
        drafts,items,supplied,problems=host.program_order(plan,store,lines[0]["order_id"],source,
                                                        lines,reporter,retention=retained)
        if host.workflow.order_cart is None:
            reporter(4,"部分商品页响应未确认，只回读实车核对本次增量")
            with host.workflow._lock():
                host.workflow.order_cart=retained.open(host.workflow,lines)
        view=host.workflow.finish_order()
    choices={line["item_code"]:option for line,option in drafts}
    results=[]
    for key,line in zip(host.workflow.order_keys,lines):
        code=line["item_code"]
        state=host.workflow.ledger.get(key)
        actual=[r for r in view.rows if state and r.sku in state.confirmed]
        choice=choices.get(code,{})
        ok=bool(state and state.done and state.confirmed=={r.sku:r.count for r in actual}
                and choice and Decimal(choice["total"])==amounts(actual))
        results.append(line_result(line,choice,actual,ok,"" if ok else "待核实",
                                   cards=retained.cards))
    review={}
    if not problems and all(v["verified"] for v in results) and host.advisor_key:
        reporter(4,"已完成实车回读，开始原程序独立复核，单独计时")
        with timer(db,source,"review"),advisor.monitor(db,source,"@review"):
            try:
                advisor.audit(host.advisor_key,supplied,items,view)
                review["result"]="通过"
            except Review as exc:
                review["result"]=str(exc)
    return results,view,problems,review


def execute(host,plan,engine,baseline,reporter=report):
    db=host.db
    store,=plan["stores"]
    lines=store["lines"]
    order=lines[0]["order_id"]
    source=order_source(order)
    require(engine in {"program","agent"} and host.mode=="direct","仅支持隔离的人工付款模式测试")
    if not store["configured"]:
        bind(db,store["key"],store["app"])
    t=bind_task(db,source,store,order,lines,engine,signature(store,lines))
    require(not t["takeover"] and not t["declared"] and not db.execute(
            "SELECT 1 FROM manual_carts").fetchone(),"测试订单已交接，禁止写入")
    require(not db.execute("SELECT 1 FROM agent_events WHERE source=? AND event IN ('本轮实测完成','复位开始')",
                           (source,)).fetchone(),"本轮已完成或在复位中，禁止再次采购")
    worker=agent_round if engine=="agent" else program_round
    results,view,problems,review=worker(host,source,plan,store,baseline,reporter)
    original=contents(baseline)
    check_same(baseline,[r for r in view.rows if r.sku in original])
    extra=[r for r in view.rows if r.sku not in original]
    require(sum(x["quantity"] for x in results)==sum(r.count for r in extra)
            and sum(Decimal(x["amount"]) for x in results)==amounts(extra),
            "实车增量与采购明细不一致，不能计为完成")
    verified=sum(x["verified"] for x in results)
    full=verified==len(lines) and not problems
    stats=metrics(db,source)
    summary=dict(order=order,engine=engine,store=store["app"],signature=t["signature"],
                 items=results,verified=verified,complete=full,quantity=sum(r.count for r in extra),
                 subtotal=number(amounts(extra)),baseline=rows_data(CartView(view.store,tuple(baseline))),
                 current=rows_data(view),problems=problems,review=review,metrics=stats,
                 model=host.model_config.model if engine=="agent" else "deepseek-flash" if host.advisor_key else "",
                 payment=False,shipping=False)
    temp=host.root/"benchmark.tmp"
    temp.write_text(json.dumps(summary,ensure_ascii=False,indent=2,default=str),encoding="utf-8")
    temp.replace(host.root/"benchmark.json")
    if full:
        with db:
            event(db,source,"本轮实测完成",dict(total=summary["subtotal"],stats=stats["total"],verified=verified))
    reporter(4,f"{engine} · 实车核对 {verified}/{len(lines)} 项，{summary['quantity']} 份，¥{summary['subtotal']}，"
             f"采购 {stats['purchase']['seconds']} 秒，含复核共 {stats['total']['tokens']} tokens，估算 ¥{stats['total']['cost']}")
    return summary


def load_order(path):
    with closing(open_db(":memory:")) as db:
        plan=prepare(db,path)
    require(len(plan["stores"])==1,"仅支持一店一单的对比")
    store,=plan["stores"]
    lines=store["lines"]
    require(lines and store["app"] and not store["excluded"] and len({r["order_id"] for r in lines})==1
            and all(r["order_id"] and r["item_code"] for r in lines)
            and len({r["item_code"] for r in lines})==len(lines),"原单缺失、重复或门店不符")
    return plan,store,order_source(lines[0]["order_id"])


def run(path,root,engine,pair,seconds=480):
    plan,store,source=load_order(path)
    require(re.fullmatch("[a-zA-Z0-9_-]{1,32}",pair) and engine in {"agent","program"} and 1<=seconds<=1800,
            "实测参数无效")
    base=root/"trials"/source/"comparisons"/pair
    spec=json.loads((base/"baseline.json").read_text(encoding="utf-8-sig"))
    require(spec["signature"]==signature(store,store["lines"]) and spec["store"]==store["app"],"对照组原单变化")
    baseline=rows_from(spec["rows"])
    folder=base/engine
    with device_lock(root/"scan-lock.sqlite3"),device_lock(root/"device-lock.sqlite3"):
        baseline_memory(root,store,source)  # 只检查业务待付单及门店冲突，两个引擎均不取得测试历史。
        with closing(Pipeline(folder,folder,None,mode="direct")) as host:
            host.advisor_key=advisor.environment_key()
            host.model_config=replace(Config.local(),seconds=seconds)
            return execute(host,plan,engine,baseline)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file",type=Path)
    parser.add_argument("--engine",choices=["agent","program"],required=True)
    parser.add_argument("--pair",required=True)
    parser.add_argument("--seconds",type=int,default=480)
    parser.add_argument("--add-to-cart",action="store_true",required=True)
    args=parser.parse_args()
    result=run(args.file,Path(os.environ["LOCALAPPDATA"])/"KuailvHelper",args.engine,args.pair,args.seconds)
    if not result["complete"]:
        raise SystemExit(2)

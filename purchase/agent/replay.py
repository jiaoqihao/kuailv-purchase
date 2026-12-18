"""本地任务回放。读取既有观察、决定、差异和凭据，不连接模型、手机或商龙。"""

from collections import defaultdict
from decimal import Decimal
import base64
import json
import re
from pathlib import Path
import sqlite3
from contextlib import closing

from ..checkout import require
from ..plan import number
from .checkpoint import task,order_source
from .reconciliation import latest
from .recordbook import load_receipts
from .trace import Trace,read_list

RECOVERY={"异常恢复","核对写操作","请求复查","未采用","已核实撤回","手动核对","报价变化","补充商品标识",
          "库存不足分批补购","包装探索","独立重选开始","独立重选意向","撤回误加意图"}


def usage(db,source):
    entries=read_list(db,"agent_usage",source)
    by=defaultdict(list)
    for e in entries:
        by[e["code"]].append(e["data"])
    def stats(data):
        return dict(count=len(data),seconds=number(sum((Decimal(x.get("ms",0))/1000 for x in data),Decimal())),
            prompt=sum(x.get("prompt_tokens",0) for x in data),cached=sum(x.get("cached_tokens",0) for x in data),
            completion=sum(x.get("completion_tokens",0) for x in data),
            errors=sum(bool(x.get("error")) for x in data),
            unpriced=sum(x.get("cost") is None for x in data),
            cost=number(sum((Decimal(x.get("cost") or 0) for x in data),Decimal())))
    return dict(total=stats([e["data"] for e in entries]),rows={k:stats(v) for k,v in by.items()},entries=entries)


def summary(db,source):
    t=task(db,source)
    require(t,"该订单没有可用的采购过程记录")
    events=read_list(db,"agent_events",source)
    observations=[]
    for key,code,at,image,permanent,raw in db.execute("""SELECT id,code,at,image,permanent,data
                      FROM agent_observations WHERE source=? ORDER BY rowid""",(source,)):
        data=json.loads(raw)
        observations.append(dict(id=key,code=code,at=at,page=data.get("visual",{}).get("page") or
                            data.get("type") or ("加购核对" if "quantity" in data else "页面证据"),
                            quantity=data.get("quantity"),permanent=bool(permanent),available=bool(image)))
    rows=read_list(db,"agent_actions",source)
    writes=db.execute("""SELECT id,code,before_qty,after_qty,status,at,data FROM agent_writes
                         WHERE source=? ORDER BY rowid""",(source,)).fetchall()
    increments=[dict(id=i,code=c,before=b,after=a,status=s,at=at,title=json.loads(raw)["card"]["title"])
                for i,c,b,a,s,at,raw in writes]
    compare={};elapsed=defaultdict(Decimal)
    for evt in events:
        if evt["event"] in {"比价","包装探索"}:
            compare[evt["code"]]=evt["data"]
        if evt["event"]=="单品用时":
            elapsed[evt["code"]]+=Decimal(str(evt["data"]["seconds"]))
    report=latest(db,source)
    # 明细与证据可核对，地址、手机号及支付渠道不写入概览。
    receipts=[dict(reference=r["reference"],at=r.get("paid_at") or r["placed"],selected=selected,
             status=r["status"],goods=r["goods"],freight=r["freight"],fees=r["fees"],total=r["total"],
             items=r["items"],issues=r["issues"]) for r,selected in load_receipts(db,source)]
    return dict(order=t["order_id"],engine=t["engine"],store=t["store"],phase=t["phase"],
          original=t["original"]["lines"],actions=rows,observations=observations,writes=increments,
          decisions=read_list(db,"agent_decisions",source),reviews=read_list(db,"agent_reviews",source),
          candidates=read_list(db,"agent_candidates",source),quotes=compare,usage=usage(db,source),
          seconds={k:number(v) for k,v in elapsed.items()},receipts=receipts,reconciliation=report,
          memory=read_list(db,"agent_memory",source),exceptions=[e for e in events if e["event"] in RECOVERY],
          events=[e for e in events if e["event"] not in {"比价","本页按钮","包装探索","未采用","重读前成交凭据"}])


def frame(db,root,source,obs):
    require(isinstance(obs,str) and re.fullmatch(r"[0-9a-f]{32}",obs),"无效页面标识")
    row=db.execute("SELECT at,code,data FROM agent_observations WHERE source=? AND id=?",(source,obs)).fetchone()
    require(row,"本单没有该观察记录")
    at,code,raw=row
    obsdata=json.loads(raw)
    evidence=Trace(root,db,source).screenshot(obs)
    buttons=db.execute("""SELECT data FROM agent_events WHERE source=? AND event='本页按钮' AND
                        json_extract(data,'$.observation_id')=? ORDER BY id DESC LIMIT 1""",(source,obs)).fetchone()
    operations=[a for a in read_list(db,"agent_actions",source) if a["data"].get("observation_id")==obs or
                a["id"]==obsdata.get("operation")]
    return dict(at=at,code=code,observation=obsdata,buttons=json.loads(buttons[0]) if buttons else {},
                actions=operations,image="data:image/png;base64,"+base64.b64encode(evidence).decode("ascii"))


def view(root,order,obs=None):
    require(isinstance(order,str) and order.strip() and len(order)<=100,"订单号无效")
    root=Path(root)
    path=root/"local.sqlite3"
    require(path.is_file(),"本机采购记录不存在")
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("BEGIN")
        source=order_source(order)
        if obs:
            return frame(db,root,source,obs)
        result=summary(db,source)
        if order.startswith("withdrawn-"):
            prior=db.execute("SELECT order_id FROM withdrawn_purchases WHERE archive=?",(order,)).fetchone()
            if prior:
                result["order"]=prior[0]
        return result

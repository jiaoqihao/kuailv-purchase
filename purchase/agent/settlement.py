"""人工付款的两种采购模式共用此入口。三道独立操作为读凭据、确认差异、回填发货。"""

from ..checkout import require
from ..history import stamp
from ..plan import fingerprint
from ..snapshots import signature
from .checkpoint import event, task, transition
from .recordbook import authorize, rotate, read_order, saved_cart, load_receipts, selectable
from .reconciliation import latest, shipping_document
from .schemas import Phase
from .trace import Trace


def panel(db, t, saved, stage):
    if not t or not t.get("declared"):
        return {}
    source=t["source"]
    out={"declared":t["declared"],"version":t["version"],"stage":stage,"receipts":[]}
    if t["phase"] not in (Phase.READING,Phase.PAUSE):
        for receipt,selected in load_receipts(db,source):
            match = selectable(db,t,saved,receipt)
            out["receipts"].append({k:receipt[k] for k in ("reference","parent","children","store","status",
                 "placed","paid_at","items","goods","total","freight","fees","summary","screenshots",
                 "state","needs_allocation","order_discount")}
                 | {"selected":selected, "match":match})
    if t["phase"] in {Phase.DIFFERENCES,Phase.VERIFIED,Phase.WRITING,Phase.UNKNOWN,Phase.DONE}:
        out["reconciliation"] = latest(db,source)
    if t["phase"] == Phase.DIFFERENCES:
        out["matching"] = _request(db, source) == ("仅自动对账申请", t["version"])
    return out


def _request(db, source):
    return db.execute("""SELECT event,json_extract(data,'$.version') FROM agent_events
        WHERE source=? AND event IN ('一键回填申请','仅自动对账申请') ORDER BY id DESC LIMIT 1""",
        (source,)).fetchone()


def request_shipping(db, order, ticket, version, digest):
    source,_,_,stage,_,_,t = authorize(db,order,ticket,{Phase.VERIFIED})
    require(stage=="cart_ready","商龙处理状态不是待回填")
    with db:
        rotate(db,source,ticket)
        current=latest(db,source)
        require(current and type(version) is int and current["version"]==version and
                current["confirmed"] and current["digest"]==digest,"对账版本需重新确认")
        require(task(db,source)["version"]==t["version"],"状态已变更，无法发货")
        event(db,source,"人工请求回填发货",dict(version=version,digest=digest))
        transition(db,source,Phase.WRITING,"已确认发货，准备重新导出并核对商龙原单")
    return source


def validate_order(plan,t,saved):
    """独立重读导出，再按不可变的原单和收货机构验签。"""
    order=t["order_id"]
    entries=[(s,r) for s in plan["stores"] for r in s["lines"] if r["order_id"]==order]
    require(entries,"指定日期的商龙未处理列表中找不到此订单")
    store = entries[0][0]
    lines = [r for _,r in entries]
    originals=t["original"]["lines"]
    require(all(s["key"]==store["key"] and not s.get("excluded") for s,_ in entries)
            and len(lines)==len(originals) and len({r["item_code"] for r in lines})==len(lines),
            "原订单跨门店、已排除或品项行数变化")
    from ..packing import clean
    require(not store["app"] or clean(store["app"])==t["store"],"原订单对应的快驴门店已变更")
    stable = dict(store,app=t["original"]["store"]["app"])
    require(clean(stable["app"])==t["store"] and signature(stable,lines)==t["signature"]==saved["signature"],
            "原单签名与本次导出不一致，禁止发货")
    require(all(r["order_date"][:10]==saved["doc"]["day"] for r in lines) and
            sorted((r["item_code"],r["name"],r["unit"],r["qty"]) for r in lines)==
            sorted((r["item_code"],r["name"],r["unit"],r["qty"]) for r in originals),
            "原始日期、品项编号、名称、单位或订货数量发生变化")


def _completed(db,source,doc):
    from .memory import feedback
    with db:
        require(db.execute("""UPDATE purchase_runs SET stage='cart_shipped',updated=?
                          WHERE source=? AND stage='cart_filling'""",(stamp(),source)).rowcount==1,
                "商龙处理状态发生变化")
        require(db.execute("""UPDATE manual_carts SET confirmed=? WHERE source=? AND confirmed IS NULL""",
                           (stamp(),source)).rowcount==1,"待付保护状态发生变化")
        transition(db,source,Phase.DONE,"已核对商龙已发货状态和成交回填明细")
        event(db,source,"发货凭据",doc)
        feedback(db,task(db,source),latest(db,source)["data"],doc["version"])


def run_paid(host, order, report):
    """扫描锁由调用方持有。读取付款时不会创建商龙会话，状态不明只能查询。"""
    from .checkpoint import order_source
    source=order_source(order)
    db=host.db
    t=task(db,source)
    require(host.mode=="direct" and t and t["declared"], "请先声明本单已付款")
    host.on_engine(t["engine"])
    row=db.execute("SELECT stage FROM purchase_runs WHERE source=?", (source,)).fetchone()
    require(row,"缺少原订单处理记录")
    if t["phase"]==Phase.DONE and row[0]=="cart_shipped":
        return "done","已发货，跳过重复请求"
    request = _request(db, source)
    if request == ("仅自动对账申请", t["version"]) and t["phase"]==Phase.DIFFERENCES and row[0]=="cart_ready":
        from .autoflow import auto_advance
        return auto_advance(host, order, report, preview=True)
    one_click = request == ("一键回填申请", t["version"])
    if t["phase"]==Phase.READING and row[0]=="cart_ready":
        result,message=read_order(host,source,report)
        if one_click and task(db,source)["phase"]==Phase.SELECT:
            from .autoflow import auto_advance
            return auto_advance(host,order,report)
        return result,message
    if one_click and t["phase"] in {Phase.SELECT,Phase.DIFFERENCES,Phase.VERIFIED} and row[0]=="cart_ready":
        from .autoflow import auto_advance
        return auto_advance(host,order,report)
    if t["phase"] not in {Phase.WRITING,Phase.UNKNOWN}:
        return "awaiting_confirmation",t["message"] or t["phase"]
    intent=db.execute("""SELECT json_extract(data,'$.version'),json_extract(data,'$.digest')
        FROM agent_events WHERE source=? AND event IN ('人工请求回填发货','余额模式回填发货')
        ORDER BY id DESC LIMIT 1""",(source,)).fetchone()
    trace=Trace(host.root,db,source)
    if row[0] in {"cart_filling","paid"}:
        with db:
            if row[0]=="paid":
                require(db.execute("""UPDATE purchase_runs SET stage='cart_filling' WHERE source=? AND stage='paid'
                        AND EXISTS(SELECT 1 FROM agent_events WHERE source=? AND event='余额模式回填发货')
                        AND EXISTS(SELECT 1 FROM agent_events WHERE source=? AND event='商龙提交意图')""",
                        (source,source,source)).rowcount==1,"没有完整的余额发货意图")
            transition(db,source,Phase.UNKNOWN,"上次发货结果待确认，只读查询商龙")
        doc=shipping_document(db,source,trace=trace)
        require(intent==(doc["version"],doc["digest"]),"未核实发货请求")
        report(6,"正在只读查询商龙状态，不重复发货")
        require(host.session.status(doc)=="shipped","商龙尚未核实已发货，继续保留订单保护")
        _completed(db,source,doc)
        return "done","商龙查询已确认此前发货成功，未重复提交"
    require(t["phase"]==Phase.WRITING and row[0]=="cart_ready","订单状态不允许发货")
    try:
        doc=shipping_document(db,source,trace=trace)
        require(intent==(doc["version"],doc["digest"]),"没有本版发货请求")
        report(5,f"重新核对 {doc['day']} 商龙原始订单、成交订单号及品项映射")
        plan=host.export_day(doc["day"])
        validate_order(plan,t,saved_cart(db,source))
        for line in doc["lines"]:
            report(6,f"{line['name']} · 成交 {line['qty']}{line['unit']} · 含税单价 {line['price']} 元 · 价税合计 {line['amount']} 元")
        with db:
            require(db.execute("""UPDATE purchase_runs SET stage='cart_filling',receipt=?,updated=?
                    WHERE source=? AND stage='cart_ready'""",(fingerprint(doc["receipt"]),stamp(),source)).rowcount==1,
                    "本次提交已开始，禁止重复发送")
            require(task(db,source)["version"]==t["version"] and shipping_document(db,source)==doc,
                    "成交确认版本变化，已停止回填")
            event(db,source,"商龙提交意图",doc)
        host.session.ship(doc)
        _completed(db,source,doc)
    except Exception as exc:
        with db:
            stage=db.execute("SELECT stage FROM purchase_runs WHERE source=?",(source,)).fetchone()[0]
            if stage!="cart_shipped":
                transition(db,source,Phase.UNKNOWN if stage=="cart_filling" else Phase.VERIFIED,
                           str(exc)[:320] or "请核对成交及商龙状态")
        raise
    return "done","商龙已根据快驴成交明细回填并核实发货"

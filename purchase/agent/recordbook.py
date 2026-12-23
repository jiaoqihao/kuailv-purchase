"""声明付款、只读采集及成交凭证防重。此处不连接商龙，也不调用模型。"""

from __future__ import annotations

import json
import secrets
import sqlite3

from ..autocart import device_lock
from ..checkout import require
from ..device import Review
from ..history import stamp
from ..plan import fingerprint
from .checkpoint import bind_task, event, order_source, task, transition
from .receipt_reader import ReceiptReader
from .receipts import match, receipt_hash, REF
from .schemas import Phase, encode
from .trace import Trace


def saved_cart(db, source):
    row = db.execute("SELECT payload FROM manual_carts WHERE source=?", (source,)).fetchone()
    require(row, "缺少本单原始采购信息")
    return json.loads(row[0])


def authorize(db, order, ticket, phases=None):
    require(isinstance(order, str) and order and isinstance(ticket, str) and ticket, "请刷新订单")
    row = db.execute("""SELECT m.source,m.store,m.created,m.payload,p.stage,m.confirmed
                        FROM manual_carts m JOIN purchase_runs p ON p.source=m.source
                        WHERE m.order_id=? AND m.ticket=?""", (order,ticket)).fetchone()
    require(row and row[0] == order_source(order), "该订单已确认或页面已过期，请刷新核对")
    source, store, created, payload, stage, confirmed = row
    saved = json.loads(payload)
    require(saved["doc"]["order"] == order, "原始订单号不符")
    t = task(db, source)
    if phases:
        require(t and t["phase"] in phases and t["declared"] and not confirmed, "当前订单状态不允许此操作")
    return source, store, saved, stage, created, confirmed, t


def rotate(db, source, ticket):
    require(db.execute("""UPDATE manual_carts SET ticket=? WHERE source=? AND ticket=? AND confirmed IS NULL""",
                       (secrets.token_urlsafe(24),source,ticket)).rowcount == 1, "订单已更新，请刷新后核对")


def legacy_task(db, source, store, saved, order, created):
    """旧单只能还原订购字段，写入前仍需用原始导出重新验签。"""
    lines = saved.get("original") or [dict(name=x["name"], item_code=x["code"], unit=x["unit"], qty=x["ordered"],
               order_id=order,order_date=saved["doc"]["day"],spec="") for x in saved["doc"]["lines"]]
    require(lines and len({r["item_code"] for r in lines}) == len(lines), "原单编码不全或重复")
    original = {"app":store, "org":store, "warehouse":"", "key":"", "legacy":True}
    t = bind_task(db,source,original,order,lines,"program",saved["signature"],created=created)
    with db:
        transition(db,source,Phase.PAYMENT)
    return t


def _record_auto_fill(db, source, at):
    # 只授权当前操作版本。重读、改选或重新对账后不能沿用早先的一键申请。
    event(db, source, "一键回填申请", {"at": at, "version": task(db, source)["version"]})


def mark_preview(db, source):
    """调用方在选单或手动重试的同一事务中登记。只授权试算当前版本。"""
    transition(db, source, Phase.DIFFERENCES, "正在自动对账，本次不会提交发货")
    event(db, source, "仅自动对账申请", {"version": task(db, source)["version"]})


def request_auto_fill(db, order, ticket, *, preview=False):
    allowed = {Phase.DIFFERENCES} if preview else {Phase.SELECT, Phase.DIFFERENCES, Phase.VERIFIED}
    source, _, _, stage, _, _, t = authorize(db, order, ticket, allowed)
    require(stage == "cart_ready", "发货状态待核实，请勿重复提交")
    with db:
        rotate(db, source, ticket)
        require(task(db, source)["version"] == t["version"], "订单已更新，请刷新后核对")
        if preview:
            mark_preview(db, source)
        else:
            _record_auto_fill(db, source, stamp())


def declare(db, order, ticket, *, one_click=False):
    source, store, saved, stage, created, confirmed, t = authorize(db,order,ticket)
    require(not confirmed, "订单已结束")
    if stage == "cart_shipped":
        with db:
            require(db.execute("""UPDATE manual_carts SET confirmed=?,payload=?
                    WHERE source=? AND ticket=? AND confirmed IS NULL""",
                    (stamp(),encode(dict(saved,legacy=True)),source,ticket)).rowcount == 1,"页面已过期")
        return False
    require(stage == "cart_ready", "发货状态待核实，请勿重复提交")
    if not t:
        legacy_task(db, source, store, saved, order, created)
    with db:
        rotate(db,source,ticket)
        at = stamp()
        require(db.execute("""UPDATE agent_tasks SET declared=?,takeover=1 WHERE source=?
                AND declared IS NULL AND phase=? AND signature=? AND store=?""",
                (at,source,Phase.PAYMENT,saved["signature"],store)).rowcount == 1, "本单尚未进入待付款或已声明付款")
        transition(db,source,Phase.READING, "已收到人工付款声明，准备读取快驴订单详情")
        event(db,source,"人工付款声明",dict(at=at,signature=saved["signature"],
              original=fingerprint(task(db,source)["original"]), preview=fingerprint(saved)))
        if one_click:
            _record_auto_fill(db, source, at)
    return True


def begin_reread(db,order,ticket):
    source, _, _, stage, _, _, t = authorize(db,order,ticket,
        {Phase.PAUSE, Phase.READING, Phase.SELECT, Phase.MATCH, Phase.DIFFERENCES, Phase.VERIFIED})
    with db:
        rotate(db,source,ticket)
        require(task(db,source)["version"]==t["version"],"订单已更新")
        if stage=="paid":
            require(db.execute("""UPDATE purchase_runs SET stage='cart_ready' WHERE source=? AND stage='paid'
                   AND EXISTS(SELECT 1 FROM agent_events WHERE source=? AND event='余额付款核实')
                   AND NOT EXISTS(SELECT 1 FROM agent_events WHERE source=? AND event='商龙提交意图')""",
                   (source,source,source)).rowcount==1,"支付或发货状态不明，只能核对")
        else:
            require(stage=="cart_ready","商龙处理状态未核实，暂停更换成交记录")
        event(db,source,"重新读取成交",{"previous":t["phase"]})
        transition(db,source,Phase.READING,"准备重新读取，之前的确认将失效")
    return order


def protect_original(db,t,saved):
    row = db.execute("""SELECT data FROM agent_events WHERE source=? AND event IN
                        ('人工付款声明','余额付款核实') ORDER BY id DESC LIMIT 1""",
                     (t["source"],)).fetchone()
    require(row,"未记录本单人工付款声明")
    payload = json.loads(row[0])
    require(payload == dict(at=t["declared"],signature=t["signature"],original=fingerprint(t["original"]),
                             preview=fingerprint(saved)) and saved["signature"] == t["signature"],
            "付款声明、原单签名或推荐清单发生变化")


def archive(db, source, receipts, warnings=()):
    t, saved = task(db,source), saved_cart(db,source)
    require(t and t["phase"] == Phase.READING and t["declared"], "没有生效的读取请求")
    protect_original(db,t,saved)
    require(len({r["reference"] for r in receipts}) == len(receipts), "快驴订单号重复")
    candidates = []
    for receipt in receipts:
        require(REF.fullmatch(receipt["reference"]) and receipt.get("screenshots"), "成交凭据缺失订单号或截图")
        assessment = match(t,saved,receipt)
        candidates.append((receipt,assessment))
    with db:
        require(db.execute("""UPDATE agent_tasks SET updated=? WHERE source=? AND version=? AND phase=?""",
                (stamp(),source,t["version"],Phase.READING)).rowcount == 1, "重读过程中订单已更新")
        # 保留此前凭据及截图，只有本轮实际读到的订单允许再次选择。
        prior = db.execute("SELECT data,digest FROM agent_receipts WHERE source=?", (source,)).fetchall()
        if prior:
            event(db,source,"重读前成交凭据",[{"receipt":json.loads(raw),"digest":digest} for raw,digest in prior])
        db.execute("DELETE FROM agent_receipt_items WHERE source=?", (source,))
        db.execute("DELETE FROM agent_receipts WHERE source=?", (source,))
        for receipt,_ in candidates:
            ref = receipt["reference"]
            db.execute("INSERT INTO agent_receipts VALUES(?,?,?,?,?,0)",
                       (source,ref,stamp(),encode(receipt),receipt_hash(receipt)))
            db.executemany("INSERT INTO agent_receipt_items VALUES(?,?,?,?)",[
                (source,ref,i,encode(item)) for i,item in enumerate(receipt["items"],1)])
        event(db,source,"成交订单候选",{"candidates":[dict(ref=r["reference"],**a) for r,a in candidates],
                                     "warnings":list(warnings)})
        state = Phase.SELECT if candidates else Phase.PAUSE
        message = "；".join(warnings)[:1000] or ("请核对收货门店、时间及拆单情况，选择一张或多张成交订单"
                                               if candidates else "未找到本次购买记录，请核对快驴订单并重读")
        transition(db,source,state,message)
    return state,message


def load_receipts(db, source, *, selected_only=False):
    rows = db.execute("""SELECT reference,data,digest,selected FROM agent_receipts
                       WHERE source=? AND (selected=1 OR ?=0) ORDER BY at,reference""", (source,int(selected_only)))
    result = []
    for ref,raw,digest,selected in rows:
        r = json.loads(raw)
        require(ref == r["reference"] and digest == receipt_hash(r), "成交凭据摘要校验失败")
        parts = db.execute("""SELECT data FROM agent_receipt_items WHERE source=? AND reference=?
                              ORDER BY position""", (source,ref)).fetchall()
        require([json.loads(part[0]) for part in parts] == r["items"], "已存成交商品行与原始凭据不一致")
        result.append((r,bool(selected)))
    return result


def verify_screens(db, source, receipt, trace=None):
    require(receipt["screenshots"],"交易缺少截图证据")
    for item in receipt["screenshots"]:
        require(db.execute("""SELECT 1 FROM agent_observations WHERE id=? AND source=? AND image=?
                         AND permanent=1 AND code='@receipt'""",
                (item["id"],source,item["sha"])).fetchone(), "成交截图索引缺失")
        if trace:
            trace.screenshot(item["id"])


def references(r):
    return {r["reference"],*r.get("children",[])}


def overlaps(r,other):
    a,b=references(r),references(other)
    return bool(a & b or r.get("parent") in b or other.get("parent") in a)


def selectable(db,t,saved,r):
    assessment = match(t,saved,r)
    linked=db.execute("SELECT data FROM agent_receipts WHERE selected=1 AND source!=?",(t["source"],))
    legacy=references(r) | ({r["parent"]} if r.get("parent") else set())
    if any(overlaps(r,json.loads(raw)) for raw, in linked) or any(db.execute(
            "SELECT 1 FROM purchase_runs WHERE receipt=? AND source!=?",
            (fingerprint(ref),t["source"])).fetchone() for ref in legacy):
        assessment["eligible"] = False
        assessment["reasons"].append("该快驴交易已绑定其他商龙单")
    return assessment


def choose_receipts(db,source,refs,*,automatic=False):
    require(isinstance(refs,list) and refs and all(isinstance(r,str) and REF.fullmatch(r) for r in refs)
            and len(refs) == len(set(refs)), "请选择本次的成交订单，禁止重复选择")
    t, saved = task(db,source), saved_cart(db,source)
    protect_original(db,t,saved)
    choices = [r for r,_ in load_receipts(db,source) if r["reference"] in refs]
    require(len(choices) == len(refs),"只能选择本轮真实读取的订单")
    for i,receipt in enumerate(choices):
        assessment = selectable(db,t,saved,receipt)
        require(assessment["eligible"], "、".join(assessment["reasons"]) or "只接受可核实的已付款订单")
        verify_screens(db,source,receipt)
        require(not set(receipt["children"]) & set(refs) and receipt["parent"] not in refs
                and not any(overlaps(receipt,prior) for prior in choices[:i]),
                "主单及其子单不能重复计入")
    db.execute("UPDATE agent_receipts SET selected=0 WHERE source=?", (source,))
    try:
        db.executemany("UPDATE agent_receipts SET selected=1 WHERE source=? AND reference=?",
                       [(source,ref) for ref in refs])
    except sqlite3.IntegrityError:
        raise Review("该快驴成交记录已被其他订单使用") from None
    transition(db,source,Phase.MATCH)
    event(db,source,"按余额回执匹配订单" if automatic else "人工选择成交订单",refs)
    return choices


def read_order(host,source,report):
    t = task(host.db,source)
    require(t and t["phase"]==Phase.READING, "没有待执行的购买记录读取任务")
    report(5,"付款声明已保存，正在打开快驴订单并展开全部成交明细")
    try:
        with device_lock(host.root/"device-lock.sqlite3"):
            trace = Trace(host.root, host.db, source)
            reader = ReceiptReader(host.device(),trace,report)
            receipts, errors = reader.read(t)
        phase,msg = archive(host.db,source,receipts,errors)
        report(5,msg)
        return "awaiting_confirmation" if phase==Phase.SELECT else "review",msg
    except Exception as exc:
        with host.db:
            if task(host.db,source)["phase"]==Phase.READING:
                transition(host.db,source,Phase.PAUSE,str(exc)[:350] or "成交明细未核实，请重读")
        raise

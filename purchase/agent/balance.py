"""保留原单独的限额余额支付入口，成交仍需打开指定订单详情并逐行核实。"""

import json
import secrets

from ..checkout import require
from ..history import stamp
from ..packing import clean
from ..plan import fingerprint
from .checkpoint import event, task, transition
from .identity import norm
from .receipt_reader import ReceiptReader
from .receipts import amount
from .recordbook import archive, choose_receipts
from .reconciliation import reconcile, _save_version, latest, shipping_document, check_version
from .schemas import Phase
from .trace import Trace


def balance_document(host, source, payload, debit, report):
    db=host.db
    t=task(db,source)
    saved=json.loads(payload)
    at=stamp()
    require(host.mode in {"production","rehearsal"} and t and not t["declared"] and
            debit.reference and saved["signature"]==t["signature"],"余额支付缺少原单签名")
    with db:
        require(db.execute("""UPDATE purchase_runs SET stage='paid',receipt=?
                    WHERE source=? AND stage='submitting'""",(fingerprint(debit.reference),source)).rowcount==1,
                "余额支付记录重复或未核实")
        db.execute("INSERT INTO manual_carts VALUES(?,?,?,?,?,?,NULL)",(
            source,t["order_id"],t["store"],secrets.token_urlsafe(24),payload,t["created"]))
        db.execute("UPDATE agent_tasks SET declared=?,takeover=1 WHERE source=?",(at,source))
        event(db,source,"余额付款核实",dict(at=at,signature=t["signature"],original=fingerprint(t["original"]),
                                         preview=fingerprint(saved)))
        transition(db,source,Phase.READING,"已核对余额支付回执，正在打开实际购买订单")
    try:
        trace=Trace(host.root,db,source)
        t=task(db,source)
        records,warnings=ReceiptReader(host.device(),trace,report).read(t)
        archive(db,source,records,warnings)
        matches=[r for r in records if r["reference"]==debit.reference]
        require(len(matches)==1,"未找到与余额支付回执同号的订单，请核实是否拆单")
        receipt=matches[0]
        require(amount(receipt["total"])==debit.total and amount(receipt["freight"])==debit.freight,
                "订单实付或运费与余额扣款不符")
        # 无法唯一确定的替代、拆单和整单优惠统一交给成交确认界面。
        with db:
            chosen=choose_receipts(db,source,[receipt["reference"]],automatic=True)
            data=reconcile(t,saved,chosen)
            packs=saved["packs"]
            require(not data["problems"] and not any(v.get("gift") for v in receipt["items"])
                    and len(receipt["items"])==len(packs) and not receipt["needs_allocation"],
                    "成交归属、拆单或优惠待核实")
            for p in packs:
                found=[v for v in receipt["items"] if norm(p["name"])==norm(v["name"]) and
                       norm(p["spec"])==norm(v["spec"]) and norm(p["supplier"])==norm(v["supplier"])]
                require(len(found)==1 and found[0]["count"]==p["count"] and
                        data["edits"][f"{debit.reference}/{found[0]['position']}"]["allocations"][0]["code"]==p["code"],
                        "成交商品变化，请确认替代或分配关系")
            _save_version(db,source,data)
            version=latest(db,source)
            check_version(db,t,saved,version["version"],version["digest"],trace=trace)
            db.execute("UPDATE agent_reconciliation SET confirmed=? WHERE source=? AND version=?",
                       (stamp(),source,version["version"]))
            event(db,source,"余额付款与成交一致",dict(version=version["version"],digest=version["digest"]))
            transition(db,source,Phase.VERIFIED)
            doc=shipping_document(db,source,trace=trace)
        return doc
    except Exception as exc:
        with db:
            db.execute("UPDATE purchase_runs SET stage='cart_ready' WHERE source=? AND stage='paid'",(source,))
            transition(db,source,Phase.PAUSE,"已支付，禁止重复下单。请在人工付款工作台重读成交记录。"+str(exc)[:280])
        raise

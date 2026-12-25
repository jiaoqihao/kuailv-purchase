"""保存付款前的原单需求或加购明细。付款确认与商龙发货是两个独立状态。"""

from contextlib import closing
import json
import secrets
import sqlite3

from .checkout import require
from .history import stamp
from .ledger import request_hash
from .packing import clean
from .plan import fingerprint, number
from .agent import checkpoint
from .agent.schemas import Phase, encode


BUILD_PHASES = {Phase.QUEUED, Phase.INTENT, Phase.SEARCH, Phase.CANDIDATES,
                Phase.COMPARE, Phase.ADD, Phase.AUDIT, Phase.PAUSE}


def initialize(db):
    from .cancellation import initialize as initialize_withdrawals
    initialize_withdrawals(db)
    db.execute("""CREATE TABLE IF NOT EXISTS purchase_runs (
        source TEXT PRIMARY KEY, stage TEXT NOT NULL, receipt TEXT UNIQUE,
        updated TEXT DEFAULT CURRENT_TIMESTAMP)""")
    db.execute("""CREATE TABLE IF NOT EXISTS manual_carts (
        source TEXT PRIMARY KEY, order_id TEXT UNIQUE NOT NULL, store TEXT NOT NULL,
        ticket TEXT UNIQUE NOT NULL, payload TEXT NOT NULL, created TEXT NOT NULL,
        confirmed TEXT
    )""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_pending_cart
                  ON manual_carts(store) WHERE confirmed IS NULL""")
    db.execute("""CREATE TABLE IF NOT EXISTS cart_builds (
        store TEXT PRIMARY KEY, source TEXT UNIQUE NOT NULL, order_id TEXT NOT NULL
    )""")


def pending_order(db, app):
    row = db.execute(
        "SELECT order_id FROM manual_carts WHERE store=? AND confirmed IS NULL", (clean(app),)
    ).fetchone()
    return row[0] if row else None


def building_order(db, app):
    row = db.execute("SELECT order_id FROM cart_builds WHERE store=?", (clean(app),)).fetchone()
    return row[0] if row else None


def claim_build(db, app, source, order):
    store = clean(app)
    db.execute("INSERT OR IGNORE INTO cart_builds VALUES(?,?,?)", (store, source, order))
    owner = db.execute("SELECT source FROM cart_builds WHERE store=?", (store,)).fetchone()
    require(owner == (source,), "该门店已有部分加购订单，请先完成原单")


def confirmed(db, source):
    return db.execute(
        "SELECT 1 FROM manual_carts WHERE source=? AND confirmed IS NOT NULL", (source,)
    ).fetchone() is not None


def signature(store, lines):
    return fingerprint([store["key"], sorted(
        (line["item_code"], request_hash(store, line)) for line in lines
    )])


def capture(store, lines, items, cart, doc, *, review_note=""):
    require(clean(cart.store) == clean(store["app"]), "购物车门店不符")
    require(len(cart.rows) == len(items) and cart.quantities == {i.sku: i.count for i in items},
            "购物车有额外商品或数量有变化，不能生成付款快照")
    originals = {line["code"]: line for line in doc["lines"]}
    by_sku = {item.sku: item for item in items}
    packs = []
    for row in cart.rows:
        item = by_sku[row.sku]
        original = originals[item.code]
        packs.append(dict(code=item.code, name=row.name, supplier=row.supplier, spec=row.spec, count=row.count,
                          quality=item.quality, requested=original["name"],
                          requestedQty=original["ordered"] + original["unit"],
                          suppliedQty=original["qty"] + original["unit"],
                          price=number(row.price), amount=number(row.price * row.count)))
    return json.dumps(dict(signature=signature(store, lines), packs=packs, doc=doc, reviewNote=review_note,
                           original=lines),
                      ensure_ascii=False)


def publish(db, source, store, order, payload):
    # 付款提示与同店防重记录一起持久化，随后只用已付款凭据对账。
    with db:
        added = db.execute(
            "INSERT OR IGNORE INTO purchase_runs(source,stage) VALUES(?,'cart_ready')", (source,)
        ).rowcount
        require(added == 1, "该单已有提交记录，已阻止重复发货")
        added = db.execute(
            """INSERT OR IGNORE INTO manual_carts(source,order_id,store,ticket,payload,created)
               VALUES(?,?,?,?,?,?)""",
            (source, order, clean(store["app"]), secrets.token_urlsafe(24), payload, stamp()),
        ).rowcount
        require(added == 1, "该门店仍有订单等待人工付款，已停止")
        db.execute("DELETE FROM cart_builds WHERE source=?", (source,))


def publish_demand(db, source, store, order, lines, *, takeover=False):
    """只保存原单，不生成购物车商品、数量或金额。沿用同店待付与发货保护。"""
    sig = signature(store, lines)
    payload = encode(dict(signature=sig, original=lines, packs=[],
                          doc=dict(order=order, day=lines[0]["order_date"][:10],
                                   basis="demand", paid=False, total=None)))
    with db:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        owner = building_order(db, store["app"])
        task = checkpoint.task(db, source)
        require(task and task["store"] == clean(store["app"]) and task["signature"] == sig
                and not task["declared"], "原单、门店或付款状态已有变化，请刷新后核对")
        existing = None
        if takeover:
            require(owner in (None, order), "该门店另有加购中的订单，请先核对原单")
            existing = db.execute("SELECT stage,receipt FROM purchase_runs WHERE source=?", (source,)).fetchone()
            require((not existing and task["phase"] in BUILD_PHASES) or
                    (existing == ("cart_ready", None) and task["phase"] in {Phase.REVIEW, Phase.PAYMENT}),
                    "本单状态已变化，不能转人工采购")
            db.execute("UPDATE agent_tasks SET takeover=1 WHERE source=?", (source,))
            checkpoint.event(db, source, "转人工采购", dict(previous=task["phase"]))
            note = "已转人工采购，请先核对快驴购物车中已有商品"
        else:
            require(not owner, "该门店有未核实的加购进度，请先核对原单")
            require(task["phase"] == Phase.QUEUED and not task["takeover"],
                    "原单已有采购进度，请先核实，未覆盖原单")
            note = "已读取采购需求，等待人工采购及付款"
        checkpoint.transition(db, source, Phase.PAYMENT, note)
        db.execute("UPDATE agent_items SET phase=?,updated=? WHERE source=?", (Phase.PAYMENT,stamp(),source))
        checkpoint.event(db, source, "读取采购需求", dict(count=len(lines), auto_purchase=False))
        if existing:
            require(db.execute("""UPDATE manual_carts SET payload=?,ticket=?
                WHERE source=? AND order_id=? AND store=? AND confirmed IS NULL""",
                (payload, secrets.token_urlsafe(24), source, order, task["store"])).rowcount == 1,
                "本单付款清单已变化，请刷新后核对")
            db.execute("DELETE FROM cart_builds WHERE source=?", (source,))
        else:
            publish(db, source, store, order, payload)


def publish_program_selection(db, source, store, order, lines, supplied, items, problems):
    """把已选方案作为付款前参考，实购份数和金额由付款凭据提供。"""
    by_code = {line["item_code"]: line for line in supplied}
    packs = []
    for item in items:
        line = by_code[item.code]
        packs.append(dict(code=item.code, name=item.name, supplier=item.supplier, spec=item.spec,
                          count=item.count, quality=item.quality, requested=line["name"],
                          requestedQty=line["qty"] + line["unit"], suppliedQty=line["supplied"] + line["unit"],
                          price=number(item.price), amount=number(item.price * item.count)))
    note = "加购记录供参考，回填以快驴已付款记录为准。"
    if problems:
        note = f"{len(problems)} 项未完成程序选购。{problems[0]}。{note}"
    payload = encode(dict(signature=signature(store, lines), original=lines, packs=packs, reviewNote=note,
                          doc=dict(order=order, day=lines[0]["order_date"][:10], paid=False, basis="cart",
                                   total=number(sum(item.price * item.count for item in items)) if items else None)))
    with db:
        checkpoint.transition(db, source, Phase.PAYMENT, "等待人工付款，回填以快驴已付款记录为准")
        publish(db, source, store, order, payload)


def load_document(db, source, store, order, day, lines):
    row = db.execute(
        "SELECT payload FROM manual_carts WHERE source=? AND store=? AND order_id=?",
        (source, clean(store["app"]), order),
    ).fetchone()
    require(row, "未找到本单的付款前记录，请人工核对")
    saved = json.loads(row[0])
    doc = saved["doc"]
    require(saved["signature"] == signature(store, lines) and doc["day"] == day
            and doc["order"] == order and doc["paid"] is False and doc["basis"] in ("cart","demand"),
            "原单、日期或门店与快照不一致，已阻止回填")
    return doc


def interrupted_builds(db):
    """只列出仍由本单持有、尚未发布或声明付款的购物车。扫描期间由工作台隐藏。"""
    rows = db.execute("""SELECT b.order_id,b.store,t.engine,t.phase,t.updated,t.message,t.signature,t.version,
                        t.source,(SELECT MAX(id) FROM agent_events e WHERE e.source=t.source),
                        json_extract(t.original,'$.lines[0].order_date')
                        FROM cart_builds b JOIN agent_tasks t
                          ON t.source=b.source AND t.store=b.store AND t.order_id=b.order_id
                        WHERE t.declared IS NULL AND t.takeover=0
                          AND NOT EXISTS(SELECT 1 FROM manual_carts m WHERE m.source=t.source
                            OR (m.store=t.store AND m.confirmed IS NULL))
                          AND NOT EXISTS(SELECT 1 FROM purchase_runs r WHERE r.source=t.source)
                          AND NOT EXISTS(SELECT 1 FROM withdrawn_purchases w
                            WHERE w.order_id=t.order_id AND w.active=1)
                          AND json_valid(t.original)
                        ORDER BY t.updated""")
    for order, store, engine, phase, updated, message, sig, version, source, event, day in rows:
        if source != checkpoint.order_source(order) or phase not in BUILD_PHASES:
            continue
        yield dict(order=order, store=store, engine=engine, phase=phase, updated=updated,
                   message=message, today=isinstance(day, str) and day[:10] == stamp()[:10],
                   ticket=fingerprint([source, store, sig, version, event]))


def require_build(db, order, ticket):
    current = next((r for r in interrupted_builds(db) if r["order"] == order), None)
    require(current and ticket == current["ticket"], "加购进度已变化，请刷新核对")
    return current


class ManualCarts:
    """工作台使用独立连接，扫描线程回填期间也可以查看和确认。"""

    def __init__(self, root):
        self.path = root / "local.sqlite3"
        with closing(sqlite3.connect(self.path)) as db:
            initialize(db)
            checkpoint.initialize(db)
            self._recover_legacy(db)
            self._advance_reviewed_carts(db)
            from .agent.trace import Trace
            Trace(root,db,"").prune()

    @staticmethod
    def _recover_legacy(db):
        # 升级前已声明付款、尚未发货的订单需重读成交记录，保留原声明时间和同店保护。
        from .agent.recordbook import declare
        rows=db.execute("""SELECT m.source,m.order_id,m.ticket,m.confirmed,m.store
            FROM manual_carts m JOIN purchase_runs p ON m.source=p.source
            WHERE m.confirmed IS NOT NULL AND p.stage='cart_ready'""").fetchall()
        for source,order,ticket,declared,store in rows:
            if pending_order(db,store) or checkpoint.task(db,source):
                continue
            with db:
                db.execute("UPDATE manual_carts SET confirmed=NULL WHERE source=?", (source,))
            declare(db,order,ticket)
            with db:
                db.execute("UPDATE agent_tasks SET declared=? WHERE source=?", (declared,source))
                db.execute("""UPDATE agent_events SET data=json_set(data,'$.at',?)
                    WHERE source=? AND event='人工付款声明'""",(declared,source))
                checkpoint.transition(db,source,Phase.PAUSE,"已保留旧版付款声明，请重新读取实际购买记录")

    @staticmethod
    def _advance_reviewed_carts(db):
        """旧版仍在付款前复查的清单直接进入待付款，保留原单和报告。"""
        with db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""SELECT m.source,m.order_id,m.payload,t.signature
                FROM manual_carts m JOIN purchase_runs p ON p.source=m.source
                JOIN agent_tasks t ON t.source=m.source AND t.order_id=m.order_id AND t.store=m.store
                WHERE p.stage='cart_ready' AND p.receipt IS NULL AND m.confirmed IS NULL
                AND t.declared IS NULL AND t.phase=?""",
                (Phase.REVIEW,)).fetchall()
            for source, order, raw, sig in rows:
                try:
                    saved = json.loads(raw)
                    doc = saved["doc"]
                    valid = (source == checkpoint.order_source(order) and saved["signature"] == sig
                             and doc["order"] == order and doc["paid"] is False and doc["basis"] == "cart"
                             and isinstance(saved["packs"], list) and isinstance(saved.get("reviews", {}), dict))
                except (ValueError, KeyError, TypeError, RuntimeError):
                    continue
                if valid:
                    db.execute("UPDATE manual_carts SET ticket=? WHERE source=?", (secrets.token_urlsafe(24), source))
                    checkpoint.transition(db, source, Phase.PAYMENT, "等待人工付款，回填以快驴已付款记录为准")

    def interrupted(self):
        with closing(sqlite3.connect(self.path)) as db:
            return list(interrupted_builds(db))

    def manual_payment(self, order, ticket):
        from .agent.audit import publish_cart_review
        from .autocart import device_lock
        with device_lock(self.path.parent / "scan-lock.sqlite3"), closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            require_build(db, order, ticket)
            source = checkpoint.order_source(order)
            original = checkpoint.task(db, source)["original"]
            publish_cart_review(db, source, original["store"], original["lines"],
                                "已停止本单自动加购，等待人工付款", manual=True)

    def pending(self):
        from .agent.settlement import panel
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("""SELECT m.order_id,m.store,m.ticket,m.payload,m.created,p.stage
                                 FROM manual_carts m LEFT JOIN purchase_runs p ON m.source=p.source
                                 WHERE m.confirmed IS NULL ORDER BY m.created""")
            result = []
            for order, store, ticket, payload, created, stage in rows:
                try:
                    saved = json.loads(payload)
                    source = checkpoint.order_source(order)
                    t = checkpoint.task(db, source) or {}
                    require(stage and isinstance(saved, dict) and isinstance(saved.get("doc"), dict)
                            and saved["doc"].get("order") == order
                            and isinstance(saved.get("packs"), list)
                            and isinstance(saved.get("reviews", {}), dict), "快照不完整")
                    manual = saved["doc"].get("basis") == "demand"
                    result.append(dict(order=order, store=store, ticket=ticket, created=created,
                                       canWithdraw=stage=="cart_ready" and not t.get("declared") and not saved.get("legacy"),
                                       demandOnly=manual, demand=saved["original"] if manual else [],
                                       engine=checkpoint.bound_engine(db, source, "program"),
                                       legacy=saved.get("legacy", False) or stage == "cart_shipped",
                                       packs=saved["packs"], total=saved["doc"]["total"],
                                       phase=t.get("phase", "等待人工付款"), message=t.get("message", ""),
                                       reviews=list(saved.get("reviews", {}).values()), takeover=bool(t.get("takeover")),
                                       differences=saved.get("differences", {}), checkedExtra=saved.get("checkedExtra", False),
                                       reviewNote=saved.get("reviewNote", ""), **panel(db, t, saved, stage)))
                except (ValueError, RuntimeError, KeyError, TypeError, IndexError, ArithmeticError, AttributeError):
                    # 单笔损坏的快照不可降级为普通待付单，也不应遮住其他订单。
                    result.append(dict(order=order, store=store, created=created,
                                       readError="本单记录不完整或校验失败，已锁定操作。请核对快驴和商龙记录，勿重复付款或发货。"))
            return result

    def confirm(self, order, ticket, *, one_click=False):
        from .agent.recordbook import declare
        with closing(sqlite3.connect(self.path)) as db:
            try:
                return declare(db, order, ticket, one_click=one_click)
            except RuntimeError as exc:
                raise ValueError(str(exc)) from exc

    def annotate(self, records):
        cancelled = [r for r in records["current"] + records["records"] if r["state"] == "withdrawn"]
        if cancelled:
            with closing(sqlite3.connect(self.path)) as db:
                for r in cancelled:
                    found = db.execute("""SELECT archive,day,active FROM withdrawn_purchases
                        WHERE order_id=? AND activity_id=? ORDER BY rowid DESC LIMIT 1""",
                        (r["order_id"],r["id"])).fetchone()
                    if found:
                        r.update(archive=found[0], retry=bool(found[2]) and found[1]==stamp()[:10])
        rows = [r for r in records["current"] + records["records"] if r["state"] == "cart_shipped"]
        if rows:
            with closing(sqlite3.connect(self.path)) as db:
                for r in rows:
                    match = db.execute("SELECT confirmed, payload FROM manual_carts WHERE order_id=?",
                                       (r["order_id"],)).fetchone()
                    if match:
                        r["manualConfirmed"] = match[0]
                        r["legacyCart"] = json.loads(match[1]).get("legacy", False)
        return records

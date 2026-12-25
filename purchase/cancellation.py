"""付款前的采购中断与撤销。正在执行的设备指令交给原线程收尾。"""

from contextlib import contextmanager, closing
from contextvars import ContextVar
import json
import secrets
import sqlite3
from threading import RLock

from .history import stamp


class Interrupted(Exception):
    """与商品缺货、模型失败等可重试异常分开。"""


_active = ContextVar("purchase_control", default=None)


class Control:
    def __init__(self, retry=None, *, resume_build=None):
        self.lock = RLock()
        self.token = secrets.token_urlsafe(24)
        self.order = ""
        self.requested = False
        self.preserve = False
        self.takeover = False
        self.retry = retry
        self.resume_build = resume_build

    def stop(self, token, *, preserve=False, takeover=False):
        with self.lock:
            if not token or token != self.token or self.requested:
                raise ValueError("本次采购已变化，请刷新后核对")
            if (preserve or takeover) and not self.order:
                raise ValueError("没有正在加购的订单，请刷新后核对")
            self.preserve = preserve
            self.takeover = takeover
            self.requested = True

    def focus(self, order):
        with self.lock:
            if self.requested:
                raise Interrupted()
            self.order = order
            self.token = secrets.token_urlsafe(24)

    @contextmanager
    def scope(self):
        token = _active.set(self)
        try:
            yield
        finally:
            _active.reset(token)


def current():
    return _active.get()


def check():
    control = current()
    if control and control.requested:
        raise Interrupted()


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS withdrawn_purchases (
        archive TEXT PRIMARY KEY, order_id TEXT NOT NULL, day TEXT NOT NULL,
        activity_id INTEGER, at TEXT NOT NULL, payload TEXT, active INTEGER NOT NULL DEFAULT 1
    )""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS withdrawn_order
                  ON withdrawn_purchases(order_id) WHERE active=1""")


def blocked(db):
    return dict(db.execute("SELECT order_id,archive FROM withdrawn_purchases WHERE active=1"))


def withdraw(root, order, *, ticket=None, running=None):
    """验证订单状态并归档本次任务和加购账本，历史与待付款列表同时更新。"""
    from .agent.checkpoint import order_source, task, event
    from .agent.recordbook import authorize
    from .agent.schemas import Phase
    from .checkout import require

    if not isinstance(order, str) or not order or (running is None and not ticket):
        raise ValueError("请刷新订单后再撤销")
    source = order_source(order)
    archive = "withdrawn-" + secrets.token_hex(16)
    archived = order_source(archive)
    at = stamp()
    with closing(sqlite3.connect(root / "local.sqlite3")) as db, db:
        db.execute("ATTACH DATABASE ? AS history", (str(root / "history.sqlite3"),))
        db.execute("BEGIN IMMEDIATE")
        if running is None:
            authorize(db, order, ticket)
        state = db.execute("SELECT stage,receipt FROM purchase_runs WHERE source=?", (source,)).fetchone()
        row = db.execute("SELECT payload,confirmed FROM manual_carts WHERE source=? AND order_id=?",
                         (source,order)).fetchone()
        require((running is not None and not state and not row) or
                (state == ("cart_ready", None) and row and row[1] is None),
                "已付款、已发货或状态待核实，不能撤销")
        t = task(db,source)
        if t:
            require(not t["declared"] and t["phase"] in {
                Phase.QUEUED, Phase.INTENT, Phase.SEARCH, Phase.CANDIDATES, Phase.COMPARE,
                Phase.ADD, Phase.AUDIT, Phase.REVIEW, Phase.PAYMENT, Phase.PAUSE
            }, "付款声明后不能撤销本次采购")
        for table in ("agent_receipts", "agent_receipt_items", "agent_mappings", "agent_reconciliation"):
            require(not db.execute(f"SELECT 1 FROM {table} WHERE source=?", (source,)).fetchone(),
                    "已有成交凭据，不能撤销")
        saved = json.loads(row[0]) if row else {}
        require(not saved.get("legacy") and (not row or saved["doc"]["paid"] is False),
                "旧单付款状态待核实，不能撤销")
        if t:
            store, lines = t["original"]["store"], t["original"]["lines"]
        elif running is not None:
            store, lines = running
        else:
            store, lines = {}, saved.get("original", [])
        day = saved["doc"]["day"] if row else lines[0]["order_date"][:10]
        entry = db.execute("SELECT id FROM history.activity WHERE order_id=? ORDER BY id DESC LIMIT 1",
                           (order,)).fetchone()
        message = "本次采购已撤销，保留快驴购物车，自动扫描将跳过此单"
        db.execute("INSERT INTO withdrawn_purchases VALUES(?,?,?,?,?,?,1)",
                   (archive,order,day,entry[0] if entry else None,at,row[0] if row else None))
        if entry:
            db.execute("UPDATE history.activity SET state='withdrawn',updated=?,message=? WHERE id=?",
                       (at,message,entry[0]))
            db.execute("INSERT INTO history.events VALUES(NULL,?,?,?)",(entry[0],at,message))
        # 旧程序的任务可能没有 agent_tasks，保留原始快照，重试时按门店核对记录。
        event(db,source,"撤销本次采购",dict(order=order,at=at))
        db.execute("UPDATE agent_tasks SET order_id=?,phase=?,message=?,updated=? WHERE source=?",
                   (archive,"已撤销",message,at,source))
        for table in ("agent_tasks","agent_items","agent_candidates","agent_decisions","agent_actions",
                      "agent_carts","agent_writes","agent_observations","agent_reviews","agent_usage",
                      "agent_events","agent_memory"):
            db.execute(f"UPDATE {table} SET source=? WHERE source=?", (archived,source))
        if store.get("key"):
            archive_lines(db,store,lines,archive)
        db.execute("DELETE FROM cart_builds WHERE source=?", (source,))
        db.execute("DELETE FROM manual_carts WHERE source=?", (source,))
        db.execute("DELETE FROM purchase_runs WHERE source=? AND stage='cart_ready' AND receipt IS NULL",
                   (source,))
    return message


def archive_lines(db, store, lines, archive):
    from .ledger import source_key
    for line in lines:
        key = source_key("",store["key"],line)
        target = source_key("",store["key"],dict(line,order_id=archive))
        for table in ("cart_progress", "cart_evidence", "cart_batch_intents"):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                db.execute(f"UPDATE {table} SET source=? WHERE source=?", (target,key))

"""在原账本旁增加任务表。所有写入使用调用方连接，可与点击意图一起提交。"""

from contextlib import closing, nullcontext
import json
import sqlite3

from ..checkout import require
from ..history import stamp
from ..packing import clean
from ..plan import fingerprint
from .schemas import Phase, encode, engine_name


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS agent_settings (
          name TEXT PRIMARY KEY, value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS agent_tasks (
          source TEXT PRIMARY KEY, order_id TEXT NOT NULL UNIQUE, store TEXT NOT NULL,
          engine TEXT NOT NULL CHECK(engine IN ('program','agent')), phase TEXT NOT NULL,
          original TEXT NOT NULL, signature TEXT NOT NULL, created TEXT NOT NULL,
          updated TEXT NOT NULL, declared TEXT, takeover INTEGER NOT NULL DEFAULT 0,
          version INTEGER NOT NULL DEFAULT 0, message TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS agent_items (
          source TEXT NOT NULL, code TEXT NOT NULL, phase TEXT NOT NULL,
          data TEXT NOT NULL, updated TEXT NOT NULL, PRIMARY KEY(source,code)
        );
        CREATE TABLE IF NOT EXISTS agent_candidates (
          source TEXT NOT NULL, code TEXT NOT NULL, id TEXT NOT NULL, data TEXT NOT NULL,
          PRIMARY KEY(source,code,id)
        );
        CREATE TABLE IF NOT EXISTS agent_decisions (
          id INTEGER PRIMARY KEY, source TEXT NOT NULL, code TEXT NOT NULL, at TEXT NOT NULL,
          data TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS agent_actions (
          id TEXT PRIMARY KEY, source TEXT NOT NULL, code TEXT NOT NULL, at TEXT NOT NULL,
          tool TEXT NOT NULL, status TEXT NOT NULL, data TEXT NOT NULL, result TEXT
        );
        CREATE TABLE IF NOT EXISTS agent_carts (
          source TEXT PRIMARY KEY, baseline TEXT NOT NULL, latest TEXT NOT NULL, updated TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS agent_writes (
          id TEXT PRIMARY KEY, source TEXT NOT NULL, code TEXT NOT NULL, sku TEXT NOT NULL,
          before_qty INTEGER NOT NULL, after_qty INTEGER NOT NULL,
          status TEXT NOT NULL, at TEXT NOT NULL, data TEXT NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS agent_pending_write ON agent_writes(source)
          WHERE status IN ('intent','unknown');
        CREATE INDEX IF NOT EXISTS agent_action_order ON agent_actions(source,code,status);
        CREATE TABLE IF NOT EXISTS agent_observations (
          id TEXT PRIMARY KEY, source TEXT NOT NULL, code TEXT NOT NULL, at TEXT NOT NULL,
          image TEXT NOT NULL, permanent INTEGER NOT NULL, data TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS agent_observation_order ON agent_observations(source,at);
        CREATE TABLE IF NOT EXISTS agent_reviews (
          source TEXT NOT NULL, code TEXT NOT NULL, data TEXT NOT NULL,
          PRIMARY KEY(source,code)
        );
        CREATE TABLE IF NOT EXISTS agent_receipts (
          source TEXT NOT NULL, reference TEXT NOT NULL, at TEXT NOT NULL,
          data TEXT NOT NULL, digest TEXT NOT NULL, selected INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY(source,reference)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS agent_unique_deal ON agent_receipts(reference)
          WHERE selected=1;
        CREATE TABLE IF NOT EXISTS agent_receipt_items (
          source TEXT NOT NULL, reference TEXT NOT NULL, position INTEGER NOT NULL,
          data TEXT NOT NULL, PRIMARY KEY(source,reference,position)
        );
        CREATE TABLE IF NOT EXISTS agent_mappings (
          source TEXT NOT NULL, version INTEGER NOT NULL, item TEXT NOT NULL, data TEXT NOT NULL,
          PRIMARY KEY(source,version,item)
        );
        CREATE TABLE IF NOT EXISTS agent_reconciliation (
          source TEXT NOT NULL, version INTEGER NOT NULL, at TEXT NOT NULL, data TEXT NOT NULL,
          digest TEXT NOT NULL, confirmed TEXT, PRIMARY KEY(source,version)
        );
        CREATE TABLE IF NOT EXISTS agent_memory (
          id INTEGER PRIMARY KEY, source TEXT NOT NULL, store TEXT NOT NULL, code TEXT NOT NULL,
          kind TEXT NOT NULL, permanent INTEGER NOT NULL, at TEXT NOT NULL, data TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS agent_memory_lookup ON agent_memory(store,code,permanent);
        CREATE TABLE IF NOT EXISTS agent_usage (
          id INTEGER PRIMARY KEY, source TEXT NOT NULL, code TEXT NOT NULL, at TEXT NOT NULL,
          data TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS agent_events (
          id INTEGER PRIMARY KEY, source TEXT NOT NULL, code TEXT NOT NULL, at TEXT NOT NULL,
          event TEXT NOT NULL, data TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS agent_events_lookup ON agent_events(source,id);
    """)


def get_setting(db, name, default):
    value = db.execute("SELECT value FROM agent_settings WHERE name=?", (name,)).fetchone()
    return json.loads(value[0]) if value else default


def put_setting(db, name, value):
    with db:
        db.execute("INSERT OR REPLACE INTO agent_settings VALUES(?,?)", (name, encode(value)))


class Settings:
    def __init__(self, root):
        self.path = root / "local.sqlite3"
        with closing(sqlite3.connect(self.path)) as db:
            initialize(db)

    def read(self, name, default):
        with closing(sqlite3.connect(self.path)) as db:
            return get_setting(db, name, default)

    def save(self, name, value):
        if name == "purchase_engine":
            engine_name(value)
        with closing(sqlite3.connect(self.path)) as db:
            put_setting(db, name, value)


def order_source(order):
    return fingerprint(["restaurant", order])


def bound_engine(db, source, default):
    row = db.execute("SELECT engine FROM agent_tasks WHERE source=?", (source,)).fetchone()
    if row:
        return row[0]
    # 升级前的待付款、部分加购和已发货订单均为程序采购。
    if db.execute("""SELECT 1 FROM manual_carts WHERE source=?
                     UNION ALL SELECT 1 FROM cart_builds WHERE source=?
                     UNION ALL SELECT 1 FROM purchase_runs WHERE source=?""",
                  (source, source, source)).fetchone():
        return "program"
    engine_name(default)
    return default


def event(db, source, kind, data, code=""):
    db.execute("INSERT INTO agent_events VALUES(NULL,?,?,?,?,?)",
               (source, code, stamp(), kind, encode(data)))


def task(db, source):
    cur = db.execute("SELECT * FROM agent_tasks WHERE source=?", (source,))
    row = cur.fetchone()
    if row is None:
        return None
    result = dict(zip((c[0] for c in cur.description), row))
    result["original"] = json.loads(result["original"])
    return result


def bind_task(db, source, store, order, lines, engine, signature, *, created=None):
    engine_name(engine)
    require(source == order_source(order) and store["app"], "订单号或门店未核验")
    original = {"store": {k: v for k, v in store.items() if k != "lines"}, "lines": lines}
    with db:
        added = db.execute("""INSERT OR IGNORE INTO agent_tasks
            (source,order_id,store,engine,phase,original,signature,created,updated)
            VALUES(?,?,?,?,?,?,?,?,?)""",
            (source, order, clean(store["app"]), engine, Phase.QUEUED,
             encode(original), signature, created or stamp(), stamp())).rowcount
        t = task(db, source)
        if t and not added and t["signature"] != signature and engine == "program":
            # 仅允许从未开始操作的程序任务补全缺失类别；任何原单变化或已有证据仍须人工核对。
            old = t["original"]
            before, after = old.get("lines", []), original["lines"]
            safe = (t["engine"] == engine and t["phase"] == Phase.QUEUED and not t["declared"]
                    and not t["takeover"] and old.get("store") == original["store"]
                    and len(before) == len(after) and bool(before))
            changed = False
            for a, b in zip(before, after):
                a, b = dict(a), dict(b)
                previous, current = a.pop("category", ""), b.pop("category", "")
                safe = safe and a == b and (previous == current or
                    previous == "" and current in {"客用餐", "员工餐", "尖货"})
                changed = changed or previous != current
            for table in ("agent_writes", "agent_actions", "agent_carts", "agent_candidates",
                          "agent_decisions", "agent_observations", "manual_carts", "purchase_runs", "cart_builds"):
                safe = safe and not db.execute(f"SELECT 1 FROM {table} WHERE source=? LIMIT 1", (source,)).fetchone()
            from ..ledger import source_key
            for line in before:
                key = source_key("", store["key"], line)
                safe = safe and not db.execute("SELECT 1 FROM cart_progress WHERE source=?", (key,)).fetchone()
            if safe and changed:
                db.execute("UPDATE agent_tasks SET original=?,signature=?,updated=? WHERE source=?",
                           (encode(original), signature, stamp(), source))
                event(db, source, "补全未开始任务类别", {"previous_signature": t["signature"],
                      "signature": signature})
                t = task(db, source)
        require(t and t["engine"] == engine and t["store"] == clean(store["app"])
                and t["signature"] == signature, "原单、日期或门店与快照不一致，已停止续跑")
        if added:
            event(db, source, "创建任务", {"engine": engine, "phase": Phase.QUEUED})
            db.executemany("INSERT INTO agent_items VALUES(?,?,?,?,?)", [
                (source, line["item_code"], Phase.QUEUED, "{}", stamp()) for line in lines])
    return t


def transition(db, source, phase, message="", *, code=""):
    """调用方管理事务，状态与对应凭据须原子落库。"""
    phase = Phase(phase)
    changed = db.execute("""UPDATE agent_tasks SET phase=?,message=?,updated=?,version=version+1
                            WHERE source=? AND phase!=?""",
                         (phase, message, stamp(), source, Phase.DONE)).rowcount
    require(changed == 1, "订单已结束或未登记")
    if code:
        changed = db.execute("UPDATE agent_items SET phase=?,updated=? WHERE source=? AND code=?",
                             (phase, stamp(), source, code)).rowcount
        require(changed == 1, "找不到原单品项")
    event(db, source, "状态", {"phase": phase, "message": message}, code)


def confirmed_spans(db, source, code):
    """每条已核实的正向写入只计一次，批量份数取前后差。撤回或不确定的写入不计入。"""
    rows = db.execute("""SELECT data,after_qty-before_qty FROM agent_writes
                         WHERE source=? AND code=? AND status='confirmed' AND after_qty>before_qty
                         ORDER BY rowid""", (source, code))
    return [(json.loads(raw)["card"], quantity) for raw, quantity in rows]


def item_state(db, source, code):
    row = db.execute("SELECT phase,data FROM agent_items WHERE source=? AND code=?",
                     (source, code)).fetchone()
    require(row, "未登记的采购品项")
    return dict(json.loads(row[1]), phase=row[0])


def save_item(db, source, code, phase, *, commit=True, **fields):
    with db if commit else nullcontext():
        data = item_state(db, source, code)
        data.pop("phase")
        data.update(fields)
        db.execute("UPDATE agent_items SET data=? WHERE source=? AND code=?",
                   (encode(data), source, code))
        transition(db, source, phase, fields.get("message", ""), code=code)

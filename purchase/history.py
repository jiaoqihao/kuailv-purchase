"""本地订单进度。与防重付款凭据分离，只记录工作台可展示的信息。"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4
from datetime import datetime, timedelta, timezone


def stamp():
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")


class History:
    def __init__(self, root, demo=False):
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / ("rehearsal-history.sqlite3" if demo else "history.sqlite3")
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
             CREATE TABLE IF NOT EXISTS activity (
              id INTEGER PRIMARY KEY, batch TEXT NOT NULL, order_id TEXT NOT NULL,
              store TEXT NOT NULL, items TEXT NOT NULL, mode TEXT NOT NULL,
              updated TEXT NOT NULL, stage INTEGER, state TEXT, message TEXT,
              UNIQUE(batch,order_id)
             );
             CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, activity INTEGER, at TEXT, message TEXT);
             CREATE INDEX IF NOT EXISTS event_order ON events(activity,id);
            """)

    def begin(self, groups, mode):
        batch = uuid4().hex
        with closing(sqlite3.connect(self.path)) as db, db:
            for order, entries in groups.items():
                items = [f"{row['name']} {row['qty']}{row['unit']}" for _, row in entries]
                db.execute(
                    "INSERT INTO activity VALUES(NULL,?,?,?,?,?,?,2,'waiting','已导出，等待处理')",
                    (
                        batch,
                        order,
                        entries[0][0]["org"],
                        json.dumps(items, ensure_ascii=False),
                        mode[order] if isinstance(mode, dict) else mode,
                        stamp(),
                    ),
                )
        return batch

    def update(self, batch, order, stage, message, state="running"):
        at = stamp()
        with closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute(
                "UPDATE activity SET updated=?,stage=COALESCE(?,stage),state=?,message=? WHERE batch=? AND order_id=? RETURNING id",
                (at, stage, state, message, batch, order),
            ).fetchone()
            if not row:
                raise ValueError("未找到对应的采购记录")
            db.execute("INSERT INTO events VALUES(NULL,?,?,?)", (row[0], at, message))

    def settle(self, order, stage, message, state):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT batch FROM activity WHERE order_id=? ORDER BY id DESC LIMIT 1",
                             (order,)).fetchone()
        if row:
            self.update(row[0],order,stage,message,state)

    def resume(self, batch, order):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                """UPDATE activity SET state='skipped',message='任务中断，快照已由新批次接续'
                   WHERE batch!=? AND order_id=? AND state IN ('running','awaiting_payment','awaiting_confirmation','waiting')""",
                (batch, order),
            )

    def delete(self, batch, record_id):
        """只删除指定批次的一条展示记录及明细，不修改采购账本。"""
        if not isinstance(batch, str) or not batch or type(record_id) is not int or not 0 < record_id < 2**63:
            raise ValueError("采购记录标识无效")
        with closing(sqlite3.connect(self.path)) as db, db:
            removed = db.execute(
                """DELETE FROM activity WHERE batch=? AND id=?
                   AND state NOT IN ('waiting','running','awaiting_payment','awaiting_confirmation')""",
                (batch, record_id),
            ).rowcount
            if removed != 1:
                raise ValueError("该记录仍在执行或已不存在，请刷新后核对")
            db.execute("DELETE FROM events WHERE activity=?", (record_id,))
        return {"deleted": record_id}

    def records(self, offset=0):
        if type(offset) is not int or offset < 0 or offset > 1000000:
            raise ValueError("记录页码无效")
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            latest = db.execute("SELECT batch FROM activity ORDER BY id DESC LIMIT 1").fetchone()
            if not latest:
                return dict(current=[], records=[], more=False)

            def rows(query, args):
                result = []
                for r in db.execute(query, args):
                    item = dict(r)
                    item["items"] = json.loads(item["items"])
                    item["events"] = [
                        list(e)
                        for e in db.execute(
                            "SELECT at,message FROM events WHERE activity=? ORDER BY id", (r["id"],)
                        )
                    ]
                    result.append(item)
                return result

            current = rows("SELECT * FROM activity WHERE batch=? ORDER BY id", (latest[0],))
            history = rows(
                "SELECT * FROM activity WHERE batch!=? ORDER BY id DESC LIMIT 21 OFFSET ?",
                (latest[0], offset),
            )
            return dict(current=current, records=history[:20], more=len(history) > 20)

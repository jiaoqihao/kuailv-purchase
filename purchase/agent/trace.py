"""按内容散列去重保存本机截图，成交凭据和普通诊断分开保留。"""

from datetime import datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
from uuid import uuid4

from ..checkout import require
from ..history import stamp
from .model import image_bytes
from .schemas import encode


class Trace:
    def __init__(self, root, db, source):
        self.path = Path(root) / "evidence"
        self.db, self.source = db, source

    def file(self, digest):
        require(re.fullmatch(r"[a-f0-9]{64}", digest), "无效截图标识")
        return self.path / (digest + ".png")

    def observe(self, code, image, data, *, permanent=False):
        raw = image_bytes(image)
        digest = sha256(raw).hexdigest()
        path = self.file(digest)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            temp = path.with_suffix("." + uuid4().hex + ".tmp")
            temp.write_bytes(raw)
            temp.replace(path)
        obs = uuid4().hex
        with self.db:
            self.db.execute("INSERT INTO agent_observations VALUES(?,?,?,?,?,?,?)",
                            (obs, self.source, code, stamp(), digest, int(permanent), encode(data)))
        return obs, digest

    def describe(self, obs, data):
        with self.db:
            self.db.execute("UPDATE agent_observations SET data=? WHERE id=? AND source=?",
                            (encode(data), obs, self.source))

    def screenshot(self, obs):
        row = self.db.execute("SELECT image FROM agent_observations WHERE source=? AND id=?",
                              (self.source, obs)).fetchone()
        require(row and row[0], "截图不存在或已过期")
        target = self.file(row[0])
        require(target.is_file() and not target.is_symlink(), "截图已缺失")
        data = target.read_bytes()
        require(sha256(data).hexdigest() == row[0], "截图校验失败")
        return data

    def prune(self, days=30):
        cutoff = (datetime.fromisoformat(stamp()) - timedelta(days=days)).isoformat(" ")
        with self.db:
            old = self.db.execute("""UPDATE agent_observations SET image='',data='{}'
                WHERE permanent=0 AND at<? AND image!='' AND NOT EXISTS (
                  SELECT 1 FROM agent_writes w WHERE w.source=agent_observations.source
                  AND w.status IN ('intent','unknown')) RETURNING id""", (cutoff,)).fetchall()
        if not old or not self.path.is_dir():
            return
        kept = {r[0] for r in self.db.execute("SELECT DISTINCT image FROM agent_observations")}
        for p in self.path.glob("*.png"):
            if (re.fullmatch(r"[a-f0-9]{64}", p.stem) and p.stem not in kept and
                    not p.is_symlink() and datetime.fromtimestamp(p.stat().st_mtime).isoformat(" ") < cutoff):
                p.unlink(missing_ok=True)


def read_list(db, table, source):
    if table not in {"agent_candidates", "agent_decisions", "agent_reviews", "agent_usage",
                     "agent_memory", "agent_reconciliation", "agent_receipts", "agent_actions",
                     "agent_events", "agent_observations", "agent_items", "agent_mappings"}:
        raise ValueError("未知记录类型")
    cur = db.execute(f"SELECT * FROM {table} WHERE source=? ORDER BY rowid", (source,))
    keys = [d[0] for d in cur.description]
    records = []
    for row in cur:
        obj = dict(zip(keys, row))
        for key in ("data", "result"):
            if obj.get(key):
                obj[key] = json.loads(obj[key])
        records.append(obj)
    return records

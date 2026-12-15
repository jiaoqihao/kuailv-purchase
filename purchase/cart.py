"""用本地 SQLite 记录加购意图，供模拟或后续执行器核对。"""

from dataclasses import dataclass
import sqlite3


@dataclass(frozen=True)
class CartTask:
    batch: str
    store: str
    sku: str
    packs: int


@dataclass(frozen=True)
class Decision:
    status: str
    target: int | None
    reason: str


def reconcile(
    db: sqlite3.Connection, task: CartTask, *, active_store: str, current: int
) -> Decision:
    """在专用连接上提交意图后才返回 add。传入该门店该 SKU 的实测件数。

    同一批次、门店、SKU 只允许一次 add。即使返回后进程中断，也只核对，
    不再次授权写入。首次已存在同款时同样保留记录，以免清空后被当作新任务。
    """
    if active_store != task.store:
        raise ValueError("当前门店与目标门店不一致，请先核对门店")
    key = (task.batch, task.store, task.sku)
    if any(not isinstance(s, str) or not s or s.strip() != s for s in key):
        raise ValueError("批次、门店和 SKU 必须为非空字符串且首尾不能有空白")
    if type(task.packs) is not int or not 1 <= task.packs < 2**63:
        raise ValueError("计划件数必须为正整数且在 SQLite 整数范围内")
    if type(current) is not int or not 0 <= current < 2**63:
        raise ValueError("购物车件数必须为非负整数且在 SQLite 整数范围内")

    with db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS cart_intents (
                batch TEXT NOT NULL,
                store TEXT NOT NULL,
                sku TEXT NOT NULL,
                packs INTEGER NOT NULL,
                initial_count INTEGER NOT NULL,
                PRIMARY KEY (batch, store, sku)
            )
        """)
        # 先由唯一约束决定谁能执行，避免两个进程同时查询到“没有记录”。
        inserted = db.execute("""
            INSERT INTO cart_intents (batch, store, sku, packs, initial_count)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (batch, store, sku) DO NOTHING
        """, (*key, task.packs, current)).rowcount
        if inserted == 1 and current == 0:
            return Decision("add", task.packs, "已记录首次加购意图，执行后请回读购物车")

        packs, initial = db.execute("""
            SELECT packs, initial_count FROM cart_intents
            WHERE batch = ? AND store = ? AND sku = ?
        """, key).fetchone()

    if initial > 0:
        return Decision("review", None, f"首次检查已有同款 {initial} 件，需确认来源")
    if packs != task.packs:
        return Decision("review", None, f"同批次计划从 {packs} 件改为 {task.packs} 件，请人工核对")
    if current == packs:
        return Decision("done", packs, "回读数量与计划一致，无需重复加购")
    return Decision("review", None, f"已记录加购意图，计划 {packs} 件，回读 {current} 件，请人工核对")

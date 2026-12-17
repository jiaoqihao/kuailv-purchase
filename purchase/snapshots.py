"""人工付款的购物车快照。付款确认与商龙发货是两个独立状态。"""

from contextlib import closing
import json
import secrets
import sqlite3

from .checkout import require
from .history import stamp
from .ledger import request_hash
from .packing import clean
from .plan import fingerprint, number


def initialize(db):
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
        packs.append(dict(name=row.name, supplier=row.supplier, spec=row.spec, count=row.count,
                          quality=item.quality, requested=original["name"],
                          requestedQty=original["ordered"] + original["unit"],
                          suppliedQty=original["qty"] + original["unit"],
                          price=number(row.price), amount=number(row.price * row.count)))
    return json.dumps(dict(signature=signature(store, lines), packs=packs, doc=doc, reviewNote=review_note),
                      ensure_ascii=False)


def publish(db, source, store, order, payload):
    # 复核通过后一次提交，网页只有在快照和防重记录均持久化后才提示付款。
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
        require(added == 1, "该门店仍有购物车等待人工付款，已停止")
        db.execute("DELETE FROM cart_builds WHERE source=?", (source,))


def load_document(db, source, store, order, day, lines):
    row = db.execute(
        "SELECT payload FROM manual_carts WHERE source=? AND store=? AND order_id=?",
        (source, clean(store["app"]), order),
    ).fetchone()
    require(row, "未找到本单已核验的购物车快照，请人工核对")
    saved = json.loads(row[0])
    doc = saved["doc"]
    require(saved["signature"] == signature(store, lines) and doc["day"] == day
            and doc["order"] == order and doc["paid"] is False and doc["basis"] == "cart",
            "原单、日期或门店与快照不一致，已阻止回填")
    return doc


class ManualCarts:
    """工作台使用独立连接，扫描线程回填期间也可以查看和确认。"""

    def __init__(self, root):
        self.path = root / "local.sqlite3"
        with closing(sqlite3.connect(self.path)) as db:
            initialize(db)

    def pending(self):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("""SELECT m.order_id,m.store,m.ticket,m.payload,m.created,p.stage
                                 FROM manual_carts m LEFT JOIN purchase_runs p ON m.source=p.source
                                 WHERE m.confirmed IS NULL ORDER BY m.created""")
            result = []
            for order, store, ticket, payload, created, stage in rows:
                saved = json.loads(payload)
                result.append(dict(order=order, store=store, ticket=ticket, created=created,
                                   legacy=saved.get("legacy", False) or stage == "cart_shipped",
                                   packs=saved["packs"], total=saved["doc"]["total"],
                                   reviewNote=saved.get("reviewNote", "")))
            return result

    def confirm(self, order, ticket):
        if not isinstance(order, str) or not isinstance(ticket, str):
            raise ValueError("请核对待付款订单")
        with closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute(
                """UPDATE manual_carts SET confirmed=?
                   WHERE order_id=? AND ticket=? AND confirmed IS NULL RETURNING source,payload""",
                (stamp(), order, ticket),
            ).fetchone()
            if not row:
                raise ValueError("该订单已确认或页面已过期，请刷新核对")
            source, payload = row
            stage = db.execute("SELECT stage FROM purchase_runs WHERE source=?", (source,)).fetchone()
            if stage and stage[0] == "cart_shipped":
                saved = dict(json.loads(payload), legacy=True)
                db.execute("UPDATE manual_carts SET payload=? WHERE source=?",
                           (json.dumps(saved, ensure_ascii=False), source))
            return stage is not None and stage[0] == "cart_ready"

    def annotate(self, records):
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

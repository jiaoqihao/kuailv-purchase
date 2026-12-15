"""将导出明细按门店分开。门店别名和复核结果留在本机。"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import Counter
from decimal import Decimal
from pathlib import Path

from .orders import OrderLine, load_orders
from .download import load_batch
from .matching import Offer, compare, recommend


def local_stores() -> dict[tuple[str, str], str]:
    """只从本机加载已确认的门店，收货机构和仓库必须同时匹配。"""
    config = Path(__file__).resolve().parents[1] / "private" / "stores.json"
    if not config.is_file():
        return {}
    rows = json.loads(config.read_text(encoding="utf-8-sig"))
    return {(row["organization"], row["warehouse"]): row["app"] for row in rows}


def number(value: Decimal | None) -> str:
    if value is None:
        return ""
    integer, _, fraction = format(value, "f").partition(".")
    return (integer + "." + fraction.rstrip("0")).rstrip(".")


def fingerprint(data) -> str:
    return hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()


def site_key(line: OrderLine) -> str:
    return fingerprint([line.organization, line.warehouse])


def search_words(name: str) -> str:
    # 原文保留在订单，以下仅作搜索建议，不据此自动认定同一种商品。
    term = re.sub(r"^(?:[（(](?:补货|北京)[）)])+", "", name.strip())
    term = re.sub(r"(?:-?(?:客用|早餐用)|[（(]早餐用[）)])$", "", term)
    return term.strip() or name


def open_db(path: str | Path) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS sites (
          key TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL
        );
        CREATE TABLE IF NOT EXISTS imports (
          batch TEXT PRIMARY KEY, first_seen TEXT DEFAULT (datetime('now','localtime'))
        );
    """)
    return db


def bind(db, key: str, name: str):
    name = name.strip()
    if not name or len(name) > 100 or not re.fullmatch(r"[a-f0-9]{64}", key):
        raise ValueError("请填写快驴里的门店全名")
    try:
        with db:
            db.execute("""INSERT INTO sites(key, name) VALUES(?,?)
                ON CONFLICT(key) DO UPDATE SET name=excluded.name""", (key, name))
    except sqlite3.IntegrityError:
        raise ValueError("该快驴门店已绑定其他仓库，请先核对两个门店") from None


def prepare(db, path: Path) -> dict:
    lines = load_batch(path) if path.suffix.lower() == ".zip" else load_orders(path)
    # 保持简表的原指纹。宽表同时区分订单、品项编码、规格和日期。
    rows = [(site_key(x), x.name, x.unit, number(x.quantity)) for x in lines]
    batch = fingerprint(sorted(
        row + (x.order_id, x.item_code, x.spec, x.order_date) if x.order_id else row
        for row, x in zip(rows, lines)
    ))
    order_hashes = {fingerprint(x.order_id) for x in lines if x.order_id}
    counts = Counter((k, name.strip()) for k, name, _, _ in rows)
    bindings = dict(db.execute("SELECT key,name FROM sites"))
    confirmed = local_stores()
    stores = {}
    for x, (key, name, unit, qty) in zip(lines, rows):
        known_name = confirmed.get((x.organization, x.warehouse), "")
        if known_name and key not in bindings:
            bind(db, key, known_name)
            bindings[key] = known_name
        store = stores.setdefault(key, {
            "key": key, "org": x.organization, "warehouse": x.warehouse,
            "app": bindings.get(key, ""), "lines": [],
        })
        store["lines"].append({
            "row": x.row, "name": name, "unit": unit, "qty": qty,
            "order_id": x.order_id, "item_code": x.item_code,
            "spec": x.spec, "order_date": x.order_date,
            "query": search_words(name), "restock": "补货" in name,
            "duplicate": counts[key, name.strip()] > 1,
        })
    overlap = 0
    with db:
        repeat = not db.execute("INSERT OR IGNORE INTO imports(batch) VALUES(?)", (batch,)).rowcount
        first = db.execute("SELECT first_seen FROM imports WHERE batch=?", (batch,)).fetchone()[0]
        if order_hashes:
            # 仅记录先前导入过哪些单号，不能据此判断是否已采购。
            db.execute("CREATE TABLE IF NOT EXISTS imported_orders (order_hash TEXT PRIMARY KEY)")
            added = db.executemany(
                "INSERT OR IGNORE INTO imported_orders(order_hash) VALUES(?)",
                ((digest,) for digest in order_hashes),
            ).rowcount
            overlap = len(order_hashes) - added
    return {"file": path.name, "batch": batch, "repeat": repeat, "first": first,
            "stores": list(stores.values()), "total": len(lines), "overlap": overlap}


def price_preview(line: dict, offers: list[Offer]) -> dict:
    quotes = compare(Decimal(line["qty"]), line["unit"], offers)
    choice = recommend(quotes, "history5")
    valid = [q for q in quotes if not q.reason]
    prev = next((q for q in valid if q.offer.bought), None)
    reason = "暂无符合规格且能整包采购的商品"
    if valid:
        if prev is not None:
            reason = "优先买过的商品，溢价不超过 5%" if choice else "买过的商品比最低价贵超过 5%，请人工选择"
        else:
            reason = "仅有一款符合要求，请确认" if choice else "没有本店购买记录，请人工选择"
    if line["duplicate"]:
        choice = None
        reason = "同店同品项有多行记录，请核实后再合并数量"
    return {
        "reason": reason, "suggested": choice.offer.sku if choice else None,
        "offers": [dict(sku=q.offer.sku, title=q.offer.title, bought=q.offer.bought,
                        price=number(q.offer.price), packs=q.packs, total=number(q.total),
                        unit_price=f"{q.unit_price:.3f}" if q.unit_price is not None else "",
                        reason=q.reason) for q in quotes],
    }

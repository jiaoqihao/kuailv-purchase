"""将导出明细按门店分开。门店别名和复核结果留在本机。"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import os
import sys
from collections import Counter
from decimal import Decimal
from pathlib import Path

from .orders import OrderLine, load_orders
from .download import load_batch
from .matching import Offer, compare, recommend


def private_dir():
    if getattr(sys, "frozen", False):
        return Path(os.environ["LOCALAPPDATA"]) / "KuailvHelper" / "private"
    return Path(__file__).resolve().parents[1] / "private"


def local_stores() -> dict[tuple[str, str], str]:
    """只从本机加载已确认的门店，收货机构和仓库必须同时匹配。"""
    config = private_dir() / "stores.json"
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
    fields = [line.organization, line.warehouse]
    if line.ordering_org and line.ordering_org != line.organization:
        fields.append(line.ordering_org)
    return fingerprint(fields)


def configured_store(mapping, org, warehouse):
    """空店名为例外仓库，禁止再走通配和模糊匹配。None 表示没有配置。"""
    for (owner, excluded), app in mapping.items():
        if owner == org and not app and excluded and excluded in "".join(warehouse.split()):
            return ""
    return mapping.get((org, warehouse), mapping.get((org, "*")))


CATEGORIES = {"员工餐":"普通", "客用餐":"优质", "尖货":"尖货"}


_MEAL = r"员工餐|客用餐|尖货"
_PREFIX = re.compile(rf"^\s*(?:[（(【\[]\s*({_MEAL})\s*[）)】\]]|({_MEAL}))[\s:：\-‐‑‒–—－_]*")
_NOTE = re.compile(r"[（(【\[]\s*(?:仅供测试|测试(?:用|专用|单)?|补货)\s*[）)】\]]")


def _parse_name(name):
    # 原始名称仅在生成搜索词时去掉业务标记，不更改回填核对字段。
    term=re.sub(r"^[（(]北京[）)]","",_NOTE.sub("",name).strip())
    found=set()
    while prefix:=_PREFIX.match(term):
        found.add(prefix[1] or prefix[2])
        term=term[prefix.end():]
    term = re.sub(r"^[（(]北京[）)]", "", term)
    end=re.search(rf"(?:[-－ ]|[（(【\[])({_MEAL}|客用)[）)】\]]?$",term)
    if end:
        found.add("客用餐" if end[1]=="客用" else end[1])
        term=term[:end.start()]
    term=re.sub(r"(?:-?(?:客用|早餐用)|[（(]早餐用[）)])$", "", term).strip()
    return term,found


def category_for(name, configured=""):
    term,found=_parse_name(name)
    if name.strip().endswith("客用"):
        found.add("客用餐")
    if configured:
        found.add(configured)
    return next(iter(found)) if term and len(found)==1 and found<=CATEGORIES.keys() else ""


def search_words(name: str, unit: str = "") -> str:
    if unit in {"包", "袋", "盒", "箱", "桶", "瓶", "罐", "件", "份"}:
        name = re.sub(rf"[（(]\s*{unit}\s*[）)]\s*$", "", name)
    term,_=_parse_name(name)
    if re.fullmatch(r"兰州包菜\s*[（(]\s*牛心菜\s*[）)]",term):
        return "牛心菜"
    return term or name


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


def prepare(db, path: Path, *, use_local=True) -> dict:
    lines = load_batch(path) if path.suffix.lower() == ".zip" else load_orders(path)
    # 保持简表的原指纹。宽表同时区分订单、品项编码、规格和日期。
    rows = [(site_key(x), x.name, x.unit, number(x.quantity)) for x in lines]
    batch = fingerprint(sorted(
        row + (x.order_id, x.item_code, x.spec, x.order_date) if x.order_id else row
        for row, x in zip(rows, lines)
    ))
    order_hashes = {fingerprint(x.order_id) for x in lines if x.order_id}
    counts = Counter((k, x.order_id, name.strip()) for x, (k, name, _, _) in zip(lines, rows))
    bindings = dict(db.execute("SELECT key,name FROM sites"))
    confirmed = local_stores() if use_local else {}
    config = private_dir() / "categories.json"
    categories = json.loads(config.read_text("utf-8-sig")) if use_local and config.is_file() else {}
    stores = {}
    for x, (key, name, unit, qty) in zip(lines, rows):
        rule = categories.get(f"{x.order_id}/{x.item_code}", "")
        category = rule.get("category", "") if isinstance(rule, dict) else rule
        org = x.ordering_org or x.organization
        known_name = configured_store(confirmed, org, x.warehouse)
        if known_name is None and org != x.organization:
            org = x.organization
            known_name = configured_store(confirmed, org, x.warehouse)
        store = stores.setdefault(key, {
            "key": key, "org": org, "warehouse": x.warehouse,
            "app": known_name if known_name is not None else bindings.get(key, ""), "lines": [],
            "configured": known_name is not None, "excluded": known_name == "",
        })
        store["lines"].append({
            "row": x.row, "name": name, "unit": unit, "qty": qty,
            "order_id": x.order_id, "item_code": x.item_code,
            "spec": x.spec, "order_date": x.order_date,
            "category": category_for(name, category),
            "allow_ungraded": isinstance(rule, dict) and rule.get("allow_ungraded") is True,
            "query": search_words(name, unit), "restock": "补货" in name,
            "duplicate": counts[key, x.order_id, name.strip()] > 1,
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

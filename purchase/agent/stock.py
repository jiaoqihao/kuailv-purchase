"""逐规格可购上限与多款补足。仅根据可复核控件和购物车增量计算余额。"""

from decimal import Decimal
from fractions import Fraction
from collections import defaultdict
import json

from ..checkout import require
from ..plan import number
from .checkpoint import event, item_state, save_item, task
from .identity import sku, norm
from .packaging import decimal
from .schemas import Phase

from ..availability import stock_limit


def recorded_limit(db, source, card):
    # 对旧版已确认增量也能从当时的真实观察中还原库存上限。
    row=db.execute("SELECT data FROM agent_observations WHERE id=? AND source=?",
                   (card["observation_id"],source)).fetchone()
    if not row or "spec_index" not in card:
        return None
    evidence=json.loads(row[0])
    nodes={r[0]:(r[1],r[2]) for r in evidence.get("nodes",[])}
    spec=card["spec_index"]
    if spec not in nodes or norm(nodes[spec][0])!=norm(card["package"]):
        return None
    return stock_limit(nodes,spec,evidence["width"])


def closed(order,code):
    return item_state(order.db,order.source,code).get("portions",[])


def retire_unavailable(order, view):
    """释放平台已标记失效且属于本单的增量，保留其他所有核实份数。"""
    db, source = order.db, order.source
    if not view.unavailable or db.execute("SELECT 1 FROM agent_writes WHERE source=? AND status IN ('intent','unknown')",
                                          (source,)).fetchone():
        return ()
    missing = order.current.quantities.keys() - view.quantities.keys()
    if not missing:
        return ()
    owners = defaultdict(list)
    baseline = {row.sku for row in order.baseline}
    for code, key in order.keys.items():
        state = order.ledger.get(key)
        if state and not state.pending:
            for product in (missing & state.confirmed.keys()) - baseline:
                if state.confirmed[product] == order.current.quantities[product]:
                    owners[product].append(code)

    def matches(card, invalid):
        return (norm(card["title"]) == norm(invalid.name) and norm(card["package"]) == norm(invalid.spec)
                and (not invalid.supplier or not card["supplier"] or
                     norm(card["supplier"]) == norm(invalid.supplier)))

    lost = defaultdict(set)
    for invalid in view.unavailable:
        if invalid in order.current.unavailable:
            continue
        hits = [(code, product) for product, codes in owners.items() for code in codes
                if product in order.all_cards[code] and matches(order.all_cards[code][product], invalid)]
        if len(hits) == 1 and not any(
                norm(row.name) == norm(invalid.name) and norm(row.spec) == norm(invalid.spec) and
                (not invalid.supplier or not row.supplier or norm(row.supplier) == norm(invalid.supplier))
                for row in order.baseline):
            code, product = hits[0]
            lost[code].add(product)
    retired = set().union(*lost.values())
    if not retired or {k: v for k, v in order.current.quantities.items() if k not in retired} != view.quantities:
        return ()

    with db:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        t = task(db, source)
        require(not t["takeover"] and not t["declared"] and not db.execute(
            "SELECT 1 FROM purchase_runs WHERE source=?", (source,)).fetchone(), "本单已交给人工处理")
        for code, products in lost.items():
            key = order.keys[code]
            state = order.ledger.get(key)
            item = item_state(db, source, code)
            require(state and not state.pending and not (item.get("designated") or item.get("replacement")),
                    "自动补购前无法核实本单的选品记录")
            retained = {k: n for k, n in state.confirmed.items() if k not in products}
            selected = item.get("selected") or {}
            portions = []
            for product, count in retained.items():
                card = order.all_cards[code][product]
                choice = next((p for p in item.get("portions", ()) if p["sku"] == product), selected)
                require(choice.get("candidate_id") == card["candidate_id"], "缺少保留商品的已核实报价")
                portions.append(dict(choice, sku=product, count=count,
                                     actual=number(decimal(Fraction(choice["size"]) * count)),
                                     total=number(Decimal(choice["pack_price"]) * count)))
            for product in products:
                before = db.execute("""SELECT COALESCE(SUM(after_qty-before_qty),0) FROM agent_writes
                    WHERE source=? AND code=? AND sku=? AND status='confirmed'""", (source, code, product)).fetchone()[0]
                require(before == state.confirmed[product], "失效商品的本单加购证据不完整")
                db.execute("""UPDATE agent_writes SET status='unavailable'
                    WHERE source=? AND code=? AND sku=? AND status='confirmed'""", (source, code, product))
                db.execute("DELETE FROM cart_evidence WHERE source=? AND sku=?", (key, product))
            if retained:
                changed = db.execute("""UPDATE cart_progress SET target=?, confirmed=?, revision=revision+1
                    WHERE source=? AND revision=? AND pending=''""",
                    (json.dumps(retained), json.dumps(retained), key, state.revision)).rowcount
            else:
                changed = db.execute("DELETE FROM cart_progress WHERE source=? AND revision=? AND pending=''",
                                     (key, state.revision)).rowcount
            require(changed == 1, "购物车进度已变化")
            removed = set(item.get("unavailable", ())) | products
            save_item(db, source, code, Phase.SEARCH, commit=False, confirmed=retained, selected=None, done=False,
                      portions=portions, unavailable=sorted(removed), message="快驴已标记缺货，按原单重新选购")
            event(db, source, "交接前发现缺货", dict(retired=sorted(products), retained=retained), code)
        order.snapshot(view)
    order.cards.clear()
    order.all_cards.clear()
    order._restore()
    order.current = view
    return tuple(lost)


def verify_partial(order, code, *, issue=None, seen=None):
    """核实已成功的数量后才释放当前选品锁，后续采购额度仅为剩余需求。"""
    card=order.cards.get(code)
    if not card:
        return False
    db, source = order.db,order.source
    original=order.lines[code]
    state=item_state(db,source,code)
    choice=state.get("selected")
    key=sku(card)
    portions=state.get("portions",[])
    if not choice or any(v["sku"]==key for v in portions):
        return False
    progress=order.ledger.get(order.keys[code])
    if not progress or progress.pending:
        return False
    count=progress.confirmed.get(key,0)
    limit = card.get("stock_evidence") or recorded_limit(db,source,card)
    if not issue and (not limit or limit["limit"]!=count):
        return False
    if count==0 or count >= choice.get("target_count",choice["count"]):
        return False
    require(choice["candidate_id"]==card["candidate_id"] and not task(db,source)["takeover"],
            "已接管或部分加购计划改变")
    require(order.current.quantities.get(key)==count and all(
            order.current.quantities.get(p["sku"])==p["count"] for p in portions),
            "部分采购数量与实车不符")
    require(not any(r.sku==key for r in order.baseline) and db.execute(
        "SELECT COALESCE(SUM(after_qty-before_qty),0) FROM agent_writes WHERE source=? AND code=? AND sku=? AND status='confirmed'",
        (source,code,key)).fetchone()[0]==count, "该商品不是本行可核实增量")
    actual=decimal(Fraction(choice["size"])*count)
    left=Decimal(original["qty"])-sum((Decimal(v["actual"]) for v in portions),Decimal())-actual
    if left <= 0:
        return False
    from .packaging import parse_package
    delta=actual-Decimal(choice["ordered"])
    partial=dict(choice,sku=key, count=count,actual=number(actual),total=number(Decimal(choice["pack_price"])*count),
                 delta=number(delta),delta_percent=number((delta*100/Decimal(choice["ordered"])).quantize(Decimal(".01"))),
                 package_info=parse_package(card["package"]).info(count),
                 shortage=issue or limit["text"],observation_id=seen or card.get("cart_observation_id") or card["observation_id"])
    parts=portions+[partial]
    reason=f"{card['title']} · {partial['shortage']}，已核实 {count} 份，继续补购 {number(left)}{original['unit']}"
    save_item(db,source,code,Phase.SEARCH,portions=parts, selected=None, done=False, remaining=number(left),
              message=reason)
    with db:
        event(db,source,"库存不足分批补购",dict(portion=partial,left=number(left),reason=reason),code)
    return True


def combined(order,code):
    state=item_state(order.db,order.source,code)
    choice=state.get("selected") or {}
    parts=state.get("portions") or []
    if not parts:
        return choice
    line=order.lines[code]
    pieces=parts+([choice] if choice else [])
    actual=sum((Decimal(v["actual"]) for v in pieces),Decimal())
    money=sum((Decimal(v["total"]) for v in pieces),Decimal())
    demand=Decimal(line["qty"])
    delta=actual-demand
    return dict(choice,title=" + ".join(v["title"] for v in pieces),package="分批补购",
                count=sum(v["count"] for v in pieces),ordered=line["qty"],difference="包装替代",
                actual=number(actual),total=number(money),delta=number(delta),unit=line["unit"],
                delta_percent=number((delta*100/demand).quantize(Decimal("0.01"))),
                unit_price=number((money/actual).quantize(Decimal("0.000001"))),portions=pieces,
                reason="。".join(v.get("shortage") if isinstance(v.get("shortage"),str) else v["reason"] for v in pieces),
                warning="多款合计，请核对各款包装和数量",difference_to_lowest=None)


def actual_for(order,code,view):
    progress=order.ledger.get(order.keys[code])
    if not progress:
        return [],False
    evidence=order.all_cards.get(code,{})
    items=[r for r in view.rows if r.sku in progress.confirmed]
    selection=combined(order,code)
    lots=selection.get("portions",[selection])
    verified={v.get("candidate_id"):v for v in lots}
    ok=bool(progress.done and not order.needs_more(code) and set(progress.confirmed)=={r.sku for r in items}
            and len(items)==len(lots)==len(verified)
            and all(r.count==progress.confirmed[r.sku] and r.sku in evidence and r.price and r.price>0 and
                    (part:=verified.get(evidence[r.sku]["candidate_id"])) and part["count"]==r.count and
                    r.price==Decimal(evidence[r.sku]["sale_price"])==Decimal(part["pack_price"]) for r in items))
    return items,ok


def remaining(order,code):
    row=order.lines[code]
    parts=closed(order,code)
    if not parts:
        return row
    progress=order.ledger.get(order.keys[code])
    require(progress and not progress.pending and all(progress.confirmed.get(p["sku"])==p["count"] and
            p["sku"] in order.all_cards[code] for p in parts),"部分加购证明缺失，请人工核对")
    left=Decimal(row["qty"])-sum(Decimal(p["actual"]) for p in parts)
    require(left>0,"已满足需求，禁止继续补购")
    return dict(row,qty=number(left))

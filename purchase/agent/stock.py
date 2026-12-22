"""逐规格可购上限与多款补足。仅根据可复核控件和购物车增量计算余额。"""

from decimal import Decimal
from fractions import Fraction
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

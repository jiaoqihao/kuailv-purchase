"""程序三方对账。原单给出编码和单位，推荐仅用作关联线索，数量与金额只能来自成交记录。"""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction
import json
import re

from ..checkout import require
from ..device import Review
from ..history import stamp
from ..plan import fingerprint, number
from .checkpoint import task, event, transition
from .identity import norm, same_title
from .packaging import parse_package, supplied, nstr, decimal, WEIGHTS
from .receipts import amount, receipt_hash
from .recordbook import (authorize, choose_receipts, load_receipts, protect_original, rotate, saved_cart,
                         selectable, verify_screens)
from .schemas import Phase, encode


def unit_price(money, qty):
    require(qty > 0 and money > 0, "数量或商品金额不是正数")
    price = (money / qty).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    require((qty*price).quantize(Decimal("0.01"),rounding=ROUND_HALF_UP) == money,
            "商龙六位单价不能还原到分，请人工核对")
    return number(price)


def quantity(value):
    require(type(value) in (int,str) and re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,6})?",str(value))
            and Decimal(value)>0,"分配份数必须为正数，最多六位小数")
    return Fraction(value)


def mapped_size(item,line,equivalent):
    pack = parse_package(item["spec"])
    try:
        return supplied(pack,line,1)
    except Review:
        if line["unit"] in {"包","袋"}:
            alternate = "袋" if line["unit"]=="包" else "包"
            if alternate in pack.amounts:
                require(equivalent, f"请核实每{alternate}是否确为原单一{line['unit']}并确认包装对应")
                return pack.convert(alternate), f"人工确认每{alternate}对应一{line['unit']}"
            if not pack.outer and pack.pieces==1 and pack.amounts.keys() & WEIGHTS.keys():
                require(equivalent, f"成交记录只列重量，请核实每销售份确为原单一{line['unit']}")
                return Fraction(1), f"人工确认每销售份对应原单一{line['unit']}"
        raise


def _code(pack,lines):
    if pack.get("code"):
        return pack["code"]
    keys = [code for code,row in lines.items() if row["name"]==pack.get("requested")]
    return keys[0] if len(keys)==1 else ""


def _suggest(item, packs, lines):
    matches = [p for p in packs if same_title(p["name"],item["name"])]
    if len(matches)>1:
        exact = [p for p in matches if norm(p["spec"])==norm(item["spec"]) and
                 (not p.get("supplier") or not item.get("supplier")
                  or norm(p["supplier"])==norm(item["supplier"]))]
        matches = exact or matches
    codes = {_code(p,lines) for p in matches}
    if len(codes)==1 and next(iter(codes)) in lines:
        return next(iter(codes))
    possible = [code for code,line in lines.items() if norm(line["name"]).split("-")[-1] == norm(item["name"])]
    return possible[0] if len(possible)==1 else ""


def _changes(item, linked, qty, paid):
    if not linked:
        return ["新增商品"]
    compatible = [p for p in linked if same_title(p["name"],item["name"])]
    if not compatible:
        return ["更换商品或品牌"]
    changes = []
    if not any(norm(p["spec"])==norm(item["spec"]) for p in compatible):
        changes.append("规格变化")
    if item["supplier"] and not any(norm(p.get("supplier"))==norm(item["supplier"]) for p in compatible):
        changes.append("商户变化")
    if not item["supplier"]:
        changes.append("详情未列供应商")
    if len(compatible)==1:
        old = compatible[0]
        if qty != old["count"]:
            changes.append("增加数量" if qty > old["count"] else "减少数量")
        if old.get("price") and paid is not None and decimal(qty)*amount(old["price"]) != paid:
            changes.append("成交单价变化")
    return changes


def reconcile(t, saved, receipts, edits=None):
    """所有分配按成交行守恒。来源不清或缺购形成阻断原因，允许保存待复查版本。"""
    require(receipts and len({r["reference"] for r in receipts})==len(receipts),"缺少有效的购买记录")
    rows = t["original"]["lines"]
    lines = {r["item_code"]:r for r in rows}
    require(len(lines)==len(rows) and all(lines),"商龙品项编码缺失或重复")
    packs = saved.get("packs",[])
    manual = saved.get("doc",{}).get("basis") == "demand"
    edits = {} if edits is None else edits
    require(isinstance(edits, dict),"成交分配格式错误")
    assigned = defaultdict(list)
    total = freight = fees = excluded = goods = Decimal()
    problems, purchase = [], []
    changes = {}
    for receipt in receipts:
        ref = receipt["reference"]
        require(receipt["state"]=="paid" and not receipt["issues"],"只能使用已付且金额状态明确的订单")
        full, sub = amount(receipt["total"],zero=False),amount(receipt["goods"],zero=False)
        ship = amount(receipt["freight"])
        other = sum((amount(v) for v in receipt["fees"].values()),Decimal())
        require(full == sub+ship+other,"实际商品金额、运费与费用不平")
        total += full
        freight += ship
        goods += sub
        fees += other
        net_sum = Decimal()
        needs_split = receipt["needs_allocation"]
        if needs_split:
            require(amount(receipt["order_discount"])>0, "订单级优惠证据缺失")
        for index,item in enumerate(receipt["items"],1):
            key = f"{ref}/{index}"
            require(item["position"]==index and type(item["count"]) is int and item["count"]>0,
                    "成交行号或数量异常")
            supplied_edit = edits.get(key,{})
            require(isinstance(supplied_edit,dict) and set(supplied_edit) <= {"net","allocations","exclude"},
                    "只能更改商品归属和有证据的优惠分配")
            original = amount(item["net"]) if item["net"] is not None else None
            raw = supplied_edit.get("net",item["net"])
            net = amount(raw) if raw not in {None,""} else None
            if needs_split:
                if "net" not in supplied_edit or net is None:
                    problems.append(f"{ref} · 请逐行确认优惠后的商品净实付")
                if net is not None:
                    ceiling = original if original is not None else amount(item["listed"])*item["count"]
                    require(net<=ceiling,"优惠后金额不得高于分摊前商品金额")
            else:
                require(original is not None and net==original,"该商品已显示净实付，禁止改价或重复扣优惠")
            if net is not None:
                net_sum += net
            suggested = _suggest(item,packs,lines)
            split = supplied_edit.get("allocations")
            ignore = supplied_edit.get("exclude",False)
            require(type(ignore) is bool,"排除字段无效")
            if split is None:
                split = ([{"code":suggested,"count":str(item["count"]),"amount":number(net)}]
                         if suggested and not ignore else [])
            require(isinstance(split,list) and len(split)<=len(lines),"成交行分配无效")
            require(not (split and ignore),"不能同时归属和排除同一商品")
            change = {"exclude":ignore,"allocations":[]}
            if needs_split and "net" in supplied_edit:
                change["net"]=number(net)
            changes[key] = change
            alerts, allocated, parts, used = [],Decimal(),Fraction(),set()
            if ignore:
                excluded += net or Decimal()
                alerts.append("确认排除")
            elif not split:
                problems.append(item["name"]+" · 请选择原单品项或明确排除")
                alerts.append("待确认原单归属" if manual else "待确认新增商品")
            for part in split:
                require(isinstance(part,dict) and set(part)<={"code","count","amount","equivalent"}
                        and {"code","count","amount"}<=set(part),"分配明细缺少编码、份数或金额")
                code=part["code"]
                require(isinstance(code,str) and code in lines and code not in used,"分配编码重复或不属于原订单")
                used.add(code)
                line=lines[code]
                count=quantity(part["count"])
                value=amount(part["amount"]) if part["amount"]!="" else None
                require(value is not None or net is None,"请填写分配金额")
                equivalent=part.get("equivalent",False)
                require(type(equivalent) is bool,"包装核对状态无效")
                change["allocations"].append(dict(code=code,count=nstr(count),amount=number(value),equivalent=equivalent))
                parts+=count
                allocated+=value or Decimal()
                linked=[p for p in packs if _code(p,lines)==code]
                if not manual:
                    alerts.extend(_changes(item,linked,count,value))
                if (not linked and not manual) or suggested!=code:
                    alerts.append("需确认替代关系")
                try:
                    size,note=mapped_size(item,line,equivalent)
                    if note:
                        alerts.append(note)
                    qty=decimal(size*count)
                    require(qty.as_tuple().exponent >= -6,"实际数量超过六位小数")
                    if value is not None:
                        assigned[code].append(dict(item=key, reference=ref, name=item["name"], spec=item["spec"],
                            supplier=item["supplier"], count=nstr(count), size=nstr(size), qty=number(qty),
                            amount=number(value), note=note))
                except Review as exc:
                    problems.append(f"{item['name']} · {exc}")
            if split:
                require(parts == item["count"] and (net is None or allocated == net),
                        item["name"]+" · 分配的份数或金额与成交明细不一致")
                if len(split)>1:
                    alerts.append("一项实购分配多个原品项")
            purchase.append(dict(key=key,ref=ref,item=item,net=number(net),needsAllocation=needs_split,
                                 changes=list(dict.fromkeys(alerts)),mapped=change,suggested=suggested))
        if net_sum!=sub:
            problems.append(ref+" · 逐行净实付合计 "+number(net_sum)+" 元，快驴商品实付 "+number(sub)+" 元")
    require(not set(edits)-set(changes),"分配中含其他订单的成交行")
    invoice=[]
    for code,line in lines.items():
        rows=assigned[code]
        qty=sum((Decimal(p["qty"]) for p in rows),Decimal())
        paid=sum((amount(p["amount"]) for p in rows),Decimal())
        price=""
        if not rows:
            # 没有成交归属的原单行：不能套用原订货量或历史价。只允许经人工确认后按“未采购 0”回填。
            # 本行不写 problems，其余有成交证据的品项仍正常核算；确认本版对账即确认该行为未采购。
            price=""
        else:
            try:
                price=unit_price(paid,qty)
            except Review as exc:
                problems.append(line["name"]+" · "+str(exc))
        invoice.append(dict(code=code,name=line["name"],unit=line["unit"],ordered=line["qty"],qty=number(qty),
                            price=price,amount=number(paid),allocations=rows))
    mapped=sum(amount(r["amount"]) for r in invoice)
    if mapped+excluded!=goods:
        problems.append("归属原单及排除商品的总金额与订单商品净实付不一致")
    return dict(original=lines, recommendations=packs, actual=purchase, lines=invoice, edits=changes,
                receipt_hashes={r["reference"]:receipt_hash(r) for r in receipts},
                signature=t["signature"], goods=number(goods), freight=number(freight), fees=number(fees),
                paid=number(total), excluded=number(excluded), total=number(mapped),
                problems=list(dict.fromkeys(problems)))


def _save_version(db, source, data):
    version = db.execute("SELECT COALESCE(MAX(version),0)+1 FROM agent_reconciliation WHERE source=?",
                         (source,)).fetchone()[0]
    digest = fingerprint([source,version,encode(data)])
    db.execute("INSERT INTO agent_reconciliation VALUES(?,?,?,?,?,NULL)",
               (source,version,stamp(),encode(data),digest))
    db.executemany("INSERT INTO agent_mappings VALUES(?,?,?,?)",
                   [(source,version,key,encode(value)) for key,value in data["edits"].items()])
    event(db,source,"对账版本",dict(version=version,digest=digest,problems=data["problems"],total=data["total"]))
    transition(db,source,Phase.DIFFERENCES,"请处理对账问题" if data["problems"] else "请核对实购差异和商龙回填预览")
    return version


def latest(db,source):
    row = db.execute("""SELECT version,data,digest,confirmed FROM agent_reconciliation
                      WHERE source=? ORDER BY version DESC LIMIT 1""",(source,)).fetchone()
    if not row:
        return None
    version, raw, digest, confirmed = row
    require(fingerprint([source,version,raw])==digest,"对账版本校验失败")
    return dict(version=version,data=json.loads(raw),digest=digest,confirmed=confirmed)


def _claimed(db, t, saved, trace=None):
    protect_original(db,t,saved)
    receipts=[r for r,_ in load_receipts(db,t["source"],selected_only=True)]
    require(receipts,"未选择快驴成交凭据")
    for r in receipts:
        require(selectable(db,t,saved,r)["eligible"],"原成交记录已失效或被其他单据使用")
        verify_screens(db,t["source"],r,trace)
    return receipts


def check_version(db,t,saved,version,digest,*,confirmed=False,trace=None):
    source=t["source"]
    current=latest(db,source)
    require(current and type(version) is int and version==current["version"] and digest==current["digest"],
            "对账版本已变化，请重新核对")
    require(not confirmed or current["confirmed"],"成交差异尚未人工确认")
    parts=db.execute("SELECT item,data FROM agent_mappings WHERE source=? AND version=?",(source,version))
    edits={i:json.loads(s) for i,s in parts}
    require(edits==current["data"]["edits"], "商品映射校验失败")
    data=reconcile(t,saved,_claimed(db,t,saved,trace),edits)
    require(encode(data)==encode(current["data"]) and not data["problems"],"对账存在差异或未解决的问题，禁止发货")
    return data


def edit(db,order,ticket,*,refs=None,edits=None,version=None):
    source,_,saved,stage,_,_,t=authorize(db,order,ticket,{Phase.SELECT,Phase.DIFFERENCES,Phase.VERIFIED})
    require(stage=="cart_ready","发货已开始，禁止更换成交记录")
    with db:
        rotate(db,source,ticket)
        require(t["version"]==task(db,source)["version"], "订单状态已变化")
        if refs is not None:
            require(edits is None,"先选择成交订单，再确认商品分配")
            choices=choose_receipts(db,source,refs)
        else:
            current=latest(db,source)
            require(t["phase"] in {Phase.DIFFERENCES,Phase.VERIFIED} and current and
                    type(version) is int and version==current["version"] and isinstance(edits,dict)
                    and set(edits)==set(current["data"]["edits"]),"提交的商品行与对账版本不符")
            choices=_claimed(db,t,saved)
            transition(db,source,Phase.MATCH)
        return _save_version(db,source,reconcile(t,saved,choices,edits))


def approve(db, order, ticket, version, digest):
    source,_,saved,stage,_,_,t=authorize(db,order,ticket,{Phase.DIFFERENCES})
    require(stage=="cart_ready","禁止重复处理")
    with db:
        rotate(db,source,ticket)
        data=check_version(db,t,saved,version,digest)
        require(db.execute("""UPDATE agent_reconciliation SET confirmed=? WHERE source=? AND version=?
                         AND digest=? AND confirmed IS NULL""",(stamp(),source,version,digest)).rowcount==1,
                "已经确认该版本")
        event(db,source,"人工确认对账",dict(version=version,digest=digest,amount=data["total"],
              refs=list(data["receipt_hashes"]),changes=data["edits"]))
        transition(db,source,Phase.VERIFIED,"成交对账已确认，等待单独确认商龙回填与发货")


def shipping_document(db, source, *, trace=None):
    t, saved = task(db,source), saved_cart(db,source)
    require(t and t["phase"] in {Phase.VERIFIED,Phase.WRITING,Phase.UNKNOWN} and t["declared"],
            "商龙回填必须先确认成交对账")
    current=latest(db,source)
    require(current,"缺少已确认的对账凭据")
    data=check_version(db,t,saved,current["version"],current["digest"],confirmed=True,trace=trace)
    refs=list(data["receipt_hashes"])
    # 未采购行没有成交单价，回填时必须作为 0 单价、0 数量、0 金额发送（不是原订货量）。
    lines=[dict(line,price=(line["price"] or "0")) for line in data["lines"]]
    return dict(day=saved["doc"]["day"],order=t["order_id"],basis="receipt",paid=True,
                receipt=",".join(refs),references=refs,signature=t["signature"],version=current["version"],
                digest=current["digest"],lines=lines,total=data["total"],goods=data["goods"],
                paidTotal=data["paid"],freight=data["freight"],fees=data["fees"],excluded=data["excluded"])

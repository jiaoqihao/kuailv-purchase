"""付款前的独立复核。此模块只产生采购建议和待付款清单。"""

from decimal import Decimal
import json
import secrets

from ..checkout import require
from ..device import Review
from ..history import stamp
from ..plan import number
from ..snapshots import signature, publish
from .cart import rows_data
from .catalog import Catalog
from .details import linked_details
from .checkpoint import event, item_state, task, transition
from .stock import actual_for, combined
from .pricing import DIFFERENCES, calculate
from .schemas import Phase, encode

AUTO = {"完全符合", "同品异名"}
BLOCK = {"明确选错", "数量或金额冲突", "信息不足"}
STATUS = DIFFERENCES | BLOCK


def validate_reviews(reply, codes):
    items = reply.get("items")
    require(isinstance(items, list) and len(items) == len(codes), "复核必须覆盖每个品项")
    by_code = {}
    for row in items:
        require(isinstance(row, dict) and row.get("code") in codes and row["code"] not in by_code
                and row.get("status") in STATUS and all(isinstance(row.get(k), str) and
                0 < len(row[k].strip()) <= 800 for k in ("reason", "evidence", "advice")), "复核行缺失或冲突")
        by_code[row["code"]] = {k: row[k] for k in ("code", "status", "reason", "evidence", "advice")}
    return by_code


def candidates(db, source, line, *, preview_trace=None):
    catalog = Catalog(db, source, line)
    quotes, ignored = calculate(line, catalog.cards.values())
    data = {"quotes": quotes, "excluded": ignored, "cards": catalog.short()}
    if preview_trace is not None:
        from .photos import previews
        data["pictures"] = previews(preview_trace, catalog.cards.values())
    return data


def _review(agent, entries, actual, differences):
    from .photos import comparison
    model = agent.model
    model.begin("@review")
    context = dict(items=entries, actual=actual, differences=differences,
                   permission="同用途替代须展示，品牌、品种、包装或等级变化须人工接受")
    codes = {item["original"]["item_code"] for item in entries}
    index, pictures = comparison(agent.trace,[c for e in entries for c in e.get("products",[])])
    context["product_images"]=index
    checked = {}
    details = []
    for entry in entries:
        for product in entry.get("products",[]):
            detail=product.get("detail")
            if not detail:
                continue
            screen=detail["screen"]
            if screen not in checked:
                if len(pictures)>=8:
                    continue
                try:
                    pictures.append(agent.trace.screenshot(screen))
                except (Review,OSError):
                    continue
                checked[screen]=len(pictures)
            details.append(dict(image=checked[screen],code=entry["original"]["item_code"],
                title=product["title"],candidate_id=product["candidate_id"],labels=detail["labels"]))
    context["detail_images"]=details
    try:
        result = model.ask("reviewer", context, images=pictures, thinking=True, max_tokens=5500,
                           validate=lambda v: validate_reviews(v, codes))
        for attempt in range(model.config.supplements):
            unclear = {k for k in codes if result[k]["status"] == "信息不足"}
            if not unclear:
                break
            evidence, images = [], []
            for item in entries:
                if item["original"]["item_code"] not in unclear:
                    continue
                key = item["card"].get("observation_id")
                if key and len(images) < 5:
                    try:
                        images.append(agent.trace.screenshot(key))
                    except (Review, OSError):
                        continue
                    evidence.append(item)
            if not images:
                break
            subset = {item["original"]["item_code"] for item in evidence}
            more = dict(context, items=evidence, product_images=[], detail_images=[], supplement=attempt + 1,
                        questions=[result[k] for k in sorted(subset)])
            result.update(model.ask("reviewer", more, images=images, thinking=True, max_tokens=3900,
                                    validate=lambda v: validate_reviews(v, subset)))
        return result
    except (Review, ValueError, RuntimeError) as exc:
        return {k: dict(code=k, status="信息不足", reason=str(exc), evidence="未取得独立复核结论",
                        advice="核实商品信息后人工处理") for k in codes}


def _review_batches(entries):
    """保持行完整，限制同次复核的原单行、图片数和候选文本量。"""
    batch = []
    for entry in entries:
        proposal = batch + [entry]
        if batch and (len(proposal) > 3 or
                      sum(max(1, sum(1 + bool(p.get("detail")) for p in e["products"])) for e in proposal) > 6 or
                      len(encode(proposal)) > 70000):
            yield batch
            batch = []
        batch.append(entry)
    if batch:
        yield batch


def audit(agent, store, lines, cart, view, differences):
    db, source = agent.db, agent.source
    entries, packs = [], []
    total = Decimal()
    for line in lines:
        code = line["item_code"]
        state = item_state(db, source, code)
        choice = combined(cart,code)
        card = cart.cards.get(code, {})
        rows,ok = actual_for(cart,code,view)
        for matched in rows:
            part_card = cart.all_cards[code][matched.sku]
            portion = next((v for v in choice.get("portions",[choice])
                            if v.get("candidate_id") == part_card["candidate_id"]), {})
            amount = matched.price * matched.count if matched.price is not None else None
            packs.append(dict(code=code, name=matched.name, supplier=matched.supplier, spec=matched.spec,
                              count=matched.count, quality=part_card.get("quality", ""), requested=line["name"],
                              requestedQty=line["qty"] + line["unit"],
                              suppliedQty=(portion.get("actual", "") + line["unit"]) if ok else "需核对",
                              price=number(matched.price) if matched.price is not None else "",
                              amount=number(amount) if amount is not None else ""))
            if amount is not None:
                total += amount
        products=[]
        for c in cart.all_cards.get(code,{}).values():
            evidence={k:c.get(k) for k in ("title","candidate_id","photo","package","purchase_label")}
            if line.get("spec"):
                evidence["detail"]=linked_details(agent.trace,code,c)
            products.append(evidence)
        entries.append(dict(original=line, selected=choice, card=card, products=products, verified=ok, problem=state.get("message"),
                            comparison=candidates(db, source, line), memory=agent.memories.get(code, [])))
    reviews = {}
    for batch in _review_batches(entries):
        reviews.update(_review(agent, batch, rows_data(view), differences))
    for entry in entries:
        line, selected, card = entry["original"], entry["selected"], entry["card"]
        code = line["item_code"]
        review = reviews[code]
        if not entry["verified"]:
            review.update(status="数量或金额冲突" if card else "信息不足",
                          reason=entry["problem"] or "未核实该行全部商品、数量和价格", advice="核对购物车或人工补购")
        elif review["status"] in AUTO:
            if selected["difference"] not in AUTO:
                review["status"] = selected["difference"]
            elif selected.get("warning"):
                review.update(status="包装替代", reason=selected["warning"])
            elif Decimal(selected["delta"]) != 0:
                review["status"] = "数量偏差"
        review.update(original=line, selected=selected, observation_id=card.get("observation_id"),
                      accepted=review["status"] in AUTO, verified=entry["verified"], manual=False)
    return dict(signature=signature(store, lines), packs=packs,
                doc=dict(order=lines[0]["order_id"], day=lines[0]["order_date"][:10], paid=False,
                         basis="cart", total=number(total), lines=[]),
                reviewNote="采购建议仅供付款前核对。原有及额外商品请单独核对。",
                differences=differences, reviews=reviews, original=lines)


def store_reviews(db, source, data):
    db.executemany("INSERT OR REPLACE INTO agent_reviews VALUES(?,?,?)",
                   [(source, k, encode(v)) for k, v in data["reviews"].items()])


def review_phase(data):
    if any(not v["accepted"] and not v["manual"] for v in data.get("reviews", {}).values()):
        return Phase.REVIEW
    if not data.get("checkedExtra") and any(data.get("differences", {}).get(k) for k in ("existing", "extras")):
        return Phase.REVIEW
    return Phase.PAYMENT


def review_and_publish(agent, store, lines, cart, view, differences):
    agent.report(4, "独立复核原单、候选报价、实际加购数量与替代差异")
    data = audit(agent, store, lines, cart, view, differences)
    db, source = agent.db, agent.source
    with db:
        require(not db.execute("""SELECT 1 FROM agent_writes WHERE source=? AND status IN
                ('unknown','intent')""", (source,)).fetchone(), "还有加购未核实，请先恢复")
        require(not task(db, source)["takeover"], "本单已由人工接管")
        store_reviews(db, source, data)
        transition(db, source, review_phase(data))
        publish(db, source, store, lines[0]["order_id"], encode(data))
    return data


def recommend_again(model, row, options, *, trace=None, cards=None):
    from .photos import comparison
    rejected = {p.get("candidate_id") for p in row["selected"].get("portions", [row["selected"]])}
    rejected.update(row.get("rejected") or [])
    if row.get("replacement"):
        rejected.add(row["replacement"]["candidate_id"])
    choices = [q for q in options["quotes"] if q["candidate_id"] not in rejected and not q.get("blocked")]
    require(choices, "没有其他已核实的报价，可在快驴手动换品")
    model.begin(row["code"])
    index, pictures = [], []
    if trace is not None and cards:
        index, pictures = comparison(trace, [cards[q["candidate_id"]] for q in choices])

    def validate(result):
        require(result.get("candidate_id") in {q["candidate_id"] for q in choices}
                and isinstance(result.get("reason"), str) and result["reason"].strip(), "没有匹配的替代候选")
        return result["candidate_id"], result["reason"][:480]
    return model.ask("reselect", dict(original=row["original"], quotes=choices, rejected=list(rejected),
                     product_images=index), images=pictures, thinking=True, validate=validate)


def decide(db, source, ticket, action, code="", candidate_id=None, *, model=None, note="", trace=None):
    """只更新建议。指定/重选不删除已加入的商品，换品交给采购员现场核对。"""
    t = task(db, source)
    require(t and t["phase"] in {Phase.REVIEW, Phase.PAYMENT} and not t["declared"], "付款声明后清单只读")
    record = db.execute("SELECT payload FROM manual_carts WHERE source=? AND ticket=? AND confirmed IS NULL",
                        (source, ticket)).fetchone()
    require(record, "页面已过期，请刷新复核")
    data = json.loads(record[0])
    require(data.get("doc", {}).get("basis") != "demand", "人工采购单不参与自动选购")
    reviews = data.get("reviews", {})
    row = reviews.get(code)
    takeover = bool(t["takeover"])
    if action == "accept-all":
        require(reviews and all(v["status"] not in BLOCK or v["manual"] for v in reviews.values()),
                "请先逐行处理未核实或冲突商品")
        for v in reviews.values():
            v["accepted"] = True
    elif action == "extra":
        data["checkedExtra"] = True
    elif action == "takeover":
        takeover = True
        for v in reviews.values():
            v["manual"] = True
        data["checkedExtra"] = True
    else:
        require(row, "此品项不在付款清单中")
        if action == "accept":
            require(row["status"] not in BLOCK or row["manual"], "请先核实商品或标记人工处理")
            row["accepted"] = True
        elif action == "manual":
            takeover = True
            row["manual"] = True
        elif action in {"reselect", "designate"}:
            options = candidates(db, source, row["original"])
            if action == "reselect":
                require(model, "重选需要可用的模型")
                candidate_id, note = recommend_again(model, row, options, trace=trace,
                                                       cards=Catalog(db, source, row["original"]).cards)
            selected = [v for v in options["quotes"] if v["candidate_id"] == candidate_id and not v.get("blocked")]
            require(len(selected) == 1, "缺少该候选的已核实报价")
            old = row.get("replacement", row["selected"]).get("candidate_id")
            row.setdefault("rejected", []).append(old)
            row.update(replacement=selected[0] | {"reason": note or "人工指定"}, accepted=False, manual=False,
                       status="包装替代", advice="在快驴核对当前报价并手工换品，完成后标记人工处理")
        elif action == "remember":
            require(isinstance(note, str) and 0 < len(note.strip()) <= 240, "请填写长期偏好，最多240字")
            row["preference"] = note.strip()
        elif action == "forget":
            row.pop("preference",None)
        else:
            raise Review("未知复核操作")
    with db:
        require(db.execute("""UPDATE manual_carts SET payload=?,ticket=? WHERE source=? AND ticket=?
                          AND confirmed IS NULL""", (encode(data), secrets.token_urlsafe(24), source, ticket)
                           ).rowcount == 1, "清单已变化，请重新核对")
        require(db.execute("""UPDATE agent_tasks SET takeover=? WHERE source=? AND version=?
                AND declared IS NULL""", (int(takeover), source, t["version"])).rowcount == 1, "本单已改变")
        store_reviews(db, source, data)
        event(db, source, "人工复查", {"action": action, "candidate": candidate_id, "note": note}, code)
        if action == "remember":
            from .memory import preference
            preference(db,t,code,note)
        elif action == "forget":
            from .memory import forget
            forget(db,t,code)
        transition(db, source, review_phase(data))
    return review_phase(data)

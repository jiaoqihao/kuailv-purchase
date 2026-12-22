"""付款前的独立复核。此模块只产生采购建议和待付款清单。"""

from decimal import Decimal
import json
import secrets
from types import SimpleNamespace

from .. import cancellation
from ..checkout import require
from ..device import Review
from ..history import stamp
from ..packing import clean
from ..plan import number
from ..snapshots import signature, publish
from .cart import rows_data
from .catalog import Catalog
from .details import linked_details
from .checkpoint import confirmed_spans, event, item_state, task, transition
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


def candidates(db, source, line, *, preview_trace=None, memory=None):
    catalog = Catalog(db, source, line)
    current = task(db, source)
    store = (current or {}).get("original", {}).get("store")
    if memory is None and current and line.get("unit") == "个":
        from .memory import lookup
        memory = lookup(db, current, line["item_code"])
    quotes, ignored = calculate(line, catalog.cards.values(), store=store, memory=memory or ())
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
                              suppliedQty=(("约" if portion.get("estimated") else "") +
                                           portion.get("actual", "") + line["unit"]) if ok else "需核对",
                              price=number(matched.price) if matched.price is not None else "",
                              amount=number(amount) if amount is not None else ""))
            if amount is not None:
                total += amount
        products=[]
        for c in cart.all_cards.get(code,{}).values():
            evidence={k:c.get(k) for k in ("title","candidate_id","photo","package","purchase_label")}
            if line.get("spec") or line["unit"] == "个":
                evidence["detail"]=linked_details(agent.trace,code,c)
            products.append(evidence)
        entries.append(dict(original=line, selected=choice, card=card, products=products, verified=ok, problem=state.get("message"),
                            comparison=candidates(db, source, line, memory=agent.memories.get(code, [])),
                            memory=agent.memories.get(code, [])))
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
        elif review["status"] in AUTO and estimated_purchase(selected):
            review.update(status="包装替代", reason=selected.get("warning") or "估算数量，请核实实际内装件数")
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


def estimated_purchase(selected):
    return selected.get("estimated") or any(v.get("estimated") for v in selected.get("portions", []))


def store_reviews(db, source, data):
    db.executemany("INSERT OR REPLACE INTO agent_reviews VALUES(?,?,?)",
                   [(source, k, encode(v)) for k, v in data["reviews"].items()])


def review_phase(data):
    # 换品建议、接受建议均不能代替人工核车。
    if data.get("differences", {}).get("cartUnverified") and not all(
            v["manual"] for v in data["reviews"].values()):
        return Phase.REVIEW
    if any(not v["accepted"] and not v["manual"] for v in data.get("reviews", {}).values()):
        return Phase.REVIEW
    if not data.get("checkedExtra") and any(data.get("differences", {}).get(k) for k in ("existing", "extras")):
        return Phase.REVIEW
    return Phase.PAYMENT


def _interrupted_line(cart, line, uncertain, program):
    db, source, code = cart.db, cart.source, line["item_code"]
    state = item_state(db, source, code)
    choice = combined(cart, code)
    spans = confirmed_spans(db, source, code)
    confirmed = sum(quantity for _, quantity in spans)
    evidence = f"此前 {len(spans)} 次核实加购共 {confirmed} 份" if confirmed else "未取得核实记录"
    if program:
        record = db.execute("""SELECT data FROM agent_events WHERE source=? AND code=?
                            AND event='程序选品' ORDER BY id DESC LIMIT 1""", (source, code)).fetchone()
        if record:
            prior = json.loads(record[0])["selection"]
            packs = "、".join(f"{p['spec']} × {p['count']}" for p in prior["packs"])
            evidence = f"程序原建议 {prior['title']} · {packs}"
    reason = state.get("message") or ("已保存原建议，尚未核验整车" if choice else "未完成整车核验")
    if uncertain:
        reason = "上次点击是否生效仍不确定，请先核对数量，勿重复加购"
    return dict(code=code, original=line, selected=choice, observation_id=choice.get("observation_id"),
                status="信息不足", reason=reason, evidence=evidence, advice="请以快驴当前购物车为准",
                accepted=False, verified=False, manual=False)


def publish_cart_review(db, source, store, lines, reason, *, manual=False):
    """仅从本机记录创建待人工核车清单。保留点击证据，禁止用旧数量或旧价格生成实车快照。"""
    cancellation.check()
    reason = str(reason).strip() or "未读到完整购物车"
    with db:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        t = task(db, source)
        require(t and not t["declared"] and not t["takeover"] and t["phase"] in {
            Phase.QUEUED, Phase.INTENT, Phase.SEARCH, Phase.CANDIDATES, Phase.COMPARE,
            Phase.ADD, Phase.AUDIT, Phase.PAUSE}, "订单状态已改变，不能转入人工复查")
        require(lines and all(row["order_id"] == t["order_id"] for row in lines)
                and clean(store["app"]) == t["store"] and signature(store, lines) == t["signature"],
                "原单或门店发生变化，禁止转入人工复查")
        owner = db.execute("SELECT source FROM cart_builds WHERE store=?", (t["store"],)).fetchone()
        require(not owner or owner == (source,), "该店另有未完成加购，请先核对原单")
        pending = db.execute("""SELECT code FROM agent_writes WHERE source=?
                              AND status IN ('unknown','intent')""", (source,)).fetchone()
        saved = db.execute("SELECT baseline FROM agent_carts WHERE source=?", (source,)).fetchone()
        if not manual:
            require(t["engine"] == "agent" and t["phase"] == Phase.AUDIT and owner and saved,
                    "尚未完成原车核对，不能生成整车复查清单")
            require(not pending, "上次点击结果待核对，请先恢复本单或手动转入人工复查，勿重复加购")
        cart = SimpleNamespace(db=db, source=source, lines={r["item_code"]: r for r in lines})
        reviews = {code: _interrupted_line(cart, line, pending and pending[0] == code, t["engine"] == "program")
                   for code, line in cart.lines.items()}
        note = (f"购物车未核实。{reason}。下方为历史建议，请在快驴逐项检查商品、数量和额外商品，"
                "核对后点「人工接管购物车」。已付款请勿重复付款。")
        data = dict(signature=t["signature"], original=lines, reviews=reviews, packs=[],
                    doc=dict(order=t["order_id"], day=lines[0]["order_date"][:10], paid=False,
                             basis="cart", total=None, lines=[]),
                    differences=dict(existing=json.loads(saved[0]) if saved else [], cartUnverified=reason),
                    reviewNote=note)
        store_reviews(db, source, data)
        event(db, source, "购物车转人工复查", dict(reason=reason, manual=manual,
              pending=pending[0] if pending else None))
        transition(db, source, Phase.REVIEW, note)
        publish(db, source, store, t["order_id"], encode(data))
    return data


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
    if data.get("differences", {}).get("cartUnverified"):
        require(action not in {"accept", "accept-all", "manual"}, "购物车未核实，请核查快驴后人工接管")
    if action == "accept-all":
        require(not any(estimated_purchase(v.get("selected") or {}) and not v["manual"] and not v["accepted"]
                        for v in reviews.values()), "包含估算数量，请先逐项核实内装件数")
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

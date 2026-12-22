"""付款后一键回填：自动选回执，内置 LLM 匹配原单需求与实际成交，确认后回填商龙。"""

from ..checkout import require
from ..device import Review
from .checkpoint import task, event, order_source
from .recordbook import saved_cart, load_receipts, selectable, overlaps
from .reconciliation import latest, edit, approve
from .schemas import Phase
from .receipt_matching import apply_mapping, order_matches, model_fields, pending, validate_mapping


def _ticket(db, source):
    row = db.execute("SELECT ticket FROM manual_carts WHERE source=?", (source,)).fetchone()
    require(row and row[0], "找不到本单操作凭据，请刷新后重试")
    return row[0]


def pick_receipts(db, source):
    """核实可用凭据。多笔独立成交由采购员选择，只有同一主单的子单可自动合并。"""
    t = task(db, source)
    saved = saved_cart(db, source)
    eligible = []
    for receipt, _ in load_receipts(db, source):
        assessment = selectable(db, t, saved, receipt)
        if assessment["eligible"]:
            eligible.append((receipt, assessment))
    require(eligible, "未找到可用的已付款成交记录，无法自动回填")
    exact = [receipt for receipt, assessment in eligible if assessment.get("exact")]
    pool = exact or [receipt for receipt, _ in eligible]
    pool.sort(key=lambda r: (r.get("parent") is not None, bool(r.get("children")), -float(r.get("total") or 0)))
    chosen = []
    for receipt in pool:
        if not any(overlaps(receipt, other) for other in chosen):
            chosen.append(receipt)
    require(chosen, "已付款成交记录存在重叠，无法自动选择")
    if len(chosen) > 1:
        parent = chosen[0].get("parent")
        require(parent and all(r.get("parent") == parent for r in chosen),
                "找到多笔独立成交，请勾选本次购买的订单并按所选订单对账")
    return [receipt["reference"] for receipt in chosen]


def _model(host, source):
    from .model import Model
    key = host.model_config.key(host.advisor_key)
    if not key:
        hint = ("在「多模态模型与智能复核」填写并保存 DeepSeek API Key"
                if host.model_config.provider == "deepseek" else "配置兼容接口 KUAILV_AGENT_API_KEY 并重启")
        raise Review("本地匹配已完成，仍有未分配的商品。请人工核对或" + hint + "，再点「仅自动对账」")
    model = Model(host.model_config, key, db=host.db, source=source)
    model.begin("@reconcile")
    return model


def _save_matches(db, order, source, current, ticket, mapping, method):
    edits = apply_mapping(current["data"], mapping)
    if edits == current["data"]["edits"]:
        return current
    # edit 同时校验页面票据和原对账版本。模型返回后不再重新取票据覆盖人工修改。
    version = edit(db, order, ticket, edits=edits, version=current["version"])
    updated = latest(db, source)
    require(updated and updated["version"] == version, "对账已更新，请刷新核对")
    with db:
        event(db, source, "成交归属匹配", dict(method=method, version=version,
              matched=sum(code is not None for code in mapping.values())))
    return updated


def reconcile_pending(host, order, current, report):
    """只补齐空行。每次匹配都重新核对真实成交数量、包装和金额。"""
    db, source = host.db, order_source(order)
    data = current["data"]
    if not pending(data):
        return current, []
    current_task = task(db, source)
    matches, substitutions = order_matches(db, current_task, data)
    if matches:
        report(5, f"已在本地匹配 {len(matches)} 个成交品项，正在核算包装与净实付")
        current = _save_matches(db, order, source, current, _ticket(db, source), matches, "本地")
    data = current["data"]
    remaining = {f"R{i}": row for i, row in enumerate(pending(data), 1)}
    if remaining:
        require(all(row["net"] not in (None, "") for row in remaining.values()),
                "存在未分摊净额的成交行，请先核对优惠后的实付金额")
        ticket = _ticket(db, source)
        model = _model(host, source)
        report(5, f"正在用模型核对剩余 {len(remaining)} 个品项，已分配的商品保持不变")
        fields = model_fields(data, remaining)
        mapping = model.ask("receiptmatch", fields,
                            validate=lambda value: validate_mapping(value, data, remaining,
                                                                   store=current_task["original"].get("store")),
                            thinking=True, max_tokens=4000)
        current = _save_matches(db, order, source, current, ticket, mapping, "模型")
        substitutions.extend(row["item"]["name"] for row in remaining.values() if mapping.get(row["key"]))
    return current, substitutions


def auto_advance(host, order, report, *, preview=False):
    """预览只保存对账分配。只有明确的一键回填请求才可进入发货流程。"""
    from .checkpoint import transition
    from .settlement import request_shipping, run_paid
    db, source = host.db, order_source(order)
    try:
        t = task(db, source)
        if preview:
            require(t["phase"] == Phase.DIFFERENCES, "仅未确认的成交差异可重新对账")
        if t["phase"] == Phase.SELECT:
            refs = pick_receipts(db, source)
            report(5, "已自动选择成交订单：" + "、".join(refs) + "；正在核对实际成交内容")
            with db:
                event(db, source, "自动选择成交订单", refs)
                edit(db, order, _ticket(db, source), refs=refs)
        current = latest(db, source)
        require(current, "自动回填缺少对账结果")
        if not current.get("confirmed"):
            current, substitutions = reconcile_pending(host, order, current, report)
            data = current["data"]
            if data["problems"]:
                raise Review("；".join(data["problems"][:3]))
            require(any(line["allocations"] for line in data["lines"]),
                    "没有成交商品匹配原单，请核对所选订单和商品归属，不能自动按全单零采购发货")
            if preview or substitutions:
                message = (f"已预填 {len(substitutions)} 项可能的替代商品。" if substitutions else "")
                message += "对账已计算，尚未发货。请核对实购归属、数量和金额后确认。"
                with db:
                    require(task(db, source)["phase"] == Phase.DIFFERENCES, "订单已更新")
                    transition(db, source, Phase.DIFFERENCES, message)
                return "awaiting_confirmation", message
            approve(db, order, _ticket(db, source), current["version"], current["digest"])
        require(not preview, "仅对账请求不能发货")
        request_shipping(db, order, _ticket(db, source), current["version"], current["digest"])
    except (Review, ValueError, RuntimeError) as exc:
        phase = task(db, source)["phase"]
        if phase in {Phase.SELECT, Phase.DIFFERENCES}:
            with db:
                transition(db, source, phase, "对账待核对：" + str(exc)[:300])
        raise
    return run_paid(host, order, report)

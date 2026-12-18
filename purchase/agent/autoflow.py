"""付款后一键回填：自动选回执，内置 LLM 匹配原单需求与实际成交，确认后回填商龙。"""
from copy import deepcopy

from ..checkout import require
from ..device import Review
from .checkpoint import task, event, order_source
from .recordbook import saved_cart, load_receipts, selectable, overlaps
from .reconciliation import latest, edit, approve
from .schemas import Phase


def _ticket(db, source):
    row = db.execute("SELECT ticket FROM manual_carts WHERE source=?", (source,)).fetchone()
    require(row and row[0], "找不到本单操作凭据，请刷新后重试")
    return row[0]


def pick_receipts(db, source):
    """只选系统已判定 eligible 的成交记录；多个不重叠的已付记录视为拆单。"""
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
    return [receipt["reference"] for receipt in chosen]


def _match_fields(data):
    return {
        "原单需求": [dict(code=line["code"], name=line["name"], unit=line["unit"], qty=line["qty"],
                       spec=line.get("spec", "")) for line in data["lines"]],
        "成交明细": [dict(key=a["key"], name=a["item"]["name"], spec=a["item"].get("spec", ""),
                         count=a["item"].get("count"), amount=a.get("net"),
                         note="、".join(a.get("changes", []))[:80]) for a in data["actual"]],
    }


def validate_mapping(result, data):
    items = {a["key"]: a for a in data["actual"]}
    codes = {line["code"] for line in data["lines"]}
    rows = result.get("matches")
    require(isinstance(rows, list) and len(rows) == len(items),
            "模型匹配条数与成交明细不一致")
    out = {}
    for row in rows:
        require(isinstance(row, dict) and isinstance(row.get("key"), str)
                and row["key"] in items and row["key"] not in out,
                "模型返回了无效或重复的成交行")
        code = row.get("code")
        if code in ("", None): code = None
        require(code is None or (isinstance(code, str) and code in codes),
                "模型返回了不存在的原品项编码")
        out[row["key"]] = code
    require(set(out) == set(items), "模型遗漏了成交行")
    missing = result.get("unpurchased", [])
    require(isinstance(missing, list) and all(isinstance(x, str) and x in codes for x in missing),
            "模型返回的漏买品项无效")
    return out


def _apply_mapping(data, mapping):
    edits = deepcopy(data["edits"])
    for a in data["actual"]:
        row = edits.setdefault(a["key"], {"allocations": [], "exclude": False})
        code = mapping.get(a["key"])
        if code is None:
            row["allocations"] = []
            row["exclude"] = True
        else:
            row["allocations"] = [dict(code=code, count=str(a["item"].get("count")),
                                       amount=str(a.get("net")), equivalent=False)]
            row["exclude"] = False
    return edits


def _model(host, source):
    from .model import Model
    model = Model(host.model_config, host.model_config.key(host.advisor_key),
                  db=host.db, source=source)
    model.begin("@reconcile")
    return model


def auto_advance(host, order, report):
    """继续自动完成：选成交 → LLM 匹配 → 确认 → 申请并执行商龙回填。"""
    from .checkpoint import transition
    from .settlement import request_shipping, run_paid
    db, source = host.db, order_source(order)
    try:
        t = task(db, source)
        if t["phase"] == Phase.SELECT:
            refs = pick_receipts(db, source)
            report(5, "已自动选择成交订单：" + "、".join(refs) + "；正在核对实际成交内容")
            event(db, source, "自动选择成交订单", refs)
            edit(db, order, _ticket(db, source), refs=refs)
        current = latest(db, source)
        require(current, "自动回填缺少对账结果")
        if not current.get("confirmed"):
            for attempt in range(3):
                data = current["data"]
                if not data["problems"]: break
                require(all(a.get("net") is not None for a in data["actual"]), "存在未分摊净额的成交行，无法自动匹配")
                report(5, "正在用内置模型匹配原单需求与实际成交" if attempt == 0 else "模型匹配未通过，再次核对归属")
                model = _model(host, source)
                fields = _match_fields(data)
                if attempt: fields["上次对账问题"] = data["problems"][:20]
                mapping = model.ask("receiptmatch", fields, validate=lambda result: validate_mapping(result, data),
                                    thinking=True, max_tokens=4000)
                edits = _apply_mapping(data, mapping)
                report(5, "模型已判定成交归属，正在重新计算数量与含税单价")
                edit(db, order, _ticket(db, source), edits=edits, version=current["version"])
                current = latest(db, source)
                if current["data"]["problems"] and any(
                        "每袋" in p or "每包" in p or "包装" in p for p in current["data"]["problems"]):
                    # 若单位为包装件与斤/瓶的换算，确认包装对应关系后再计入。
                    for row in edits.values():
                        for part in row.get("allocations", []): part["equivalent"] = True
                    edit(db, order, _ticket(db, source), edits=edits, version=current["version"])
                    current = latest(db, source)
            if current["data"]["problems"]:
                raise Review("自动回填未完成：" + "；".join(current["data"]["problems"][:3]))
            ticket = _ticket(db, source)
            approve(db, order, ticket, current["version"], current["digest"])
            current = latest(db, source)
        request_shipping(db, order, _ticket(db, source), current["version"], current["digest"])
    except (Review, ValueError, RuntimeError) as exc:
        phase = task(db, source)["phase"]
        if phase in {Phase.SELECT, Phase.MATCH} or (phase == Phase.DIFFERENCES and not (latest(db, source) or {}).get("confirmed")):
            with db: transition(db, source, Phase.DIFFERENCES, "自动回填未完成：" + str(exc)[:300])
        raise
    return run_paid(host, order, report)

"""仅记录本地证据。经验是搜索线索，只有人工明确保存的偏好具有长期效力。"""

from collections import Counter, defaultdict
from fractions import Fraction
import json

from ..checkout import require
from ..device import Review
from ..history import stamp
from ..plan import fingerprint
from ..product_rules import fixed_rice, title_issue
from .checkpoint import event,task
from .identity import norm
from .packaging import parse_package, WEIGHTS
from .schemas import encode, Phase
from .unit_bridge import single_weight

KINDS={"商品知识","门店偏好","操作经验","失败经验"}


def record(db,t,code,kind,data,*,permanent=False):
    require(kind in KINDS and (not permanent or kind=="门店偏好" and data.get("note")),
            "仅人工明确设置的门店偏好可长期生效")
    db.execute("INSERT INTO agent_memory VALUES(NULL,?,?,?,?,?,?,?)",
               (t["source"],t["store"],code,kind,int(permanent),stamp(),encode(data)))


def preference(db,t,code,note,*, product="", spec="", search=""):
    require(isinstance(note,str) and 0<len(note.strip())<=240,"请填写长期偏好，最多240字")
    db.execute("""UPDATE agent_memory SET permanent=0 WHERE store=? AND code=?
                  AND permanent=1 AND kind='门店偏好'""",(t["store"],code))
    data = {"note":note.strip()}
    if product and spec and search:
        data.update(product=product, spec=spec, search=search)
    record(db,t,code,"门店偏好",data,permanent=True)


def forget(db,t,code):
    rows=db.execute("""UPDATE agent_memory SET permanent=0 WHERE store=? AND code=? AND
                       permanent=1 AND kind='门店偏好'""",(t["store"],code)).rowcount
    require(rows,"此门店品项没有长期偏好")
    event(db,t["source"],"取消长期偏好",{"removed":rows},code)


def _same_package(a, b):
    """兼容等重单袋，以及 0.8kg×6袋 与成交页 4800g/组(6袋) 等相同内装。"""
    if not a or not b:
        return False
    if norm(a) == norm(b):
        return True
    try:
        left, right = parse_package(a), parse_package(b)
        if left.outer and right.outer and left.outer != right.outer:
            return False
        if single_weight(left) and single_weight(right):
            return left.convert("g") == right.convert("g")
        def grouped(pack):
            if pack.single or pack.outer not in {"", "组"}:
                return None
            contents = [(u, n) for u, n in pack.amounts.items() if u not in WEIGHTS and u != pack.outer]
            if len(contents) == 1 and contents[0][0] in {"袋", "包", "盒"} and contents[0][1] > 1:
                return contents[0], pack.convert("g")
        group = grouped(left)
        return group is not None and group == grouped(right)
    except (Review, ValueError):
        return False


def repeat_choices(memory):
    """已发货实购线索。单次人工更换优先，但不替代本次库存、规格和价格核实。"""
    return [r["repeat"] for r in memory or () if r.get("repeat")]


def preferred_product(memory):
    return next((r["detail"] for r in memory or () if r.get("scope")=="人工长期偏好"
                 and r.get("detail", {}).get("product")), {})


def repeat_match(memory, card):
    """以本页标题、销售包装及可核实的商家匹配同款，返回对应成交证据。"""
    match = None
    for choice in repeat_choices(memory):
        if (norm(choice["product"]) == norm(card.get("title"))
                and _same_package(choice["spec"], card.get("package"))
                and (not choice["supplier"] or norm(choice["supplier"]) == norm(card.get("supplier")))):
            if match and (choice.get("unit"), choice.get("size")) != (match.get("unit"), match.get("size")):
                return None
            match = match or choice
    return match


def repeat_rank(memory, card):
    choice = repeat_match(memory, card)
    if choice:
        return 1 if choice["corrected"] else 2
    return None


def _rejections(db, source):
    rejected = defaultdict(list)
    for code, raw in db.execute("SELECT code,data FROM agent_reviews WHERE source=?", (source,)):
        review = json.loads(raw)
        for key in filter(None, review.get("rejected") or ()):
            candidate = db.execute("SELECT data FROM agent_candidates WHERE source=? AND code=? AND id=?",
                                   (source, code, key)).fetchone()
            card = json.loads(candidate[0]) if candidate else review.get("selected", {})
            if card.get("title") and (candidate or card.get("candidate_id") == key):
                rejected[code].append((norm(card["title"]), card.get("package")))
    return rejected


def _usable_allocation(actual, part, code, unit):
    if not actual or actual["item"].get("gift") or actual["mapped"]["exclude"]:
        return False
    parts = actual["mapped"]["allocations"]
    if len(parts) != 1 or parts[0]["code"] != code:
        return False
    try:
        size, count = Fraction(part["size"]), actual["item"]["count"]
        if (size <= 0 or count <= 0 or size * count != Fraction(part["qty"])
                or Fraction(parts[0]["count"]) != count or Fraction(part["amount"]) <= 0
                or Fraction(part["amount"]) != Fraction(actual["net"]) or
                Fraction(parts[0]["amount"]) != Fraction(actual["net"])):
            return False
        if unit == "个":
            # 重量装按个复购须有实购明示件数或原版人工填写的每份件数。
            from .reconciliation import mapped_size
            proven, _ = mapped_size(actual["item"], {"unit": unit}, False, pieces=parts[0].get("piecesPerPack"))
            return size.denominator == 1 and proven == size
        return True
    except (Review, ValueError, KeyError, TypeError, ZeroDivisionError):
        return False


def _history(db, t, lines):
    """整单批量读最近的同店成交，旧单直接核对最终凭据，无需重建记忆表。"""
    choices = defaultdict(dict)
    rejected = _rejections(db, t["source"])
    store = (t.get("original") or {}).get("store") or {}
    rows = db.execute("""SELECT t.source,t.signature,r.version,r.data,r.digest,r.confirmed
        FROM (SELECT source, signature FROM agent_tasks WHERE store=? AND source<>?
              AND phase=? AND declared IS NOT NULL ORDER BY rowid DESC LIMIT 32) t
        JOIN agent_reconciliation r ON r.source=t.source
        AND r.version=(SELECT MAX(version) FROM agent_reconciliation WHERE source=t.source)
        WHERE r.confirmed IS NOT NULL ORDER BY r.confirmed DESC,r.rowid DESC""",
        (t["store"], t["source"], Phase.DONE))
    for source, signature, version, raw, digest, confirmed in rows:
        if not confirmed or fingerprint([source, version, raw]) != digest:
            continue
        data = json.loads(raw)
        if data.get("problems") or data.get("signature") != signature or not data.get("receipt_hashes"):
            continue
        for code, blocked in _rejections(db, source).items():
            rejected[code].extend(blocked)
        actual = {a["key"]: a for a in data["actual"]}
        for row in data["lines"]:
            code = row["code"]
            line, prior = lines.get(code), data["original"].get(code)
            if (not line or not prior or row["unit"] != line["unit"] or
                    any(norm(line.get(k)) != norm(prior.get(k)) for k in ("name", "unit", "spec", "category"))):
                continue
            proposed = [v for v in data["recommendations"] if v.get("code") == code or
                        (not v.get("code") and v.get("requested") == line["name"])]
            for p in row["allocations"]:
                a = actual.get(p["item"])
                if not _usable_allocation(a, p, code, line["unit"]) or a["ref"] not in data["receipt_hashes"]:
                    continue
                name, spec, supplier = p["name"], p["spec"], p.get("supplier", "")
                if (not name or not spec or a["item"]["name"] != name or a["item"]["spec"] != spec
                        or title_issue(line, name, store)
                        or fixed_rice(line, store) and not _same_package("25kg/袋", spec)
                        or any(title == norm(name) and (not pack or _same_package(spec, pack))
                               for title, pack in rejected[code])):
                    continue
                changed = not any(norm(v["name"]) == norm(name) and _same_package(v["spec"], spec)
                                  for v in proposed)
                key = norm(name), norm(spec), norm(supplier)
                found = choices[code].get(key)
                if found:
                    found["sources"].add(source)
                    found["corrected"] |= changed
                    if found["size"] != p["size"]:
                        found["ambiguous"] = True
                    continue
                choices[code][key] = dict(product=name, spec=spec, supplier=supplier, size=p["size"],
                    unit=row["unit"], note=p.get("note", ""), corrected=changed, day=confirmed[:10], sources={source})
    for options in choices.values():
        for key in [k for k, v in options.items() if v.get("ambiguous")]:
            del options[key]
    return choices


def _lookup(db,t,code,choices):
    results=[]
    counts=Counter()
    history=Counter()
    # 同一成交行的重复日志不增加复购次数。只把当前需求仍适用的实购线索交给模型。
    ranked = sorted(choices.values(), key=lambda p: (p["corrected"], p["day"], len(p["sources"])), reverse=True)
    for choice in ranked[:3]:
        detail = {k: choice[k] for k in ("product", "spec", "supplier")}
        repeat = {k: v for k, v in choice.items() if k != "sources"}
        repeat["occurrences"] = len(choice["sources"])
        results.append(dict(kind="门店偏好", scope="单次实购经验，须重新核实", day=choice["day"],
                            detail=detail, repeat=repeat))
    rows=db.execute("""SELECT kind,permanent,at,data,source FROM agent_memory WHERE store=? AND code=?
                     AND (source<>? OR permanent=1) ORDER BY permanent DESC,id DESC LIMIT 100""",
                    (t["store"],code,t["source"]))
    for kind,permanent,at,raw,source in rows:
        value=json.loads(raw)
        if counts[kind]>=2 or permanent and counts["active"]:
            continue
        if permanent:
            counts["active"]+=1
            results.insert(0,dict(kind=kind,scope="人工长期偏好",day=at[:10],detail=value))
            continue
        if kind=="门店偏好":
            key=norm(value.get("product")),norm(value.get("spec")),norm(value.get("supplier"))
            if key in choices and source in choices[key]["sources"]:
                history[(value["product"],value.get("supplier",""),value.get("spec",""))] += 1
            continue
        if kind in {"商品知识","操作经验"} and not any(
                source in c["sources"] and norm(value.get("product") or value.get("title")) == norm(c["product"])
                and _same_package(value.get("spec") or value.get("package"), c["spec"]) for c in ranked[:3]):
            continue
        results.append(dict(kind=kind,scope="单次经验，须重新核实",day=at[:10],detail=value))
        counts[kind]+=1
    if history:
        (name,supplier,spec),freq=history.most_common(1)[0]
        if freq>1:
            results.append(dict(kind="常购统计",scope="仅供参考",product=name,supplier=supplier,spec=spec,
                                occurrences=freq))
    return results


def lookup_many(db, t):
    lines = {line["item_code"]: line for line in t["original"]["lines"]}
    choices = _history(db, t, lines)
    return {code: _lookup(db, t, code, choices[code]) for code in lines}


def lookup(db,t,code):
    lines = {line["item_code"]: line for line in t.get("original", {}).get("lines", ()) if line["item_code"] == code}
    choices = _history(db, t, lines)
    return _lookup(db, t, code, choices[code])


def experience(db,source,code):
    t=task(db,source)
    success=db.execute("""SELECT data FROM agent_writes WHERE source=? AND code=? AND status='confirmed'
                          ORDER BY rowid DESC LIMIT 1""",(source,code)).fetchone()
    failures=db.execute("""SELECT event,data FROM agent_events WHERE source=? AND code=? AND
                event IN ('异常恢复','核对写操作','已核实撤回','库存不足分批补购','请求复查','包装探索')
                ORDER BY id DESC LIMIT 8""",(source,code)).fetchall()
    if success:
        card=json.loads(success[0])["card"]
        actions=db.execute("""SELECT tool,data FROM agent_actions WHERE source=? AND code=? AND status='confirmed'
                ORDER BY rowid DESC LIMIT 12""",(source,code))
        steps=[]
        for tool,raw in actions:
            cmd=json.loads(raw)
            # 编号和坐标不跨页面复用。
            steps.append(cmd.get("args",{}).get("text") or cmd.get("args",{}).get("direction") or tool)
        record(db,t,code,"操作经验",dict(query=card.get("query"),title=card["title"],
               package=card["package"],steps=steps[::-1],recovered=bool(failures)))
    if failures:
        problems=[]
        for kind,raw in failures:
            data=json.loads(raw)
            why=data.get("problem") or data.get("reason") or data.get("review")
            if kind=="包装探索":
                why="大幅偏差时先搜索其他名称，展开不同包装后比较总成本"
            if kind=="已核实撤回":
                why="上次撤回了过大的包装，优先寻找合适规格"
            problems.append((why or kind)[:180])
        record(db,t,code,"失败经验",dict(issues=list(dict.fromkeys(problems))[:4]))


def feedback(db,t,data,version):
    """用最终实购与建议的差异描述人工选择，保留证据，禁止直接固化为采购规则。"""
    mapped={v["key"]:v for v in data["actual"]}
    for row in data["lines"]:
        code=row["code"]
        prior=[p for p in data["recommendations"] if p.get("code")==code or
               not p.get("code") and p.get("requested")==row["name"]]
        seen=set()
        for part in row["allocations"]:
            value=mapped[part["item"]]
            diff=list(value["changes"])
            products=[p for p in prior if p["name"]==part["name"]]
            seen.update(p["name"] for p in products)
            if prior and not products:
                diff.append("更换品牌或品种")
            record(db,t,code,"商品知识",dict(original=row["name"],product=part["name"],spec=part["spec"],
                   size=part["size"],unit=row["unit"],explanation=part["note"],version=version))
            record(db,t,code,"门店偏好",dict(product=part["name"],supplier=part["supplier"],
                   spec=part["spec"],quantity=part["qty"],unit=row["unit"],historical_amount=part["amount"],
                   changes=diff,version=version))
        omitted=[p["name"] for p in prior if p["name"] not in seen]
        if omitted:
            record(db,t,code,"失败经验",dict(issues=["实购中移除或替换了原推荐"],products=omitted))
        event(db,t["source"],"实购反馈",dict(version=version,original=row["ordered"],recommendations=prior,
              allocations=row["allocations"],omitted=omitted),code)
    for item in data["actual"]:
        if item["mapped"]["exclude"]:
            event(db,t["source"],"排除实购商品",dict(version=version,item=item["item"]["name"],net=item["net"]))

"""仅记录本地证据。经验是搜索线索，只有人工明确保存的偏好具有长期效力。"""

from collections import Counter
import json

from ..checkout import require
from ..history import stamp
from .checkpoint import event,task
from .schemas import encode

KINDS={"商品知识","门店偏好","操作经验","失败经验"}


def record(db,t,code,kind,data,*,permanent=False):
    require(kind in KINDS and (not permanent or kind=="门店偏好" and data.get("note")),
            "仅人工明确设置的门店偏好可长期生效")
    db.execute("INSERT INTO agent_memory VALUES(NULL,?,?,?,?,?,?,?)",
               (t["source"],t["store"],code,kind,int(permanent),stamp(),encode(data)))


def preference(db,t,code,note):
    require(isinstance(note,str) and 0<len(note.strip())<=240,"请填写长期偏好，最多240字")
    db.execute("""UPDATE agent_memory SET permanent=0 WHERE store=? AND code=?
                  AND permanent=1 AND kind='门店偏好'""",(t["store"],code))
    record(db,t,code,"门店偏好",{"note":note.strip()},permanent=True)


def forget(db,t,code):
    rows=db.execute("""UPDATE agent_memory SET permanent=0 WHERE store=? AND code=? AND
                       permanent=1 AND kind='门店偏好'""",(t["store"],code)).rowcount
    require(rows,"此门店品项没有长期偏好")
    event(db,t["source"],"取消长期偏好",{"removed":rows},code)


def lookup(db,t,code):
    """只传同店同编码的数据。人工偏好与一次性选择分栏，历史价格不进入当前报价。"""
    results=[]
    counts=Counter()
    history=Counter()
    rows=db.execute("""SELECT kind,permanent,at,data FROM agent_memory WHERE store=? AND code=?
                     AND (source<>? OR permanent=1) ORDER BY permanent DESC,id DESC LIMIT 100""",
                    (t["store"],code,t["source"]))
    for kind,permanent,at,raw in rows:
        value=json.loads(raw)
        if not permanent and "note" in value:
            continue
        if kind=="门店偏好" and not permanent and value.get("product"):
            history[(value["product"],value.get("supplier",""),value.get("spec",""))] += 1
        if counts[kind]>=2 or permanent and counts["active"]:
            continue
        if permanent:
            counts["active"]+=1
        results.append(dict(kind=kind,scope="人工长期偏好" if permanent else "单次经验，须重新核实",
                            day=at[:10],detail=value))
        counts[kind]+=1
    if history:
        (name,supplier,spec),freq=history.most_common(1)[0]
        if freq>1:
            results.append(dict(kind="常购统计",scope="仅供参考",product=name,supplier=supplier,spec=spec,
                                occurrences=freq))
    return results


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

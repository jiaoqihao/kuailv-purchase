"""把实际点开的详情页与加购候选绑定，只接受本商品明示的包装说明。"""
import json
import re

from ..device import Review
from ..piece_counts import LABEL, DESCRIBED, compact, piece_weight_label
from .identity import norm


def package_text(labels, card):
    """排除下方相似商品、推荐列表、赠品及运送信息。"""
    labels = [norm(v) for v in labels]
    title, spec = norm(card["title"]), norm(card["package"])
    sales = norm(card.get("monthly_sales")).removeprefix("月售")
    if (labels.count(title) != 1 or not sales or not {"加入收藏","购物车","加入购物车"} <= set(labels)):
        return ()
    start = labels.index(title)
    before = labels[:start]
    if before.count(spec)!=1 or before.count("月售"+sales)!=1:
        return ()
    result=[]
    for text in labels[start+1:start+23]:
        if ("相似商品" in text or "推荐" in text or "送达" in text or "更多" in text
                or text in {"进店","加入收藏","加入购物车","购物车"}):
            break
        if re.search("赠|送|每满|限购|套餐|样品|其他规格|随机|或|不同规格",text):
            continue
        for part in re.split(r"[,，。;；、]",compact(text).removeprefix("商品介绍:")):
            if LABEL.fullmatch(part) or DESCRIBED.fullmatch(part) or piece_weight_label(part):
                result.append(part)
    return tuple(dict.fromkeys(result))


def linked_details(trace, code, card):
    """核验同一候选、原屏按钮编号、实际点击、下一屏、回到列表后的报价与截图。"""
    history=card.get("observations",[])
    if len(history)<2 or not card.get("monthly_sales") or not card.get("photo"):
        return None
    db,source=trace.db,trace.source
    stop=card["observation_id"]
    if history[-1]["id"]!=stop:
        return None
    for old in reversed(history[-7:-1]):
        start=old["id"]
        if old["price"]!=card["sale_price"] or old["query"]!=card["query"]:
            break
        row=db.execute("""SELECT after.id,after.data FROM agent_observations before
            JOIN agent_observations after ON after.source=before.source AND after.code=before.code
            JOIN agent_observations endlist ON endlist.source=before.source AND endlist.code=before.code
            WHERE before.source=? AND before.code=? AND before.id=? AND endlist.id=?
            AND after.rowid>before.rowid AND after.rowid<endlist.rowid ORDER BY after.rowid LIMIT 1""",
            (source,code,start,stop)).fetchone()
        if not row:
            continue
        detail=json.loads(row[1])
        previous=detail.get("previous") or {}
        label=previous.get("button","")
        if ((detail.get("visual") or {}).get("page")!="detail" or previous.get("tool")!="点击按钮"
                or not label.startswith("商品详情 · ") or norm(label.removeprefix("商品详情 · "))!=norm(card["title"])):
            continue
        button=previous.get("args",{}).get("button")
        if type(button) is not int:
            continue
        clicks=db.execute("""SELECT count(*) FROM agent_actions WHERE source=? AND code=?
            AND status='confirmed' AND tool='点击按钮' AND json_extract(data,'$.observation_id')=?
            AND json_extract(data,'$.args.button')=?""",(source,code,start,button)).fetchone()[0]
        entries=db.execute("""SELECT data FROM agent_events WHERE source=? AND code=? AND
            event='本页按钮' AND json_extract(data,'$.observation_id')=?""",(source,code,start)).fetchall()
        if clicks!=1 or len(entries)!=1:
            continue
        entry=json.loads(entries[0][0])
        buttons=entry["buttons"]
        # 尚缺内装个数时可能无法形成报价和加号。此时必须已在原列表核实唯一规格、
        # 相同候选号及同一标题按钮，且返回页仍须独立取得实际可购报价。
        source_id=entry.get("detail_sources",{}).get(str(button))
        if (sum(b["label"]==label for b in buttons)!=1 or
                not any(b["id"]==button and b["label"]==label for b in buttons) or
                not (source_id==card["candidate_id"] or
                     any(b.get("candidate_id")==card["candidate_id"] for b in buttons))):
            continue
        parts=package_text([n[1] for n in detail["nodes"]],card)
        if not parts:
            continue
        try:
            trace.screenshot(start)
            trace.screenshot(row[0])
            trace.screenshot(stop)
        except (Review,OSError):
            continue
        return dict(list_screen=start,screen=row[0],return_screen=stop,
                    candidate_id=card["candidate_id"],labels=list(parts))
    return None

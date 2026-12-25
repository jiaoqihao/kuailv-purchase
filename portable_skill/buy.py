"""Fast, bounded purchase selection in one verified USB session per order."""

from decimal import Decimal
from fractions import Fraction
from itertools import combinations
import json
from math import ceil
import re

from purchase.agent.identity import norm, same_title
from purchase.agent.receipt_matching import _weight_matches
from purchase.checkout import require
from purchase.device import Review
from purchase.packing import matches
from purchase.product_rules import title_issue

from .cart import OrderSession, package_label, package_size, row_from_data, start
from .phone import OfferRow


# Fresh produce aliases describe the actual variety, not a competing product or a processed substitute.
VARIETIES = {
    "香菜": ("香菜", r"香菜|芫荽"), "番茄": ("西红柿", r"(?<!小)番茄|(?<!小)西红柿"),
    "红薯": ("红薯", r"红薯|蜜薯|番薯|地瓜"), "小白菜": ("小白菜", r"小白菜|杭白菜|毛白菜"),
    "大白菜": ("黄心大白菜", r"大白菜|黄心白菜"), "娃娃菜": ("娃娃菜", r"娃娃菜"),
    "小宽面": ("小宽面", r"小宽面|韭叶面"), "河粉": ("鲜河粉", r"河粉|粿条"),
    "米粉": ("新鲜米粉", r"米粉|米线"), "白玉菇": ("白玉菇", r"白玉菇"),
    "蟹味菇": ("蟹味菇", r"蟹味菇"), "香菇": ("鲜香菇", r"香菇"),
    "球生菜": ("西生菜", r"圆生菜|球生菜|西生菜"), "苦菊": ("苦菊", r"苦菊"),
    "黄瓜": ("黄瓜", r"黄瓜|青瓜"), "菠菜": ("菠菜", r"菠菜"),
    "黄豆芽": ("黄豆芽", r"黄豆芽"), "长豆角": ("长豆角", r"长豆角|豇豆"),
    "上海青": ("上海青", r"上海青|油菜小棵|油菜大颗|油菜小"), "包菜": ("圆白菜", r"包菜|圆白菜|卷心菜|洋白菜"),
    "莲藕": ("莲藕", r"莲藕|新藕|藕把|白藕|脆藕"), "大土豆": ("大土豆", r"土豆大|大土豆|土豆.*四两起|土豆.*4两起"),
    "香蕉": ("国产香蕉", r"香蕉"), "小葱": ("小葱", r"小葱|香葱"),
    "大蒜叶": ("青蒜", r"青蒜|蒜苗|大蒜叶"), "青椒": ("大青椒", r"青椒|青圆椒|青尖椒|青甜椒"),
    "红千禧果（小番茄）": ("千禧果", r"千禧|圣女果|小番茄"), "玉米": ("甜玉米", r"玉米"),
    "老豆腐": ("老豆腐", r"老豆腐|北豆腐|卤水豆腐"), "绢豆腐": ("绢豆腐", r"绢(?:丝)?豆腐|立富内酯豆腐"),
    "五花肉": ("鲜五花肉", r"五花肉"), "三黄鸡": ("鲜三黄鸡", r"三黄鸡"),
    "细面条（临时采买）": ("鲜细面条", r"细面条|细汤面|细鲜面|细切面"),
    "小酥肉1kg": ("小酥肉", r"小酥肉"), "大馒头": ("大馒头", r"大馒头|老面圆馒头"),
    "海阳雪花培根（早餐用）-袋": ("海旸雪花培根", r"海[旸暘阳].*雪花.*(?:培根|腌腊肉制品)"),
    "安井南瓜饼": ("安井南瓜饼", r"安井.*南瓜饼"), "恒春春卷": ("恒春春卷", r"恒春.*春卷"),
    "（安井）奶香小馒头1kg": ("安井奶香馒头", r"安井.*奶香.*馒头"),
    "安井葱油花卷1kg": ("安井葱油花卷", r"安井.*葱油.*花卷"),
    "安井香菇素菜包720g": ("安井香菇素菜包", r"安井.*香菇.*素菜包"),
    "熟腰果": ("熟腰果", r"(?:熟|烤|焙).*腰果|腰果.*(?:熟|烤|焙)"),
    "桃汁1L": ("桃汁1L", r"桃(?:果)?汁"),
}

AVOID={
    "番茄": r"小番茄|圣女|千禧|番茄酱", "小白菜": r"大白菜|娃娃菜|菜苔|速冻", "大白菜": r"娃娃|小白菜|圆白菜",
    "红薯": r"粉条|粉丝|红薯粉|蜜薯干|薯片", "香菇": r"干香菇|香菇干|香菇酱|包子|素菜包|冻干|香菇丸",
    "黄瓜": r"小黄瓜|乳瓜|腌|即食", "香蕉": r"脆皮|冻|香蕉干|香蕉片|香蕉泥|香蕉味|果汁",
    "莲藕": r"清水|藕片|藕带|藕尖|酸辣|藕丁|藕粉", "三黄鸡": r"熟|卤|烤|鸡块|分割",
    "五花肉": r"烟熏|腊|卤|红烧|肉丝|后上肉/后腿肉", "米粉": r"糯米粉|粘米粉|婴|即食|蒸肉米粉|干米粉",
    "河粉": r"调味|即食|干河粉", "玉米": r"玉米粒|玉米笋|玉米面|玉米粉|玉米油",
    "大蒜叶": r"蒜薹|蒜苔|蒜苗种", "恒春春卷": r"春卷皮", "桃汁1L": r"茶饮|洗洁精|浓缩|香精|糖浆",
    "大馒头": r"小馒头|奶香|花卷", "细面条（临时采买）": r"挂面|方便|熟面|油面",
}


def compatible_name(store,line,title):
    query=line["query"]
    candidate=norm(title)
    if title_issue(line,title,store) or re.search(AVOID.get(query,r"\b\B"),candidate):
        return False
    if query in VARIETIES:
        return bool(re.search(VARIETIES[query][1],candidate))
    return matches(dict(line,best_effort=True,usb_no_grade=True),title,"")


def compatible_size(store,line,row):
    if not compatible_name(store,line,row.title):
        return None
    try:
        if not _weight_matches({"name":row.title,"spec":row.spec},line):
            return None
        return package_size(row,line)
    except (Review,ValueError):
        return None


def history(db,store):
    previous=db.execute("""SELECT r.data FROM agent_reconciliation r JOIN agent_tasks t ON r.source=t.source
        WHERE t.store=? AND t.phase='已完成' AND r.confirmed IS NOT NULL
        ORDER BY r.confirmed DESC LIMIT 8""",(store["app"],))
    bought={}
    for raw, in previous:
        for line in json.loads(raw)["lines"]:
            bought.setdefault(line["code"],set()).update(a["name"] for a in line["allocations"])
    return bought


def best_selection(candidates,needed,unit,prior=()):
    """Compare bounded exact and near-exact whole packs, with historical purchases and sales."""
    found={}
    for row in candidates:
        size=Fraction(row["size_per_sale"])
        remaining=row["remaining"]
        if not 0<size or remaining<1:
            continue
        key=(norm(row["title"]),norm(row["supplier"]),package_label(row["spec"]))
        offer=(row,size,remaining)
        if key not in found or Decimal(row["price"])<Decimal(found[key][0]["price"]):
            found[key]=offer
    offers=list(found.values())
    if not offers:
        return []
    options=[]
    high=max(row["sales"] for row,_,_ in offers)
    ceiling=needed*(Fraction(5,4) if unit=="斤" else Fraction(1))

    def keep(parts):
        if any(not 0<count<=cap for (_,_,cap),count in parts):
            return
        supplied=sum(size*count for (_,size,_),count in parts)
        if not needed<=supplied<=ceiling:
            return
        cost=sum(Decimal(row["price"])*count for (row,_,_),count in parts)
        weak=sum(size*count for (row,size,_),count in parts if row["sales"]*5<high)
        familiar=sum(size*count for (row,size,_),count in parts
                     if row["recent"] or any(same_title(row["title"],title) for title in prior))
        options.append((supplied,weak,cost,familiar,parts))

    for row in offers:
        keep([(row,ceil(needed/row[1]))])
    for first,second in combinations(offers,2):
        for a,b in ((first,second),(second,first)):
            for count in range(1,min(a[2],ceil(needed/a[1])-1,24)+1):
                keep([(a,count),(b,ceil((needed-a[1]*count)/b[1]))])
    if not options:
        return []
    supplied=min(v[0] for v in options)
    eligible=[v for v in options if v[0]==supplied]
    weak=min(v[1] for v in eligible)
    eligible=[v for v in eligible if v[1]==weak]
    floor=min(v[2] for v in eligible)
    preferred=[v for v in eligible if v[3] and v[2]<=floor*Decimal("1.15")]
    chosen=min(preferred or eligible,key=lambda v:(v[2],len(v[4]),sum(n for _,n in v[4])))
    return [{"id":row["id"],"count":count} for (row,_,_),count in chosen[4]]


def _use_existing(session,codes):
    available=[]
    for row in session.baseline:
        if row.sku in session.retained():
            continue
        offer=OfferRow(row.name,row.spec,row.price,"月售0",row.supplier,"",-1,None)
        matches=[]
        for code,line in session.lines.items():
            if not session._saved(code) and (size:=compatible_size(session.store,line,offer)):
                matches.append((code,size))
        if len(matches)==1 and matches[0][0] in codes:
            available.append((row.sku,*matches[0]))
    session.retain(available)


def buy(host,order,day,app="",*,items=(),use_existing=False,report=lambda *_:None):
    task=start(host,order,day,app)
    if task["phase"] in {"等待人工付款","已完成"}:
        return {"order":order,"phase":task["phase"],"items":[]}
    session=OrderSession(host,order)
    session.editable()
    codes=tuple(dict.fromkeys(items)) if items else tuple(session.lines)
    require(set(codes)<=set(session.lines),"指定品项不属于本单")
    session.recover()
    if use_existing:
        _use_existing(session,codes)
    session.shop.to_home()
    session.live_search=True
    previous=history(host.db,session.store)
    results=[]
    for code in codes:
        line=session.lines[code]
        requested=Fraction(line["qty"])
        remaining=requested-session.retained_quantity(code)
        if remaining<=0:
            results.append(dict(code=code,name=line["query"],state="原车足量"))
            continue
        saved=session._saved(code)
        if (progress:=session.ledger.get(session.key(code))) and progress.done:
            results.append(dict(code=code,name=line["query"],state="已加购"))
            continue
        note="前排结果没有核实到满足数量的同品规格"
        last_offers=[]
        try:
            selection=None
            if not saved:
                first=VARIETIES.get(line["query"],(line["query"],))[0]
                for term in dict.fromkeys((first,line["query"])):
                    usable=lambda title:compatible_name(session.store,line,title)
                    quoted=session.quote(code,term,quick=True,usable=usable)["candidates"]
                    last_offers=quoted
                    candidates=[]
                    for row in quoted:
                        if not (size:=compatible_size(session.store,line,row_from_data(row))):
                            continue
                        old=[r for r in session.baseline if session._matches_row(row,r)]
                        if old and (len(old)!=1 or session.retained().get(old[0].sku)!=(code,size)):
                            continue
                        if row["size_per_sale"]!=str(size):
                            continue
                        limit=400 if row["limit"] is None else row["limit"]
                        candidates.append(row | {"remaining":limit-sum(r.count for r in old)})
                    selection=best_selection(candidates,remaining,line["unit"],previous.get(code,()))
                    if selection:
                        break
                if not selection:
                    results.append(dict(code=code,name=line["query"],state="待补",reason=note,candidates=last_offers[:12]))
                    continue
            result=session.add(code,selection)
            session.live_search=True
            results.append(result | {"state":"已加购"})
            report("add",line["name"]+" 已加购并读回")
        except Review as exc:
            results.append(dict(code=code,name=line["query"],state="待核对",reason=str(exc)))
            if any((p:=session.ledger.get(session.key(c))) and p.pending for c in session.lines):
                break
            session.live_search=False
    processed={v["code"] for v in results}
    results.extend(dict(code=code,name=session.lines[code]["query"],state="待继续") for code in codes if code not in processed)
    covered=sum(r["state"] in {"原车足量","已加购"} for r in results)
    return dict(order=order,store=session.store["app"],covered=covered,total=len(codes),items=results)

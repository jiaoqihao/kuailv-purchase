"""按页面明确标出的每包装件数核验替代。独立于重量和购物车销售份数。"""
from dataclasses import dataclass
from fractions import Fraction
import re
import unicodedata


INNER = r"个只枚颗粒支条片根块张"
OUTER = r"包袋盒板箱件瓶桶罐组筐提"
RANGE = r"(?<![\d.])([1-9]\d{0,5})(?:[-~至到—–]([1-9]\d{0,5}))?([" + INNER + "])"
TARGET = re.compile(r"([1-9]\d{0,5})([" + INNER + r"])(?:装)?/([" + OUTER + r"])")
LABEL = re.compile(r"(?:单|每|一)([" + OUTER + "])(?:内含|含|约有|有|装|共|约|大约|:)*" + RANGE + r"(?:左右|上下)?")
DESCRIBED = re.compile(RANGE + r"(?:装)?/([" + OUTER + r"])")
FREE = re.compile(RANGE + r"(?:装)?(?:$|[×*x(,)】\]])")
_WEIGHT = {"斤": 500, "市斤": 500, "克": 1, "公克": 1, "g": 1,
           "kg": 1000, "千克": 1000, "公斤": 1000}
_WEIGHT_UNIT = "|".join(sorted(_WEIGHT, key=len, reverse=True))
_MASS = (rf"(?<![\d.])(?:(?P<lo>\d+(?:\.\d+)?)(?P<lo_unit>{_WEIGHT_UNIT})?[-~至到—–])?"
         rf"(?P<hi>\d+(?:\.\d+)?)(?P<unit>{_WEIGHT_UNIT})")
_WEIGHT_PER_PIECE = re.compile(_MASS + rf"(?:左右)?/(?P<piece>[{INNER}])(?!起|以上|以下)", re.I)
_PIECE_WEIGHT = re.compile(rf"(?:单|每|一)(?P<piece>[{INNER}])(?:净重|重|约|:)*" + _MASS
                           + r"(?:左右|上下)?(?![\d.\-~至到—–]|左右|上下|起|以上|以下)", re.I)


def compact(value):
    return "".join(unicodedata.normalize("NFKC",value or "").split())


def same_outer(a,b):
    return a==b or {a,b}=={"袋","包"}


def pack_labels(frame, start, stop):
    """只接收标题下、首个规格报价前的独立包装说明。排除相邻商品及促销。"""
    result=[]
    for node in frame.nodes[start+1:stop]:
        value=compact(node.text)
        if value.startswith(("¥","￥","月销","特价","收起","选规格")):
            break
        if LABEL.fullmatch(value) or DESCRIBED.fullmatch(value) or piece_weight_label(value):
            result.append(value)
    return tuple(dict.fromkeys(result))


@dataclass(frozen=True)
class PieceCheck:
    conflict: str = ""
    warning: str = ""
    detail: str = ""


def check_pieces(line,title,spec,labels=()):
    requested=TARGET.fullmatch(compact(line.get("spec")))
    if not requested or not same_outer(requested[3],line.get("unit")):
        return PieceCheck()
    expected,_,unit=requested.groups()
    n=int(expected)
    evidence=[]
    for raw in (*labels,spec,title):
        text=compact(raw)
        matches=list(LABEL.finditer(text))
        if matches:
            for m in matches:
                if same_outer(unit,m[1]):
                    evidence.append((int(m[2]),int(m[3] or m[2]),m[0]))
            continue
        matches=list(DESCRIBED.finditer(text))
        if matches:
            for m in matches:
                if same_outer(unit,m[4]):
                    evidence.append((int(m[1]),int(m[2] or m[1]),m[0]))
            continue
        if not evidence and raw in (title,spec) and not re.search(r"赠|送|每满|限购|共计|整箱共|合计|单个重",text):
            # 例如“12枚×6盒”的 12 枚是每盒内装。外包装总件数无法反推单包。
            match=FREE.search(text)
            if match and not re.search(r"\d+["+OUTER+r"](?:装)?[(/×*x]",text[:match.start()]):
                evidence.append((int(match[1]),int(match[2] or match[1]),match[0].rstrip("×*x(,)]")))
    if not evidence:
        return PieceCheck(warning=f"原单 {requested[0]}，未核实每{unit}件数，不可根据重量推算")
    detail="、".join(dict.fromkeys(t for _,_,t in evidence))
    if any(hi<lo or hi*5<n*4 or lo*5>n*6 for lo,hi,_ in evidence):
        return PieceCheck(conflict=f"每{unit}件数冲突。原单 {requested[0]}，候选 {detail}，不按外包装数量替代",detail=detail)
    if any(lo!=n or hi!=n or any(w in t for w in ("约","左右","上下")) for lo,hi,t in evidence):
        return PieceCheck(warning=f"原单 {requested[0]}，候选 {detail}，请复核每{unit}件数差异",detail=detail)
    return PieceCheck(detail=detail)


def piece_weight_label(text):
    return bool(_WEIGHT_PER_PIECE.fullmatch(text) or _PIECE_WEIGHT.fullmatch(text))


def _weight_interval(match):
    unit = match["unit"].lower()
    low = Fraction(match["lo"] or match["hi"]) * _WEIGHT[(match["lo_unit"] or unit).lower()]
    high = Fraction(match["hi"]) * _WEIGHT[unit]
    return low, high


def piece_weight_issue(line, title, package, labels=()):
    """原单明确按单件重量区间选购时，整包重量不能代替单件重量。"""
    requested = next((m for field in (line.get("spec"), line.get("name"))
                      for m in _WEIGHT_PER_PIECE.finditer(compact(field)) if m["lo"]), None)
    if requested is None:
        return ""
    low, high = _weight_interval(requested)
    piece = requested["piece"]
    evidence = [m for text in (title, package, *labels)
                for rule in (_WEIGHT_PER_PIECE, _PIECE_WEIGHT)
                for m in rule.finditer(compact(text)) if m["piece"] == piece]
    if not evidence:
        return f"原单要求 {requested[0]}，未核实单{piece}重量，请查看详情或换款"
    for match in evidence:
        actual_low, actual_high = _weight_interval(match)
        if not low <= actual_low <= actual_high <= high:
            return f"单{piece}重量不符：原单 {requested[0]}，候选 {match[0]}"
    return ""

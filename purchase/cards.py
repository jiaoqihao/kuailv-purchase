"""Read candidate products from the visible, ordered 快驴 TextView labels."""
from dataclasses import dataclass
from decimal import Decimal
import re

from .matching import Offer


@dataclass(frozen=True)
class Card:
    title: str
    spec: str
    price: Decimal | None  # yuan per complete pack, never the comparison rate
    size: Decimal | None
    unit: str
    bought: bool
    reason: str
    grade: int = 0
    sales: int = 0
    quality: str = ""
    purchase_label: str = ""

    def as_offer(self, sku: str, approved: bool = False) -> Offer:
        if self.reason or self.price is None or self.size is None or not self.unit:
            raise ValueError(self.reason or "商品规格或包价不完整")
        if not sku.strip():
            raise ValueError("缺少商品编号")
        return Offer(sku.strip(), self.title, self.unit, self.size, self.price,
                     bought=self.bought, approved=approved)


@dataclass(frozen=True)
class CardLocation:
    """Indices refer to the original labels, including empty or background nodes."""
    card: Card
    name: str
    supplier: str
    title_index: int
    spec_index: int
    end_index: int


_NUMBER = r"[0-9]{1,7}(?:\.[0-9]{1,4})?"
_UNIT = r"市斤|斤|千克|公斤|公克|克|kg|g|件|箱|瓶|袋|个|包|盒|桶|罐|份|枚|只"
PACK_UNIT = r"袋|包|盒|箱|桶|瓶|罐|件|份"
_SIZE = re.compile(rf"({_NUMBER})\s*({_UNIT})", re.I)
_PACK = re.compile(rf"({_NUMBER})\s*({_UNIT})\s*(?:/\s*|[x×*]\s*([1-9]\d{{0,4}})\s*)({PACK_UNIT})", re.I)
_MULTI = re.compile(rf"{_NUMBER}\s*(?:{_UNIT})(?:\s*[x×*/]\s*{_NUMBER}\s*(?:{_UNIT}))+", re.I)
_SALES = re.compile(r"月售\s*\d+(?:\.\d+)?[万千]?\+?")
_BADGE = re.compile(
    r"去毛叶|大小均匀|紧实|松散|不?带泡沫网|圆球形|扁球形|尖形|尖货|精选|新土豆|黄皮黄心土豆|内蒙|山东|本地|不含土|含土\d+%以下|大小偏差[<≤]\d+%|"
    r"\d+(?:-\d+)?两(?:起|以下)?|快递送·\d+-\d+日达|去叶|带叶|去泥|带泥|带根|去根|水洗|净菜|\ue066|食堂菜|"
    r"带刺|不带刺|袋装|散装|中码|国产|特级|一级|二级|大|中|小|超低客诉·口碑好货|"
    r"破损率[<≤]\d+%|[\d.]+个≤每斤[＜<][\d.]+个|单果约\d+g起?|回购第\d+·.+|长短均匀|微弯|"
    r"销量第\d+.*|(?:超)?\d+[+%]?门店常回购|普通|优质|精品|大小不均|非水洗|"
    r"瑕疵率\s*[<≤]?\s*\d+%|长?\d+(?:\.\d+)?(?:-\d+(?:\.\d+)?)?cm(?:以上|以下)?|"
    r"不区分|基地直采|白头|粗细不均|中&细|回购率超\d+%同类品|无杂色|弯曲|长短不均|辣|"
    r"单包约\d+个|单个约\d+(?:-\d+)?g|(?:非)?真空|原味|圆形|熟面|"
    r"软|适中|有嚼劲|仅剩[1-9]\d{0,4}(?:袋|包|件|箱|组)|"
    r"非散装|是|否|即食|非即食|不即食|香辣|微辣|中辣|特辣|蒜香|五香|素|荤|品牌直采|"
    r"[\"“]工厂直营[，,]老面更筋道[\"”]", re.I
)
_RANGE = re.compile(rf"[¥￥]({_NUMBER}(?:[-~至]{_NUMBER})?(?:/({_UNIT}))?)", re.I)
_MINE = {"买过", "我买过", "最近买过", "昨天买过", "今天买过", "前天买过", "本店买过"}


def purchase_label(labels):
    hits = {re.sub(r"\s+", "", text) for text in labels} & _MINE
    return "最近买过" if "最近买过" in hits else min(hits, default="")
_OUT = {"缺货", "已售罄", "无货", "暂时售罄", "售罄", "已下架", "补货中"}
_BUTTONS = {"加入购物车", "加入采购车", "加购", "增加", "减少", "+", "＋", "−", "－", "-"}
_PRICE = re.compile(rf"[¥￥]\s*({_NUMBER})(?:\s*/\s*({_UNIT}))?", re.I)
_RATE = re.compile(rf"/\s*({_UNIT})", re.I)
_TOTAL = re.compile(rf"共\s*[¥￥]\s*({_NUMBER})")
_OFFER_NOTE = re.compile(r"不满意免费退|满\d+赠[^¥]{1,25}|同品.+低价|特价(?:限\d+.)?|尝鲜价|仅剩\d+.|秒杀限\d+.|"
                         r"¥[\d.]+/\w+|\d+件满(?:折|减)后¥[\d.]+|满[\d.]+(?:减[\d.]+|件[\d.]+折)")
_PRIVATE = re.compile(
    r"地址|收货|收件|电话|手机|联系人|配送至|定位|门牌|街道|单元|号楼|"
    r"[路街巷弄]\s*\d|\d+\s*[号室栋幢]|(?:\d[\s*-]*){7}|\d{3}\*{3,}"
)
_GRADES = {"普通", "优质", "尖货", "食堂菜", "精品", "精选"}


def _is_title(text: str) -> bool:
    return (
        1 < len(text) <= 80
        and re.search(r"[\u4e00-\u9fff]", text) is not None
        and text not in {"同行都在买", "购物车", "切换门店", "首页", "搜索", "加入购物车",
                         "进店", "常买清单", "全部规格", "选规格", "帮我挑", "筛选"}
        and not _PRIVATE.search(text)
        and text not in _OUT | _BUTTONS
        and not any(mark in text for mark in ("¥", "￥", "月售", "回购", "买过"))
        and not _SIZE.fullmatch(text) and not _PACK.fullmatch(text) and not _MULTI.fullmatch(text)
    )


def _read_price(fields: list[str], size: Decimal | None, unit: str) -> tuple[Decimal | None, str]:
    """Parse the first displayed price only, never a later discount or reference price."""
    if not fields:
        return None, "缺少包价"
    label = fields.pop(0)
    if label in {"¥", "￥"} and fields:
        label += fields.pop(0)
    match = _PRICE.fullmatch(label)
    if not match or Decimal(match[1]) <= 0:
        return None, "包价无法识别"
    amount = Decimal(match[1])
    basis = match[2]
    if fields and fields[0].startswith("/"):
        rate = _RATE.fullmatch(fields.pop(0))
        if not rate or basis:
            return None, "计价单位需复核"
        basis = rate[1]
    if fields and fields[0].startswith("共"):
        total = _TOTAL.fullmatch(fields.pop(0))
        if not total or Decimal(total[1]) <= 0:
            return None, "总价需复核"
        return Decimal(total[1]), ""
    if basis and (size != 1 or basis.lower() != unit):
        return None, "仅有单位价，需核对整包总价"
    return amount, ""


def _active_range(labels: list[str]) -> tuple[int, int]:
    """A search overlay can expose the entire home screen behind its own labels."""
    if "综合排序" not in labels:
        return 0, len(labels)
    start = labels.index("综合排序") + 1
    if "筛选" in labels[start:start + 8]:
        start = labels.index("筛选", start) + 1
    elif "销量" in labels[start:start + 4] and "价格" in labels[start:start + 6]:
        start = labels.index("价格", start) + 1
    else:
        return 0, 0
    seen_sales = False
    for end in range(start, len(labels)):
        if _SALES.fullmatch(labels[end]):
            seen_sales = True
        if labels[end] in {"帮我挑", "首页", "常买清单", "综合排序", "全部", "商品分类", "筛选"}:
            # A brand sidebar after the filter row can contain its own "全部"; it is not an end marker.
            if labels[end] == "全部" and not seen_sales:
                continue
            return start, end
    return start, len(labels)


def _supplier(labels: list[str], start: int) -> tuple[str, int]:
    # The supplier is immediately before 进店 and must belong to this card.
    for i in range(start, min(start + 10, len(labels))):
        if (_SALES.fullmatch(labels[i]) or "\ue000" <= labels[i][0] <= "\uf8ff"
                or re.fullmatch(r"全部\d+个供应商报价", labels[i])):
            break
        if labels[i] == "进店":
            if i > start and _is_title(labels[i - 1]):
                return labels[i - 1], i
            break
    return "", start


def brand_label(name):
    # 括号内的品牌仅作为同款识别标识，不推断实际的结算商户。
    match = re.match(r"^[(（]([\u4e00-\u9fff]{2,10})[)）].+ (?:普通|优质|尖货)$",name)
    return f"({match[1]})" if match else ""


def monthly_sales(text: str) -> int:
    value = text.removeprefix("月售").strip().rstrip("+")
    factor = {"万":10000, "千":1000}.get(value[-1],1)
    return int(Decimal(value.rstrip("万千"))*factor)


def pack_measurement(spec: str, *, allow_multi=False) -> tuple[Decimal | None, str, str] | None:
    if parsed := _SIZE.fullmatch(spec):
        size = Decimal(parsed[1])
        return size, parsed[2].lower(), "" if size > 0 else "包装数量需复核"
    if parsed := _PACK.fullmatch(spec):
        if not allow_multi and parsed[3] not in (None, "1") and parsed[2] not in {"个", "只", "枚"}:
            return None, "", "多重包装规格需复核"
        return Decimal(parsed[3] or 1), parsed[4], "" if Decimal(parsed[1]) > 0 else "包装数量需复核"
    if _MULTI.fullmatch(spec):
        return None, "", "多重包装规格需复核"
    return None


def title_index(labels, i):
    """完整报价和折叠卡片使用同一个标题边界，防止把单独的等级徽标当成相邻商品。"""
    left = i - 1
    while left >= 0 and (labels[left] in _MINE | _OUT or _BADGE.fullmatch(labels[left])):
        left -= 1
    # 商品标题有独立的等级后缀时，用可见等级徽标确认标题归属。
    # 这样在标题与月售之间出现新属性时，属性不会被当成品名。
    if left >= 0 and labels[left].split()[-1] not in _GRADES:
        for j in range(left - 1, max(left - 7, -1), -1):
            if labels[j] in {"进店", "收起", "选规格"} or _SALES.fullmatch(labels[j]):
                break
            parts = labels[j].rsplit(maxsplit=1)
            if len(parts) == 2 and parts[1] in _GRADES and parts[1] in labels[j + 1 : i]:
                left = j
                break
    return left


def locate_cards(texts: tuple[str, ...]) -> list[CardLocation]:
    """Resolve the supplier, title and each price row within the active results."""
    entries = [(i, text.strip()) for i, text in enumerate(texts) if text.strip()]
    start, stop = _active_range([text for _, text in entries])
    entries = entries[start:stop]
    labels = [text for _, text in entries]
    cards = []
    for i, text in enumerate(labels):
        if not _SALES.fullmatch(text):
            continue
        left, right = title_index(labels,i), i+1
        if left < 0 or not _is_title(labels[left]):
            continue
        while right < len(labels) and (labels[right] in _MINE | _OUT or _BADGE.fullmatch(labels[right])
                or labels[right] in {"切块", "不切块", "无白霜", "整颗贴标", "地冬瓜"}
                or (len(labels[right])>=2 and labels[right] in labels[left] and not _SIZE.fullmatch(labels[right]))
                or (labels[right].endswith("苹果") and "红富士" in labels[left])):
            right += 1
        if right >= len(labels):
            continue
        marked = _GRADES.intersection(labels[left:right]) | _GRADES.intersection(labels[left].split()[-1:])
        quality = next(iter(marked)) if len(marked)==1 else ""
        sales = monthly_sales(text)
        # Separate display nodes can hold the currency, range and price unit.
        # Without selecting a concrete pack these are not actionable prices.
        if "选规格" in labels[right:right+4]:
            end = labels.index("选规格", right, right + 4)
            interval = _RANGE.fullmatch("".join(labels[right:end]))
            if interval:
                supplier, last = _supplier(labels, end + 1)
                if labels[end+1:end+2] == ["自营"]:
                    supplier, last = "自营", end+1
                name = labels[left]
                title = f"{name}（{supplier}）" if supplier else name
                bought = any(label in _MINE for label in labels[max(0,left-1):right])
                reason = "商品缺货" if _OUT.intersection(labels[left:last]) else "请点选规格，确认包装数量和整包总价"
                card = Card(title, interval[1], None, None, (interval[2] or "").lower(), bought, reason, sales=sales, quality=quality)
                cards.append(CardLocation(card, name, supplier, entries[left][0],
                                          entries[end][0], entries[min(last, len(entries)-1)][0]))
                continue
        # Expanded cards share a supplier after all the consecutive pack prices.
        # Consume each price once and only continue at an adjacent specification.
        variants = []
        self_sold = {}
        familiar = purchase_label(labels[max(0,left-1):right])
        bought = bool(familiar)
        while right < len(labels):
            spec = labels[right]
            measurement = pack_measurement(spec)
            if measurement is None:
                break
            size, unit, reason = measurement
            pos = right + 1
            while pos < len(labels) and labels[pos] in _MINE:
                pos += 1
            end = min(pos + 4, len(labels))
            fields = labels[pos:end]
            price, problem = _read_price(fields, size, unit)
            history = purchase_label([familiar, *labels[right+1:pos]])
            variants.append((right, spec, price, size, unit, history, reason or problem))
            right = end - len(fields)
            if price is None:
                break
            # 加购后份数和参考单价可能交错显示。
            while right < len(labels):
                label = labels[right]
                if (_OFFER_NOTE.fullmatch(label) or label in _BUTTONS or label.isdigit()
                        or re.fullmatch(r"(?:数量[：:]?|[×xX])\d+", label)):
                    right += 1
                elif label == "自营" and labels[right+1:right+2] != ["进店"]:
                    self_sold[variants[-1][0]] = right
                    right += 1
                else:
                    break
        if variants:
            if labels[right:right+1] == ["更多规格"]:
                supplier, last = _supplier(labels, right + 1)
                card = Card(labels[left], "", None, None, "", bought, "请点选规格，确认完整包装列表",
                            sales=sales, quality=quality)
                cards.append(CardLocation(card, labels[left], supplier, entries[left][0],
                                          entries[right][0], entries[min(last, len(entries)-1)][0]))
                continue
            supplier, last = _supplier(labels, right)
            # 品牌商户在部分移动端只显示于标题，不把相邻商品的店名当成供应商。
            if not supplier and labels[right:right+1] == ["收起"]:
                supplier, last = brand_label(labels[left]), right
            name = labels[left]
            out = _OUT.intersection(labels[left:max(right, last)])
            attrs = labels[left:variants[0][0]]
            grade = 2 if any(t in {"特级","精品","优质","一级"} or t.endswith((" 优质"," 精品"))
                             for t in attrs) else 1 if "超低客诉·口碑好货" in attrs else 0
            for index, spec, price, size, unit, history, reason in variants:
                vendor, end = ("自营", self_sold[index]) if index in self_sold else (supplier, last)
                title = f"{name}（{vendor}）" if vendor else name
                card = Card(title, spec, price, size, unit, bool(history), "商品缺货" if out else reason,
                            grade, sales, quality, history)
                cards.append(CardLocation(card, name, vendor, entries[left][0],
                                          entries[index][0], entries[min(end, len(entries)-1)][0]))
    return cards


def read_cards(texts: tuple[str, ...]) -> list[Card]:
    return [item.card for item in locate_cards(texts)]

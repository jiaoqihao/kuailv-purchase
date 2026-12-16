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
_SIZE = re.compile(rf"({_NUMBER})\s*({_UNIT})", re.I)
_MULTI = re.compile(rf"{_NUMBER}\s*(?:{_UNIT})(?:\s*[x×*/]\s*{_NUMBER}\s*(?:{_UNIT}))+", re.I)
_SALES = re.compile(r"月售\s*\d+(?:\.\d+)?[万千]?\+?")
_BADGE = re.compile(
    r"去毛叶|大小均匀|紧实|松散|不?带泡沫网|圆球形|扁球形|尖形|尖货|精选|新土豆|黄皮黄心土豆|内蒙|山东|本地|不含土|含土\d+%以下|大小偏差[<≤]\d+%|"
    r"\d+(?:-\d+)?两(?:起|以下)?|快递送·\d+-\d+日达|去叶|带叶|去泥|带泥|带根|去根|水洗|净菜|\ue066|食堂菜|"
    r"带刺|不带刺|袋装|散装|中码|国产|特级|一级|二级|大|中|小|超低客诉·口碑好货|"
    r"破损率[<≤]\d+%|[\d.]+个≤每斤[＜<][\d.]+个|单果约\d+g起?|回购第\d+·.+|长短均匀|微弯|"
    r"销量第\d+.*|(?:超)?\d+[+%]?门店常回购|普通|优质|精品|大小不均|非水洗|"
    r"瑕疵率\s*[<≤]?\s*\d+%|长\d+(?:\.\d+)?(?:-\d+(?:\.\d+)?)?cm(?:以上|以下)?", re.I
)
_RANGE = re.compile(rf"[¥￥]({_NUMBER}(?:[-~至]{_NUMBER})?/({_UNIT}))", re.I)
_MINE = {"买过", "我买过", "最近买过", "昨天买过", "今天买过", "前天买过", "本店买过"}
_OUT = {"缺货", "已售罄", "无货", "暂时售罄", "售罄", "已下架", "补货中"}
_BUTTONS = {"加入购物车", "加入采购车", "加购", "增加", "减少", "+", "＋", "−", "－", "-"}
_PRICE = re.compile(rf"[¥￥]\s*({_NUMBER})(?:\s*/\s*({_UNIT}))?", re.I)
_RATE = re.compile(rf"/\s*({_UNIT})", re.I)
_TOTAL = re.compile(rf"共\s*[¥￥]\s*({_NUMBER})")
_OFFER_NOTE = re.compile(r"满\d+赠[^¥]{1,25}|同品.+低价|特价(?:限\d+.)?|尝鲜价|仅剩\d+.|秒杀限\d+.|"
                         r"¥[\d.]+/\w+|\d+件满(?:折|减)后¥[\d.]+|满[\d.]+(?:减[\d.]+|件[\d.]+折)")
_PRIVATE = re.compile(
    r"地址|收货|收件|电话|手机|联系人|配送至|定位|门牌|街道|单元|号楼|"
    r"[路街巷弄]\s*\d|\d+\s*[号室栋幢]|(?:\d[\s*-]*){7}|\d{3}\*{3,}"
)


def _is_title(text: str) -> bool:
    return (
        1 < len(text) <= 80
        and re.search(r"[\u4e00-\u9fff]", text) is not None
        and text not in {"同行都在买", "购物车", "切换门店", "首页", "搜索", "加入购物车",
                         "进店", "常买清单", "全部规格", "选规格", "帮我挑", "筛选"}
        and not _PRIVATE.search(text)
        and text not in _OUT | _BUTTONS
        and not any(mark in text for mark in ("¥", "￥", "月售", "回购", "买过"))
        and not _SIZE.fullmatch(text) and not _MULTI.fullmatch(text)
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
    if "筛选" not in labels[start:]:
        return 0, 0
    start = labels.index("筛选", start) + 1
    for end in range(start, len(labels)):
        if labels[end] in {"帮我挑", "首页", "常买清单", "综合排序", "全部", "商品分类", "筛选"}:
            return start, end
    return start, len(labels)


def _supplier(labels: list[str], start: int) -> tuple[str, int]:
    # The supplier is immediately before 进店 and must belong to this card.
    for i in range(start, min(start + 10, len(labels))):
        if _SALES.fullmatch(labels[i]) or "\ue000" <= labels[i][0] <= "\uf8ff":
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
        left, right = i - 1, i + 1
        while left >= 0 and (labels[left] in _MINE | _OUT or _BADGE.fullmatch(labels[left])):
            left -= 1
        if left < 0 or not _is_title(labels[left]):
            continue
        while right < len(labels) and (labels[right] in _MINE | _OUT or _BADGE.fullmatch(labels[right])
                or (len(labels[right])>=2 and labels[right] in labels[left] and not _SIZE.fullmatch(labels[right]))
                or (labels[right].endswith("苹果") and "红富士" in labels[left])):
            right += 1
        if right >= len(labels):
            continue
        tags = {"普通","优质","尖货","食堂菜","精品","精选"}
        marked = tags.intersection(labels[left:right]) | tags.intersection(labels[left].split()[-1:])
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
                card = Card(title, interval[1], None, None, interval[2].lower(), bought, reason, sales=sales, quality=quality)
                cards.append(CardLocation(card, name, supplier, entries[left][0],
                                          entries[end][0], entries[min(last, len(entries)-1)][0]))
                continue
        # Expanded cards share a supplier after all the consecutive pack prices.
        # Consume each price once and only continue at an adjacent specification.
        variants = []
        self_sold = []
        bought = any(label in _MINE for label in labels[max(0,left-1):right])
        while right < len(labels):
            spec = labels[right]
            parsed = _SIZE.fullmatch(spec)
            if parsed:
                size, unit = Decimal(parsed[1]), parsed[2].lower()
                reason = "" if size > 0 else "包装数量需复核"
            elif _MULTI.fullmatch(spec):
                size, unit, reason = None, "", "多重包装规格需复核"
            else:
                break
            pos = right + 1
            while pos < len(labels) and labels[pos] in _MINE:
                pos += 1
            end = min(pos + 4, len(labels))
            fields = labels[pos:end]
            price, problem = _read_price(fields, size, unit)
            variants.append((right, spec, price, size, unit, bought or pos > right + 1, reason or problem))
            right = end - len(fields)
            if price is None:
                break
            # A stepper replaces the add icon after the first tap.
            while right < len(labels) and (labels[right] in _BUTTONS or labels[right].isdigit()
                                            or re.fullmatch(r"(?:数量[：:]?|[×xX])\d+", labels[right])):
                right += 1
            while right < len(labels) and _OFFER_NOTE.fullmatch(labels[right]):
                right += 1
            if right < len(labels) and labels[right] == "自营" and labels[right+1:right+2] != ["进店"]:
                self_sold.append(right)
                right += 1
        if variants:
            supplier, last = _supplier(labels, right)
            # 品牌商户在部分移动端只显示于标题，不把相邻商品的店名当成供应商。
            if not supplier and labels[right:right+1]==["收起"] :
                supplier=brand_label(labels[left])
            if self_sold:
                supplier = "自营" if len(self_sold) == len(variants) else ""
                last = self_sold[-1]
            name = labels[left]
            title = f"{name}（{supplier}）" if supplier else name
            out = _OUT.intersection(labels[left:last])
            attrs = labels[left:variants[0][0]]
            grade = 2 if any(t in {"特级","精品","优质","一级"} or t.endswith((" 优质"," 精品"))
                             for t in attrs) else 1 if "超低客诉·口碑好货" in attrs else 0
            for index, spec, price, size, unit, history, reason in variants:
                card = Card(title, spec, price, size, unit, history, "商品缺货" if out else reason, grade, sales, quality)
                cards.append(CardLocation(card, name, supplier, entries[left][0],
                                          entries[index][0], entries[min(last, len(entries)-1)][0]))
    return cards


def read_cards(texts: tuple[str, ...]) -> list[Card]:
    return [item.card for item in locate_cards(texts)]

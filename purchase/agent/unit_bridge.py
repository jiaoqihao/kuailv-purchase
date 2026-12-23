"""从门店、内装和明确件数换算单位。仅供选购的估算不进入实购凭据。"""
from fractions import Fraction
import re

from ..checkout import require
from ..piece_counts import compact
from .packaging import nstr, parse_package, WEIGHTS


def size_text(size):
    """每袋可能刚好是 1/6 箱，按实购袋数相乘后才转换成商龙小数。"""
    denominator = size.denominator
    for factor in (2, 5):
        while denominator % factor == 0:
            denominator //= factor
    return nstr(size) if denominator == 1 else str(size)


def carton_size(pack, line, store, title=""):
    """仅在原单明确外箱、内装数量及单包重量时，按门店核对不同的外包装。"""
    unit = line["unit"]
    if unit not in {"箱", "件"}:
        return None
    spec = compact(line.get("spec")).lower()
    region = ""
    # 多地并列的原规格必须由原单门店唯一选中，不能按实购重量反推地区。
    if "," in spec and re.match(r"^[一-龥]+[0-9]", spec):
        variants = [re.fullmatch(r"([一-龥]+)([0-9].*)", part) for part in spec.split(",")]
        require(all(variants), "原单地区包装不完整，请核对各地规格")
        matches = [v for v in variants if any(compact(store.get(k)).startswith(v[1])
                                              for k in ("org", "app", "warehouse"))]
        require(len(matches) == 1, "无法按门店唯一确定原单包装，请核实地区")
        region, spec = matches[0].groups()
    counted = re.fullmatch(rf"([1-9]\d{{0,5}})([袋盒包瓶罐])/{unit}", spec)
    if counted:
        number, inner = counted.groups()
        pieces = pack.amounts.get(inner)
        require(pieces and not pack.single,
                f"销售包装未明示{inner}数，无法按原单每{unit}{number}{inner}换算")
        size = pieces / int(number)
        if pack.amounts.get(unit) == size:
            return size, ""
        return size, f"销售包装每份{pieces}{inner}，按原单每{unit}{number}{inner}折算"
    # 800g/袋，一箱6袋 或 0.5kg/盒10盒/件。
    head = r"([0-9]+(?:\.[0-9]+)?(?:kg|g|克|千克|公斤|斤))/([袋盒包])"
    match = (re.fullmatch(head + rf",一{unit}([1-9][0-9]{{0,5}})\2", spec) or
             re.fullmatch(head + rf"([1-9][0-9]{{0,5}})\2/{unit}", spec))
    if not match:
        return None
    weight, inner, n = match.groups()
    expected = parse_package(f"{weight}×{n}{inner}/{unit}")
    note = f"按{region}原单每{unit}{n}{inner}、每{inner}{weight}换算"
    # 列表可只写重量，标题必须指明同样的内包装。不能把不同规格的箱当成散盒。
    if pack.outer in {"", inner, "组"} and not pack.single:
        units = pack.amounts.get(inner)
        if not units and set(pack.amounts) <= WEIGHTS.keys():
            label = re.findall(r"(?<![约近~至\d.])(\d+(?:\.\d+)?(?:kg|g|克|千克|公斤|斤))/"+inner,
                               compact(title).lower())
            if len(label) == 1 and parse_package(label[0]).convert("g") == expected.convert("g") / int(n):
                units = 1
        if units and units < int(n) and int(n) % units == 0 and pack.convert("g")/units == expected.convert("g")/int(n):
            return units / Fraction(n), note + f"，每份{int(units)}{inner}"
    require(pack.amounts.get(inner) == int(n) and pack.convert("g") == expected.convert("g"),
            f"包装 {pack.source} 与{region}原规格 {spec} 的内装数量或总重不符")
    return Fraction(1), note


def single_weight(pack):
    return (not pack.single and pack.pieces == 1 and pack.outer in {"", "袋", "包"}
            and bool(WEIGHTS.keys() & pack.amounts.keys())
            and set(pack.amounts) <= WEIGHTS.keys() | {pack.outer})


def single_bag(pack):
    """已知净重的单份，或只写一袋、一包的销售规格。"""
    return single_weight(pack) or (not pack.single and pack.pieces == 1 and
                                   pack.amounts in ({"袋": 1}, {"包": 1}))


def piece_count(pack, title, labels=(), *, planning=False):
    """单袋按本商品件数换算。详情或近似个数仅供付款前参考。"""
    if not single_bag(pack):
        return None
    counts = set()
    estimated = False
    for value in [title, *labels]:
        text = compact(value)
        if not re.search(r"\d个", text):
            continue
        if re.search(r"赠|送|每满|限购|多种|随机|[~至到—–-]\d+个|或|[0-9]个起", text):
            return None
        numbers = re.findall(r"(?<![.\d])([1-9]\d{0,5})个", text)
        if (len(numbers) != 1 or not re.search(
                r"(?:[单每一][袋包](?:内含|含|装|约有|约|有)?\d+个|\d+个(?:装|/[袋包]|$)|[(【\[]约?\d+个[)】\]])", text)):
            return None
        estimated |= bool(re.search("约|左右|大概|上下", text))
        counts.add(int(numbers[0]))
    if not counts or estimated and not planning:
        return None
    require(len(counts) == 1, "商品标题与详情标注的个数不一致，请核实")
    n = counts.pop()
    return Fraction(n), (f"按包装说明估算每袋约{n}个，请核实" if estimated else f"包装明示每袋{n}个")

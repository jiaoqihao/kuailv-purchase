"""补读快驴未暴露给 Android 的商品卡。只接受明确的销量、规格、包价和店名。"""

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from io import BytesIO
import subprocess
import base64
import re
import unicodedata

from .device import Review
from .cards import monthly_sales, purchase_label
from .packing import Product


@dataclass(frozen=True)
class VisualCard:
    title: str
    quality: str
    sales: int
    sale_y: int
    rows: tuple[tuple[Product, int], ...]
    expand: tuple | None

    @property
    def products(self):
        return tuple(product for product, _ in self.rows)


def screen_text(device, frame):
    header = "筛选" if "筛选" in frame.page.texts else "价格"
    if header not in frame.page.texts or "综合排序" not in frame.page.texts:
        raise Review("仅可补读快驴商品列表")
    x = int(frame.width * 0.31)
    y = next(n.bounds[3] for n in frame.nodes if n.text == header) + 12
    return region_text(device.image(), (x, y, frame.width, frame.height - 80))


def region_text(image, box):
    x, y = box[:2]
    buf = BytesIO()
    image.crop(box).save(buf, format="PNG")
    try:
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(Path(__file__).with_name("read-screen.ps1")),
            ],
            input=base64.b64encode(buf.getvalue()) + b"\n",
            capture_output=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=True,
        )
        result = []
        for raw in proc.stdout.decode("utf-8").splitlines():
            if not raw.strip():
                continue
            left, top, txt = raw.split(" ", 2)
            result.append(
                (x + round(float(left)), y + round(float(top)), unicodedata.normalize("NFKC", txt))
            )
        return result
    except (OSError, ValueError, subprocess.SubprocessError):
        raise Review("无法读取系统中文 OCR，请核对快驴商品列表") from None


def visual_cards(words, width, *, allow_ungraded=False):
    labels = sorted(words, key=lambda w: w[1])
    title_grade = re.compile(r"(普通|优质|尖货)$")
    titles = []
    previous = None
    for x, y, label in labels:
        if x >= .76 * width:
            continue
        grade = title_grade.search(label)
        if grade and len(label) > 2:
            titles.append((y, label, grade[1]))
        elif grade and previous:
            px, py, text = previous
            if (0 < y - py < width * .075 and abs(px - x) < width * .08
                    and not title_grade.search(text) and not any(mark in text for mark in ("¥", "月售", "进店", "瑕疵率"))
                    and re.search(r"[一-龥]{2}", text)):
                # 较长的标题换行时，明确等级可能单独占一行。
                titles.append((py, text + label, label))
        previous = (x, y, label)
    if allow_ungraded:
        last_sale = -1
        for i, (x, y, label) in enumerate(labels):
            if not re.match(r"月售\d", label):
                continue
            if not any(last_sale < top < y for top, _, _ in titles):
                for px, py, text in reversed(labels[:i]):
                    if y - py > width * .12 or py <= last_sale:
                        break
                    if (.30 * width <= px < .76 * width and re.search(r"[一-龥]{2}", text) and not purchase_label([text])
                            and not re.search(r"[¥￥]|月售|进店|售罄|补货|瑕疵率|品质等级", text)):
                        titles.append((py, text, ""))
                        break
            last_sale = y
        titles.sort()
    cards = []
    for i, (top, title, grade) in enumerate(titles):
        stop = titles[i + 1][0] if i + 1 < len(titles) else float("inf")
        name = title[: -len(grade)] + " " + grade if grade else title
        body = [w for w in labels if top < w[1] < stop]
        sales = [(y, monthly_sales(m[0])) for _, y, t in body
                 if (m := re.match(r"月售\s*\d+(?:\.\d+)?[万千]?\+?", t))]
        if len(sales) != 1 or not any(t.startswith(grade) for _, _, t in body):
            continue
        vendors = [t.split("进店")[0] for x, y, t in body if "进店" in t]
        expand = [(x + round(width * 0.04), y) for x, y, t in body if x > 0.8 * width and t == "选规格"]
        products = []
        if (len(vendors) == 1 and vendors[0] and not any(mark in vendors[0] for mark in ("…", "..."))
                and not any(mark in title for mark in ("…", "..."))
                and not any(re.search(r"全部\d+个供应商报价|补货中|已售罄|商品缺货", t) for _, _, t in body)):
            for x, y, t in body:
                spec = re.match(r"(\d+(?:\.\d+)?)(斤|千克|公斤|克|kg|g|个|件|枚|袋|包|盒|瓶)¥", t)
                if not spec or Decimal(spec[1]) <= 0:
                    continue
                prices = [
                    Decimal(m[1])
                    for _, h, v in body
                    if abs(h - y) < width * 0.02
                    and (m := re.search(r"共¥(\d+(?:\.\d{1,2})?)$", v.replace("·", ".")))
                ]
                if not prices and allow_ungraded:
                    # 部分列表直接显示加粗的整包价，后面另列每单位参考价。
                    pack = re.fullmatch(r"¥(\d+(?:\.\d{1,2})?)", t[spec.end()-1:].replace("·", "."))
                    rates = [Decimal(m[1]) for left, h, v in body if left > x and abs(h - y) < width * .02
                             and (m := re.fullmatch(rf"¥(\d+(?:\.\d{{1,2}})?)/{spec[2]}", v.replace("·", ".")))]
                    if pack and len(rates) == 1 and abs(Decimal(pack[1]) / Decimal(spec[1]) - rates[0]) <= Decimal("0.005"):
                        prices = [Decimal(pack[1])]
                    elif pack and not rates and Decimal(spec[1]) == 1 and spec[2] in {"袋", "包", "瓶", "盒", "件"}:
                        # 单个容器的明确标价即该份包价；多件装仍须有可复核的单位价或总价。
                        prices = [Decimal(pack[1])]
                if len(prices) == 1 and prices[0] > 0:
                    label = purchase_label(t for _, h, t in body if h <= sales[0][0] or abs(h-y)<width*.02)
                    products.append(
                        (Product(name, vendors[0], spec[1] + spec[2], Decimal(spec[1]), spec[2], prices[0],
                                 sales=sales[0][1], quality=grade, bought=bool(label), purchase_label=label), y)
                    )
        cards.append(
            VisualCard(name, grade, sales[0][1], sales[0][0], tuple(products), expand[0] if len(expand) == 1 else None)
        )
    return cards

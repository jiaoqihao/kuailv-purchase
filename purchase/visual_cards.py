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
from .cards import monthly_sales
from .packing import Product


@dataclass(frozen=True)
class VisualCard:
    title: str
    quality: str
    sales: int
    products: tuple
    expand: tuple | None


def screen_text(device, frame):
    if "筛选" not in frame.page.texts or "综合排序" not in frame.page.texts:
        raise Review("仅可补读快驴商品列表")
    x = int(frame.width * 0.31)
    y = next(n.bounds[3] for n in frame.nodes if n.text == "筛选") + 12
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


def visual_cards(words, width):
    labels = sorted(words, key=lambda w: w[1])
    titles = [
        (y, s, m[1])
        for x, y, s in labels
        if x < 0.76 * width and (m := re.search(r"(普通|优质|尖货)$", s)) and len(s) > 2
    ]
    cards = []
    for i, (top, title, grade) in enumerate(titles):
        stop = titles[i + 1][0] if i + 1 < len(titles) else float("inf")
        name = title[: -len(grade)] + " " + grade
        body = [w for w in labels if top < w[1] < stop]
        sales = [
            monthly_sales(m[0]) for x, y, t in body if (m := re.match(r"月售\d+(?:\.\d+)?[万千]?\+?", t))
        ]
        if len(sales) != 1 or not any(t.startswith(grade) for _, _, t in body):
            continue
        vendors = [t.split("进店")[0] for x, y, t in body if "进店" in t]
        expand = [(x + round(width * 0.04), y) for x, y, t in body if x > 0.8 * width and t == "选规格"]
        products = []
        if len(vendors) == 1 and vendors[0]:
            for x, y, t in body:
                spec = re.match(r"(\d+(?:\.\d+)?)(斤|千克|公斤|克|kg|g|个|件|枚)¥", t)
                if not spec:
                    continue
                prices = [
                    Decimal(m[1])
                    for _, h, v in body
                    if abs(h - y) < width * 0.02
                    and (m := re.search(r"共¥(\d+(?:\.\d{1,2})?)$", v.replace("·", ".")))
                ]
                if len(prices) == 1:
                    products.append(
                        Product(
                            name,
                            vendors[0],
                            spec[1] + spec[2],
                            Decimal(spec[1]),
                            spec[2],
                            prices[0],
                            sales=sales[0],
                            quality=grade,
                        )
                    )
        cards.append(
            VisualCard(name, grade, sales[0], tuple(products), expand[0] if len(expand) == 1 else None)
        )
    return cards

"""识别未提供无障碍文字的加号。只检查已锁定的规格行右侧的小区域。"""

from __future__ import annotations

from .device import Point


def _orange(rgb: tuple[int, int, int]) -> bool:
    r, g, b = rgb
    return r >= 185 and 20 <= g <= 165 and b <= 115 and r - g > 65 and g - b > 4


def _round_plus(pixels, box: tuple[int, int, int, int]) -> bool:
    """检查四角、十字四臂和四个橙色象限，排除价格和减号。"""
    x1, y1, x2, y2 = box
    radius = (x2 - x1 + y2 - y1 + 2) / 4
    cx, cy = (x1 + x2) / 2, (y1 + y2) / 2

    def color(x, y):
        return pixels[round(cx + radius * x), round(cy + radius * y)]

    def white(x, y):
        r, g, b = color(x, y)
        return min(r, g, b) >= 175 and max(r, g, b) - min(r, g, b) < 80

    if not white(0, 0):
        return False
    for sign in (-1, 1):
        for distance in (0.2, 0.35):
            if not white(sign * distance, 0) or not white(0, sign * distance):
                return False
        if not _orange(color(sign * 0.76, 0)) or not _orange(color(0, sign * 0.76)):
            return False
        for other in (-1, 1):
            if not _orange(color(sign * 0.4, other * 0.4)):
                return False
            if _orange(color(sign * 0.88, other * 0.88)):
                return False
    return True


def plus_centers(image, row_y: int) -> list[Point]:
    """找连通区域并验证圆形、白色十字和所在行，不以固定坐标替代图标。"""
    width, height = image.size
    radius = int(width * 0.055)
    y1, y2 = row_y - radius, row_y + radius
    if y1 < 0 or y2 > height:
        return []
    x1 = int(width * 0.72)
    pixels = image.load()
    remaining = {(x, y) for y in range(y1, y2) for x in range(x1, width) if _orange(pixels[x, y])}
    found = []
    while remaining:
        start = remaining.pop()
        stack = [start]
        left = right = start[0]
        top = bottom = start[1]
        count = 0
        while stack:
            x, y = stack.pop()
            count += 1
            left, right = min(left, x), max(right, x)
            top, bottom = min(top, y), max(bottom, y)
            for pos in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                if pos in remaining:
                    remaining.remove(pos)
                    stack.append(pos)
        w, h = right - left + 1, bottom - top + 1
        if not (width * 0.036 <= w <= width * 0.09 and 0.88 <= w / h <= 1.14):
            continue
        if not 0.48 < count / (w * h) < 0.86:
            continue
        cx, cy = (left + right) // 2, (top + bottom) // 2
        if abs(cy - row_y) > width * 0.021 or left == x1 or right == width - 1:
            continue
        if top > y1 and bottom < y2 - 1 and _round_plus(pixels, (left, top, right, bottom)):
            found.append((cx, cy))
    return sorted(found)

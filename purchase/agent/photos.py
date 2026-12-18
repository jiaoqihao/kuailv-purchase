"""商品图证据。仅裁取已定位到的卡片左侧图片，核价和库存仍独立校验。"""

from base64 import b64encode
from hashlib import sha256
from io import BytesIO

from PIL import Image, ImageStat

from ..device import Review


def describe(seen, title):
    frame, image = seen.frame, seen.image
    w, h = frame.width, frame.height
    if image.size != (w, h) or title.bounds[0] < .275*w:
        return {}
    # 列表左图和商品标题齐顶。列表可以纵向滚动，禁止截到固定栏或下一行。
    top = title.bounds[1]
    header = max((n.bounds[3] for n in frame.nodes if n.text=="综合排序"),default=0)
    left, right = round(.024*w), min(title.bounds[0]-round(.02*w),round(.291*w))
    next_title = min((n.bounds[1] for n in frame.nodes
                      if n.bounds[1]>title.bounds[3] and
                      any(n.text==c.get("title") for c in seen.view["cards"])),default=h)
    bottom = min(top+right-left,next_title,h)
    if top<header or right-left<.21*w or bottom-top<.21*w:
        return {}
    box=[left,top,right,bottom]
    crop=image.crop(box).convert("RGB")
    if ImageStat.Stat(crop.convert("L")).stddev[0]<6:
        return {}
    return dict(box=box,sha256=sha256(crop.tobytes()).hexdigest(),observation=seen.id)


def restore(trace, photo):
    """重新计算摘要以免对照时把同名商品的示意图串到下一张卡片。"""
    with Image.open(BytesIO(trace.screenshot(photo["observation"]))) as screen:
        left,top,right,bottom=photo["box"]
        if not (0<=left<right<=screen.width and 0<=top<bottom<=screen.height):
            raise Review("商品图范围不匹配")
        crop=screen.crop((left,top,right,bottom)).convert("RGB")
    if sha256(crop.tobytes()).hexdigest()!=photo["sha256"]:
        raise Review("商品图片与原页面不符")
    return crop


def comparison(trace, cards, limit=8):
    """同一款的不同包装共用商品图，只发送一次且明确说明对应的全部编号。"""
    table, images, groups = [], [], {}
    for row in cards:
        photo = row.get("photo")
        if not photo or not row.get("candidate_id"):
            continue
        digest = photo["sha256"]
        if digest not in groups:
            if len(images)>=limit:
                continue
            try:
                picture = restore(trace,photo)
            except (Review,OSError,ValueError):
                continue
            images.append(picture)
            group = dict(image=len(images),title=row["title"],candidate_ids=[],observation=photo["observation"])
            table.append(group)
            groups[digest]=group
        keys = groups[digest]["candidate_ids"]
        if row["candidate_id"] not in keys:
            keys.append(row["candidate_id"])
    return table, images


def previews(trace, cards):
    """按需在本机生成候选对照图。直接从已核实的截图裁取，不返回整屏。"""
    groups, pictures = comparison(trace, cards, limit=24)
    result = []
    for group, picture in zip(groups, pictures):
        picture.thumbnail((240, 240), Image.Resampling.LANCZOS)
        stream = BytesIO()
        picture.save(stream, "JPEG", quality=89)
        result.append(dict(group, src="data:image/jpeg;base64," +
                           b64encode(stream.getvalue()).decode("ascii")))
    return result

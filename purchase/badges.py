"""核对快驴卡片的购买标记，不把「高回购」或促销标签当作本店购买记录。"""
from .device import Review


def recent_badge(image, top):
    """原生树可能遗漏标题左边的橙色图片标记。颜色只触发局部 OCR，必须读到原文。"""
    if not isinstance(getattr(image,"size",None),tuple) or len(image.size)!=2 or top < 0:
        return ""
    w, h = image.size
    box = (int(.305*w), max(0, top-int(.018*w)), int(.47*w), min(h,top+int(.078*w)))
    if box[3]-box[1] < .042*w:
        return ""
    badge = image.crop(box).convert("RGB")
    pixels = badge.resize((20,12))
    def orange(rgb):
        r,g,b=rgb
        return r>205 and 75<g<190 and b<90
    if sum(orange(pixels.getpixel((x,y))) for x in range(20) for y in range(12)) < 24:
        return ""
    rows = [y for y in range(badge.height) if sum(orange(badge.getpixel((x,y)))
            for x in range(0,badge.width,3)) > .08*badge.width]
    if len(rows)<.022*w:
        return ""
    top = box[1]+min(rows)
    badge=image.crop((round(.311*w),max(0,top-round(.0165*w)),round(.463*w),min(h,top+round(.054*w))))
    from .visual_cards import region_text
    enlarged = badge.resize((badge.width*3,badge.height*3))
    try:
        words = region_text(enlarged,(0,0,*enlarged.size))
    except Review:
        return ""
    return "最近买过" if any("".join(t.split()) == "最近买过" for _,_,t in words) else ""


def control_badge(frame, title, spec):
    """核准标题到首条规格前，以及当前规格同一行的标记。其他规格不会继承。"""
    from .cards import purchase_label
    begin = title.bounds[1] - int(frame.width*.03)
    sales = [n.center[1] for n in frame.nodes if n.text.startswith("月售")
             and title.center[1] < n.center[1] < spec.center[1]]
    end = min(sales,default=title.bounds[3]+int(.04*frame.width))
    return purchase_label(n.text for n in frame.nodes if begin<=n.center[1]<=end
                          or abs(n.center[1]-spec.center[1])<frame.width*.025)

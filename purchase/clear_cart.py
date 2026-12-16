"""在已经核对门店的快驴购物车里清理上一单。"""
import re

from .cart_screen import _EMPTY, is_cart, read_full_cart
from .device import Review
from .plus import _orange
from .visual_cards import region_text


def _control(frame, label, bottom=False):
    matches = [n for n in frame.nodes if n.text == label and n.enabled and
               (n.center[1] > .8 * frame.height if bottom else n.center[1] < .16 * frame.height)]
    if len(matches) != 1:
        raise Review(f"无法唯一确认购物车的「{label}」控件")
    return matches[0]


def _selected(shop, frame, label):
    if label.selected:
        return True
    # 部分版本的全选图标没有 selected 属性，只在标签紧邻左侧识别橙色勾选圆圈。
    image = shop.device.image().convert("RGB")
    w = frame.width
    x, y = label.bounds[0] - round(.034*w), label.center[1]
    radius = round(.024*w)
    if x <= radius or image.size != (w, frame.height):
        raise Review("无法核实全选状态")
    patch = image.crop((x-radius, y-radius, x+radius, y+radius))
    pixels = patch.load()
    orange = sum(_orange(pixels[i,j]) for i in range(patch.width) for j in range(patch.height))
    return orange > .38 * patch.width * patch.height


def _confirm(shop, frame, count):
    w, h = frame.width, frame.height
    words = [(n.center[0], n.center[1], n.text) for n in frame.nodes if .32*h < n.center[1] < .65*h]
    image = None
    if not any("确认要删除" in text for _, _, text in words):
        # 原生对话框在部分 Android 版本中没有可访问节点。
        box = (0, int(.32*h), w, int(.65*h))
        image = shop.device.image()
        words = region_text(image, box)
    prompts = [(y, text) for _, y, text in words if re.fullmatch(
        rf"确认要删除这{count}种商品么[?？]?", text)]
    cancel = [(x,y) for x,y,s in words if s == "取消" and .12*w < x < .45*w]
    delete = [(x,y) for x,y,s in words if s == "删除" and .55*w < x < .88*w]
    if not (len(prompts) == len(cancel) == len(delete) == 1 and
            prompts[0][0] < delete[0][1] and abs(delete[0][1]-cancel[0][1]) < .025*h):
        raise Review("未核实删除确认框或商品种数不符，请检查手机，未确认删除")
    if image is not None and image.crop(box).tobytes() != shop.device.image().crop(box).tobytes():
        raise Review("确认框已变化，未执行删除")
    shop.device.tap(delete[0])


def clear_verified(shop, frame, expected=None):
    if not is_cart(frame):
        raise Review("未进入购物车")
    if any(n.text in _EMPTY for n in frame.nodes):
        if expected:
            raise Review("测试商品已不在购物车")
        return False

    def header(current):
        return tuple(n.text for n in current.nodes if n.center[1] < current.height*.09 and
                     (n.text.startswith("当前门店") or len(n.text) >= 6))

    address = header(frame)
    if len(address) != 1:
        raise Review("购物车门店栏无法核实，未删除")

    def move(forward):
        shop.device.scroll(forward=forward)
        after = shop._read()
        if not is_cart(after) or shop._state(after) in {"selection", "conflict"}:
            raise Review("检查待清空商品时购物车变化")
        return after

    cart = read_full_cart(frame, shop.store, (), move, clearing=expected is None)
    if not cart.rows or expected is not None and cart.rows != expected:
        raise Review("待清空商品与预期不符，未删除")
    frame = shop._read()
    if header(frame) != address or not is_cart(frame):
        raise Review("待清空门店发生变化，未删除")

    def managed():
        current = shop._read()
        _control(current, "退出管理")
        if header(current) != address or shop._state(current) in {"conflict","selection"}:
            raise Review("购物车管理页门店信息有变化，未删除")
        return current

    shop._tap(frame, _control(frame, "管理"))
    frame = managed()
    select = _control(frame, "全选", True)
    if not _selected(shop, frame, select):
        shop._tap(frame, select)
        frame = managed()
        if not _selected(shop, frame, _control(frame, "全选", True)):
            raise Review("无法确认购物车已全选，未执行删除")
    shop._tap(frame, _control(frame, "删除", True))
    _confirm(shop, shop._read(), len(cart.rows))
    for _ in range(5):
        frame = shop._read()
        if "退出管理" in frame.page.texts and any(n.text in _EMPTY for n in frame.nodes):
            shop._tap(frame, _control(frame, "退出管理"))
            frame = shop._read()
        if is_cart(frame) and any(n.text in _EMPTY for n in frame.nodes):
            verified = shop._ensure_store(frame, switch=False)
            if any(n.text in _EMPTY for n in verified.nodes):
                return True
            break
        shop.device.settle()
    raise Review("删除后未核实目标门店空车，已停止加购")

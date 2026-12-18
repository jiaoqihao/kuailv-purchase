"""只回退已证明属于本单且包装严重不符的单次误加，模型没有删除权限。"""

from decimal import Decimal
import json
from uuid import uuid4

from ..cart_screen import is_cart
from ..checkout import require
from ..device import Review
from ..history import stamp
from ..mobile import active_layer
from ..packing import clean
from .checkpoint import event, item_state, transition
from .identity import matches_row, sku
from .observation import capture
from .recovery import WriteUncertain
from .schemas import Phase, encode


def stepper(frame, image, card, count, *, minus_only=False):
    require(is_cart(frame) and "管理" in frame.page.texts and "退出管理" not in frame.page.texts,
            "仅支持普通购物车页逐行纠错")
    nodes = frame.nodes
    titles = [i for i, n in enumerate(nodes) if clean(n.text) == clean(card["title"])]
    require(len(titles) == 1 and titles[0]+1<len(nodes) and
            clean(nodes[titles[0]+1].text) == clean(card["package"]), "当前可见购物车商品不唯一")
    i = titles[0]
    controls = [n for n in nodes[i+2:i+15] if n.kind == "EditText" and n.enabled and not n.focused]
    require(controls and controls[0].text == str(count) and controls[0].center[0] > .72*frame.width,
            "商品份数与记录不符")
    x, y = controls[0].center
    require(0 < y - nodes[i].center[1] < .11*frame.height and .14*frame.height < y < .84*frame.height,
            "本行数量位置无法核对")
    prices = [n for n in nodes[i+2:nodes.index(controls[0])] if n.text.replace(".", "", 1).isdecimal()
              and abs(n.center[1]-y) < .03*frame.width]
    require(prices and Decimal(prices[0].text) == Decimal(card["sale_price"]), "购物车商品包价不符")
    # 识别同一行步进器的减号短横及右侧加号，排除文字、价格、圆点和选中标记。
    pixels = image.convert("RGB").load()
    w = frame.width
    def ink(left, right, threshold=105):
        return [(a,b) for a in range(left, right) for b in range(y-round(w*.021), y+round(w*.021))
                if max(pixels[a,b]) <= threshold]
    def box(points):
        require(points, "未核实步进器图形")
        xx, yy = zip(*points)
        return (min(xx)+max(xx))//2, (min(yy)+max(yy))//2, max(xx)-min(xx)+1, max(yy)-min(yy)+1
    require(x+.115*w < w, "步进器超出屏幕")
    mx, my, mw, mh = box(ink(x-round(w*.115), x-round(w*.04)))
    cross=ink(x+round(w*.04), x+round(w*.115))
    if minus_only and not cross:
        cross=ink(x+round(w*.04),x+round(w*.115),210)
    px, py, pw, ph = box(cross)
    require(.012*w <= mw <= .032*w and .001*w < mh < .008*w and mw > 3*mh and
            .012*w < pw < .032*w and .75 < pw/ph < 1.3 and
            abs(mx+px-2*x) < .009*w and abs(my-py) < .009*w and abs(y-my) < .009*w,
            "本行减号与加号图形无法核实")
    # 仅在右侧图标有明显竖线与横线，且两者交于中心时认定为加号。
    require(sum(abs(a-px)<=w*.003 for a,b in cross)>=ph*.8 and
            sum(abs(b-py)<=w*.003 for a,b in cross)>=pw*.8 and
            all(abs(a-px)<w*.006 or abs(b-py)<w*.006 for a,b in cross),
            "右侧图标不是加号")
    return (mx,my), (None if minus_only else (px,py)), i+1


def minus_point(frame, image, card):
    return stepper(frame,image,card,1)[0]


def verified_replacement(cart,code,approved):
    """限已获人工授权的单次换品，选品本身必须由独立的真实页面重选产生。"""
    db,source=cart.db,cart.source
    last=db.execute("""SELECT event,data FROM agent_events WHERE source=? AND code=? AND
             event IN ('独立重选意向','独立重选开始','已核实撤回') ORDER BY id DESC LIMIT 1""",
             (source,code)).fetchone()
    require(last and last[0]=="独立重选意向","还没有独立重选结果")
    data=json.loads(last[1])
    card,choice=data["card"],data["choice"]
    line=cart.lines[code]
    progress=cart.ledger.get(cart.keys[code])
    require(approved.get("source")==source and approved.get("code")==code and
            approved.get("before")==progress.confirmed and approved.get("choice")==choice["candidate_id"] and
            Decimal(choice["total"])<=Decimal(approved["ceiling"]) and
            Decimal(choice["actual"])==Decimal(approved["amount"]) and
            line["unit"]==approved["unit"]==choice["unit"], "重选结果与本次授权不符")
    require(not data["clicked"] and not data["existing"] and choice["within"] and
            choice["candidate_id"]==card["candidate_id"] and choice["observation_id"]==card["observation_id"] and
            not choice.get("shortage") and choice["count"]==1 and
            not any(matches_row(card,r,clicked=True) for r in cart.current.rows),"重选证据不完整或已有相同商品")
    require(cart.trace and cart.trace.screenshot(card["observation_id"]), "缺少重选截图")
    return {"candidate":card["candidate_id"], "query":card["query"], "choice":choice}


def reverse_one(cart, code, *, approved=None):
    """调用方持有手机锁。只允许从 0 到 1 的严重误选或获准换品的本单增量。"""
    db, source, key = cart.db, cart.source, cart.keys[code]
    writes = db.execute("""SELECT id,before_qty,after_qty,data FROM agent_writes
                         WHERE source=? AND code=? AND status='confirmed'""", (source, code)).fetchall()
    require(len(writes) == 1 and writes[0][1:3] == (0, 1), "无本任务单次误加证据")
    old, _, _, payload = writes[0]
    saved = json.loads(payload)
    card, choice = saved["card"], saved["choice"]
    target = sku(card)
    progress = cart.ledger.get(key)
    replacement=verified_replacement(cart,code,approved) if approved else None
    require(progress and progress.done and progress.confirmed == {target: 1} and
            not any(matches_row(card, r, clicked=True) for r in cart.baseline) and
            (Decimal(choice["actual"]) > 2*Decimal(cart.lines[code]["qty"]) or
             replacement and not choice["within"] and Decimal(replacement["choice"]["total"])<Decimal(choice["total"])) and
            item_state(db, source, code)["selected"] == choice, "本单没有符合条件的误加记录")
    before = cart.read()
    require(before == cart.current or (before.quantities == cart.current.quantities
            and {r.sku:r.price for r in before.rows} == {r.sku:r.price for r in cart.current.rows}),
            "购物车发生外部变化，禁止回退")
    require(before.quantities.get(target) == 1, "本行数量有变化")
    op = uuid4().hex
    if replacement:
        for _ in range(30):
            f=active_layer(cart.shop._read())
            require(is_cart(f) and cart.shop._state(f) not in {"selection","conflict"},"换品时门店变化")
            titles=[n for n in f.nodes if clean(n.text)==clean(card["title"])]
            if len(titles)==1 and .12*f.height<titles[0].center[1]<.71*f.height:
                break
            require(not titles or len(titles)==1 and titles[0].center[1]>=.71*f.height,
                    "换品目标位置不明确")
            cart.shop.device.scroll(forward=True)
        else:
            raise Review("本次换品未找到原商品")
    for attempt in range(2):
        raw, image = capture(cart.shop.device)
        frame = active_layer(raw)
        cart.shop._check_context(frame)
        require(cart.shop._verified_address and cart.shop._verified_address == cart.shop._address(frame)
                or cart.shop._state(frame) == "match", "购物车门店不符")
        point = minus_point(frame, image, card)
        if attempt == 0:
            expected = point, frame.nodes
            if cart.trace:
                cart.trace.observe(code, image, {"corrects":old, "operation":op, "tree":frame.page.tree})
        else:
            require(expected == (point, frame.nodes), "纠错前页面变化")
    with db:
        require(db.execute("""UPDATE agent_tasks SET updated=? WHERE source=? AND takeover=0
            AND declared IS NULL AND NOT EXISTS(SELECT 1 FROM manual_carts WHERE source=?)""",
                           (stamp(), source, source)).rowcount, "本单已交接，禁止回退")
        db.execute("INSERT INTO agent_writes VALUES(?,?,?,?,?,?,?,?,?)",
                   (op, source, code, target, 1, 0, "intent", stamp(),
                    encode({"corrects":old, "card":card, "choice":choice,"replacement":replacement,
                            "reason":"授权换品" if replacement else "换算数量超出需求两倍"})))
        event(db, source, "撤回误加意图", {"operation":op, "corrects":old}, code)
    try:
        cart.shop.device.tap(point)
        confirm_removal(cart, op)
        after = cart.read()
        finish_reverse(cart, code, op, old, after)
    except Exception as exc:
        with db:
            db.execute("UPDATE agent_writes SET status='unknown' WHERE id=? AND status='intent'", (op,))
        raise WriteUncertain("回退尚未核实，严禁重复点击。"+str(exc)) from exc


def confirm_removal(cart, op):
    """只处理刚点减号出现的单件提示。不得把批量删除、付款等确认框当成单件提示。"""
    from ..visual_cards import region_text
    db, source = cart.db, cart.source
    row = db.execute("""SELECT code, data FROM agent_writes WHERE id=? AND source=? AND before_qty=1
                        AND after_qty=0 AND status IN ('intent','unknown')""", (op,source)).fetchone()
    require(row, "没有待核实的单件回退")
    code, raw = row
    info = json.loads(raw)
    card = info["card"]
    require(info.get("corrects") and not info.get("dialog") and cart.trace and
            not any(matches_row(card, r, clicked=True) for r in cart.baseline), "没有可用的单件回退证据")
    evidence = db.execute("""SELECT data FROM agent_observations WHERE source=? AND code=?
                           AND json_extract(data,'$.operation')=?""", (source, code, op)).fetchone()
    require(evidence, "缺少本次误选回退前的页面证据")
    original = json.loads(evidence[0])["tree"]
    for attempt in range(2):
        raw, image = capture(cart.shop.device)
        f = active_layer(raw)
        if not any(clean(n.text) == clean(card["title"]) for n in f.nodes):
            return
        require(is_cart(f) and json.loads(encode(f.page.tree)) == original, "回退页面已变化，禁止确认")
        region = (0, round(f.height*.36), f.width, round(f.height*.55))
        words = sorted(region_text(image, region), key=lambda t:(t[1]//int(f.height*.035),t[0]))
        require([clean(n[2]) for n in words] == ["确认要删除此商品吗?", "取消", "确认"]
                and words[1][0] < .45*f.width < words[2][0]
                and abs(words[1][1]-words[2][1]) < .025*f.height, "无法确认单件删除提示")
        found = tuple(words[2][:2])
        if attempt == 0:
            point = found
        else:
            require(point == found, "单件回退弹窗变化")
    obs, _ = cart.trace.observe(code, image, {"dialog":op,"tree":f.page.tree})
    with db:
        require(db.execute("""UPDATE agent_writes SET data=? WHERE id=? AND source=?
                AND json_extract(data,'$.dialog') IS NULL AND EXISTS(SELECT 1 FROM agent_tasks WHERE
                source=? AND takeover=0 AND declared IS NULL)""",
                (encode(dict(info,dialog=obs)),op,source,source)).rowcount == 1, "该操作已登记或已经交接")
    cart.shop.device.tap(point)


def finish_reverse(cart, code, op, old, after):
    db, source, key = cart.db, cart.source, cart.keys[code]
    target = sku(cart.cards[code])
    require({r.sku:(r.price,r.count) for r in after.rows} ==
            {r.sku:(r.price,r.count) for r in cart.current.rows if r.sku != target} and
            cart.current.quantities.get(target) == 1 and target not in after.quantities,
            "未核实只撤回了本任务的目标增量")
    with db:
        require(db.execute("""UPDATE agent_writes SET status='reversed' WHERE id=? AND status='confirmed'
                           AND source=? AND code=? AND sku=?""",(old, source, code, target)).rowcount == 1,
                "原始增量已变更")
        require(db.execute("""UPDATE agent_writes SET status='corrected' WHERE id=? AND source=?
                           AND status IN ('unknown','intent')""", (op, source)).rowcount == 1, "回退记录已变化")
        state = cart.ledger.get(key)
        require(state and state.confirmed == {target:1} and state.done, "已核对进度变更")
        db.execute("DELETE FROM cart_progress WHERE source=? AND revision=?", (key, state.revision))
        db.execute("DELETE FROM cart_evidence WHERE source=? AND sku=?", (key,target))
        item = item_state(db, source, code)
        item.pop("phase")
        item.update(selected=None, confirmed={}, done=False, message="已撤回数量过大的包装，请寻找更小规格")
        replacement=json.loads(db.execute("SELECT data FROM agent_writes WHERE source=? AND id=?",
                                          (source,op)).fetchone()[0]).get("replacement")
        if replacement:
            item.update(designated=replacement["candidate"],replacement=replacement,
                        message="已完成独立重选，重新搜索你选定的商品并核对当前报价。")
        db.execute("UPDATE agent_items SET data=? WHERE source=? AND code=?", (encode(item), source, code))
        transition(db, source, Phase.SEARCH, code=code)
        cart.snapshot(after)
        event(db, source, "已核实撤回", {"corrects":old,"operation":op, "sku":target}, code)
    del cart.cards[code]
    cart.all_cards.pop(code,None)

"""有基线的逐份加购。点击前事务持久化，数量不明只能查车，不能重发。"""

from __future__ import annotations

from dataclasses import asdict
from decimal import Decimal
from fractions import Fraction
import json
import re

from ..cart_screen import (CartRow, CartView, _body, _cart_gifts, _END, _EMPTY, _TOTAL, _quantity, _SPEC,
                           _join_pages, _pack_price, _without_cart_gifts, is_cart)
from ..checkout import require
from ..device import Review
from ..history import stamp
from .. import cancellation
from ..ledger import Ledger, source_key, request_hash
from ..mobile import _row_quantity, active_layer
from ..packing import Bundle, Pack, Product, clean
from ..snapshots import claim_build
from .checkpoint import event, item_state, save_item, task
from .identity import MEASURE, matches_row, norm, same_product, sku, substantiate
from .observation import Observation, capture
from .recovery import WriteUncertain
from .schemas import Phase, encode
from .stock import closed, retire_unavailable, verify_partial, stock_limit


def rows_data(view):
    return [asdict(row) | {"price": str(row.price) if row.price is not None else None} for row in view.rows]


def rows_from(data):
    return [CartRow(**{**r, "price": Decimal(r["price"]) if r.get("price") else None}) for r in data]


def cart_rows(nodes):
    """支持列表内缺商户、横向步进器和卡片底部的自营标签。绝不从推荐区取货。"""
    nodes = _without_cart_gifts(nodes)
    labels = [clean(n.text) for n in nodes]
    if set(labels) & {clean(v) for v in _EMPTY}:
        require(not any(MEASURE.fullmatch(v) for v in labels), "空车标记与商品冲突")
        return []
    amounts = [(i, n) for i, node in enumerate(nodes) if (n := _quantity(labels, i, node.kind)) is not None]
    require(amounts, "没有读到购物车商品数量")
    rows = []
    start = 0
    for i, count in amounts:
        specs = [k for k in range(start+1, i) if MEASURE.match(labels[k].replace(" ", ""))
                 and not re.search("以上|以下|满减|起送|限购|门店|配送|后付|已选|优惠", labels[k])
                 and not labels[k].startswith(("¥", "共"))]
        if count <= 0 or len(specs) != 1:
            hints = "、".join(f"{labels[k-1][:24]} {labels[k][:20]}" for k in specs[:3])
            raise Review(f"购物车商品包装与数量无法唯一关联（第 {len(rows)+1} 个数量框显示 {count}，"
                         f"读到 {len(specs)} 个规格{('，请核对 ' + hints) if hints else ''}）")
        k = specs[0]
        name, spec = labels[k-1], labels[k]
        require(name and not any(t in name for t in ("…", "...", "售罄", "失效商品"))
                and not name.startswith(("¥", "供应商:")), "购物车商品名称不完整")
        price_labels = labels[k+1:i]
        # “规格 | 每瓶单价 … 整组价”中每瓶价不是整包价；仅剔除明确标在竖线后的单位价。
        if len(price_labels) >= 2 and price_labels[0] == "|" and re.fullmatch(
                r"[¥￥]\d+(?:\.\d{1,2})?/(?:斤|公斤|千克|克|g|kg|瓶|袋|个|支|件)",
                price_labels[1], re.I):
            price_labels = price_labels[2:]
        price = _pack_price(price_labels)
        if price is None:
            values = [Decimal(m[1]) for txt in price_labels
                      if (m := re.fullmatch(r"(?:包价|共¥)(\d+(?:\.\d{1,2})?)", txt))]
            price = values[0] if len(values) == 1 else None
        tail = i + 1
        if tail < len(labels) and labels[tail].startswith("比上次购买"):
            tail += 1
        vendors = [v.partition(":")[2] for v in labels[start:k-1] if v.startswith(("供应商:", "商家:"))]
        if tail < len(labels) and labels[tail] == "自营":
            vendors.append("自营")
        require(len(set(vendors)) <= 1, "购物车供应商信息冲突")
        rows.append(CartRow(name, vendors[0] if vendors else "", spec, count, price))
        start = i + 1
    require(not any(MEASURE.fullmatch(t) for t in labels[start:]), "购物车尾部有未读完的商品")
    return rows


def incomplete_cart(exc):
    """只对商品区读取异常重试。不自动切换门店或绕过设备、地址校验。"""
    return str(exc).startswith(("购物车商品包装", "没有读到购物车商品数量", "购物车尾部", "购物车底部",
                                "购物车相邻", "恢复购物车顶部", "购物车商品名称不完整", "购物车供应商信息冲突",
                                "购物车商品重名", "空车标记与商品冲突"))


_UNAVAILABLE = {"失效", "已失效", "售罄", "已售罄", "缺货", "已下架", "停售", "无货"}


def split_unavailable(nodes):
    """读出明确失效的完整品名、规格，部分可见的行不用于补购。"""
    labels = [clean(n.text) for n in nodes]
    rows, ignored = [], set()
    section = next((i for i, text in enumerate(labels)
                    if re.fullmatch(r"失效商品(?:\(\d+\))?", text)), len(labels))
    require(not any(_quantity(labels, i, nodes[i].kind) is not None for i in range(section, len(labels))),
            "购物车失效区与正常商品数量重叠，无法核实")
    for i, spec in enumerate(labels):
        if not i or not _SPEC.fullmatch(spec):
            continue
        name = labels[i-1]
        if not re.search(r"[一-龥]", name) or name in _UNAVAILABLE or name.startswith(("¥", "规格", "供应商")):
            continue
        end = i + 1
        while end < len(labels) and end <= i + 3 and (labels[end] in _UNAVAILABLE or
                re.fullmatch(r"(?:[¥￥]|包价)\d+(?:\.\d{1,2})?(?:/\w+)?", labels[end])):
            end += 1
        if i <= section and not any(label in _UNAVAILABLE for label in labels[i+1:end]):
            continue
        if end < len(labels) and _quantity(labels, end, nodes[end].kind) is not None:
            continue
        vendor = next((label.partition(":")[2] for label in labels[max(section, i-4):i-1]
                       if label.startswith(("供应商:", "商家:"))), "")
        rows.append(CartRow(name, vendor, spec, 0))
        ignored.update(range(i-1, end))
    if section < len(labels):
        ignored.update(range(section, len(labels)))
    return tuple(n for i, n in enumerate(nodes) if i not in ignored), tuple(rows)


def cart_displayed_total(frame):
    nodes = frame.nodes
    values = set()
    for index, n in enumerate(nodes):
        label = clean(n.text)
        if not label.startswith("合计") or n.center[1] <= frame.height * .75:
            continue
        fields = [label, *(clean(v.text) for v in nodes[index+1:index+4]
                           if abs(n.center[1]-v.center[1]) < frame.height*.025 and v.center[0]>n.center[0])]
        match = re.match(r"合计:?\s*[¥￥]\s*(\d+(?:\.\d{1,2})?)", "".join(fields))
        if match:
            values.add(Decimal(match[1]))
    return values.pop() if len(values) == 1 else None


def read_cart(shop, *, switch=False):
    try:
        return _read_cart(shop, switch=switch)
    except Review as exc:
        if not incomplete_cart(exc):
            raise
        shop.device.settle()
        return _read_cart(shop, switch=False)


def _read_cart(shop, *, switch=False):
    first = shop._cart_page(shop._read())
    first = shop._ensure_store(first, switch)
    shop._verified = True

    def move(forward):
        shop.device.scroll(forward=forward)
        for attempt in range(3):
            new = shop._read()
            state = shop._state(new)
            require(is_cart(new) and state not in {"selection", "conflict"}, "购物车门店或页面变化")
            if state == "match":
                return new
            address = shop._address(new)
            # 滚动动画期间顶栏可能暂缺。只重读当前屏，地址改变或此前未核实均立即停止。
            require(shop._verified_address and (not address or address == shop._verified_address),
                    "购物车地址不能核对")
            if address:
                return new
            if attempt < 2:
                shop.device.settle()
        raise Review("购物车地址不能核对")

    def active_rows(f):
        return split_unavailable(_body(f))[0]

    def content(f):
        # XML 可能含底部悬浮栏下面被截断的半个控件。只比较窗口可见区。
        return [(n.text,n.kind) for n in _body(f) if n.center[1] < f.height*.90]

    if not set(first.page.texts) & (_EMPTY | _END) or (
            not set(first.page.texts) & _EMPTY and not any(
                re.fullmatch(r"(今天|明天|后天)(上午|下午|晚上)?达", n.text)
                and n.center[1]<first.height*.16 for n in first.nodes)):
        for _ in range(40):
            fresh = move(False)
            if content(first) == content(fresh):
                first = fresh
                break
            first = fresh
        else:
            raise Review("购物车顶部未确认")
    unavailable = {}
    gifts = {}

    def observe_cart(f):
        body = _body(f, include_gifts=True)
        _, observed_gifts = _cart_gifts(body)
        _, invalid = split_unavailable(_without_cart_gifts(body))
        unavailable.update((row.sku, row) for row in invalid)
        gifts.update(dict.fromkeys(observed_gifts))

    observe_cart(first)
    nodes = active_rows(first)
    page = first
    turns = 0
    total = {int(match[1]) for node in first.nodes if (match := _TOTAL.fullmatch(clean(node.text)))}
    while not any(n.text in _END | _EMPTY for n in page.nodes):
        require(turns < 50, "购物车末尾未确认")
        updated = move(True)
        observe_cart(updated)
        if _body(page) == _body(updated):
            # 有些版本只列购物车总件数。已读商品须与独立总数一致，静止本身不能作结束证据。
            rows = cart_rows(nodes) if len(total) == 1 and nodes else []
            require((rows or unavailable) and total == {sum(row.count for row in rows)},
                    "购物车底部缺少结束标记，请展开核对")
            break
        # 部分 Android 帧会泄漏视口外商品的残缺单价及份数。仅裁切被遮挡的尾端，
        # 下一屏仍须通过原来的唯一完整商品重叠校验。
        body = active_rows(page)
        clip = 0
        for n in reversed(body):
            if n.center[1] < .92*page.height:
                break
            clip += 1
        next_nodes = active_rows(updated)
        if next_nodes and next_nodes != body:
            nodes = _join_pages(nodes[:-clip] if clip else nodes, next_nodes)
        page = updated
        turns += 1
    if turns:
        # 顶部吸附可能移动数个像素，只比对商品区原文、顺序、数量和价格，忽略像素位移。
        for _ in range(turns + 4):
            if content(move(False)) == content(first):
                break
        else:
            raise Review("恢复购物车顶部后商品已变化")
    labels = [clean(n.text) for n in nodes]
    only_unavailable = unavailable and not any(_SPEC.fullmatch(labels[i]) or
                                               _quantity(labels, i, n.kind) is not None
                                               for i, n in enumerate(nodes))
    rows = [] if only_unavailable else cart_rows(nodes)
    require(len({r.sku for r in rows}) == len(rows), "购物车商品重名，请核实商户")
    require(not total or total == {sum(row.count for row in rows)}, "购物车件数合计不一致")
    return CartView(shop.store, tuple(rows), tuple(unavailable.values()), tuple(gifts),
                    cart_displayed_total(first))


class OrderCart:
    def __init__(self, db, source, shop, store, lines, batch, *, trace=None):
        self.db, self.source, self.shop, self.store = db, source, shop, store
        self.trace = trace
        self.lines = {line["item_code"]: line for line in lines}
        self.keys = {k: source_key(batch, store["key"], row) for k, row in self.lines.items()}
        self.ledger = Ledger(db)
        self.current = CartView(store["app"])
        self.baseline = []
        self.cards = {}
        self.all_cards = {}
        self._restore()

    def _restore(self):
        saved = self.db.execute("SELECT baseline,latest FROM agent_carts WHERE source=?", (self.source,)).fetchone()
        if saved:
            self.baseline = rows_from(json.loads(saved[0]))
            self.current = CartView(self.shop.store, tuple(rows_from(json.loads(saved[1]))))
        for code, raw in self.db.execute("""SELECT code,data FROM agent_writes
                WHERE source=? AND status IN ('intent','unknown','confirmed') ORDER BY rowid""", (self.source,)):
            self.remember(code, json.loads(raw)["card"])

    def remember(self, code, card):
        self.cards[code] = card
        self.all_cards.setdefault(code, {})[sku(card)] = card

    def needs_more(self, code):
        if code not in self.cards:
            return False
        return any(v["sku"] == sku(self.cards[code]) for v in closed(self, code))

    def open(self):
        t = task(self.db, self.source)
        require(t and not t["takeover"] and not t["declared"], "本单已由人工接管，禁止再调整")
        require(not self.db.execute("SELECT 1 FROM purchase_runs WHERE source=?", (self.source,)).fetchone(),
                "本单已提交复查或付款，禁止重新加购")
        saved = self.db.execute("SELECT 1 FROM agent_carts WHERE source=?", (self.source,)).fetchone()
        # 一轮可能依次恢复多个门店。新订单会话先定位目标店，再与该门店自己的账本核对。
        view = read_cart(self.shop, switch=True)
        if not saved:
            require(not any(self.ledger.get(key) for key in self.keys.values()), "已有其他任务的加购账本，请先核实")
            self.baseline = list(view.rows)
            self.current = view
            with self.db:
                claim_build(self.db, self.shop.store, self.source, t["order_id"])
                data = encode(rows_data(view))
                self.db.execute("INSERT INTO agent_carts VALUES(?,?,?,?)", (self.source, data, data, stamp()))
                event(self.db, self.source, "原有购物车", rows_data(view))
        else:
            retire_unavailable(self, self.normalize(view))
            self.recover(view)
            for code in self.lines:
                verify_partial(self, code)
        return self.current

    def snapshot(self, view):
        self.current = view
        self.db.execute("UPDATE agent_carts SET latest=?,updated=? WHERE source=?",
                        (encode(rows_data(view)), stamp(), self.source))

    def normalize(self, view):
        normalized = []
        for r in view.rows:
            matches = [c for choices in self.all_cards.values() for c in choices.values()
                       if matches_row(c, r, clicked=True)]
            if len(matches) == 1:
                c = matches[0]
                normalized.append(CartRow(c["title"], c["supplier"], c["package"], r.count, r.price))
            else:
                require(not matches, "多个品项可能对应同一购物车商品")
                normalized.append(r)
        require(len({r.sku for r in normalized}) == len(normalized), "购物车存在重复行")
        return CartView(view.store, tuple(normalized), view.unavailable, view.gifts, view.displayed_total)

    def read(self):
        return self.normalize(read_cart(self.shop))

    def _finish(self, code, op, view, *, recovered=False):
        key = self.keys[code]
        request = request_hash(self.store, self.lines[code])
        progress = self.ledger.verify(key, request, view.quantities, order_keys=tuple(self.keys.values()))
        require(progress and not progress.pending, "未核验本次加购")
        with self.db:
            self.snapshot(view)
            self.db.execute("UPDATE agent_writes SET status='confirmed' WHERE source=? AND id=?", (self.source, op))
            self.db.execute("UPDATE agent_actions SET status='confirmed',result=? WHERE source=? AND id=?",
                            (encode({"quantities": progress.confirmed, "recovered": recovered}), self.source, op))
            event(self.db, self.source, "加购已核实", {"id": op, "confirmed": progress.confirmed,
                  "recovered": recovered}, code)
        save_item(self.db, self.source, code, Phase.AUDIT if progress.done else Phase.ADD,
                  confirmed=progress.confirmed, done=progress.done)
        return progress

    def recover(self, view=None):
        actual = self.normalize(view) if view else self.read()
        pending = self.db.execute("""SELECT id,code,sku,before_qty,after_qty FROM agent_writes
                                   WHERE source=? AND status IN ('intent','unknown')""", (self.source,)).fetchall()
        require(len(pending) <= 1, "存在多次未核清点击，请人工复核")
        if pending:
            op, code, target, before, after = pending[0]
            if after < before:
                from .correction import finish_reverse
                record = json.loads(self.db.execute("SELECT data FROM agent_writes WHERE id=?", (op,)).fetchone()[0])
                require(after == 0 and record.get("corrects"), "纠错需要人工核实")
                finish_reverse(self, code, op, record["corrects"], actual)
                return actual
            if actual.quantities.get(target, 0) == after:
                self._finish(code, op, actual, recovered=True)
            else:
                raise WriteUncertain(f"加购前 {before} 份，预期 {after} 份，购物车回读 "
                                     f"{actual.quantities.get(target, 0)} 份，禁止重复点击")
        if actual.quantities != self.current.quantities:
            with self.db:
                event(self.db, self.source, "购物车回读差异", self.differences(actual))
            raise WriteUncertain("购物车与已核实的进度冲突，暂停写操作")
        for code, key in self.keys.items():
            self.ledger.verify(key, request_hash(self.store, self.lines[code]), actual.quantities)
        with self.db:
            self.snapshot(actual)
        return actual

    def differences(self, view):
        actual, expected = view.quantities, self.current.quantities
        return {"extras": [asdict(r) for r in view.rows if r.sku not in expected],
                "existing": [asdict(r) for r in self.baseline],
                "missing": [k for k in expected if k not in actual],
                "changed": [k for k in expected if k in actual and expected[k] != actual[k]],
                "unavailable": [dict(name=r.name, supplier=r.supplier, spec=r.spec) for r in view.unavailable],
                "prices": [asdict(r) for r in view.rows for old in self.current.rows
                           if r.sku == old.sku and old.price != r.price]}


class _Frozen:
    def __init__(self, image):
        self._image = image

    def image(self):
        return self._image


def current_offer(seen, card, *, after_click=False):
    try:
        return substantiate(seen, card)
    except Review as exc:
        if not after_click or str(exc) != "商户没有观察证据" or not card.get("product_image"):
            raise
    # 步进器出现后商户栏可能折叠。仅在标题唯一、原图、规格、销量和包价一致时沿用刚核实的商户。
    require(sum(norm(n.text) == norm(card["title"]) for n in seen.frame.nodes) == 1,
            "点击后同名商品无法唯一定位")
    refreshed = substantiate(seen, dict(card, supplier=""))
    require(refreshed["product_image"] == card["product_image"], "点击后商品图发生变化")
    title = seen.frame.nodes[refreshed["title_index"]]
    spec = seen.frame.nodes[refreshed["spec_index"]]
    vendors = [re.fullmatch(r"(?:供应商|商家|店铺):(.+)", norm(n.text))
               for n in seen.frame.nodes if title.center[1] <= n.center[1] <= spec.center[1]]
    require(all(v[1] == norm(card["supplier"]) for v in vendors if v), "点击后商品商户发生变化")
    return dict(refreshed, supplier=card["supplier"])


def locate_current(nav, seen, card, *, strict):
    raw, image = capture(nav.device)
    frame = nav.guard(active_layer(raw))
    if strict:
        require(frame.nodes == seen.frame.nodes, "加购前页面已刷新，请重新定位")
    current = Observation(seen.id, seen.digest, frame, image, seen.view)
    verified = current_offer(current, card, after_click=not strict)
    require(same_product(card, verified) and verified["sale_price"] == card["sale_price"], "商品或整包价已变化")
    point = tuple(verified["plus"])
    if strict:
        # 无障碍树有时保留被无文本弹窗遮住的按钮，点击前同时复核该位置的图像。
        from PIL import ImageChops
        x, y = point
        half = max(8, int(frame.width * .026))
        region = (max(0, x-half), max(0, y-half), min(frame.width, x+half), min(frame.height, y+half))
        before = seen.image.crop(region).convert("RGB")
        after = image.crop(region).convert("RGB")
        changed = ImageChops.difference(before, after).convert("L").histogram()
        require(sum(changed[32:]) <= before.width * before.height * .12, "加号被遮挡或图像变化，请重新观察")
    require(not any(n.text in {"去结算", "确认送达", "确认", "关闭", "去购买"} and
            n.bounds[0] <= point[0] <= n.bounds[2] and n.bounds[1] <= point[1] <= n.bounds[3]
            for n in frame.nodes), "加号被遮挡")
    count = _row_quantity(frame, _Frozen(image), point)
    if strict and verified.get("stock_evidence"):
        require(count < verified["stock_evidence"]["limit"], "已达该规格可购上限")
    return current, point, count


class ItemCart:
    def __init__(self, order_cart, catalog, report):
        self.order, self.catalog, self.report = order_cart, catalog, report
        self.code = catalog.code
        self.line = catalog.line
        self.done = False
        self.replan = False
        self.key = order_cart.keys[self.code]
        self.request = request_hash(order_cart.store, order_cart.lines[self.code])
        catalog.exclude_portions(closed(order_cart, self.code))
        if self.code in order_cart.cards and not order_cart.needs_more(self.code):
            self.catalog.locked_id = order_cart.cards[self.code]["candidate_id"]

    def _on_cart(self, frame, image, card, count, *, before):
        from .correction import stepper
        require(count>0 and not any(matches_row(card,r,clicked=True) for r in self.order.baseline),
                "禁止改变原有商品")
        _,point,idx = stepper(frame,image,card,count)
        nodes={i:(n.text,n.bounds) for i,n in enumerate(frame.nodes)}
        limit=stock_limit(nodes,idx,frame.width) or card.get("stock_evidence")
        if before:
            require(not limit or count<limit["limit"], "已达购物车本款数量上限")
        require(not any(n.bounds[0] <= point[0] <= n.bounds[2] and
                n.bounds[1] <= point[1] <= n.bounds[3] and n.text for n in frame.nodes),
                "购物车加号被遮挡")
        return point,limit

    def resume_button(self, seen):
        from .navigation import Button
        choice=self.catalog.selected
        c=self.order
        card=c.cards.get(self.code)
        if not (choice and card and is_cart(seen.frame) and
                choice["candidate_id"]==self.catalog.locked_id==card["candidate_id"]):
            return
        current=c.ledger.get(self.key)
        if not current or current.pending or current.done:
            return
        count=current.confirmed.get(sku(card),0)
        if not 0<count<choice["count"] or count!=c.current.quantities.get(sku(card)):
            return
        try:
            point,_=self._on_cart(seen.frame,seen.image,card,count,before=True)
        except Review:
            return
        label=f"＋ 续购 {card['title']} · {card['package']} · ¥{card['sale_price']} · 已核实 {count}/{choice['count']}"
        return Button("cart_plus",label,point,candidate=card["candidate_id"])

    def _locate(self, h, seen, card, *, strict, on_cart):
        if not on_cart:
            return locate_current(h.nav,seen,card,strict=strict)
        raw,image=capture(h.nav.device)
        frame=h.nav.guard(active_layer(raw))
        require(is_cart(frame) and (not strict or frame.nodes==seen.frame.nodes),"续购前购物车已刷新")
        count=self.order.current.quantities[sku(card)]+int(not strict)
        point,limit=self._on_cart(frame,image,card,count,before=strict)
        if strict:
            card.update(stock_evidence=limit,cart_observation_id=seen.id)
        return Observation(seen.id,seen.digest,frame,image,seen.view),point,count

    def _reserve(self, card, choice, op, count, *, batch_count=1):
        from ..piece_counts import check_pieces, piece_weight_issue
        issue = piece_weight_issue(self.line, card["title"], card["package"], card.get("piece_labels") or ())
        require(not issue, issue)
        pieces=check_pieces(self.line,card["title"],card["package"],card.get("piece_labels") or ())
        require(not pieces.conflict,pieces.conflict)
        product = Product(card["title"], card["supplier"], card["package"], Fraction(choice["size"]),
                          self.line["unit"], Decimal(choice["pack_price"]), quality=card["quality"])
        c = self.order
        replacement = item_state(c.db,c.source,self.code).get("replacement")
        if replacement:
            selected = replacement["choice"]
            require(choice["candidate_id"]==selected["candidate_id"] and
                    all(choice[k]==selected[k] for k in ("count","actual","unit","pack_price","package","title")),
                    "独立重选的商品、数量或报价已变更，停止换品")
        parts = closed(c, self.code)
        packs = []
        for p in parts:
            prior = c.all_cards[self.code][p["sku"]]
            packs.append(Pack(Product(prior["title"], prior["supplier"], prior["package"],
                        Fraction(p["size"]), self.line["unit"], Decimal(p["pack_price"]),
                        quality=prior["quality"]), p["count"]))
        bundle = Bundle(tuple(packs) + (Pack(product, choice.get("target_count", choice["count"])),))
        previous = c.ledger.get(self.key)
        split = None
        if not previous or product.sku not in previous.target:
            if parts:
                split = {p["sku"]:p["count"] for p in parts}
            require(not any(matches_row(card, row, clicked=True) or
                            clean(row.name) == clean(card["title"]) and clean(row.spec) == clean(card["package"])
                            for row in c.current.rows), "购物车已经有同款，保留原数量，暂停写操作")
        require(count == c.current.quantities.get(product.sku, 0), "点击前数量与本单记录不符")
        require(not any(norm(r.name) == norm(card["title"]) and norm(r.spec) == norm(card["package"]) and
                        (not r.supplier or norm(r.supplier) == norm(card["supplier"]))
                        for r in c.current.unavailable), "购物车已标记该款缺货")
        require(choice["pack_price"] == card["sale_price"], "选品后出现价格变化，请重新比价")

        def intent():
            c.db.execute("UPDATE agent_tasks SET updated=? WHERE source=?", (stamp(), c.source))
            t = task(c.db, c.source)
            require(not t["takeover"] and not t["declared"], "人工已接管，本单禁止调整")
            require(not c.db.execute("SELECT 1 FROM purchase_runs WHERE source=?", (c.source,)).fetchone(),
                    "本单已提交复查或付款，禁止重新加购")
            require(not c.db.execute("""SELECT 1 FROM agent_writes WHERE source=?
                     AND status IN ('intent','unknown')""", (c.source,)).fetchone(), "本单上次点击未核实")
            c.db.execute("INSERT INTO agent_writes VALUES(?,?,?,?,?,?,?,?,?)", (
                op, c.source, self.code, product.sku, count, count + batch_count, "intent", stamp(),
                encode({"order": t["order_id"], "store": c.shop.store, "card": card, "choice": choice})))

        c.ledger.reserve(self.key, self.request, bundle, product.sku, c.current.quantities, previous,
                         before=intent, split=split, count=batch_count)
        c.remember(self.code, card)
        self.catalog.locked_id = choice["candidate_id"]

    def add(self, h, seen, card, choice, op, *, cart_button=None):
        cancellation.check()
        c = self.order
        current, point, count = self._locate(h,seen,card,strict=True,on_cart=bool(cart_button))
        require(not cart_button or point==cart_button.point,"本行购物车加号已经变化")
        require(count < choice["count"], "已达到计划数量，不再加购")
        # 购物车续购仍逐份处理；搜索页在同一已核实按钮连续点击，最后统一核验。
        batch_count = (min(10, choice["count"] - count)
                       if not cart_button and not choice.get("estimated") and getattr(h, "batch_enabled", False) else 1)
        limit = (card.get("stock_evidence") or {}).get("limit", choice.get("stock_limit"))
        require(not limit or count + batch_count <= limit, "批量数量超过当前可购上限")
        self._reserve(card, choice, op, count, batch_count=batch_count)
        h.observer.current = None
        try:
            cancellation.check()
            for index in range(batch_count):
                cancellation.check()
                if index:
                    raw, image = capture(h.nav.device)
                    frame = h.nav.guard(active_layer(raw))
                    current_screen = Observation(current.id, current.digest, frame, image, current.view)
                    verified = current_offer(current_screen, card, after_click=True)
                    require(same_product(card, verified) and verified["sale_price"] == card["sale_price"]
                            and tuple(verified["plus"]) == point, "批量加购时页面或商品发生变化")
                    fresh_limit = (verified.get("stock_evidence") or {}).get("limit")
                    require(not fresh_limit or count + batch_count <= fresh_limit,
                            "批量加购期间库存发生变化，请核对购物车")
                h.nav.device.tap(point)
            after, _, actual = self._locate(h,current,card,strict=False,on_cart=bool(cart_button))
            require(actual == count+batch_count, "批量点击后份数与预期不符")
            changed = CartRow(card["title"], card["supplier"], card["package"], actual, Decimal(card["sale_price"]))
            view = CartView(c.shop.store, tuple(r for r in c.current.rows if r.sku != sku(card)) + (changed,))
            progress = c._finish(self.code, op, view)
            if c.trace:
                c.trace.observe(self.code, after.image, {"operation": op, "quantity": actual,
                               "tree": after.frame.page.tree, "expected": count+batch_count})
        except cancellation.Interrupted:
            raise
        except Exception as exc:
            with c.db:
                c.db.execute("UPDATE agent_writes SET status='unknown' WHERE id=? AND status='intent'", (op,))
                event(c.db, c.source, "核对写操作", {"id": op, "reason": str(exc)[:200]}, self.code)
            try:
                c.recover()
                progress = c.ledger.get(self.key)
                require(progress and not progress.pending, "核对结果不确定")
            except Exception as check:
                raise WriteUncertain(f"点击后状态不明，已停止所有加购。{check}") from exc
        confirmed = progress.confirmed[sku(card)]
        if not progress.done and (card.get("stock_evidence") or choice.get("shortage")):
            limit = (card.get("stock_evidence") or {}).get("limit", choice.get("stock_limit"))
            if limit == confirmed:
                c.recover()
                self.replan = verify_partial(c, self.code)
        self.done = progress.done and not self.replan
        self.report(4, f"{self.line['name']} · {card['package']} 已核验 {confirmed}/{choice['count']} 份")
        return {"verified": confirmed, "target": choice["count"], "done": self.done,
                "replan": self.replan, "operation": op}

    def _correct(self, c, h, seen, card, op):
        # 仅回退本任务最后一个、已逐份确认且无既有数量冲突的增量，绝不点击删除或确认弹窗。
        last = c.db.execute("""SELECT id,before_qty,after_qty FROM agent_writes
            WHERE source=? AND code=? AND sku=? AND status='confirmed' ORDER BY rowid DESC LIMIT 1""",
            (c.source, self.code, sku(card))).fetchone()
        require(last and self.catalog.selected and last[2] > self.catalog.selected["count"]
                and last[1] >= 1 and last[2] == last[1] + 1
                and not any(matches_row(card, r, clicked=True) for r in c.baseline),
                "无本任务误加证据，禁止减少或删除")
        fresh, point, qty = locate_current(h.nav, seen, card, strict=True)
        require(qty == last[2] == c.current.quantities[sku(card)], "纠错前份数变化")
        buttons = [n for n in fresh.frame.nodes if clean(n.text) in {"-", "−", "减少"}
                   and n.enabled and abs(n.center[1] - point[1]) < fresh.frame.width*.02
                   and point[0] - fresh.frame.width*.22 < n.center[0] < point[0]]
        require(len(buttons) == 1, "无法核实本行减号")
        with c.db:
            c.db.execute("INSERT INTO agent_writes VALUES(?,?,?,?,?,?,?,?,?)", (
                op, c.source, self.code, sku(card), qty, qty-1, "intent", stamp(),
                encode({"corrects": last[0], "card": card, "choice": self.catalog.selected})))
        h.observer.current = None
        try:
            cancellation.check()
            h.nav.device.tap(buttons[0].center)
            _, _, after = locate_current(h.nav, fresh, card, strict=False)
            require(after == qty-1, "回退结果不明")
            with c.db:
                state = c.ledger.get(self.key)
                require(state and state.confirmed == {sku(card): qty} and not state.pending, "原确认数量变化")
                bundle = Bundle((Pack(Product(card["title"], card["supplier"], card["package"],
                    Fraction(self.catalog.selected["size"]), self.line["unit"], Decimal(card["sale_price"])), after),))
                c.db.execute("""UPDATE cart_progress SET confirmed=?, target=?,signature=?,revision=revision+1
                    WHERE source=?""", (encode(bundle.quantities), encode(bundle.quantities), bundle.signature, self.key))
                c.db.execute("UPDATE agent_writes SET status='reversed' WHERE id=?", (last[0],))
                c.db.execute("UPDATE agent_writes SET status='corrected' WHERE id=?", (op,))
                c.snapshot(CartView(c.shop.store, tuple(
                    CartRow(r.name, r.supplier, r.spec, after, r.price) if r.sku == sku(card) else r
                    for r in c.current.rows)))
            return {"verified": after}
        except Exception as exc:
            raise WriteUncertain("纠错后数量待核实，已暂停本单") from exc

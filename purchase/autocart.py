"""从订单行生成短期可执行预览。每次调用最多点一次加号，始终回读购物车。"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from math import ceil
from pathlib import Path
import re
import secrets
import sqlite3
import time
from typing import Callable

from . import snapshots
from .cards import Card, CardLocation, pack_measurement
from .cart_screen import CartRow, CartView
from .device import Device, Review
from .ledger import Ledger, Progress, request_hash, source_key
from . import cancellation
from .mobile import MobileShop
from .packing import Bundle, Pack, Product, automatic_choice, choices, clean, exact_name, matches_pack, suggestion, sku_for
from .piece_counts import piece_weight_issue
from .plan import CATEGORIES, configured_store, fingerprint, local_stores, number
from .product_rules import RICE, fixed_rice, title_issue


@contextmanager
def device_lock(path: Path):
    """同一台电脑上即使开两个工作台，也只能有一个任务在操作手机。"""
    db = sqlite3.connect(path, timeout=0)
    try:
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            raise Review("另一个工作台正在操作手机，请稍后再试") from None
        yield
    finally:
        db.close()


@dataclass(frozen=True)
class Preview:
    key: str
    context: str
    device_id: str
    options: tuple[Bundle, ...]
    expires: float
    revision: int
    comparison: str
    allow_switch: bool = False
    automatic: bool = False


def _context(plan: dict, store: dict, line: dict) -> str:
    return fingerprint([plan["batch"], store["key"], store["app"], line])


def _price_list(options: list[Bundle]) -> str:
    return fingerprint(
        sorted(
            (
                option.signature,
                option.bought,
                [(p.product.quality, p.product.sales) for p in option.packs],
            )
            for option in options
        )
    )


def _conflicts(cart: CartView, line: dict, bundle: Bundle, state: Progress | None) -> bool:
    own = state.target if state else {}
    name = clean(bundle.packs[0].product.name)
    return any(
        row.sku not in own and (clean(row.name) == name or exact_name(line, row.name))
        for row in cart.rows
    )


def _receipt(state: Progress, option: Bundle) -> list[dict]:
    return [
        {
            "spec": pack.product.spec,
            "confirmed": state.confirmed.get(pack.product.sku, 0),
            "target": pack.count,
        }
        for pack in option.packs
    ]


def _order_search_terms(line):
    if line.get("_fixed_rice"):
        return RICE
    original = clean(line.get("original_query", line["query"]))
    terms = [term.strip() for term in original.split("/")]
    if len(terms) < 2 or any(len(re.findall(r"[\u4e00-\u9fff]", term)) < 2 for term in terms):
        return [line["query"]]
    size = clean(line.get("spec", "")).split("/")[0]
    return list(dict.fromkeys(term.removesuffix(size).strip() if size and term != size else term for term in terms))


def _program_line(store, line):
    """明确的原单品种优先于搜索词建议。只作用于自动选购。"""
    if line.get("fill_missing"):
        return line
    if fixed_rice(line, store):
        return dict(line, _fixed_rice=True, original_query="/".join(RICE), query=RICE[0])
    if "水芹" in clean(line["name"]).replace(" ", ""):
        return dict(line, original_query="水芹", query="水芹")
    return line


def _program_allowed(store, line, product):
    if line.get("fill_missing"):
        return True
    # 同品模型的判断不能替代明确的品种及单袋重量要求。
    if title_issue(line, product.name, store) or piece_weight_issue(line, product.name, product.spec, product.piece_labels):
        return False
    if not line.get("_fixed_rice"):
        return True
    from .agent.packaging import parse_package
    from .agent.unit_bridge import single_weight
    try:
        pack = parse_package(product.spec)
        return bool(product.supplier.strip()) and single_weight(pack) and pack.convert("kg") == 25
    except Review:
        return False


def _program_options(store, line, products, shop):
    allowed = [p for p in products if _program_allowed(store, line, p)]
    if line.get("fill_missing"):
        demand = Fraction(line["qty"])
        bundles = []
        for product in allowed:
            size = product.size_for(line)
            if not product.supplier or not size:
                continue
            count = ceil(demand / size)
            if count > 0 and (product.stock_limit is None or count <= product.stock_limit):
                bundles.append(Bundle((Pack(product, count),)))
        return bundles
    if not line.get("_fixed_rice"):
        return choices(line, allowed, round_up=True, same_product=shop.same_product)
    # 每条报价独立核对供应商、库存和整包数量。销量、等级和「最近买过」不挤掉低价固定款。
    options = [bundle for p in allowed
               for bundle in choices(line, [p], round_up=True, same_product=shop.same_product)]
    return sorted(options, key=lambda b: (b.total, not b.bought, b.signature))


def _preview_search(shop, store, line, automatic):
    if not automatic:
        products = shop.search(line["query"], line=None)
        return products, choices(line, products), {}
    line = _program_line(store, line)
    if not line.get("_fixed_rice"):
        products = shop.search(line["query"], line=line)
        return products, _program_options(store, line, products, shop), {}
    found, origins = {}, {}
    for term in RICE:
        for p in shop.search(term, line=dict(line, query=term), prefer_grade=False):
            key = p.sku, p.sales
            if key in found and found[key].price != p.price:
                raise Review("同款商品在不同搜索结果中的包价不一致")
            found[key], origins[key] = p, term
    products = list(found.values())
    return products, _program_options(store, line, products, shop), origins


def _alternate_search(query):
    return {"肉包": "鲜肉包", "小馒头": "奶香小馒头", "冬瓜": "冬瓜切块",
            "长豆角": "豇豆", "螺丝椒": "龙椒"}.get(query)


def _confirmed_bundle(line, cart, state):
    packs = []
    for row in cart.rows:
        if row.sku not in state.target:
            continue
        measurement = pack_measurement(row.spec, allow_multi=line.get("best_effort"))
        if measurement is None:
            return None
        size, unit, reason = measurement
        quality = CATEGORIES.get(line.get("category"), "")
        if line.get("allow_ungraded") and not clean(row.name).endswith(f" {quality}"):
            quality = ""
        card = Card(row.name, row.spec, row.price, size, unit, False, reason, quality=quality)
        product = Product.from_card(CardLocation(card, row.name, row.supplier, 0, 0, 0))
        if (product is None or not (line.get("best_effort") or matches_pack(line, product))
                or product.size_for(line) is None):
            return None
        packs.append(Pack(product, row.count))
    bundle = Bundle(tuple(packs))
    return bundle if bundle.quantities == state.target and bundle.signature == state.signature else None


def normalize_usb_cart(db, source, view):
    """沿用直读已落盘的商品身份，兼容购物车的商户省略及原包名称。"""
    from .agent.identity import norm, same_title, _cart_display_name
    import json
    plans = []
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='usb_plans'").fetchone():
        plans.extend(p for raw, in db.execute("SELECT data FROM usb_plans WHERE source=?", (source,))
                     for p in json.loads(raw))
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_events'").fetchone():
        plans.extend(json.loads(raw) for raw, in db.execute(
            "SELECT data FROM agent_events WHERE source=? AND event='工作台补购规格'", (source,)))
    rows = []
    for row in view.rows:
        matches = {sku_for(p["title"], p["supplier"], p["spec"]): p for p in plans if
                   norm(p["spec"]) == norm(row.spec) and
                   (not row.supplier or not p["supplier"] or norm(row.supplier) == norm(p["supplier"])) and
                   (same_title(p["title"], row.name) or _cart_display_name(p["title"], row.name) or
                    norm(row.name) == norm(p.get("cart_alias", "")) or
                    norm(row.name) == _former_title(p["title"])) and row.price == Decimal(p["price"])}
        if len(matches) == 1:
            plan = next(iter(matches.values()))
            row = CartRow(plan["title"], plan["supplier"], plan["spec"], row.count, row.price)
        rows.append(row)
    if len({r.sku for r in rows}) != len(rows):
        raise Review("直读加购的同名商品无法唯一核对")
    return CartView(view.store, tuple(rows), view.unavailable, view.gifts, view.displayed_total)


def _former_title(title):
    from .agent.identity import norm
    match = re.fullmatch(r"(\[[^\]]+\])[^()]+\(原([^()]+)\)(.*)", norm(title))
    return "".join(match.groups()) if match else ""


class CartWorkflow:
    def __init__(self, db: sqlite3.Connection, connect: Callable[[], Device], lock_path=None):
        self.ledger = Ledger(db)
        self.connect = connect
        self.lock_path = lock_path
        self.pending: dict[str, Preview] = {}
        self.order_shop = None
        self.order_cart = None
        self.order_ref = None
        self.order_keys = ()
        self.match_names = None
        self.match_substitutes = None
        self.retention = None
        self.batch_enabled = False

    def shop_for(self, device, store):
        if self.order_shop and self.order_shop.device is device and self.order_shop.store == store:
            return self.order_shop
        return MobileShop(device, store, match_names=self.match_names)

    def _lock(self):
        return device_lock(self.lock_path) if self.lock_path else nullcontext()

    def _remember(self, draft: Preview) -> str:
        now = time.monotonic()
        self.pending = {k: v for k, v in self.pending.items() if v.expires > now and v.key != draft.key}
        token = secrets.token_urlsafe(24)
        self.pending[token] = draft
        return token

    def invalidate(self) -> None:
        self.pending.clear()
        self.order_cart = None
        self.order_shop = None
        self.order_ref = None
        self.order_keys = ()
        self.retention = None

    def _validate(self, plan: dict, store: dict, line: dict) -> str:
        if not store["app"].strip():
            raise Review("请先绑定完整的快驴门店名")
        if store.get("excluded"):
            raise Review("该仓库需人工处理，禁止自动采购")
        if store.get("configured"):
            if configured_store(local_stores(), store["org"], store["warehouse"]) != store["app"]:
                raise Review("本机门店配置已变化，请重新导入订单")
        elif self.lock_path:
            saved = self.ledger.db.execute(
                "SELECT name FROM sites WHERE key=?", (store["key"],)
            ).fetchone()
            if not saved or saved[0] != store["app"]:
                raise Review("门店绑定已变化，请重新导入订单")
        key = source_key(plan["batch"], store["key"], line)
        same_source = sum(
            source_key(plan["batch"], store["key"], item) == key for item in store["lines"]
        )
        if line["duplicate"] or same_source > 1:
            raise Review("该商品在当前门店有多行记录，请先核对合并数量")
        return key

    def prepare_order(self, plan, store, lines, *, protect_phone=False, order_ref=None, retention=None,
                      preserve_cart=False):
        with self._lock():
            keys = tuple(self._validate(plan, store, line) for line in lines)
            self.order_cart = None
            self.order_ref = order_ref
            self.retention = retention
            self.order_keys = keys
            self.order_shop = MobileShop(self.connect(), store["app"], match_names=self.match_names)
            self.order_shop.evidence = self.ledger.evidence(keys)
            if self.retention is not None:
                self.order_cart = self.retention.open(self,lines)
                return "已逐项核对原车以及本次加购进度，保留既有商品"
            if preserve_cart or any(self.ledger.get(key) for key in keys):
                if order_ref:
                    with self.ledger.db:
                        snapshots.claim_build(self.ledger.db, store["app"], *order_ref)
                self.order_cart = (self._read_preserved_cart(switch=True) if preserve_cart
                                   else self.order_shop.cart(switch=True))
                if order_ref:
                    self.order_cart = normalize_usb_cart(self.ledger.db, order_ref[0], self.order_cart)
                return ("已读取实车，保留原有商品和已加购份数" if preserve_cart
                        else "已有本单加购记录，保留购物车并逐项复核")
            cleared = self.order_shop.prepare_cart(protect_phone=protect_phone)
            self.order_cart = CartView(store["app"], ())
            return "已清空目标门店购物车并核对空车" if cleared else "目标门店购物车为空"

    def _read_preserved_cart(self, *, switch=False):
        from .agent.cart import read_cart
        view = read_cart(self.order_shop, switch=switch)
        evidence = self.ledger.evidence(self.order_keys)
        rows = []
        for row in view.rows:
            if not row.supplier and row.price is not None:
                matches = {supplier for sku, (supplier, price) in evidence.items()
                           if supplier and Decimal(price) == row.price and sku_for(row.name, supplier, row.spec) == sku}
                if len(matches) == 1:
                    row = CartRow(row.name, matches.pop(), row.spec, row.count, row.price)
            rows.append(row)
        return CartView(view.store, tuple(rows), view.unavailable, view.gifts, view.displayed_total)

    def add_order_line(self, plan, store, line, report, *, skip_done=False):
        """同一单内按商品页回读份数，最后再核对一次完整购物车。"""
        key = self._validate(plan, store, line)
        with self._lock():
            shop, cart = self.order_shop, self.order_cart
            if shop is None or cart is None or shop.store != store["app"]:
                raise Review("本单购物车状态需要重新核对")
            request = request_hash(store, line)
            try:
                state = self.ledger.verify(key, request, cart.quantities, order_keys=self.order_keys)
            except Review:
                if not line.get("fill_missing") or not self._release_missing_usb(line, key, request):
                    raise
                state = None
            if state and state.done and skip_done:
                return None
            line = _program_line(store, line)
            if state and state.done and (confirmed := _confirmed_bundle(line, cart, state)):
                if any(not _program_allowed(store, line, pack.product) for pack in confirmed.packs):
                    raise Review("原有商品和指定品种或包装不符，保留原购物车，请人工核对")
                report(4, "已核对原加购记录和购物车快照，保留已有份数")
                return confirmed
            products = {}
            sources = {}
            original = line.get("original_query", line["query"])
            problem = None
            query = line["query"]

            def collect(term, match_query, prefer_grade=True):
                nonlocal query, problem
                query = term
                search_term = f" · 搜索词 {query}" if query != original else ""
                report(3, f"正在搜索 {line['name']} · {line['category']} · {line['qty']}{line['unit']}{search_term}")
                search_line = dict(line, original_query=match_query, query=query)
                try:
                    candidates = shop.search(query, line=search_line, prefer_grade=prefer_grade)
                except Review as exc:
                    if not line.get("best_effort"):
                        raise
                    report(3, f"{query} · {exc}")
                    if prefer_grade and shop.grade_filtered:
                        collect(term, match_query, prefer_grade=False)
                        return
                    problem = exc
                    return
                if (line.get("best_effort") and prefer_grade and shop.grade_filtered
                        and not any(p.supplier and p.size_for(line) for p in candidates)):
                    collect(term, match_query, prefer_grade=False)
                    return
                for product in candidates:
                    product_key = product.sku, product.sales
                    if product_key in products and products[product_key].price != product.price:
                        raise Review("同款商品在不同搜索结果中的包价不一致")
                    products[product_key] = product
                    sources[product_key] = (query, search_line, prefer_grade)

            flexible = line.get("fill_missing") and not state
            term = ""
            if flexible:
                from .advisor import quick_search_term
                term = quick_search_term(line["name"], line["query"])
                try:
                    bundle = self._recover_from_visible_results(line, key, request, term, report)
                except Review as exc:
                    if self.ledger.get(key):
                        raise
                    report(3, f"{line['name']} · 补购搜索「{term}」{exc}")
                else:
                    if bundle is not None:
                        return bundle
                collect(term, term, prefer_grade=False)
            else:
                for term in _order_search_terms(line):
                    collect(term, original, prefer_grade=not line.get("_fixed_rice"))
            selection_line = line
            options = _program_options(store, selection_line, products.values(), shop)
            if line.get("_fixed_rice") and not options:
                raise Review("两款指定大米均未核实可购的25kg装，请人工核对")
            if line["query"] == "水芹" and not options and not problem:
                raise Review("未核实可购的水芹，禁止使用香芹或其他芹菜代替")
            if (not flexible and not line.get("_fixed_rice") and line.get("best_effort")
                    and not any(option.packs[0].product.supplier for option in options)
                    and "/" in original and "大米" in original):
                products.clear()
                sources.clear()
                selection_line = dict(line, original_query="大米")
                report(3, f"{line['name']} · 优先品名未核对到可购商品，继续查找同类大米")
                collect("东北大米25kg", "大米")
                options = _program_options(store, selection_line, products.values(), shop)
            fallback_query = selection_line.get("original_query", original)
            alternate = _alternate_search(fallback_query) if line.get("best_effort") and not state and not flexible else None
            if fallback_query == "大米" and selection_line is not line:
                alternate = "大米25kg"
            alternates = [(alternate, fallback_query)] if alternate else []
            if alternate and fallback_query == "小馒头":
                alternates.append(("馒头", "馒头"))
            while options or alternates:
                if not options:
                    term, match_query = alternates.pop(0)
                    if term == query:
                        continue
                    selection_line = dict(line, original_query=match_query)
                    collect(term, match_query)
                    options = _program_options(store, selection_line, products.values(), shop)
                    continue
                selected, reason = ((options[0].signature, "已核实可购的同类商品，直接买足")
                                    if flexible else automatic_choice(selection_line, options))
                if not selected:
                    if alternates:
                        problem = Review(reason)
                        options = []
                        continue
                    raise Review(reason)
                option = options[0]
                report(3, "指定大米按可购25kg装比价，优先低价" if line.get("_fixed_rice") else reason)
                try:
                    return self._apply_option(key, request, state, line, option, query, sources, report)
                except Review as exc:
                    if not line.get("best_effort") or state or self.ledger.get(key):
                        raise
                    problem = exc
                    report(3, f"{option.packs[0].product.name} · {exc} · 继续尝试前 10 条里的可购商品")
                    for pack in option.packs:
                        products.pop((pack.product.sku, pack.product.sales))
                    query = ""
                    options = _program_options(store, selection_line, products.values(), shop)
            if problem:
                raise problem
            raise Review("搜索前 10 条里没有读到可加购的同类商品")

    def _release_missing_usb(self, line, key, request):
        """两次实车均证明已核实的旧直读商品完全不在，才允许重新选购。"""
        if not self.order_ref:
            return False
        from .agent.checkpoint import event
        from .agent.identity import norm, same_title
        import json
        db, shop = self.ledger.db, self.order_shop
        source, order = self.order_ref
        state = self.ledger.get(key)
        if not state or not state.done or not state.target or state.request != request:
            return False
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='usb_plans'").fetchone():
            return False
        row = db.execute("SELECT data FROM usb_plans WHERE source=? AND code=?",
                         (source, line["item_code"])).fetchone()
        if not row or set(state.target) & self.order_cart.quantities.keys():
            return False
        plans = json.loads(row[0])
        if not plans:
            return False
        prior = self.order_cart
        fresh = normalize_usb_cart(db, source, self._read_preserved_cart())
        titles = [p["title"] for p in plans]
        term = norm(line["query"])
        if (fresh.quantities != prior.quantities or set(state.target) & fresh.quantities.keys() or
                any((term and term in norm(row.name)) or any(same_title(title, row.name) for title in titles)
                    for row in (*fresh.rows, *fresh.unavailable))):
            return False
        with db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            if (snapshots.building_order(db, shop.store) != order or
                    db.execute("SELECT 1 FROM purchase_runs WHERE source=?", (source,)).fetchone()):
                raise Review("本单交接状态已变化，暂停补购")
            changed = db.execute("DELETE FROM cart_progress WHERE source=? AND revision=? AND pending=''",
                                 (key, state.revision)).rowcount
            if changed != 1:
                raise Review("本品项加购记录已变化，暂停补购")
            event(db, source, "两次回读确认直读商品不在车，重新补购",
                  {"previous": plans, "confirmed": state.confirmed, "request": state.request,
                   "signature": state.signature, "revision": state.revision}, line["item_code"])
            db.execute("DELETE FROM cart_evidence WHERE source=?", (key,))
            db.execute("DELETE FROM usb_plans WHERE source=? AND code=?", (source, line["item_code"]))
        self.order_cart = fresh
        return True

    def _recover_from_visible_results(self, line, key, request, query, report):
        """补购使用真机可见规格，直接落在本工作台的加购账本。"""
        from portable_skill.phone import DirectShop
        from portable_skill.cart import package_size
        from .agent.checkpoint import event
        shop = DirectShop(self.order_shop.device, self.order_shop.store)
        shop._verified, shop._verified_address = self.order_shop._verified, self.order_shop._verified_address
        report(3, f"{line['name']} · 补购搜索「{query}」")
        offers = shop.quote(query, quick=True)
        names = list(dict.fromkeys(offer.title for offer in offers))
        if not names:
            return None
        accepted = (self.match_substitutes(line["name"], names) if self.match_substitutes else
                    self.match_names(query, names) if self.match_names else set(names) & {query})
        rows = {row.sku: row for row in self.order_cart.rows}
        counts = self.order_cart.quantities
        choices = []
        for offer in offers:
            if offer.title not in accepted:
                continue
            try:
                size = package_size(offer, line)
            except Review:
                from .agent.packaging import parse_package, WEIGHTS
                try:
                    pack = parse_package(offer.spec)
                except Review:
                    continue
                interchangeable = {"包", "袋", "盒"}
                if line["unit"] not in interchangeable:
                    continue
                visible_packs = interchangeable & pack.amounts.keys()
                if visible_packs:
                    size = max(pack.amounts[u] for u in visible_packs)
                elif WEIGHTS.keys() & pack.amounts.keys() and re.search(r"[包装袋盒]装|单[袋包盒]", offer.title):
                    size = Fraction(1)
                else:
                    continue
            count = ceil(Fraction(line["qty"]) / size)
            if count < 1 or offer.limit is not None and count > offer.limit:
                continue
            product = Product(offer.title, offer.supplier, offer.spec, size, line["unit"], offer.price, sales=offer.sales)
            bundle = Bundle((Pack(product, count),))
            if product.sku not in counts and not _conflicts(self.order_cart, line, bundle, None):
                choices.append((bundle, offer))
        for bundle, offer in choices:
            product, target = bundle.packs[0].product, bundle.packs[0].count
            try:
                point = shop.point(query, offer, 0)
            except Review:
                if not any(r.key == offer.key and r.price == offer.price
                           for r in shop.quote(query, title=offer.title, target=offer.key)):
                    continue
                try:
                    point = shop.point(query, offer, 0)
                except Review:
                    continue
            state = None
            for before in range(target):
                cancellation.check()
                if before:
                    point = shop.point(query, offer, before)
                def record():
                    if before == 0 and self.order_ref:
                        event(self.ledger.db, self.order_ref[0], "工作台补购规格", offer.public(),
                              line["item_code"])

                self.ledger.reserve(key, request, bundle, product.sku, counts, state, before=record)
                try:
                    shop.device.tap(point)
                    shop.point(query, offer, before + 1, after=point)
                    counts[product.sku] = before + 1
                    state = self.ledger.verify(key, request, counts)
                except Exception:
                    self.order_cart = None
                    raise
                rows[product.sku] = CartRow(product.name, product.supplier, product.spec, before + 1, product.price)
                self.order_cart = CartView(shop.store, tuple(rows.values()))
            report(4, f"{line['name']} · 补购 {product.name} {product.spec} × {target}，已核对份数")
            return bundle
        return None

    def _apply_option(self, key, request, state, line, option, query, sources, report):
        shop, cart = self.order_shop, self.order_cart
        if state and option.signature != state.signature:
            raise Review("当前最优方案与已加购记录不一致")
        if _conflicts(cart, line, option, state):
            raise Review("购物车已有同名商品，已保留原数量，请人工核对")
        if state and state.done:
            report(4, "已有加购份数与本轮比价一致，跳过重复加购")
            return option

        rows = {row.sku: row for row in cart.rows}
        counts = cart.quantities

        def claim():
            if self.order_ref:
                snapshots.claim_build(self.ledger.db, shop.store, *self.order_ref)
            if self.retention is not None:
                for index in range(batch_count):
                    self.retention.intent(key,line,product,option,query,count + index)

        for pack in option.packs:
            product = pack.product
            origin, search_line, prefer_grade = sources[product.sku, product.sales]
            if counts.get(product.sku, 0) < pack.count and origin != query:
                query = origin
                if product not in shop.search(query, line=search_line, prefer_grade=prefer_grade):
                    raise Review("重新定位时已核价的商品或规格发生变化")
            while counts.get(product.sku, 0) < pack.count:
                cancellation.check()
                count = counts.get(product.sku, 0)
                batch_count = min(10, pack.count - count) if self.batch_enabled else 1

                def reserve():
                    cancellation.check()
                    self.ledger.reserve(key, request, option, product.sku, counts, state, before=claim,
                                        count=batch_count)
                    shop.evidence.update(self.ledger.evidence([key]))

                try:
                    if self.order_ref and not counts.get(product.sku, 0):
                        shop.on_verified_selection = lambda term, selected: self._capture_selected(
                            shop, line, term, selected)
                    if batch_count == 1:
                        shop.add_one(query, product, reserve, expected_count=count)
                    else:
                        shop.add_many(query, product, reserve, expected_count=count, count=batch_count)
                    counts[product.sku] = count + batch_count
                    state = self.ledger.verify(key, request, counts)
                except Exception:
                    saved = self.ledger.get(key)
                    if saved and saved.pending:
                        self.order_cart = None
                    raise
                finally:
                    shop.on_verified_selection = None
                rows[product.sku] = CartRow(product.name, product.supplier, product.spec, count + batch_count, product.price)
                self.order_cart = CartView(shop.store, tuple(rows.values()))
                report(4, f"{line['name']} · {product.spec} 已加 {count + batch_count}/{pack.count} 份")
        return option

    def _capture_selected(self, shop, line, query, product):
        """只保存已定位的实际商品截图；找不到唯一商品图则保留未取到标记。"""
        from types import SimpleNamespace
        from .agent.observation import capture, controls
        from .agent.photos import describe
        from .agent.trace import Trace
        from .agent.checkpoint import event
        source, _ = self.order_ref
        try:
            frame, image = capture(shop.device)
            shop._validate_results(frame, query)
            titles = [n for n in frame.nodes if clean(n.text) == clean(product.name)]
            trace = Trace(self.lock_path.parent, self.ledger.db, source)
            obs, _ = trace.observe(line["item_code"], image, {"kind": "程序选品截图",
                "title": product.name, "spec": product.spec, "price": str(product.price),
                "width": frame.width, "height": frame.height, "nodes": controls(frame)})
            photo = {}
            if not titles and "综合排序" in frame.page.texts:
                from .visual_cards import region_text, visual_cards
                header = "筛选" if "筛选" in frame.page.texts else "价格"
                tops = [n.bounds[3] for n in frame.nodes if n.text == header]
                if len(tops) == 1:
                    words = region_text(image, (int(frame.width * .31), tops[0] + 12,
                                                frame.width, frame.height - 80))
                    cards = [card for card in visual_cards(words, frame.width, allow_ungraded=True)
                             if any(p.sku == product.sku and p.price == product.price and p.sales == product.sales
                                    for p in card.products)]
                    if len(cards) == 1:
                        hits = [(x, y) for x, y, text in words if clean(text) == clean(cards[0].title)]
                        if len(hits) == 1:
                            x, y = hits[0]
                            titles = [SimpleNamespace(bounds=(x, y, x + 1, y + 1))]
            if len(titles) == 1:
                seen = SimpleNamespace(frame=frame, image=image, id=obs,
                                       view={"cards": [{"title": product.name}]})
                photo = describe(seen, titles[0])
            with self.ledger.db:
                event(self.ledger.db, source, "程序选品截图", {"observation": obs, "photo": photo,
                    "title": product.name, "spec": product.spec, "price": str(product.price)},
                    line["item_code"])
        except (Review, ValueError, RuntimeError, OSError, AttributeError):
            # 缺少图片不得伪造或阻止已核实的购物车操作。
            return

    def finish_order(self):
        with self._lock():
            if self.order_shop is None or self.order_cart is None:
                raise Review("本单有未核实的加购结果，无法生成购物车快照")
            if self.retention is not None:
                return self.retention.finish(self)
            cart = self.order_shop.cart({row.supplier for row in self.order_cart.rows})
            if cart.quantities != self.order_cart.quantities:
                raise Review("购物车最终数量与已确认加购不一致")
            return cart

    def preview(
        self,
        plan: dict,
        store: dict,
        line: dict,
        *,
        multi_store=False,
        automatic=False,
        resume_cart=False,
    ) -> dict:
        key = self._validate(plan, store, line)
        with self._lock():
            device = self.connect()
            shop = self.shop_for(device, store["app"])
            cart = shop.cart(switch=True)
            state = self.ledger.verify(key, request_hash(store, line), cart.quantities)
            if state and state.done and not resume_cart:
                return {"status": "already", "message": "已处理过该订单行，购物车数量与上次回读一致"}
            products, options, _ = _preview_search(shop, store, line, automatic)
            comparison = _price_list(options)
            before = cart.quantities
            cart = shop.cart({p.supplier for p in products if p.supplier})
            if cart.quantities != before:
                raise Review("搜索期间购物车发生变化，请重新预览")
            if state:
                if automatic and (not options or options[0].signature != state.signature):
                    raise Review("当前最优方案与已加购记录不一致")
                options = [o for o in options if o.signature == state.signature]
                if not options:
                    raise Review("上次只完成了部分加购，原规格或价格已变化，请人工核对")
            eligible = [o for o in options if not _conflicts(cart, line, o, state)]
            if options and not eligible:
                raise Review("购物车已有同名商品，已保留原数量，请人工核对")
            if automatic and options and options[0] not in eligible:
                raise Review("最低价商品与购物车冲突，已暂停")
            selected, reason = (automatic_choice if automatic else suggestion)(line, eligible)
            if not eligible or (automatic and not selected):
                return {"status": "review", "message": reason, "visible": len(products)}
            if automatic and not state:
                eligible = [eligible[0]]
            if state:
                selected = eligible[0].signature
                reason = "已核对上次的部分加购，只继续未完成的份数"
            ticket = self._remember(
                Preview(
                    key,
                    _context(plan, store, line),
                    device.identity,
                    tuple(eligible),
                    time.monotonic() + 30 * 60,
                    state.revision if state else 0,
                    comparison,
                    allow_switch=multi_store,
                    automatic=automatic,
                )
            )
            return {
                "status": "confirmed" if state and state.done else "ready",
                "ticket": ticket,
                "message": reason,
                "options": [
                    dict(
                        option.info(),
                        nearest_packs=[
                            dict(sku=pack.product.sku, count=pack.count,
                                 size=number(Decimal(size.numerator) / Decimal(size.denominator)))
                            for pack in option.packs
                            for size in [pack.product.size_in(line["unit"])]
                        ] if automatic and abs(amount - Fraction(line["qty"])) * 5 > Fraction(line["qty"]) else [],
                        supplied=number(Decimal(amount.numerator) / Decimal(amount.denominator)),
                    )
                    for option in eligible
                    for amount in [option.supplied_for(line) if automatic else option.supplied(line["unit"])]
                ],
                "selected": selected,
                "receipt": _receipt(state, eligible[0]) if state else [],
            }

    def step(
        self, plan: dict, store: dict, line: dict, ticket: str, selection: str, *, enter_store=False
    ) -> dict:
        """只接受服务端生成的方案，客户端不能传入价格、坐标或任意点击次数。"""
        draft = self.pending.pop(ticket, None)
        if not draft or draft.expires <= time.monotonic():
            raise Review("加购预览已使用或过期，请重新预览")
        if draft.context != _context(plan, store, line) or draft.key != self._validate(
            plan, store, line
        ):
            raise Review("订单或门店已变化，请重新预览")
        option = next((o for o in draft.options if o.signature == selection), None)
        if option is None:
            raise Review("所选方案与预览不一致")
        with self._lock():
            device = self.connect()
            if device.identity != draft.device_id:
                raise Review("手机连接已变化，请重新预览")
            shop = self.shop_for(device, store["app"])
            suppliers = {p.product.supplier for p in option.packs}
            cart = shop.cart(suppliers, switch=draft.allow_switch and enter_store)
            request = request_hash(store, line)
            state = self.ledger.verify(draft.key, request, cart.quantities)
            if draft.revision != (state.revision if state else 0):
                raise Review("其他任务已处理过该行，请再次核对")
            if _conflicts(cart, line, option, state):
                raise Review("购物车已有同款，已暂停加购")
            if state and state.done:
                return {"status": "already", "message": "该行已完成"}
            # 重新搜索，不能使用预览时的旧位置或旧价格。
            _, current, origins = _preview_search(shop, store, line, draft.automatic)
            if _price_list(current) != draft.comparison:
                raise Review("商品价格、购买标记或库存已变化，请重新预览")
            target = next(
                p.product for p in option.packs if cart.quantities.get(p.product.sku, 0) < p.count
            )
            query = line["query"]
            if draft.automatic:
                search_line = _program_line(store, line)
                query = origins.get((target.sku, target.sales), search_line["query"])
                if origins and query != RICE[-1] and target not in shop.search(
                        query, line=dict(search_line, query=query), prefer_grade=False):
                    raise Review("重新定位时已核价的指定大米发生变化")

            def reserve():
                if draft.expires <= time.monotonic():
                    raise Review("加购预览已过期，请重新预览")
                self.ledger.reserve(draft.key, request, option, target.sku, cart.quantities, state)
                shop.evidence.update(self.ledger.evidence([draft.key]))

            try:
                shop.add_one(query, target, reserve)
            except RuntimeError:
                # 若点击的响应丢失但手机仍可读，通过实际购物车判定结果。
                saved = self.ledger.get(draft.key)
                if not saved or not saved.pending:
                    raise
            result = shop.cart(suppliers)
            checked = self.ledger.verify(draft.key, request, result.quantities)
            if not checked or checked.revision <= draft.revision:
                raise Review("未取得新增数量的回读，请核对手机")
            receipt = _receipt(checked, option)
            if checked.done:
                return {"status": "done", "message": "购物车数量已核对", "receipt": receipt}
            next_ticket = self._remember(
                Preview(
                    draft.key,
                    draft.context,
                    draft.device_id,
                    (option,),
                    draft.expires,
                    checked.revision,
                    draft.comparison,
                    automatic=draft.automatic,
                )
            )
            return {
                "status": "next",
                "ticket": next_ticket,
                "receipt": receipt,
                "message": "已核对一份",
            }

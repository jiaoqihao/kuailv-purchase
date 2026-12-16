"""从订单行生成短期可执行预览。每次调用最多点一次加号，始终回读购物车。"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
import secrets
import sqlite3
import time
from typing import Callable

from .cart_screen import CartView
from .device import Device, Review
from .ledger import Ledger, Progress, request_hash, source_key
from .mobile import MobileShop
from .packing import Bundle, automatic_choice, choices, clean, exact_name, suggestion
from .plan import configured_store, fingerprint, local_stores, number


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


class CartWorkflow:
    def __init__(self, db: sqlite3.Connection, connect: Callable[[], Device], lock_path=None):
        self.ledger = Ledger(db)
        self.connect = connect
        self.lock_path = lock_path
        self.pending: dict[str, Preview] = {}
        self.order_shop = None

    def shop_for(self, device, store):
        if self.order_shop and self.order_shop.device is device and self.order_shop.store == store:
            return self.order_shop
        return MobileShop(device, store)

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
        self.order_shop = None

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

    def prepare_order(self, plan, store, lines, *, protect_phone=False):
        with self._lock():
            keys = [self._validate(plan, store, line) for line in lines]
            self.order_shop = MobileShop(self.connect(), store["app"])
            self.order_shop.evidence = self.ledger.evidence(keys)
            if any(self.ledger.get(key) for key in keys):
                return "已有本单加购记录，保留购物车并逐项复核"
            cleared = self.order_shop.prepare_cart(protect_phone=protect_phone)
            return "已清空目标门店购物车并核对空车" if cleared else "目标门店购物车为空"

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
            products = shop.search(line["query"], line=line if automatic else None)
            options = choices(line, products, round_up=automatic)
            comparison = _price_list(options)
            before = cart.quantities
            cart = shop.cart({p.supplier for p in products})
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
            if automatic and selected and not state:
                eligible = [eligible[0]]
            if not eligible:
                return {"status": "review", "message": reason, "visible": len(products)}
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
                    for amount in [option.supplied(line["unit"])]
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
            current = shop.search(line["query"], line=line if draft.automatic else None)
            if _price_list(choices(line, current, round_up=draft.automatic)) != draft.comparison:
                raise Review("商品价格、购买标记或库存已变化，请重新预览")
            target = next(
                p.product for p in option.packs if cart.quantities.get(p.product.sku, 0) < p.count
            )

            def reserve():
                if draft.expires <= time.monotonic():
                    raise Review("加购预览已过期，请重新预览")
                self.ledger.reserve(draft.key, request, option, target.sku, cart.quantities, state)
                shop.evidence.update(self.ledger.evidence([draft.key]))

            try:
                shop.add_one(line["query"], target, reserve)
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

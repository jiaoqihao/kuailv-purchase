"""从订单行生成短期可执行预览。每次调用最多点一次加号，始终回读购物车。"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
import secrets
import sqlite3
import time
from typing import Callable

from .cart_screen import CartView
from .device import Device, Review
from .ledger import Ledger, Progress, request_hash, source_key
from .mobile import MobileShop
from .packing import Bundle, choices, clean, exact_name, suggestion
from .plan import fingerprint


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


def _context(plan: dict, store: dict, line: dict) -> str:
    return fingerprint([plan["batch"], store["key"], store["app"], line])


def _price_list(options: list[Bundle]) -> str:
    return fingerprint(sorted((option.signature, option.bought) for option in options))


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

    def _lock(self):
        return device_lock(self.lock_path) if self.lock_path else nullcontext()

    def _remember(self, draft: Preview) -> str:
        now = time.monotonic()
        self.pending = {
            k: v for k, v in self.pending.items() if v.expires > now and v.key != draft.key
        }
        token = secrets.token_urlsafe(24)
        self.pending[token] = draft
        return token

    def invalidate(self) -> None:
        self.pending.clear()

    def _validate(self, plan: dict, store: dict, line: dict) -> str:
        if not store["app"].strip():
            raise Review("请先绑定完整的快驴门店名")
        if self.lock_path:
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

    def preview(self, plan: dict, store: dict, line: dict, *, multi_store=False) -> dict:
        key = self._validate(plan, store, line)
        with self._lock():
            device = self.connect()
            shop = MobileShop(device, store["app"])
            cart = shop.cart(switch=True)
            state = self.ledger.verify(key, request_hash(store, line), cart.quantities)
            if state and state.done:
                return {"status": "already", "message": "已处理过该订单行，购物车数量与上次回读一致"}
            products = shop.search(line["query"])
            options = choices(line, products)
            comparison = _price_list(options)
            before = cart.quantities
            cart = shop.cart({p.supplier for p in products})
            if cart.quantities != before:
                raise Review("搜索期间购物车发生变化，请重新预览")
            if state:
                options = [o for o in options if o.signature == state.signature]
                if not options:
                    raise Review("上次只完成了部分加购，原规格或价格已变化，请人工核对")
            eligible = [o for o in options if not _conflicts(cart, line, o, state)]
            if options and not eligible:
                raise Review("购物车已有同名商品，已保留原数量，请人工核对")
            selected, reason = suggestion(line, eligible)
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
                )
            )
            return {
                "status": "ready",
                "ticket": ticket,
                "message": reason,
                "options": [option.info() for option in eligible],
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
            shop = MobileShop(device, store["app"])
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
            current = shop.search(line["query"])
            if _price_list(choices(line, current)) != draft.comparison:
                raise Review("商品价格、购买标记或库存已变化，请重新预览")
            target = next(
                p.product for p in option.packs if cart.quantities.get(p.product.sku, 0) < p.count
            )

            def reserve():
                if draft.expires <= time.monotonic():
                    raise Review("加购预览已过期，请重新预览")
                self.ledger.reserve(draft.key, request, option, target.sku, cart.quantities, state)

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
                )
            )
            return {
                "status": "next",
                "ticket": next_ticket,
                "receipt": receipt,
                "message": "已核对一份",
            }

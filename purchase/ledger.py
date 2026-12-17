"""本机逐次加购日志。只保存哈希和件数，点击前提交，回读成功再确认。"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import json
import sqlite3

from .device import Review
from .packing import Bundle, clean
from .plan import fingerprint


def source_key(batch: str, store: str, line: dict) -> str:
    # 宽表重新导出或混入新单时，原订单号和品项编码仍代表同一笔采购。
    if line.get("order_id") and line.get("item_code"):
        return fingerprint(["order", store, line["order_id"], line["item_code"]])
    return fingerprint(["file", store, batch, clean(line["name"]), line["unit"]])


def request_hash(store: dict, line: dict) -> str:
    """分开记录来源和需求。相同来源改量或重新绑定后，不能沿用原结果。"""
    fields = [store["app"], line["name"], line["qty"], line["unit"],
              line.get("spec", ""), line.get("order_date", ""), line.get("category", "")]
    if line.get("allow_ungraded") is True:
        fields.append("允许按规格核对未标等级商品")
    return fingerprint(fields)


def cart_hash(values: dict[str, int]) -> str:
    return fingerprint(sorted(values.items()))


@dataclass(frozen=True)
class Progress:
    request: str
    signature: str
    target: dict[str, int]
    confirmed: dict[str, int]
    pending: str
    expected_hash: str
    revision: int

    @property
    def done(self):
        return not self.pending and self.confirmed == self.target


class Ledger:
    def __init__(self, db: sqlite3.Connection):
        self.db = db
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS cart_progress (
                source TEXT PRIMARY KEY,
                request TEXT NOT NULL,
                signature TEXT NOT NULL,
                target TEXT NOT NULL,
                confirmed TEXT NOT NULL,
                pending TEXT NOT NULL,
                expected_hash TEXT NOT NULL,
                revision INTEGER NOT NULL,
                updated TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """
        )

        db.execute("""CREATE TABLE IF NOT EXISTS cart_evidence (
            source TEXT NOT NULL, sku TEXT NOT NULL, supplier TEXT NOT NULL, price TEXT NOT NULL,
            PRIMARY KEY(source, sku))""")

    def evidence(self, keys):
        # 仅使用同单已点击或正在核验的 SKU，不凭价格猜商户。
        result = {}
        for key in keys:
            state = self.get(key)
            if state:
                for sku, supplier, price in self.db.execute(
                    "SELECT sku,supplier,price FROM cart_evidence WHERE source=?", (key,)
                ):
                    if sku == state.pending or state.confirmed.get(sku, 0):
                        result[sku] = (supplier, price)
        return result

    def get(self, key: str) -> Progress | None:
        row = self.db.execute(
            """
            SELECT request, signature, target, confirmed, pending, expected_hash, revision
            FROM cart_progress WHERE source=?
        """,
            (key,),
        ).fetchone()
        if not row:
            return None
        return Progress(row[0], row[1], json.loads(row[2]), json.loads(row[3]), *row[4:])

    def _matches_order_cart(self, key, pending, cart, order_keys):
        if key not in order_keys:
            return False
        expected = Counter()
        for order_key in order_keys:
            progress = self.get(order_key)
            if progress:
                if order_key != key and progress.pending:
                    return False
                expected.update(progress.confirmed)
        expected[pending] += 1
        return dict(expected) == cart

    def verify(self, key: str, request: str, cart: dict[str, int], *, order_keys=()) -> Progress | None:
        state = self.get(key)
        if not state:
            return None
        if state.request != request:
            raise Review("相同订单的门店、品项或数量已改变，请对照原购物车核实")
        confirmed = Counter(state.confirmed)
        if state.pending:
            # 点击后超时也只核对回读。无法排除延迟生效时，绝不重放。
            if state.expected_hash != cart_hash(cart) and not self._matches_order_cart(key, state.pending, cart, order_keys):
                raise Review("上次点击结果待核对，购物车与预期不符，已暂停重试")
            confirmed[state.pending] += 1
        if any(cart.get(sku, 0) != confirmed[sku] for sku in state.target):
            raise Review("购物车与此前已确认的数量不符，请核对是否已下单或手动改量")
        if state.pending:
            with self.db:
                changed = self.db.execute(
                    """
                    UPDATE cart_progress SET confirmed=?, pending='', expected_hash='',
                        revision=revision+1, updated=CURRENT_TIMESTAMP
                    WHERE source=? AND revision=? AND pending=?
                """,
                    (json.dumps(confirmed), key, state.revision, state.pending),
                ).rowcount
                if changed != 1:
                    raise Review("另一个任务正在核对相同商品，请重新预览")
            return self.get(key)
        return state

    def reserve(
        self,
        key: str,
        request: str,
        bundle: Bundle,
        sku: str,
        cart: dict[str, int],
        previous: Progress | None,
        *, before=None,
    ) -> None:
        target = bundle.quantities
        if previous and (
            previous.request != request
            or previous.pending
            or previous.signature != bundle.signature
            or previous.target != target
        ):
            raise Review("已有其他加购计划或未确认的点击")
        counts = previous.confirmed if previous else {}
        if any(cart.get(k, 0) != counts.get(k, 0) for k in target):
            raise Review("购物车中已存在同款或数量已变化")
        if sku not in target or cart.get(sku, 0) >= target[sku]:
            raise Review("该规格已达到计划数量")
        expected = cart_hash({**cart, sku: cart.get(sku, 0) + 1})
        with self.db:
            if before:
                before()
            if previous:
                changed = self.db.execute(
                    """
                    UPDATE cart_progress SET pending=?, expected_hash=?, revision=revision+1,
                        updated=CURRENT_TIMESTAMP
                    WHERE source=? AND signature=? AND revision=? AND pending=''
                """,
                    (sku, expected, key, bundle.signature, previous.revision),
                ).rowcount
            else:
                changed = self.db.execute(
                    """
                    INSERT INTO cart_progress
                        (source, request, signature, target, confirmed, pending, expected_hash, revision)
                    VALUES (?, ?, ?, ?, '{}', ?, ?, 1)
                    ON CONFLICT(source) DO NOTHING
                """,
                    (key, request, bundle.signature, json.dumps(target), sku, expected),
                ).rowcount
            if changed != 1:
                raise Review("同一订单已开始处理，请先核对购物车")
            product = next(p.product for p in bundle.packs if p.product.sku == sku)
            self.db.execute("INSERT OR REPLACE INTO cart_evidence VALUES(?,?,?,?)",
                            (key, sku, product.supplier, str(product.price)))

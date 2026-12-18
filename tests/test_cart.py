from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from purchase.cart import CartTask, reconcile
from purchase.ledger import Ledger
from purchase.packing import Product, Pack, Bundle
from purchase.device import Review
from decimal import Decimal


class CartTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.task = CartTask("批次1", "甲店", "货号1", 3)

    def check(self, task, current, status, target=None):
        result = reconcile(self.db, task, active_store=task.store, current=current)
        self.assertEqual((result.status, result.target), (status, target))
        self.assertTrue(result.reason)

    def test_timeout_late_success_and_cart_cleared_after_confirmation(self):
        self.check(self.task, 0, "add", 3)
        for count in (0, 1, 4):
            self.check(self.task, count, "review")
        self.check(self.task, 3, "done", 3)
        self.check(self.task, 3, "done", 3)
        self.check(self.task, 0, "review")

    def test_batch_partial_or_unknown_never_replays_and_full_cart_recovers(self):
        ledger = Ledger(self.db)
        item = Product("测试", "商户", "1斤", Decimal(1), "斤", Decimal(2))
        bundle = Bundle((Pack(item, 3),))
        ledger.reserve("item", "request", bundle, item.sku, {}, None, count=3)
        for quantity in (0, 1, 2, 4):
            with self.assertRaises(Review):
                ledger.verify("item", "request", {item.sku: quantity})
            self.assertTrue(ledger.get("item").pending)
            with self.assertRaises(Review):
                ledger.reserve("item", "request", bundle, item.sku, {item.sku: quantity}, ledger.get("item"), count=1)
        state = ledger.verify("item", "request", {item.sku: 3})
        self.assertTrue(state.done)
        self.assertFalse(state.pending)

    def test_batch_intent_survives_restart_and_partial_cart_stays_blocked(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "batch.sqlite3"
            item = Product("测试", "商户", "1斤", Decimal(1), "斤", Decimal(2))
            bundle = Bundle((Pack(item, 3),))
            with closing(sqlite3.connect(path)) as db:
                Ledger(db).reserve("item", "request", bundle, item.sku, {}, None, count=3)
            with closing(sqlite3.connect(path)) as db:
                ledger = Ledger(db)
                with self.assertRaises(Review):
                    ledger.verify("item", "request", {item.sku: 2})
                self.assertTrue(ledger.get("item").pending)
                self.assertTrue(ledger.verify("item", "request", {item.sku: 3}).done)

    def test_preexisting_even_if_count_matches_or_cart_is_later_cleared(self):
        for initial in (1, 3, 5):
            task = replace(self.task, batch=str(initial))
            self.check(task, initial, "review")
            self.check(task, 3, "review")
            self.check(task, 0, "review")

    def test_plan_change_never_replaces_original_intent(self):
        self.check(self.task, 0, "add", 3)
        updated = replace(self.task, packs=5)
        for count in (0, 3, 5):
            self.check(updated, count, "review")
        self.check(self.task, 3, "done", 3)

    def test_store_mismatch_does_not_reserve_task(self):
        with self.assertRaisesRegex(ValueError, "门店"):
            reconcile(self.db, self.task, active_store="乙店", current=0)
        self.check(self.task, 0, "add", 3)

    def test_all_three_keys_are_independent(self):
        for task in (self.task, replace(self.task, batch="批次2"),
                     replace(self.task, store="乙店"), replace(self.task, sku="货号2")):
            self.check(task, 0, "add", 3)
            self.check(task, 0, "review")

    def test_invalid_inputs_do_not_reserve_task(self):
        for field, value in [("batch", ""), ("store", "  "), ("sku", "货号1 "),
                             ("packs", 0), ("packs", 1.5), ("packs", True), ("packs", 2**63)]:
            task = replace(self.task, **{field: value})
            with self.subTest(task=task), self.assertRaises(ValueError):
                reconcile(self.db, task, active_store=task.store, current=0)
        for count in (-1, None, False, 3.0):
            with self.subTest(current=count), self.assertRaises(ValueError):
                reconcile(self.db, self.task, active_store=self.task.store, current=count)
        self.check(self.task, 0, "add", 3)

    def test_concurrent_workers_only_one_add_and_restart_is_safe(self):
        start = Barrier(4)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "cart.db"

            def worker(_):
                with closing(sqlite3.connect(path)) as db:
                    start.wait(timeout=5)
                    return reconcile(db, self.task, active_store=self.task.store, current=0).status

            with ThreadPoolExecutor(max_workers=4) as pool:
                statuses = list(pool.map(worker, range(4)))
            self.assertCountEqual(statuses, ["add", "review", "review", "review"])
            with closing(sqlite3.connect(path)) as db:
                result = reconcile(db, self.task, active_store=self.task.store, current=3)
                self.assertEqual(result.status, "done")

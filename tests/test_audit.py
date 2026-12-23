import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from purchase.agent.audit import _review_batches, audit, candidates, decide, review_and_publish, validate_reviews
from purchase.agent.checkpoint import item_state, task
from purchase.agent.model import Config
from purchase.agent.schemas import Phase
from purchase.device import Review
from purchase.snapshots import ManualCarts
from tests import test_agent_cart


class AuditBatchTests(TestCase):
    def test_ten_lines_and_partial_stock_are_reviewed_once_in_order(self):
        entries = [dict(code=i, products=[{}]*count)
                   for i, count in enumerate([1, 1, 1, 4, 2, 1, 0, 1, 2, 1])]
        batches = list(_review_batches(entries))
        self.assertEqual([len(group) for group in batches], [3, 2, 3, 2])
        self.assertTrue(all(sum(len(v["products"]) for v in batch) <= 6 for batch in batches))
        self.assertEqual([v for batch in batches for v in batch], entries)

    def test_length_limit_preserves_one_large_line_without_an_empty_batch(self):
        entries = [dict(code=i, products=[], notes="图"*count)
                   for i, count in enumerate([35000, 35000, 72000, 1])]
        self.assertEqual(list(_review_batches(entries)), [[e] for e in entries])
        self.assertEqual(list(_review_batches([])), [])


class AuditTests(TestCase):
    def setUp(self):
        p = self.p = test_agent_cart.TransactionTests()
        self.addCleanup(p.doCleanups)
        p.setUp()
        p.add()
        p.h.observe()
        p.add()
        self.model = Mock(config=Config())
        self.agent = SimpleNamespace(db=p.db, source=p.source, model=self.model, memories={},
                                     trace=p.h.trace, report=Mock())
        self.verdict = dict(code="01", status="完全符合", reason="实物完整", evidence="2斤两份", advice="通过")
        self.model.ask.side_effect = self.evaluate
        self.carts = ManualCarts(p.root)
        self.view = p.order.read()

    def evaluate(self, role, data, **options):
        self.assertEqual(role, "reviewer")
        self.assertEqual(len(data["actual"]), 2)
        return options["validate"]({"items": [self.verdict]})

    def publish(self):
        p = self.p
        return review_and_publish(self.agent, p.store, [p.row], p.order, self.view, p.order.differences(self.view))

    def command(self, action, **kw):
        p = self.p
        return decide(p.db, p.source, self.carts.pending()[0]["ticket"], action, "01", **kw)

    def test_existing_goods_are_displayed_without_blocking_manual_payment(self):
        data = self.publish()
        self.assertTrue(data["reviews"]["01"]["accepted"])
        self.assertEqual(data["doc"]["total"], "6.5")
        self.assertEqual(self.carts.pending()[0]["phase"], Phase.PAYMENT)
        self.model.ask.assert_not_called()
        self.assertEqual(self.command("extra"), Phase.PAYMENT)
        self.assertEqual(self.p.phone.counts[self.p.extra.sku], 1)
        self.assertEqual(self.p.db.execute("SELECT stage FROM purchase_runs").fetchone(), ("cart_ready",))

    def test_estimated_quantity_is_advisory_before_payment(self):
        from purchase.agent.checkpoint import item_state, save_item
        selected = item_state(self.p.db, self.p.source, "01")["selected"]
        selected.update(estimated=True,warning="按包装估算，需核实")
        save_item(self.p.db,self.p.source,"01",Phase.ADD,selected=selected)
        data = self.publish()
        self.assertFalse(data["reviews"]["01"]["accepted"])
        self.assertEqual(self.carts.pending()[0]["phase"], Phase.PAYMENT)
        with self.assertRaisesRegex(Review, "估算"):
            self.command("accept-all")
        self.command("extra")
        self.assertEqual(self.command("accept"), Phase.PAYMENT)

    def test_review_is_per_line_and_allows_manual_ownership(self):
        self.verdict["status"] = "品牌替代"
        self.publish()
        old = self.carts.pending()[0]["ticket"]
        self.command("extra")
        p = self.p
        with self.assertRaises(Review):
            decide(p.db, p.source, old, "accept-all")
        self.command("remember", note="同店优先原包装")
        self.assertEqual(self.command("accept"), Phase.PAYMENT)
        self.assertEqual(p.db.execute("SELECT count(*) FROM agent_memory WHERE permanent").fetchone()[0], 1)
        self.command("manual")
        self.assertTrue(task(p.db, p.source)["takeover"])
        with self.assertRaises(Review):
            p.order.open()

    def test_reselect_and_designate_keep_original_change_visible(self):
        p = self.p
        card = p.catalog.cards[p.key].copy()
        card.update(title="示例甜菜小装", candidate_id="other", package="1斤")
        with p.db:
            p.catalog._store(card)
        self.publish()
        current = dict(p.phone.counts)
        model = Mock()
        model.ask.side_effect = lambda role, data, **kw: kw["validate"](
            {"candidate_id":"other","reason":"可替换"})
        self.command("reselect", model=model)
        row, = self.carts.pending()[0]["reviews"]
        self.assertEqual(row["replacement"]["candidate_id"], "other")
        self.assertEqual(row["selected"]["candidate_id"], p.key)
        self.assertEqual(self.command("designate", candidate_id=p.key), Phase.PAYMENT)
        with self.assertRaises(Review):
            self.command("designate", candidate_id="made-up")
        self.assertEqual(p.phone.counts, current)

    def test_audit_detects_missing_rows_and_refuses_global_ok(self):
        p = self.p
        with self.assertRaises(Review):
            validate_reviews({"ok":True}, {"01"})
        with self.assertRaises(Review):
            validate_reviews({"items":[self.verdict]*2}, {"01","02"})
        self.model.ask.side_effect = Review("审核超时")
        data = audit(self.agent,p.store,[p.row],p.order,self.view,p.order.differences(self.view))
        self.assertEqual(data["reviews"]["01"]["status"], "信息不足")
        self.publish()
        self.assertEqual(self.carts.pending()[0]["phase"], Phase.PAYMENT)
        self.model.ask.assert_called_once()
        self.assertEqual(self.command("takeover"), Phase.PAYMENT)
        self.assertTrue(item_state(p.db,p.source,"01")["done"])
        self.assertFalse(json.loads(p.db.execute("SELECT payload FROM manual_carts").fetchone()[0])["doc"]["paid"])

    def test_reselection_and_local_preview_use_only_verified_candidate_photos(self):
        from hashlib import sha256
        from PIL import Image
        p = self.p
        picture = Image.new("RGB", (360, 720), "green")
        obs, _ = p.h.trace.observe("01", picture, {})
        box = [12, 20, 144, 152]
        photo = dict(box=box, observation=obs, sha256=sha256(picture.crop(box).tobytes()).hexdigest())
        other = dict(p.catalog.cards[p.key], title="甜菜小袋", candidate_id="other", package="1斤", photo=photo)
        with p.db:
            p.catalog._store(other)
            p.catalog._store(dict(other, candidate_id="large", package="99斤", photo=dict(photo, sha256="0"*64)))
        self.publish()
        result = candidates(p.db, p.source, p.row, preview_trace=p.h.trace)
        self.assertEqual([v["candidate_ids"] for v in result["pictures"]], [["other"]])
        self.assertTrue(result["pictures"][0]["src"].startswith("data:image/jpeg;base64,"))
        def choose(role, data, **kw):
            self.assertEqual(role, "reselect")
            self.assertEqual([q["candidate_id"] for q in data["quotes"]], ["other"])
            self.assertEqual(data["product_images"][0]["candidate_ids"], ["other"])
            self.assertEqual(kw["images"][0].size, (132, 132))
            return kw["validate"]({"candidate_id":"other", "reason":"可见绿色示意图"})
        model = Mock()
        model.ask.side_effect = choose
        self.command("reselect", model=model, trace=p.h.trace)
        with self.assertRaises(Review):
            self.command("reselect", model=model, trace=p.h.trace)
        with self.assertRaises(Review):
            self.command("designate", candidate_id="large")
        self.assertEqual(model.ask.call_count, 1)

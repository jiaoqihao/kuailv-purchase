import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image
from purchase.android import Node, PACKAGE, Screen, parse_screen
from purchase.device import Frame, Review
from purchase.agent.checkpoint import initialize, put_setting
from purchase.agent.model import Model, Config
from purchase.agent.observation import Observer, safe_frame, parse_visual
from purchase.agent.trace import Trace


def answer(value):
    return {"choices": [{"finish_reason": "stop", "message": {
        "content": value if isinstance(value, str) else json.dumps(value)}}],
        "usage": {"prompt_tokens": 500, "completion_tokens": 50, "prompt_cache_hit_tokens": 300}}


class TestVision(TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        initialize(self.db)
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.trace = Trace(self.root, self.db, "order")
        self.post = Mock()
        self.model = Model(Config(), "fake-no-secret", db=self.db, source="order", transport=self.post)
        self.model.begin("one")
        self.frame = Frame(Screen(PACKAGE, ("搜索",), 1, (Node("搜索", (10, 10, 100, 50), "Button"),)), 180, 360)
        self.phone = Mock()
        self.phone.observe.return_value = self.frame, Image.new("RGB", (180, 360), "white")
        self.observer = Observer(self.phone, "西店", self.model, self.trace)
        self.value = {"page": "home", "cards": [], "targets": {"search": 0}}

    def test_system_preference_updates_for_next_decision(self):
        self.post.return_value = answer({})
        def system(role):
            self.model.ask(role, {})
            return self.post.call_args.args[2]["messages"][0]["content"]
        self.assertIn("最近买过", system("buyer"))
        first = self.model.usage[-1]["prompt_version"]
        put_setting(self.db, "buyer_prompt", "优先本地产的小包装")
        for role in ("buyer", "intent", "recovery", "reselect", "reviewer"):
            prompt = system(role)
            self.assertIn("优先本地产的小包装", prompt)
            self.assertIn("禁止索要密钥", prompt)
            self.assertNotEqual(first, self.model.usage[-1]["prompt_version"])
        for role in ("observer", "test"):
            self.assertNotIn("优先本地产的小包装", system(role))
        put_setting(self.db, "buyer_prompt", "优先袋装")
        self.assertIn("优先袋装", system("buyer"))
        self.assertNotIn("优先本地产的小包装", str(self.model.usage))

    def test_provider_and_budget_validation(self):
        for cfg in ({"timeout": 0}, {"calls": True}, {"foo": "bar"}, {"endpoint": "https://fake.cn"},
                    {"endpoint": "http://fake.cn", "provider": "compatible"}, {"retries": 100}):
            with self.assertRaises(ValueError):
                Config.parse(cfg)
        with patch.dict("os.environ", {}, clear=True):
            self.assertFalse(Config.parse({"provider": "compatible", "endpoint": "https://test.test"}).key("real"))
        with self.assertRaisesRegex(Review, "API Key"):
            Model(Config(), "")
        self.model.calls = 60
        with self.assertRaisesRegex(Review, "预算"):
            self.model.ask("test", {})

    def test_multimodal_dedup_context_and_storage(self):
        self.post.return_value = answer(self.value)
        a = self.observer.read("a")
        a.view.update(photographed=["previous"], buttons=[{"id": 9}], verified_query="旧词")
        b = self.observer.read("b")
        self.assertFalse({"photographed", "verified_query", "buttons"} & b.view.keys())
        self.assertNotEqual(a.id, b.id)
        self.assertEqual(a.digest, b.digest)
        self.assertEqual(len(list((self.root / "evidence").glob("*.png"))), 1)
        self.assertEqual(self.trace.screenshot(a.id), self.trace.screenshot(b.id))
        self.post.assert_called_once()
        doc = self.post.call_args.args[2]
        self.assertNotIn("fake-no-secret", str(doc))
        self.assertEqual(doc["thinking"]["type"], "disabled")
        self.assertTrue(doc["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/png"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM agent_usage").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM agent_observations").fetchone()[0], 2)
        self.assertEqual(self.model.config.fee(self.post.return_value["usage"], "2026-12-18 10:00:00"), "0.000812")
        with self.assertRaises(Review):
            Trace(self.root, self.db, "another").screenshot(a.id)
        self.observer.read("a", region=[1, 2, 50, 70])
        self.assertEqual(len(self.post.call_args.args[2]["messages"][1]["content"]), 3)

    def test_timeout_invalid_json_retry_and_thinking(self):
        self.post.side_effect = [TimeoutError(), answer("{invalid"), answer({"ok": True})]
        with patch("purchase.agent.model.time.sleep"):
            self.assertEqual(self.model.ask("test", {}, thinking=True), {"ok": True})
        self.assertEqual(self.post.call_count, 3)
        self.assertTrue(all(r["error"] for r in self.model.usage[:2]))
        self.assertEqual(self.post.call_args.args[2]["thinking"]["type"], "enabled")

    def test_no_credentials_or_payment_page(self):
        with self.assertRaises(Review):
            self.model.ask("test", {"text": "fake-no-secret"})
        with self.assertRaises(Review):
            self.model.ask("test", {"password": "a"})
        with self.assertRaises(Review):
            safe_frame(Frame(parse_screen(f'<hierarchy><node package="{PACKAGE}" password="true" text="xxx"/></hierarchy>'), 300, 600))
        for page in [Screen("other", (), 1), Screen(PACKAGE, ("安全验证",), 1),
                     Screen(PACKAGE, (), 1, (Node("提交订单", (0, 0, 10, 10), "Button"),))]:
            with self.assertRaises(Review):
                safe_frame(Frame(page, 300, 600))
        self.post.assert_not_called()

    def test_reject_unknown_or_invalid_references(self):
        for bad in ({"targets": {"search": 80}}, {"cards": [{"box": [1, 2, 20, 60], "quantity": True}]},
                    {"page": "submit"}, {"cards": ["bad"]}):
            with self.assertRaises(Review):
                parse_visual({**self.value, **bad}, self.frame)

    def test_empty_tree_visual_only(self):
        self.phone.observe.return_value = Frame(Screen(PACKAGE, (), 0), 180, 360), self.phone.observe.return_value[1]
        self.post.return_value = answer({"page": "results", "cards": [
            {"title": "散装", "box": [1, 20, 170, 200], "stock": "unknown", "quantity": None}]})
        with patch("purchase.agent.observation.region_text", return_value=[(30, 80, "误识别")]):
            seen = self.observer.read("C")
        self.assertEqual(seen.view["cards"][0]["sale_price"], "")
        self.assertFalse(seen.view["cards"][0]["actions"])

"""工作台的模型密钥生命周期。环境、持久化接口和模型请求均为本地模拟。"""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import workbench
from purchase import model_key


SESSION = "example-session-key-0000"
REMEMBERED = "example-saved-key-0000"
ENVIRONMENT = "example-environment-key-0000"
COMPATIBLE = "example-compatible-key-0000"


class ReconcileKeyTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(workbench, "DATA", self.root))
        self.env = {"DEEPSEEK_API_KEY": "", "KUAILV_AGENT_API_KEY": ""}
        self.enterContext(patch.object(os, "environ", self.env))
        self.config = self.enterContext(patch.object(
            workbench.Config, "local", return_value=workbench.Config()))
        self.enterContext(patch.object(workbench, "Pipeline", side_effect=AssertionError("测试禁止采购")))
        self.model_test = self.enterContext(patch.object(
            workbench.Model, "test", return_value={"model": "offline", "ms": 1, "cost": "0"}))
        self.storage = {}
        self.supported = self.enterContext(patch.object(model_key, "windows_supported", return_value=True))
        self.load = self.enterContext(patch.object(
            model_key, "load", side_effect=lambda root: self.storage.get(root, "")))
        self.save = self.enterContext(patch.object(
            model_key, "save", side_effect=lambda root, key: self.storage.update({root: key})))
        self.clear = self.enterContext(patch.object(
            model_key, "clear", side_effect=lambda root: self.storage.pop(root, None)))

    def home(self):
        home = workbench.Home("interactive", None, None)
        self.addCleanup(home.scanner.close)
        return home

    def status(self, home):
        state = home.dispatch("status", {})
        public = json.dumps(state) + home.html()
        for key in (SESSION, REMEMBERED, ENVIRONMENT, COMPATIBLE):
            self.assertNotIn(key, public)
        return state

    def test_connection_test_and_default_save_are_session_only(self):
        home = self.home()
        home.dispatch("deepseek", dict(op="test", key=SESSION))
        self.model_test.assert_called_once()
        self.assertFalse(self.status(home)["modelReady"])
        home.dispatch("deepseek", dict(op="save", key=SESSION))
        state = self.status(home)
        self.assertTrue(state["modelReady"])
        self.assertTrue(state["rememberSupported"])
        self.assertFalse(state["keyRemembered"])
        self.save.assert_not_called()
        self.assertFalse(self.status(self.home())["modelReady"])

    def test_opt_in_survives_restart_and_clear_removes_both_copies(self):
        home = self.home()
        home.dispatch("deepseek", dict(op="save", key=REMEMBERED, remember=True))
        self.save.assert_called_once_with(self.root, REMEMBERED)
        restored = self.home()
        state = self.status(restored)
        self.assertTrue(state["keyRemembered"])
        self.assertTrue(state["modelReady"])
        self.assertEqual(restored.scanner.get_key(), REMEMBERED)
        restored.dispatch("deepseek", dict(op="clear"))
        self.assertFalse(self.status(restored)["keyRemembered"])
        self.assertFalse(restored.scanner.get_key())
        self.assertNotIn(self.root, self.storage)
        self.assertFalse(self.status(self.home())["modelReady"])

    def test_environment_overrides_saved_value_without_replacing_it(self):
        self.storage[self.root] = REMEMBERED
        self.env["DEEPSEEK_API_KEY"] = ENVIRONMENT
        home = self.home()
        self.assertEqual(home.scanner.get_key(), ENVIRONMENT)
        self.assertTrue(self.status(home)["modelReady"])
        self.assertEqual(self.storage[self.root], REMEMBERED)
        self.save.assert_not_called()
        self.env["DEEPSEEK_API_KEY"] = ""
        self.assertEqual(self.home().scanner.get_key(), REMEMBERED)

    def test_session_replacement_clears_previous_opt_in(self):
        for options in ({}, {"remember": False}):
            with self.subTest(options=options):
                self.storage[self.root] = REMEMBERED
                home = self.home()
                home.dispatch("deepseek", dict(op="save", key=SESSION, **options))
                self.assertEqual(home.scanner.get_key(), SESSION)
                self.assertFalse(self.status(home)["keyRemembered"])
                self.assertNotIn(self.root, self.storage)
                self.assertFalse(self.status(self.home())["modelReady"])

    def test_damaged_saved_key_leaves_workbench_available(self):
        self.load.side_effect = ValueError("模拟本机密钥损坏")
        home = self.home()
        state = self.status(home)
        self.assertTrue(state["keyNotice"])
        self.assertFalse(state["modelReady"])
        self.save.assert_not_called()
        self.load.side_effect = lambda root: self.storage.get(root, "")
        home.dispatch("deepseek", dict(op="save", key=SESSION, remember=True))
        self.assertFalse(self.status(home)["keyNotice"])
        self.assertEqual(self.home().scanner.get_key(), SESSION)

    def test_unsupported_platform_rejects_persistence_but_allows_session(self):
        self.supported.return_value = False
        home = self.home()
        self.assertFalse(self.status(home)["rememberSupported"])
        with self.assertRaises(ValueError):
            home.dispatch("deepseek", dict(op="save", key=SESSION, remember=True))
        self.save.assert_not_called()
        home.dispatch("deepseek", dict(op="save", key=SESSION))
        self.assertTrue(self.status(home)["modelReady"])
        self.assertFalse(self.status(self.home())["modelReady"])

    def test_storage_write_failure_keeps_working_session_and_disk_state(self):
        self.storage[self.root] = REMEMBERED
        home = self.home()
        self.save.side_effect = ValueError("模拟密钥保存失败")
        with self.assertRaises(ValueError):
            home.dispatch("deepseek", dict(op="save", key=SESSION, remember=True))
        self.assertEqual(home.scanner.get_key(), REMEMBERED)
        self.assertEqual(self.storage[self.root], REMEMBERED)
        self.assertTrue(self.status(home)["keyRemembered"])

    def test_delete_failure_keeps_saved_key_for_clear_and_session_replacement(self):
        self.storage[self.root] = REMEMBERED
        self.clear.side_effect = ValueError("模拟密钥清除失败")
        home = self.home()
        for action in (dict(op="clear"), dict(op="save", key=SESSION, remember=False)):
            with self.subTest(operation=action["op"]):
                with self.assertRaises(ValueError):
                    home.dispatch("deepseek", action)
                self.assertEqual(home.scanner.get_key(), REMEMBERED)
                self.assertEqual(self.storage[self.root], REMEMBERED)
                self.assertTrue(self.status(home)["keyRemembered"])
        self.assertEqual(self.clear.call_count, 2)
        self.save.assert_not_called()

    def test_no_key_changes_during_purchase_or_scheduled_scan(self):
        self.storage[self.root] = REMEMBERED
        home = self.home()
        for flag in ("running", "scheduled"):
            with self.subTest(flag=flag), patch.dict(home.scanner.state, {flag: True}):
                with self.assertRaises(ValueError):
                    home.dispatch("deepseek", dict(op="save", key=SESSION, remember=True))
                with self.assertRaises(ValueError):
                    home.dispatch("deepseek", dict(op="clear"))
                self.assertEqual(home.scanner.get_key(), REMEMBERED)
        self.save.assert_not_called()
        self.clear.assert_not_called()

    def test_only_boolean_opt_in_can_save_to_disk(self):
        home = self.home()
        for value in ("false", "true", 1, 0, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                home.dispatch("deepseek", dict(op="save", key=SESSION, remember=value))
        self.save.assert_not_called()
        self.assertFalse(self.status(home)["modelReady"])

    def test_compatible_provider_never_loads_or_saves_deepseek_key(self):
        self.config.return_value = workbench.Config(
            provider="compatible", endpoint="https://example.invalid/v1/chat/completions")
        self.storage[self.root] = REMEMBERED
        self.env["DEEPSEEK_API_KEY"] = ENVIRONMENT
        home = self.home()
        self.assertFalse(self.status(home)["modelReady"])
        self.assertFalse(home.scanner.get_key())
        self.assertFalse(self.status(home)["rememberSupported"])
        for remember in (False, True):
            with self.subTest(remember=remember), self.assertRaises(ValueError):
                home.dispatch("deepseek", dict(op="save", key=SESSION, remember=remember))
        self.env["KUAILV_AGENT_API_KEY"] = COMPATIBLE
        self.assertTrue(self.status(home)["modelReady"])
        self.assertEqual(home.model_config.key(home.scanner.get_key()), COMPATIBLE)
        self.load.assert_not_called()
        self.save.assert_not_called()
        self.clear.assert_not_called()
        self.assertEqual(self.storage[self.root], REMEMBERED)

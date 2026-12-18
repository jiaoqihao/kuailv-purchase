from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch

import workbench
from purchase.agent.checkpoint import Settings, bind_task, bound_engine, order_source
from purchase.pipeline import Pipeline
from purchase.scanner import Scanner
from purchase.snapshots import signature


class EngineTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(workbench, "DATA", self.root))
        self.enterContext(patch("purchase.advisor.environment_key", return_value=""))

    def home(self):
        home = workbench.Home("interactive", None, None)
        self.addCleanup(home.scanner.close)
        return home

    def test_workbench_rejects_duplicate_listener(self):
        with workbench.WorkbenchServer(("127.0.0.1", 0), workbench.Handler) as live:
            with self.assertRaises(OSError):
                with workbench.WorkbenchServer(live.server_address, workbench.Handler):
                    pass

    def test_buyer_prompt_can_be_saved_while_running(self):
        home = self.home()
        home.dispatch("purchase-engine", {"purchase_engine": "agent"})
        value = "土豆优先中果\n豆腐优先上次的品牌"
        with home.scanner.lock:
            home.scanner.state["running"] = True
            self.assertEqual(home.dispatch("buyer-prompt", {"prompt": value}), {"prompt": value})
            home.scanner.state["running"] = False
        home.api_key = "hidden-secret-value"
        for invalid in (None, {}, True, "字"*4001, home.api_key, "sk-"+"x"*26):
            with self.assertRaises(ValueError):
                home.dispatch("buyer-prompt", {"prompt":invalid})
        saved = self.home().dispatch("status", {})
        self.assertEqual(saved["buyerPrompt"], value)
        self.assertIn("最近买过", saved["promptDefault"])
        self.assertEqual(saved["purchase_engine"], "agent")
        home.dispatch("buyer-prompt", {"prompt":""})
        self.assertEqual(home.dispatch("status", {})["buyerPrompt"], "")

    def test_engine_api_persistence_and_key_guard(self):
        home = self.home()
        self.assertEqual(home.dispatch("purchase-engine", {})["purchase_engine"], "program")
        home.dispatch("purchase-engine", {"purchase_engine": "agent"})
        for action, data in (("start", {}), ("schedule", {"enabled": True, "scan_time": "20:00"})):
            with self.assertRaisesRegex(ValueError, "API Key"):
                home.dispatch(action, data)
        self.assertFalse(home.scanner.status()["running"])
        self.assertEqual(self.home().dispatch("status", {})["purchase_engine"], "agent")
        with self.assertRaises(ValueError):
            home.dispatch("purchase-engine", {"purchase_engine": []})

    def test_switch_during_task_forbidden_and_selected_engine_forwarded(self):
        home = self.home()
        start, finish = Event(), Event()
        runner = Mock()

        def run(report):
            start.set()
            finish.wait(3)
            return "done", "ok"

        runner.run.side_effect = run
        home.scanner.factory = lambda: runner
        home.api_key = "test"
        home.scanner.set_engine("agent")
        try:
            home.scanner.start()
            self.assertTrue(start.wait(2))
            self.assertEqual(runner.purchase_engine, "agent")
            with self.assertRaisesRegex(ValueError, "执行"):
                home.scanner.set_engine("program")
        finally:
            finish.set()

    def test_bound_engine_survives_global_mode_change_and_old_tasks_use_program(self):
        p = Pipeline(self.root, self.root, None, mode="direct")
        self.addCleanup(p.close)
        s = dict(key="s", app="东店")
        lines = [dict(item_code="1", name="苹果", qty="1", unit="箱")]
        key = order_source("A")
        bind_task(p.db, key, s, "A", lines, "agent", signature(s, lines))
        self.assertEqual(bound_engine(p.db, key, "program"), "agent")
        with p.db:
            p.db.execute("INSERT INTO cart_builds VALUES(?,?,?)", ("西店", order_source("B"), "B"))
        self.assertEqual(bound_engine(p.db, order_source("B"), "agent"), "program")
        self.assertEqual(bound_engine(p.db, order_source("C"), "agent"), "agent")

    def test_missing_category_can_be_completed_only_before_cart_work(self):
        p = Pipeline(self.root, self.root, None, mode="direct")
        self.addCleanup(p.close)
        store = dict(key="s", app="东店")
        old = [dict(item_code="1", name="蚝油", qty="12", unit="瓶", category="")]
        new = [dict(old[0], category="客用餐")]
        source = order_source("A")
        bind_task(p.db, source, store, "A", old, "program", signature(store, old))
        result = bind_task(p.db, source, store, "A", new, "program", signature(store, new))
        self.assertEqual(result["original"]["lines"], new)
        self.assertEqual(p.db.execute("SELECT count(*) FROM agent_events WHERE source=? AND event=?",
                                     (source, "补全未开始任务类别")).fetchone()[0], 1)
        changed_qty = [dict(new[0], qty="13")]
        with self.assertRaisesRegex(Exception, "快照不一致"):
            bind_task(p.db, source, store, "A", changed_qty, "program", signature(store, changed_qty))

        source2 = order_source("B")
        bind_task(p.db, source2, store, "B", old, "program", signature(store, old))
        with p.db:
            p.db.execute("INSERT INTO agent_carts VALUES(?,?,?,?)", (source2, "[]", "[]", "now"))
        with self.assertRaisesRegex(Exception, "快照不一致"):
            bind_task(p.db, source2, store, "B", new, "program", signature(store, new))

    def test_daily_uses_selected_engine(self):
        from datetime import datetime, timedelta
        now = [datetime(2026, 12, 10, 19, 59, 59)]
        hit = Event()
        runner = Mock()
        runner.run.side_effect = lambda report: (hit.set() or ("done", "ok"))
        settings = Settings(self.root)
        scan = Scanner(lambda: runner, interactive=True, now=lambda: now[0],
                       settings=settings, get_key=lambda: "fake")
        self.addCleanup(scan.close)
        scan.schedule("20:00", True)
        scan.set_engine("agent")
        with scan.lock:
            now[0] += timedelta(seconds=1)
            scan.lock.notify_all()
        self.assertTrue(hit.wait(3))
        self.assertEqual(runner.purchase_engine, "agent")
        self.assertEqual(scan.status()["trigger"], "定时")

    def test_auto_purchase_is_independent_and_remembered(self):
        home = self.home()
        self.assertIs(home.dispatch("status", {})["auto_purchase"], True)
        home.dispatch("purchase-engine", {"purchase_engine":"agent"})
        for value in (0, "false", None, []):
            with self.assertRaises(ValueError):
                home.dispatch("auto-purchase", {"enabled":value})
        home.dispatch("auto-purchase", {"enabled":False})
        with self.assertRaisesRegex(ValueError, "设置已改变"):
            home.dispatch("start", {"auto_purchase":True})
        saved = self.home()
        self.assertFalse(saved.dispatch("status", {})["auto_purchase"])
        self.assertEqual(saved.scanner.status()["purchase_engine"], "agent")
        runner = Mock()
        started, release = Event(), Event()
        def run(report):
            started.set()
            release.wait(3)
            return "done","ok"
        runner.run.side_effect = run
        saved.scanner.factory = lambda:runner
        try:
            saved.dispatch("start", {"auto_purchase":False})
            self.assertTrue(started.wait(2))
            self.assertFalse(runner.auto_purchase)
            with self.assertRaisesRegex(ValueError, "执行"):
                saved.dispatch("auto-purchase", {"enabled":True})
        finally:
            release.set()
        home.dispatch("auto-purchase", {"enabled":True})
        with self.assertRaisesRegex(ValueError, "API Key"):
            home.dispatch("start", {})

    def test_daily_can_read_demand_without_model(self):
        from datetime import datetime,timedelta
        now=[datetime(2026,12,10,19,59,59)]
        runner=Mock()
        hit=Event()
        runner.run.side_effect=lambda report: (hit.set() or ("done","ok"))
        scan=Scanner(lambda:runner,interactive=True,settings=Settings(self.root),now=lambda:now[0])
        self.addCleanup(scan.close)
        scan.set_engine("agent")
        scan.set_auto_purchase(False)
        scan.schedule("20:00",True)
        with scan.lock:
            now[0]+=timedelta(seconds=1)
            scan.lock.notify_all()
        self.assertTrue(hit.wait(3))
        self.assertFalse(runner.auto_purchase)
        self.assertTrue(scan.status()["scheduled"])

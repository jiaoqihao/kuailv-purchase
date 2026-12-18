"""验证本机采购记忆、凭据保留和不依赖手机、模型及网站的逐帧回放。"""
import json
from unittest import TestCase
from unittest.mock import patch

from PIL import Image
from purchase.agent import memory, replay
from purchase.agent.checkpoint import order_source, task, event
from purchase.agent.schemas import encode
from purchase.agent.trace import Trace
from purchase.device import Review
from purchase.history import stamp
from tests import test_direct


class TestMemoryReplay(TestCase):
    def setUp(self):
        self.case = test_direct.DirectTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.host = self.case.pipe
        self.db = self.host.db
        self.root = self.host.root
        self.order = "EXAMPLE"
        self.source = order_source(self.order)
        self.trace = Trace(self.root, self.db, self.source)

    def test_explicit_preference_is_scoped_and_revocable(self):
        self.assertEqual(self.case.process_and_confirm()[0], "done")
        cur = task(self.db, self.source)
        other = dict(cur, source="other")
        self.assertFalse(memory.lookup(self.db, cur, "01"))
        prior = memory.lookup(self.db, other, "01")
        self.assertEqual({r["kind"] for r in prior}, {"门店偏好", "商品知识"})
        self.assertTrue(all("单次" in r["scope"] for r in prior))
        memory.record(self.db, cur, "01", "门店偏好", prior[0]["detail"])
        self.assertEqual(memory.lookup(self.db, other, "01")[-1]["occurrences"], 2)
        for note in ["少量多次", "优先小包装"]:
            memory.preference(self.db, cur, "01", note)
        self.assertEqual([r["detail"]["note"] for r in memory.lookup(self.db, other, "01")
                          if "长期" in r["scope"]], ["优先小包装"])
        self.assertFalse(memory.lookup(self.db, dict(other, store="隔壁"), "01"))
        self.assertFalse(memory.lookup(self.db, other, "02"))
        memory.forget(self.db, other, "01")
        self.assertFalse(any("note" in x.get("detail", {}) for x in memory.lookup(self.db, other, "01")))
        with self.assertRaises(Review):
            memory.record(self.db, cur, "01", "商品知识", {"note":"禁止"}, permanent=True)

    def test_failures_actions_buttons_and_actual_deal_replay(self):
        self.assertEqual(self.case.process_and_confirm()[0], "done")
        source = self.source
        obs, _ = self.trace.observe("01", Image.new("RGB",(80,40)), {"tree":["搜索"]})
        with self.db as db:
            event(db,source,"本页按钮",dict(observation_id=obs,buttons=["搜索"]),"01")
            event(db,source,"异常恢复",dict(problem="搜索栏隐藏"),"01")
            db.execute("INSERT INTO agent_actions VALUES(?,?,?,?,?,?,?,?)",
                ("a",source,"01",stamp(),"滑动","confirmed",
                 encode(dict(observation_id=obs,args=dict(direction="下"))),encode("已刷新")))
            db.execute("INSERT INTO agent_usage VALUES(NULL,?,?,?,?)",
                (source,"01",stamp(),encode(dict(ms=750,prompt_tokens=50,cached_tokens=4,
                 completion_tokens=12,cost="0.00025"))))
            memory.experience(db,source,"01")
        with patch("purchase.pipeline.Pipeline.device",side_effect=AssertionError), \
             patch("purchase.agent.model.Model.__init__",side_effect=AssertionError):
            data = replay.view(self.root,self.order)
            screen = replay.view(self.root,self.order,obs)
        self.assertEqual(data["usage"]["total"]["cost"],"0.00025")
        self.assertEqual(data["usage"]["rows"]["01"]["seconds"],"0.75")
        self.assertEqual(data["exceptions"][-1]["data"]["problem"], "搜索栏隐藏")
        self.assertEqual(data["memory"][-1]["data"]["issues"], ["搜索栏隐藏"])
        self.assertEqual(data["reconciliation"]["data"]["total"],"5.23")
        self.assertEqual(data["receipts"][0]["reference"],"KL_EXAMPLE")
        self.assertEqual(screen["actions"][0]["result"],"已刷新")
        self.assertEqual(screen["buttons"]["buttons"],["搜索"])
        self.assertTrue(screen["image"].startswith("data:image/png;base64,"))
        with self.assertRaises(Review):
            replay.view(self.root,"another",obs)
        with self.assertRaises(Review):
            replay.view(self.root,self.order,"../local.sqlite3")

    def test_diagnostics_expire_but_payment_and_unresolved_click_survive(self):
        blank=Image.new("RGB",(70,40),"white")
        initial, key = self.trace.observe("01",blank,dict(page="搜索"))
        paid, _ = self.trace.observe("@receipt",blank,dict(page="实购"),permanent=True)
        with self.db as db:
            db.execute("UPDATE agent_observations SET at='2020-01-01'")
            db.execute("INSERT INTO agent_writes VALUES(?,?,?,?,?,?,?,?,?)",
                       ("w",self.source,"01","sku",0,1,"unknown",stamp(),json.dumps({})))
        self.trace.prune()
        self.assertEqual(self.trace.screenshot(initial),self.trace.screenshot(paid))
        with self.db as db:
            db.execute("UPDATE agent_writes SET status='confirmed'")
        self.trace.prune()
        with self.assertRaises(Review):
            self.trace.screenshot(initial)
        self.assertTrue(self.trace.file(key).exists())
        self.assertTrue(self.trace.screenshot(paid))

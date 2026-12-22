"""离线回放列表、详情及刷新；不操作真实手机。"""
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from purchase.agent.catalog import Catalog
from purchase.agent.checkpoint import initialize
from purchase.agent.harness import Harness, validate_command
from purchase.agent.model import Config
from purchase.agent.navigation import Button, Navigator, StaleNavigation
from purchase.agent.observation import Observer
from purchase.agent.orchestrator import DecisionLoop
from purchase.agent.recovery import Budget
from purchase.agent.trace import Trace
from purchase.android import Node, Screen, PACKAGE
from purchase.device import Frame, Review
from purchase.mobile import MobileShop


def screen(*rows):
    nodes = tuple(Node(text, (x, y, x+100, y+36), "TextView") for text, x, y in rows)
    return Frame(Screen(PACKAGE, tuple(n.text for n in nodes), len(nodes), nodes), 1080, 2340)


def listing(top=550, query="馒头"):
    return screen((query, 200, 105), ("综合排序", 45, 280), ("老面馒头", 420, top),
                  ("月售2000+", 420, top+70), ("1kg/袋", 420, top+200),
                  ("¥4.28", 650, top+200), ("+", 910, top+200))


def detail(title="老面馒头"):
    return screen(("月售2000+", 100, 500), ("1kg/袋", 100, 650), (title, 100, 750),
                  ("每袋10个", 100, 850), ("加入收藏", 100, 2200), ("购物车", 350, 2200),
                  ("加入购物车", 740, 2200))


class RecoveryTests(TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        initialize(self.db)
        trace = Trace(Path(self.enterContext(TemporaryDirectory())), self.db, "test")
        self.phone = Mock(spec=["capture","image","identity","tap","back","scroll","settle"])
        img = Image.new("RGB", (1080,2340), "white")
        ImageDraw.Draw(img).rectangle([60,570,160,730], fill="green")
        self.phone.image.return_value = img
        self.phone.capture.return_value = listing()
        shop = MobileShop(self.phone, "演练东店")
        shop._verified = True
        self.line = dict(item_code="C", name="大馒头", unit="个", qty="10", spec="")
        model = Mock()
        def ask(role, context, *, validate, **kwargs):
            self.assertEqual(role, "observer")
            if any(n[1]=="加入购物车" for n in context["nodes"]):
                return validate(dict(page="detail", cards=[]))
            return validate(dict(page="results", cards=[dict(title="老面馒头", package="1kg/袋",
                    sale_price="4.28", stock="available", monthly_sales="月售2000+",
                    evidence=[2,3,4,5,6], box=[30,400,1080,2300])]))
        model.ask.side_effect = ask
        self.h = Harness(Observer(self.phone, shop.store, model, trace), Navigator(shop), Budget(Config()),
                         self.line, [], catalog=Catalog(self.db,"test",self.line))
        self.h.nav.last_query = "馒头"

    def click(self, kind):
        i, = [i for i,b in self.h.buttons.items() if b.kind==kind]
        self.h.call(dict(observation_id=self.h.seen.id, tool="点击按钮", args={"button":i}))

    def review(self, text="没有可用加号或报价"):
        return dict(observation_id=self.h.seen.id, review=text)

    def test_no_quote_detail_returns_once_and_rechecks_evidence(self):
        with patch("purchase.agent.pricing.explore", return_value={"quotes":[]}):
            self.h.observe()
        self.click("detail")
        self.phone.capture.return_value = detail()
        self.h.observe()
        for reason in ("品种不符", "门店变化，无法加购", "已点击加号但结果不明"):
            self.assertEqual(self.h.recover_navigation(self.review(reason)), self.review(reason))
        cmd = self.h.recover_navigation(self.review())
        self.assertEqual(cmd["tool"], "返回")
        self.assertIn("review", self.h.recover_navigation(self.review()))
        self.h.call(cmd)
        self.phone.back.assert_called_once_with()
        self.phone.capture.return_value = listing()
        self.h.observe()
        self.assertNotIn("detail", [b.kind for b in self.h.buttons.values()])
        row, = self.h.catalog.visible.values()
        self.assertEqual(row["detail"]["labels"], ["每袋10个"])
        self.phone.tap.assert_called_once_with((470,568))

    def test_decision_loop_recovers_detail_without_reusing_old_offers(self):
        self.phone.tap.side_effect = lambda *args: setattr(self.phone.capture, "return_value", detail())
        self.phone.back.side_effect = lambda: setattr(self.phone.capture, "return_value", listing())
        model = Mock()
        pages = []
        def decide(role, data, *, validate, **kwargs):
            current = data["current"]
            pages.append(current["page"])
            oid = current["observation_id"]
            if len(pages) == 1:
                self.assertFalse(data["comparison"]["quotes"])
                self.assertEqual(len(data["comparison"]["estimate_options"]), 1)
                control, = [b for b in current["buttons"] if b["label"].startswith("商品详情")]
                return validate(dict(observation_id=oid, tool="点击按钮", args={"button": control["id"]}))
            if len(pages) == 2:
                return validate(dict(observation_id=oid, review="本页仅显示包装，无可购报价"))
            quote, = data["comparison"]["quotes"]
            self.assertEqual((quote["actual"],quote["count"]), ("10",1))
            self.assertTrue(quote["detail_screen"])
            self.assertFalse(data["comparison"].get("estimate_options"))
            return validate(dict(observation_id=oid, review="人工核实商品等级"))
        model.ask.side_effect = decide
        self.assertEqual(DecisionLoop(model,self.h,{},{}).run(), {"review":"人工核实商品等级"})
        self.assertEqual(pages, ["results","detail","results"])
        self.assertEqual(self.db.execute("SELECT tool FROM agent_actions ORDER BY rowid").fetchall(),
                         [("点击按钮",),("返回",)])
        self.assertEqual(self.db.execute("SELECT count(*) FROM agent_writes").fetchone()[0], 0)

    def test_unrelated_detail_or_locked_item_cannot_trigger_navigation(self):
        self.phone.capture.return_value = detail()
        self.h.observe()
        self.assertEqual(self.h.recover_navigation(self.review()), self.review())
        self.phone.capture.return_value = listing()
        self.h.observe()
        self.click("detail")
        self.phone.capture.return_value = detail("其他商品")
        self.h.observe()
        self.assertEqual(self.h.recover_navigation(self.review()), self.review())
        self.phone.capture.return_value = detail()
        self.h.observe()
        self.h.catalog.locked_id = "already_added"
        self.assertEqual(self.h.recover_navigation(self.review()), self.review())
        self.phone.back.assert_not_called()

    def test_verified_edge_scrolled_once_without_touching_plus(self):
        self.phone.capture.return_value = listing(2000)
        seen = self.h.observe()
        self.assertIn("手指向上", seen.view["navigation"])
        swipe = self.h.recover_navigation(self.review())
        self.assertEqual(swipe, dict(tool="滑动", args={"direction":"上"}, observation_id=seen.id))
        self.h.call(swipe)
        self.phone.scroll.assert_called_once_with(forward=True)
        self.h.observe()
        self.assertIn("review", self.h.recover_navigation(self.review()))
        self.h.nav.last_query = "油条"
        self.h.observe()
        self.assertFalse(self.h.search_verified)
        self.assertIn("review", self.h.recover_navigation(self.review()))
        self.phone.tap.assert_not_called()

    def test_stale_controls_are_skipped_without_taps_and_restored_after_query_changes(self):
        for i in range(2):
            self.phone.capture.return_value = listing()
            self.h.observe()
            self.phone.capture.return_value = listing(600+i)
            with self.assertRaises(StaleNavigation):
                self.click("detail")
        self.phone.capture.return_value = listing()
        self.h.observe()
        self.assertNotIn("detail", [b.kind for b in self.h.buttons.values()])
        self.assertIn("focus", [b.kind for b in self.h.buttons.values()])
        self.phone.tap.assert_not_called()
        self.h.nav.last_query = "老面"
        self.phone.capture.return_value = listing(query="老面")
        self.h.observe()
        self.assertIn("detail", [b.kind for b in self.h.buttons.values()])

    def test_transient_layout_must_match_exactly_before_navigation(self):
        self.h.observe()
        self.phone.capture.side_effect = [listing(615),listing()]
        self.click("detail")
        self.phone.tap.assert_called_once_with((470,568))
        self.phone.settle.assert_called_once_with()

    def test_no_progress_limits_repeated_expansion_but_not_collapse_or_new_price(self):
        seen = self.h.observe()
        recovery = self.h.recovery
        controls = {1: Button("expand", "全部规格 · 老面馒头", (450,500)),
                    2: Button("expand", "收起 · 老面馒头", (450,550)),
                    3: Button("plus", "＋ 老面馒头", (950,610),candidate="A")}
        for _ in range(2):
            self.assertEqual(recovery.prepare("馒头", seen, controls), controls)
            recovery.record("馒头", seen, controls[1])
        self.assertEqual(set(recovery.prepare("馒头",seen,controls)), {2,3})
        seen.view["cards"][0]["sale_price"] = "4.29"
        self.assertEqual(recovery.prepare("馒头",seen,controls), controls)

    def test_locked_or_partial_cart_remains_available_after_repeat_limit(self):
        self.phone.capture.return_value = listing()
        for _ in range(2):
            self.h.observe()
            self.click("detail")
        self.h.observe()
        self.assertNotIn("detail", [b.kind for b in self.h.buttons.values()])
        self.h.catalog.locked_id = next(iter(self.h.catalog.visible))
        self.h.observe()
        self.assertIn("detail", [b.kind for b in self.h.buttons.values()])
        self.h.catalog.locked_id = None
        self.h.requirement["acquired"] = [{"count":1}]
        self.h.observe()
        self.assertIn("detail", [b.kind for b in self.h.buttons.values()])

    def test_estimates_require_a_visible_candidate_and_positive_integer_string(self):
        with patch("purchase.agent.pricing.explore", side_effect=lambda c,*args:dict(
                quotes=[],estimate_options=[dict(candidate_id=next(iter(c.visible)))])):
            seen = self.h.observe()
        (button,key), = [(i,b.candidate) for i,b in self.h.buttons.items() if b.kind=="plus"]
        selection = dict(candidate_id=key, count=1, reason="件数待验", difference="包装替代", estimated_size="10")
        cmd = dict(observation_id=seen.id,tool="点击按钮",args={"button":button},selection=selection)
        self.assertEqual(validate_command(cmd, seen), cmd)
        for invalid in (1,True,"-1","1.5","0","01","9999999",None):
            with self.assertRaises(Review):
                validate_command(dict(cmd,selection=dict(selection,estimated_size=invalid)), seen)
        self.phone.tap.assert_not_called()

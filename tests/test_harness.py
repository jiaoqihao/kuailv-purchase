from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock
from PIL import Image

from purchase.agent.checkpoint import initialize
from purchase.agent.harness import Harness, TOOLS, validate_command
from purchase.agent.intent import requirement, understand
from purchase.agent.model import Config
from purchase.agent.navigation import Button, Navigator
from purchase.agent.observation import Observer
from purchase.agent.orchestrator import DecisionLoop
from purchase.agent.recovery import Budget, BudgetExceeded
from purchase.agent.trace import Trace
from purchase.device import Review
from purchase.mobile import MobileShop
from purchase.simulation import VirtualDevice


class VisualPhone(VirtualDevice):
    def image(self):
        return Image.new("RGB", (self.width, self.height), ("white" if self.state == "home" else "gray"))


class SimModel:
    def __init__(self, phone, script=()):
        self.phone = phone
        self.script = iter(script)
        self.roles = []

    def ask(self, role, data, *, validate, **kw):
        self.roles.append(role)
        if role == "observer":
            page = self.phone.state
            result = {"page": page, "cards": []}
            for i, n in enumerate(data["nodes"]):
                if n[1] == "选规格":
                    result["cards"].append({"title": "示例", "box": [0, 300, 1080, 2000],
                                            "evidence": [n[0]], "actions": {"spec": n[0]}})
            return validate(result)
        name, args = next(self.script)
        if name == "review":
            return validate({"observation_id":data["current"]["observation_id"], "review":args["reason"]})
        if name == "点击按钮":
            args = {"button": next(b["id"] for b in data["current"]["buttons"] if b["label"].startswith(args))}
        return validate(dict(tool=name, args=args, observation_id=data["current"]["observation_id"]))


class HarnessTests(TestCase):
    def setUp(self):
        self.phone = VisualPhone()
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        initialize(self.db)
        self.shop = MobileShop(self.phone, self.phone.current)
        self.shop._verified = True
        self.model = SimModel(self.phone)
        self.trace = Trace(self.root, self.db, "order")
        self.observer = Observer(self.phone, self.phone.current, self.model, self.trace)
        self.h = Harness(self.observer, Navigator(self.shop), Budget(Config()), {"item_code": "C"}, [])

    def call(self, tool, **params):
        return self.h.call(dict(tool=tool, args=params, observation_id=self.h.seen.id))

    def test_home_search_uses_input_hint_instead_of_two_search_buttons(self):
        from purchase.android import Node
        self.phone.state = "home"
        seen = self.h.observe()
        hint = Node("搜索想要的商品", (162,195,864,270), "TextView")
        actions = (
            Node("搜索", (867,195,1050,270), "TextView"),
            Node("搜索", (865,108,1040,174), "TextView"),
        )
        nodes = (*seen.frame.nodes, *actions, hint)
        seen.frame = replace(seen.frame, page=replace(seen.frame.page, nodes=nodes,
                             texts=tuple(n.text for n in nodes)))
        buttons = Navigator(self.shop).buttons(seen,{})
        self.assertEqual([(b.kind,b.point) for b in buttons.values()], [("focus", hint.center)])

    def test_unauthorized_tools_missing_fields_stale_id_wrong_card_no_taps(self):
        seen = self.h.observe()
        for tool, params in [("adb", {}), ("shell", {}), ("payment", {}), ("cancel_order", {}),
                             ("add_one", {"candidate_id": 1}), ("open_detail", {"card": -1}),
                             ("scroll_up", {"x": 500, "y": 99}), ("search_product", {"query": "x&adb"}),
                             ("inspect_region", {"box": [0, -1, 10, 10]})]:
            with self.assertRaises(Review):
                self.call(tool, **params)
        self.assertEqual(set(TOOLS), {"点击按钮", "滑动", "输入文字", "返回", "等待"})
        self.h.observe()
        with self.assertRaisesRegex(Review, "过期"):
            validate_command({"tool": "open_search", "args": {}, "observation_id": seen.id}, self.h.seen)
        self.assertEqual(self.phone.trace, [])

    def test_dynamic_navigation_and_recovery(self):
        self.model.script = iter([("点击按钮", "去选购"), ("点击按钮", "搜索"),
                                  ("输入文字", {"text":"小白菜"}), ("点击按钮", "搜索"),
                                  ("点击按钮", "选规格"), ("滑动", {"direction":"上"}),
                                  ("滑动", {"direction":"下"}), ("review", {"reason":"价格需要核对"})])
        result = DecisionLoop(self.model, self.h, {}, {}).run()
        self.assertEqual(result["review"], "价格需要核对")
        self.assertIn("recovery", self.model.roles)
        self.assertTrue(self.phone.opened)
        self.assertEqual(self.h.nav.last_query, "小白菜")
        self.assertEqual(self.db.execute("SELECT count(*) FROM agent_actions").fetchone()[0], 7)

    def test_only_opened_matching_detail_sends_photo_and_only_own_attributes(self):
        from purchase.android import Node, Screen, PACKAGE
        from purchase.device import Frame
        seen = self.h.observe()
        labels = ("主图", "小点心", "单包约24个", "非真空", "点心·相似商品",
                  "单包约9个", "加入收藏", "购物车", "加入购物车")
        nodes = tuple(Node(label, (1, 1, 33, 11), "TextView") for label in labels)
        seen.frame = Frame(Screen(PACKAGE,labels,len(labels),nodes),1080,2340)
        seen.view = {"page":"detail","cards":[],"tools":["返回"],"buttons":[]}
        for title,match in (("小点心",True), ("其他",False)):
            model = Mock()
            loop = DecisionLoop(model,self.h,{}, {})
            loop.history = [{"button":"商品详情 · "+title}]
            loop._next()
            args,kwargs = model.ask.call_args
            self.assertEqual(bool(kwargs["images"]),match)
            if match:
                self.assertIs(kwargs["images"][0],seen.image)
                self.assertEqual(args[1]["detail_checks"][title]["attributes"], ["单包约24个","非真空"])
            else:
                self.assertNotIn("detail_checks",args[1])

    def test_new_foreground_or_store_never_performs_operation(self):
        self.h.observe()
        self.phone.current = self.phone.stores[0]
        with self.assertRaisesRegex(Review, "门店"):
            self.call("点击按钮", button=1)
        self.assertFalse(self.phone.trace)

    def test_unsubmitted_search_is_not_evidence_of_an_empty_result(self):
        self.model.script = iter([("点击按钮", "去选购"), ("点击按钮", "搜索"),
                                  ("输入文字", {"text":"小白菜"}), ("review", {"reason":"没有商品"}),
                                  ("点击按钮", "搜索"), ("review", {"reason":"价格需要核对"})])
        result = DecisionLoop(self.model, self.h, {}, {}).run()
        self.assertEqual(result["review"], "价格需要核对")
        self.assertEqual(self.h.nav.last_query,"小白菜")
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM agent_events WHERE event='请求复查'").fetchone()[0],1)

    def test_scanning_without_a_quote_switches_terms_and_then_leaves_the_item(self):
        self.h.observe()
        self.h.catalog = Mock(locked_id=None, selected=None, filled=set())
        self.h.cart = Mock()
        self.h.requirement["name"] = "客用餐-红豆"
        self.h.seen.view.update(page="results", tools=["点击按钮"], buttons=[{"id": 1}])
        self.h.buttons = {1: Button("focus", "搜索框", (1, 1))}
        self.h.search_verified = True
        self.h.nav.last_query = "红豆"
        self.h.budget.searches.add("红豆")
        loop = DecisionLoop(self.model, self.h, {"queries": ["红豆", "赤小豆"]}, {})
        for _ in range(3):
            self.assertIsNone(loop._navigation())
        self.assertEqual(loop._navigation()["args"], {"button": 1})
        self.h.seen.view.update(page="editor", tools=["输入文字"])
        self.assertEqual(loop._navigation()["args"], {"text": "赤小豆"})
        self.h.seen.view.update(page="results", tools=["点击按钮"])
        self.h.nav.last_query = "赤小豆"
        self.h.budget.searches.add("赤小豆")
        for _ in range(3):
            self.assertIsNone(loop._navigation())
        self.assertIn("先处理下一项", loop._navigation()["review"])
        self.assertFalse(self.phone.trace)

    def test_renew_search_plan_from_photos_without_changing_requirement(self):
        photo = Image.new("RGB",(50,50),"white")
        original = dict(name="点心",unit="盒",qty="8",spec="12个/盒")
        trial = {"previous_offers":[{"title":"小点心","package":"1kg×8盒","search":"小点心"}],
                 "product_images":[{"image":1,"title":"小点心","candidate_ids":["c1"]}]}
        model = Mock()
        def propose(role, context, **kwargs):
            self.assertEqual(role,"intent")
            self.assertIs(kwargs["images"][0],photo)
            self.assertEqual(context["retry"],trial)
            self.assertNotIn("prior_problem",context)
            return kwargs["validate"]({"food":"点心","queries":["小点心","蒸点心"],
                                       "qty":1, "notes":"先核对详情和图片"})
        model.ask.side_effect=propose
        plan = understand(model,original,[],retry=trial,images=[photo])
        self.assertEqual(plan["queries"],["小点心","蒸点心"])
        self.assertNotIn("qty",plan)
        self.assertEqual(original["qty"],"8")

    def test_stalled_search_switches_terms_and_can_use_verified_hot_dog_offer(self):
        self.h.observe()
        self.h.catalog = Mock(locked_id=None, selected=None, filled=set(), visible={})
        self.h.cart = Mock()
        self.h.requirement["name"] = "（补货）蛮香阁热狗香肠（早餐用）"
        self.h.seen.view.update(page="results", tools=["点击按钮"], buttons=[{"id":1}])
        self.h.buttons = {1: Button("focus", "搜索框", (1, 1))}
        self.h.search_verified = True
        self.h.nav.last_query = "蛮香阁热狗香肠"
        self.h.budget.searches.add("蛮香阁热狗香肠")
        loop = DecisionLoop(self.model, self.h, {"queries":["蛮香阁热狗香肠","热狗香肠"],
                            "variety":"热狗香肠"}, {})
        loop.problem = "模型返回的 JSON、字段或引用无效"
        self.assertEqual(loop._recover()["args"], {"button":1})
        self.assertIsNone(loop._recover())
        self.h.catalog.visible["carton"] = {}
        self.h.buttons[2] = Button("plus", "＋", (5, 5), candidate="carton")
        self.h.comparison["quotes"] = [dict(candidate_id="carton", title="[蛮香阁]原味热狗香肠",
            count=1, shortage=False, within=True, delta="0", unit_price="210", total="210",
            warning="按原单每箱10袋折算")]
        self.assertEqual(loop._recover()["selection"]["count"], 1)
        self.h.comparison["quotes"][0]["blocked"] = "规格冲突"
        self.assertIsNone(loop._fallback_offer())

    def test_hallucinated_card_control_transaction_or_hidden_target(self):
        self.phone.state = "results"
        self.phone.query = "小白菜"
        o = self.h.observe()
        self.assertFalse(any("结算" in b["label"] for b in o.view["buttons"]))
        with self.assertRaises(Review):
            self.call("点击按钮", button=3000)
        self.assertFalse(self.phone.trace)

    def test_hidden_search_must_overlap_the_verified_previous_results(self):
        from purchase.android import Node, Screen, PACKAGE
        from purchase.device import Frame
        from purchase.agent.observation import Observation
        def page(query="", sales="100", kind="results", missing=False):
            nodes = [Node("\ue051", (900, 90, 960, 155), "TextView"),
                     Node("综合排序", (30, 180, 240, 220), "TextView"),
                     Node("青菜", (315, 350, 600, 395), "TextView"),
                     Node("月售"+sales, (315, 425, 600, 455), "TextView")]
            if query:
                nodes.insert(0, Node(query, (80, 55, 800, 126), "EditText"))
            if missing:
                nodes.pop()
            screen = Screen(PACKAGE, tuple(n.text for n in nodes), len(nodes), tuple(nodes))
            return Observation("test", "digest", Frame(screen, 1080, 2200), None,
                               {"page":kind, "cards":[dict(title="青菜",monthly_sales=sales)]})
        self.h.nav.last_query = "新鲜蔬菜"
        self.h.previous = {"tool":"滑动"}
        self.assertFalse(self.h._verify_results(page()))
        for bad in [page("其他商品"),page(sales="101"),page(kind="detail"),page(missing=True)]:
            self.assertTrue(self.h._verify_results(page("新鲜蔬菜")))
            self.assertTrue(self.h._verify_results(page()))
            self.assertFalse(self.h._verify_results(bad))
            self.assertFalse(self.h._verify_results(page()))
        self.assertTrue(self.h._verify_results(page("新鲜蔬菜")))
        self.h.previous = {"tool":"返回"}
        self.assertFalse(self.h._verify_results(page()))
        self.assertFalse(self.phone.trace)

    def test_previous_result_price_hidden_behind_search_cannot_become_a_query(self):
        from purchase.android import Node, Screen, PACKAGE
        from purchase.agent.navigation import _header, result_matches
        from purchase.agent.observation import Observation
        from purchase.device import Frame
        from purchase.agent.catalog import Catalog
        def node(text,x,y,w=90):
            return Node(text, (x,y,x+w,y+60), "TextView")
        def observe(ns):
            f=Frame(Screen(PACKAGE,tuple(n.text for n in ns),len(ns),tuple(ns)),1080,2340)
            seen=Observation("test", "digest",f,None,{"page":"results","cards":[]})
            self.observer.read=Mock(return_value=seen)
            self.h.observe()
            return f,seen
        self.h.catalog=Catalog(self.db,"order",{"item_code":"C"})
        top=[node("\ue005",15,110,72),node("前一商品",125,110,220),node("\ue000",345,110,43)]
        listing=[node("综合排序",30,370),node("50斤",355,60),node("0.93",472,61),
                 node("自营",355,120),node("选规格",910,580)]
        f,visible=observe(top+listing)
        self.assertEqual(_header(f),top[1])
        self.assertTrue(result_matches(f,"前一商品"))
        self.assertFalse(result_matches(f,"50斤"))
        self.assertFalse(result_matches(f,"自营"))
        self.assertEqual([b["label"] for b in visible.view["buttons"]], ["搜索框 · 前一商品"])
        self.assertNotIn("滑动",visible.view["tools"])
        self.assertFalse(self.h.search_verified)
        f,hidden=observe([node("商品分类",40,80),node("\ue051",160,80)]+listing)
        self.assertFalse(hidden.view["buttons"])
        self.assertIsNone(_header(f))
        self.assertFalse(result_matches(f,"自营"))
        with self.assertRaises(Review):
            validate_command({"observation_id":hidden.id,"tool":"滑动","args":{"direction":"上"}},hidden)
        validate_command({"observation_id":hidden.id,"tool":"滑动","args":{"direction":"下"}},hidden)
        self.assertFalse(self.phone.trace)

    def test_budget_and_repeated_no_progress(self):
        self.model.script = iter([("等待", {})] * 6)
        with self.assertRaisesRegex(BudgetExceeded, "进展"):
            DecisionLoop(self.model, self.h, {}, {}).run()
        b = Budget(replace(Config(), searches=1, turns=1))
        b.search("a", "f")
        with self.assertRaises(BudgetExceeded):
            b.search("b", "f")
        b.failed.add(("a", "f"))
        with self.assertRaises(Review):
            b.search("a", "f")
        b.next()
        with self.assertRaises(BudgetExceeded):
            b.next()

    def test_original_order_immutable_and_query_not_restricted_to_original(self):
        row = dict(name="员工餐-番茄", unit="斤", qty="2", item_code="5", category="员工餐")
        req = requirement(dict(app="东", org="供应", warehouse="仓"), row)
        model = Mock()
        model.ask.side_effect = lambda role, data, **kw: kw["validate"](
            {"food": "番茄", "queries": ["西红柿", "西红柿", "番茄"]})
        self.assertEqual(understand(model, req, [])["queries"], ["西红柿", "番茄"])
        self.assertEqual(req["name"], "员工餐-番茄")

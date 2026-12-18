"""商品检索临时失败，重载仅限已核实词的前景结果页。"""
from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock
from purchase.agent.navigation import Navigator
from purchase.agent.observation import Observation, parse_visual
from purchase.android import PACKAGE,Node,Screen
from purchase.device import Frame, Review
from purchase.mobile import MobileShop,active_layer,failed_search
from purchase.simulation import VirtualDevice


def blocked(term="小白菜",extra=()):
    nodes=(
        Node("\ue005",(15,105,87,177),"TextView"),
        Node(term,(129,96,552,186),"TextView"),
        Node("\ue000",(552,96,597,186),"TextView"),
        Node("服务器开小差了，请稍后重试",(225,1305,852,1371),"TextView"),
        Node("重新加载",(408,1413,669,1512),"TextView"),
        Node("\ue012",(66,2139,132,2205),"TextView"),
        Node("3",(111,2112,153,2151),"TextView"),
        *extra,
        Node("首页",(69,87,156,153),"TextView"),
        Node("搜索",(865,165,1044,246),"TextView"),
    )
    return Frame(Screen(PACKAGE,tuple(n.text for n in nodes),len(nodes),nodes),1080,2340)


class FailurePhone(VirtualDevice):
    def __init__(self, failures=1):
        super().__init__()
        self.state="editor"
        self.failures=failures

    def capture(self):
        if self.state=="results" and self.failures:
            return blocked(self.query)
        return super().capture()

    def tap(self, point):
        if self.state=="results" and self.failures:
            term, retry=failed_search(self.capture())
            if point==retry.center:
                self.trace.append(("reload",self.query))
                self.failures-=1
                return
            if point==term.center:
                self.trace.append(("edit",self.query))
                self.state="editor"
                return
            raise AssertionError("不应点击背景")
        return super().tap(point)


class FailedSearchTests(TestCase):
    def setUp(self):
        self.phone=FailurePhone()
        self.shop=MobileShop(self.phone,self.phone.current)
        self.shop._verified=True

    def test_ignores_background_and_conflicting_buttons(self):
        f=active_layer(blocked())
        self.assertEqual(len(f.nodes),7)
        self.assertIsNotNone(failed_search(f))
        self.assertNotIn("首页",f.page.texts)
        for name in ("去结算","确认支付","删除","重新加载","请选择门店","确认订单"):
            bad=blocked(extra=(Node(name,(400,1413,670,1520),"TextView"),))
            self.assertIsNone(failed_search(bad))
        altered=replace(f,page=replace(f.page,sensitive=True))
        self.assertIsNone(failed_search(altered))

    def test_program_reloads_only_own_query_and_never_touches_product(self):
        self.shop.search("小白菜")
        self.assertEqual(self.phone.trace.count(("reload","小白菜")),1)
        self.assertFalse(any(a[0]=="plus" for a in self.phone.trace))

    def test_program_stops_after_two_reloads_and_next_query_opens_existing_field(self):
        self.phone.failures=4
        with self.assertRaisesRegex(Review,"已重载两次"):
            self.shop.search("测试蔬菜")
        self.assertEqual(self.phone.trace.count(("reload","测试蔬菜")),2)
        self.phone.failures=1
        self.shop.search("小白菜")
        self.assertIn(("edit","测试蔬菜"),self.phone.trace)
        self.assertEqual(self.phone.trace.count(("reload","小白菜")),1)

    def test_program_moved_button_or_changed_keyword_stops(self):
        f=active_layer(blocked())
        self.phone.tap=Mock()
        self.phone.capture=Mock(return_value=blocked("另一种商品"))
        for query in ("小白菜","另一个"):
            with self.assertRaises(Review):
                self.shop._reload_search(f,query)
        self.phone.tap.assert_not_called()

    def test_agent_only_offers_actual_retry_using_existing_click(self):
        f=active_layer(blocked())
        seen=Observation("a","b",f,None,parse_visual({"page":"home","cards":[{}]},f))
        self.assertEqual(seen.view["page"],"popup")
        self.assertEqual(seen.view["cards"],[])
        nav=Navigator(self.shop)
        nav.last_query="上次其他词"
        self.assertEqual([b.kind for b in nav.buttons(seen,{}).values()],["focus"])
        nav.last_query="小白菜"
        self.phone.state="results"
        self.phone.query=nav.last_query
        self.phone.failures=4
        for _ in range(2):
            b=nav.buttons(seen,{})[2]
            self.assertEqual(b.kind,"reload")
            nav.navigate(seen,"点击按钮",{"button":2},b)
        self.assertEqual([b.kind for b in nav.buttons(seen,{}).values()],["focus"])
        with self.assertRaises(Review):
            nav.navigate(seen,"点击按钮",{"button":2},b)
        self.assertEqual(self.phone.trace,[("reload","小白菜")]*2)

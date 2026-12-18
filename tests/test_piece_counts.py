from decimal import Decimal
from types import SimpleNamespace
from unittest import TestCase

from purchase.android import Node, Screen, PACKAGE
from purchase.device import Frame
from purchase.piece_counts import check_pieces, pack_labels
from purchase.packing import Product, choices
from purchase.agent.navigation import related_searches
from purchase.agent.pricing import calculate


class PieceCountTests(TestCase):
    def setUp(self):
        self.line=dict(unit="袋",qty="6",spec="48个/袋",category="客用餐",best_effort=True)
        self.card=dict(stock="available",supplier="甲",title="餐点",candidate_id="A",
                       package="0.82kg×2袋",sale_price="9.01")

    def test_correct_number_of_bags_cannot_mask_wrong_contents(self):
        for title,labels in [("餐点10个",()),("餐点",("单包约9-10个",)),("餐点",("每袋10只",)),
                             ("餐点（6个装）",()),("餐点",("9个/袋",))]:
            with self.subTest(labels=labels,title=title):
                quotes,bad=calculate(self.line,[dict(self.card,title=title,piece_labels=labels)])
                self.assertFalse(quotes)
                self.assertIn("件数冲突",bad["A"])
                p=Product(title,"甲","0.82kg×2袋",Decimal(2),"袋",Decimal("9.01"),sales=300,piece_labels=labels)
                self.assertEqual(choices(self.line,[p],round_up=True,same_product=lambda *a:True),[])

    def test_count_and_pack_levels_remain_independent(self):
        for labels,message in [(("单包约50只",),"差异"),((),"未核实"),(("48个/袋",),"")]:
            q,bad=calculate(self.line,[dict(self.card,piece_labels=labels)])
            self.assertFalse(bad)
            self.assertEqual((q[0]["count"],q[0]["total"],q[0]["actual"]),(3,"27.03","6"))
            self.assertIn(message,q[0]["warning"])
        line=dict(unit="盒",spec="12枚/盒")
        self.assertFalse(check_pieces(line,"鲜品","12枚×6盒").warning)
        self.assertTrue(check_pieces(line,"鲜品","3枚×6盒").conflict)
        self.assertFalse(check_pieces(line,"满赠5个","240g",("每箱24枚",)).conflict)
        self.assertFalse(check_pieces(dict(self.line,spec="500g/袋"),"组合10枚","1斤").conflict)

    def test_labels_are_local_to_the_product(self):
        f=SimpleNamespace(nodes=[SimpleNamespace(text=t) for t in
           ("单包约10个","商品","月售20","单包约48个","1公斤","¥","20","每包10个","下一个")])
        self.assertEqual(pack_labels(f,1,4),("单包约48个",))
        self.assertEqual(pack_labels(f,1,8),("单包约48个",))

    def test_horizontal_page_suggestions_are_raw_clues_not_controls(self):
        def node(text,x,y):
            return Node(text,(x,y,x+100,y+50),"TextView")
        head=(node("\ue005",0,110),node("原词",140,110),node("\ue000",250,110))
        ns=head+tuple(node(t,x,560) for t,x in
                     (("细面",30),("立即付款",200),("宽面",420),("全麦卷",700),("入库",1010)))+(node("综合排序",30,780),)
        frame=Frame(Screen(PACKAGE,tuple(n.text for n in ns),len(ns),ns),1080,2340)
        self.assertEqual(related_searches(frame),["细面","宽面","全麦卷","入库"])

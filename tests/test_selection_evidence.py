"""跨品类包装、真实图片证据约束、标签和报价筛选。"""
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image, ImageDraw

from purchase.agent.catalog import Catalog
from purchase.agent.checkpoint import initialize
from purchase.agent.harness import validate_command
from purchase.agent.identity import substantiate
from purchase.agent.photos import comparison, restore
from purchase.agent.pricing import explore
from purchase.agent.trace import Trace
from purchase.android import Node
from purchase.badges import recent_badge
from purchase.cards import locate_cards
from purchase.device import Review
from purchase.packing import Product, automatic_choice, choices
from tests.test_identity import offer,seen_offer


# 此处均为新的离线需求，名称只用作证据，大小与数量未从标题推断。
VARIETY = [
    ("新鲜蔬菜","菜心 茭白 莴笋 苦瓜 西蓝花 芥蓝","750g","斤","1.5"),
    ("水果","脐橙 蓝莓 山竹 哈密瓜 白桃 龙眼","2.5kg/箱","斤","5"),
    ("冷冻食品","虾滑 墨鱼丸 鱼豆腐 蟹柳 蛋挞皮 芝麻汤圆","500g×4袋/箱","kg","2"),
    ("肉类","牛腩 牛腱 鸡胸肉 小排 羊腿 鸭胗","4斤/包","克","2000"),
    ("鸡蛋","农场鸡蛋 绿壳鸡蛋 有机鸡蛋 白壳鸡蛋 富硒蛋 谷物蛋","3kg/50枚","枚","50"),
    ("粮油","小米 高粱米 玉米糁 全麦粉 糙米 红小豆","2.5公斤×4袋/箱","斤","20"),
    ("调味料","花椒油 生抽 料酒 白醋 香醋 芝麻油","500ml×6瓶/箱","升","3"),
    ("饮料","椰汁 矿泉水 燕麦奶 酸梅汤 乌龙茶 苏打水","0.33L×12罐/箱","毫升","3960"),
    ("复合包装","奶油球 沙拉酱 蜂蜜条 黄油块 冻干咖啡 海苔卷","10g×24包×5盒/箱","包","120"),
    ("多品牌","甲牌豆奶 乙牌豆奶 丙牌豆奶 甲牌牛奶 乙牌牛奶 丙牌牛奶","250ml×6瓶×4组/箱","瓶","24")
]


class SelectionTests(TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(TemporaryDirectory()))
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        initialize(self.db)
        self.trace=Trace(self.root,self.db,"new")

    def test_sixty_unseen_lines_multiple_brands_variants_and_amounts(self):
        codes=set()
        for n,(category,names,pack,unit,size) in enumerate(VARIETY):
            for i,title in enumerate(names.split()):
                with self.subTest(category=category,title=title):
                    x=i+1
                    target=D(size)*x
                    line=dict(name=title,item_code=f"N{n}{i}",qty=str(target),unit=unit)
                    cat=Catalog(self.db,"new",line)
                    price=D("7.03")+D(i)/100
                    high=offer(title,pack,str(price+1),supplier="甲")
                    low=offer(title,pack,str(price),supplier="乙")
                    cat.collect(seen_offer(high,offset=10*i),title)
                    cat.collect(seen_offer(low,offset=30*i),title)
                    result=cat.compare()
                    self.assertEqual(len(result["quotes"]),2)
                    q=next(q for q in result["quotes"] if q["supplier"]=="乙")
                    args=dict(candidate_id=q["candidate_id"],count=x,reason="对照折算单价",difference="完全符合")
                    selected=cat.choose(args)
                    self.assertEqual(D(selected["total"]),price*x)
                    self.assertEqual(D(selected["actual"]),target)
                    self.assertEqual(selected["delta"],"0")
                    codes.add(q["candidate_id"])
        self.assertEqual(len(codes),60)

    def test_program_prefers_valid_recent_tag_only_in_price_band(self):
        line=dict(query="秋葵",unit="斤",qty="5",category="员工餐",best_effort=True)
        base=Product("秋葵 普通","甲","5斤",D(5),"斤",D("10"),sales=5000,quality="普通")
        tagged=replace(base,supplier="乙",price=D("10.50"),purchase_label="最近买过",bought=True)
        for p,winner in [(tagged,"乙"),(replace(tagged,price=D("10.51")),"甲"),
                         (replace(tagged,purchase_label="高回购"),"甲"),(replace(tagged,supplier=""),"甲"),
                         (replace(tagged,spec="10斤",size=D(10)),"甲"),(replace(tagged,quality="尖货"),"甲")]:
            options=choices(line,[base,p],round_up=True)
            self.assertEqual(options[0].packs[0].product.supplier,winner)
            key,msg=automatic_choice(line,options)
            self.assertEqual(key,options[0].signature)
            self.assertEqual("最近买过" in msg,winner=="乙")
        cards=locate_cards(("最近买过","秋葵 普通","月售100+","5斤","¥10","菜场甲","进店"))
        self.assertEqual(cards[0].card.purchase_label,"最近买过")

    def test_badge_not_shared_with_neighbor_or_invented_by_model(self):
        card=dict(offer(),purchase_label="最近买过")
        for y,text,expected in [(530,"最近买过","最近买过"),(530,"高回购",""),(1370,"最近买过","")]:
            seen=seen_offer(card)
            nodes=seen.frame.nodes+(Node(text,(310,y,470,y+35),"TextView"),)
            seen.frame=replace(seen.frame,page=replace(seen.frame.page,nodes=nodes))
            self.assertEqual(substantiate(seen,card)["purchase_label"],expected)
        i=Image.new("RGB",(1080,2340),"white")
        ImageDraw.Draw(i).rectangle((345,524,492,562),fill=(255,142,5))
        for ocr,expected in [("最近买过","最近买过"),("买过","买过"),("高回购",""),("最近买遍","")]:
            with patch("purchase.visual_cards.region_text",return_value=[(2,3,ocr)]):
                self.assertEqual(recent_badge(i,505),expected)
        with patch("purchase.visual_cards.region_text",side_effect=Review("无法读图")):
            self.assertEqual(recent_badge(i,505),"")

    def test_program_bypasses_short_stock_and_keeps_full_case(self):
        line=dict(query="鱼丸",unit="袋",qty="6",category="员工餐",best_effort=True)
        bag=Product("鱼丸","甲","1kg",D(1),"kg",D("5"),sales=30,quality="普通",
                    purchase_label="最近买过",stock_limit=3)
        case=replace(bag,supplier="乙",spec="1kg×6袋",size=D(6),unit="袋",price=D("35"),
                     purchase_label="",stock_limit=1)
        self.assertEqual(choices(line,[bag],round_up=True),[])
        option,=choices(line,[bag,case],round_up=True)
        self.assertEqual(option.quantities,{case.sku:1})
        self.assertEqual(option.supplied_for(line),6)
        self.assertEqual(choices(dict(line,qty="3"),[bag],round_up=True)[0].quantities,{bag.sku:3})

    def test_photo_group_bound_to_exact_frame_and_visual_decision(self):
        card=offer()
        seen=seen_offer(card)
        ImageDraw.Draw(seen.image).ellipse((70,530,260,760),fill="green")
        seen.id,seen.digest=self.trace.observe("new",seen.image,{"picture":"spec"})
        v=substantiate(seen,card)
        table,images=comparison(self.trace,[dict(v,candidate_id=k) for k in ("a","b")])
        self.assertEqual((len(table),len(images)),(1,1))
        self.assertEqual(table[0]["candidate_ids"],["a","b"])
        self.assertEqual(images[0].getpixel((100,130)),(0,128,0))
        with self.assertRaises(Review):
            restore(self.trace,dict(v["photo"],sha256="0"*64))
        seen.view.update(buttons=[dict(id=1,candidate_id="a")],tools=["点击按钮"],photographed=["a","b"])
        cmd=dict(observation_id=seen.id,tool="点击按钮",args={"button":1},
                 selection=dict(candidate_id="a",count=1,reason="符合",difference="完全符合"))
        with self.assertRaises(Review):
            validate_command(cmd,seen)
        cmd["selection"]["visual"]="单颗绿色圆果，图示无法证明实际品质"
        self.assertEqual(validate_command(cmd,seen),cmd)

    def test_any_category_explores_other_packs_before_tolerating_excess(self):
        cat=Catalog(self.db,"new",dict(item_code="V",name="芦笋",qty="6",unit="斤"))
        cat.collect(seen_offer(offer("芦笋",pack="10斤",price="10")),"芦笋")
        result=explore(cat,{"芦笋"},{"选规格"},set(),5)
        self.assertTrue(result["quotes"][0]["blocked"])
        cat.collect(seen_offer(offer("芦笋",pack="5斤",price="6")),"绿芦笋")
        result=explore(cat,{"芦笋","绿芦笋"},{"选规格"},{"已展开"},5)
        self.assertEqual([v["actual"] for v in result["quotes"] if not v["blocked"]],["5"])

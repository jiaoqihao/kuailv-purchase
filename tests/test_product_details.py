"""商品详情与选品和核查共用一条证据链。"""
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from PIL import Image
from purchase.agent.audit import _review
from purchase.agent.checkpoint import initialize, event
from purchase.agent.details import linked_details, package_text
from purchase.agent.model import Config
from purchase.agent.pricing import calculate
from purchase.agent.schemas import encode
from purchase.agent.trace import Trace
from purchase.piece_counts import check_pieces


class DetailTests(TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        initialize(self.db)
        self.trace=Trace(Path(self.enterContext(TemporaryDirectory())), self.db, "test")
        self.line=dict(item_code="a", qty="5", unit="盒", spec="12枚/盒")
        self.card=dict(title="燕麦脆片", package="300g×5盒", candidate_id="candidate",
                       monthly_sales="月售60+",stock="available",supplier="厂家",
                       query="燕麦",sale_price="30")
        self.texts=["主图","月售60+",self.card["package"],self.card["title"],"国产",
                    "一盒12枚左右，一箱5盒。","相似商品","每盒6枚","加入收藏","购物车","加入购物车"]
        picture=Image.new("RGB",(60,120),"green")
        label="商品详情 · "+self.card["title"]
        initial,_=self.trace.observe("a",picture,{"visual":{"page":"results"}})
        cmd={"button":label,"args":{"button":3},"tool":"点击按钮"}
        self.detail,_=self.trace.observe("a",picture,dict(nodes=list(enumerate(self.texts)),
                    visual=dict(page="detail"),previous=cmd))
        end,_=self.trace.observe("a",picture,{"visual":{"page":"results"}})
        self.card.update(observation_id=end,photo={"observation":end},
                         observations=[dict(query="燕麦",price="30",id=oid) for oid in (initial,end)])
        with self.db:
            event(self.db,"test","本页按钮",dict(observation_id=initial,
                  buttons=[dict(id=3,label=label),dict(id=4,candidate_id="candidate",label="＋ 燕麦脆片")]),"a")
            self.db.execute("INSERT INTO agent_actions VALUES(?,?,?,?,?,?,?,NULL)",
                ("op","test","a","now","点击按钮","confirmed",encode(dict(cmd,observation_id=initial))))

    def test_same_listing_click_detail_return_and_matching_spec(self):
        proof=linked_details(self.trace,"a",self.card)
        self.assertEqual(proof["screen"],self.detail)
        self.assertEqual(proof["labels"],["一盒12枚左右"])
        q,bad=calculate(self.line,[dict(self.card,piece_labels=proof["labels"],detail=proof)])
        self.assertFalse(bad)
        self.assertEqual(q[0]["actual"],"5")
        self.assertEqual(q[0]["detail_screen"],self.detail)
        self.assertIn("差异",q[0]["warning"])
        self.assertIn("一盒12枚左右",q[0]["warning"])
        self.assertTrue(check_pieces(self.line,"套餐","300g",["每盒2枚"]).conflict)
        for changed in (dict(title="燕麦"),dict(package="100g"),dict(monthly_sales="月售6+"),
                        dict(candidate_id="other"),dict(query="燕麦脆片"),dict(sale_price="34")):
            self.assertIsNone(linked_details(self.trace,"a",dict(self.card,**changed)))
        self.db.execute("UPDATE agent_actions SET status='unknown'")
        self.assertIsNone(linked_details(self.trace,"a",self.card))

    def test_missing_screenshot_no_detail(self):
        self.assertIsNotNone(linked_details(self.trace,"a",self.card))
        self.db.execute("UPDATE agent_observations SET image='' WHERE id=?",(self.detail,))
        self.assertIsNone(linked_details(self.trace,"a",self.card))

    def test_neighbor_or_gift_not_used(self):
        for t in ("每满100赠一盒12枚","样品，每盒8枚","随机装，每盒6枚","其他规格，一盒6枚"):
            labels=list(self.texts)
            labels[5]=t
            self.assertEqual(package_text(labels,self.card),())
        self.assertEqual(package_text(self.texts+["燕麦脆片"],self.card),())

    def test_review_receives_original_detail_image_and_label(self):
        model=Mock(config=Config())
        proof=linked_details(self.trace,"a",self.card)
        row=dict(original=self.line,products=[dict(self.card,photo=None,detail=proof)])
        model.ask.return_value={"a":dict(status="包装替代")}
        _review(SimpleNamespace(model=model,trace=self.trace),[row],[],{})
        args,kwargs=model.ask.call_args
        self.assertEqual(args[1]["detail_images"],[dict(image=1,title="燕麦脆片",candidate_id="candidate",
                                    code="a",labels=["一盒12枚左右"])])
        self.assertEqual(kwargs["images"],[self.trace.screenshot(self.detail)])

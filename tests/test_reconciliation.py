"""独立成交样本。程序与智能体模式共用的回填、防重及差额校验。"""
from copy import deepcopy
from decimal import Decimal
from unittest import TestCase
from unittest.mock import Mock, patch

from purchase.agent.reconciliation import reconcile,edit,approve,latest,shipping_document,unit_price
from purchase.agent.checkpoint import task, order_source
from purchase.agent.recordbook import archive
from purchase.agent.settlement import request_shipping
from purchase.agent.schemas import Phase
from purchase.device import Review
from purchase.plan import number
from purchase.snapshots import ManualCarts
from tests import test_direct, paid_fixture
from tests.test_agent_pricing import history
from tests.receipt_fixtures import receipt


def records():
    lines,packs,items=[],[],[]
    for line,card,count,value,_ in history():
        lines.append(line)
        name=card["title"]
        common=dict(name=name,spec=card["package"],count=count,supplier=card["supplier"])
        packs.append(dict(common,code=line["item_code"],price=card["sale_price"],amount=value))
        items.append(dict(common,listed=card["sale_price"],net=value))
    return dict(original=dict(lines=lines),signature="snapshot"),dict(packs=packs),items


class CalculationTests(TestCase):
    def test_all_six_required_amount_examples(self):
        for name,qty,amount,price in [
            ("玉米","10","14.90","1.49"),("玉米改量","15","22.35","1.49"),
            ("小馒头","6","80.30","13.383333"),("小馒头两箱优惠","12","156.00","13"),
            ("冬瓜","30","19.50","0.65"),("包菜","5","4.20","0.84")]:
            with self.subTest(name=name):
                self.assertEqual(unit_price(Decimal(amount),Decimal(qty)),price)
        with self.assertRaises(Review):
            unit_price(Decimal("1.23"),Decimal("1200000"))

    def test_saved_sausage_mapping_uses_actual_weight_and_price(self):
        line = dict(item_code="H01", name="员工餐-方腿", qty="3", unit="斤")
        t = dict(original=dict(lines=[line]), signature="snapshot")
        saved = dict(doc=dict(basis="demand"), packs=[])
        item = dict(name="三文治香肠1.8kg/根", spec="1.8kg/根", count=1, net="18.04")
        proof = receipt([item])
        key = proof["reference"] + "/1"
        edits = {key: dict(exclude=False, allocations=[
            dict(code="H01", count="1", amount="18.04", equivalent=False)])}
        result = reconcile(t, saved, [proof], deepcopy(edits))
        row, = result["lines"]
        self.assertEqual(result["edits"], edits)
        self.assertEqual(result["problems"], [])
        self.assertEqual((row["ordered"], row["qty"], row["price"], row["amount"]),
                         ("3", "3.6", "5.011111", "18.04"))
        self.assertEqual(result["total"], result["paid"])
        self.assertEqual(result, reconcile(t, saved, [proof], result["edits"]))

    def test_complete_history_requires_package_proof_and_actual_record(self):
        t,saved,items=records()
        proof=receipt(items,freight="2.50")
        preview=reconcile(t,saved,[proof])
        self.assertTrue(preview["problems"])
        self.assertNotEqual(preview["total"],"407.62")
        edits=preview["edits"]
        edits[proof["reference"]+"/5"]["allocations"][0]["equivalent"]=True
        result=reconcile(t,saved,[proof],edits)
        self.assertEqual(result["problems"],[])
        self.assertEqual((len(result["lines"]),result["total"],result["paid"]),(10,"407.62","410.12"))
        self.assertEqual([r["qty"] for r in result["lines"]],["10","1","1","10","6","6","5","30","10","5"])
        self.assertEqual(result["lines"][5]["price"],"13.383333")
        self.assertEqual(sum(v["count"] for v in items),18)
        with self.assertRaises(Review):
            reconcile(t,saved,[])
        with self.assertRaises(Review):
            reconcile(t,saved,[proof,proof])

    def test_manual_edits_change_only_effective_shipments(self):
        t,saved,items=records()
        items[0].update(count=3,net="22.35")
        items[2].update(name="[新牌]东北大米",net="125.90",listed="125.90",supplier="供应乙")
        items[4].update(spec="1kg/包")
        items[5].update(count=2,net="156")
        removed=items.pop(6)
        items.append(dict(name="非本单饮料",spec="2L/瓶",count=1,net="4"))
        items[7].update(count=1,net="23.75")
        proof=receipt(items,extras=("优惠券","¥4.60"),freight="3")
        result=reconcile(t,saved,[proof])
        self.assertTrue(result["problems"])
        self.assertEqual(result["lines"][6]["qty"],"0")
        self.assertEqual(result["lines"][6]["price"],"")
        edits=result["edits"]
        edits[proof["reference"]+"/3"]["allocations"]=[dict(code="T03",count="1",amount="125.9")]
        edits[proof["reference"]+"/10"].update(exclude=True)
        actual=receipt([dict(removed,spec="2斤",count=3,net="5.1",listed="1.7")],ref="KL88001022")
        result=reconcile(t,saved,[proof,actual],edits)
        self.assertEqual(result["problems"],[])
        self.assertEqual((result["lines"][0]["qty"],result["lines"][0]["price"]),("15","1.49"))
        self.assertEqual((result["lines"][5]["qty"],result["lines"][5]["price"]),("12","13"))
        self.assertEqual(result["lines"][6]["qty"],"6")
        self.assertEqual(result["lines"][8]["qty"],"5")
        self.assertIn("需确认替代关系",result["actual"][2]["changes"])
        self.assertEqual(result["excluded"],"4")
        self.assertEqual(result["freight"],"3")
        self.assertEqual(result["total"],number(Decimal(proof["goods"])+Decimal("5.1")-4))
        self.assertNotEqual(result["total"],"407.62")
        self.assertEqual(Decimal(result["paid"]),Decimal(result["total"])+7)

    def test_different_skus_supply_the_same_line(self):
        t,saved,_=records()
        t["original"]["lines"]=t["original"]["lines"][5:6]
        products=[dict(name=n,spec="1kg/袋",count=3,net=v,listed=p)
                  for n,v,p in [("奶香小馒头甲","41.97","13.99"),("奶香小馒头乙","40.62","13.54")]]
        proof=receipt(products)
        changes={proof["reference"]+"/"+str(i):dict(allocations=[
            dict(code="T06",count="3",amount=item["net"])]) for i,item in enumerate(products,1)}
        result=reconcile(t,saved,[proof],changes)
        self.assertEqual(result["problems"],[])
        row,=result["lines"]
        self.assertEqual((row["qty"],row["amount"],row["price"]),("6","82.59","13.765"))

    def test_shared_item_half_pack_split_and_manual_coupon(self):
        t,saved,items=records()
        t["original"]["lines"]=[dict(t["original"]["lines"][0],item_code=key) for key in ("T01","T11")]
        proof=receipt(items[:1],goods="12.4",extras=("订单优惠","¥2.50"))
        key=proof["reference"]+"/1"
        self.assertTrue(reconcile(t,saved,[proof])["problems"])
        data={key:dict(net="12.4",allocations=[
            dict(code="T01",count="1.5",amount="9.3"),dict(code="T11",count="0.5",amount="3.1")])}
        good=reconcile(t,saved,[proof],data)
        self.assertFalse(good["problems"])
        self.assertEqual([v["qty"] for v in good["lines"]],["7.5","2.5"])
        self.assertEqual(good["total"],"12.4")
        for field,value in (("amount","3.11"),("count","0.4"),("code","T01"),("code","FAKE")):
            wrong=deepcopy(data)
            wrong[key]["allocations"][1][field]=value
            with self.assertRaises(Review):
                reconcile(t,saved,[proof],wrong)
        with self.assertRaisesRegex(Review,"重复扣优惠"):
            reconcile(t,saved,[receipt(items[:1])],data)

    def test_unpaid_and_after_sales_never_usable(self):
        t,saved,items=records()
        for state in ("待支付","已退款","部分退款","待付款","退款中"):
            with self.assertRaises(Review):
                reconcile(t,saved,[receipt(items,status=state)])


class ConfirmationTests(TestCase):
    def setUp(self):
        self.case=case=test_direct.DirectTests("test_cart_mismatch")
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.host=case.pipe
        self.order=case.line["order_id"]
        self.source=order_source(self.order)
        self.db=case.pipe.db
        self.assertEqual(case.pipe.process(case.plan,lambda *_:None)[0],"awaiting_confirmation")
        self.carts=ManualCarts(self.host.root)

    def ticket(self):
        return paid_fixture.pending(self.host,self.order)["ticket"]

    def test_versions_are_atomic_protected_and_require_explicit_shipping(self):
        self.carts.confirm(self.order,self.ticket())
        t=task(self.db,self.source)
        r=paid_fixture.sample(self.host,t)
        archive(self.db,self.source,[r])
        ticket=self.ticket()
        refs=[r["reference"]]
        version=edit(self.db,self.order,ticket,refs=refs)
        self.assertEqual(version,1)
        with self.assertRaises(Review):
            edit(self.db,self.order,ticket,refs=refs)
        old=latest(self.db,self.source)
        self.assertEqual(self.host.paid_job(self.order,lambda *_:None)[0],"awaiting_confirmation")
        self.assertEqual(edit(self.db,self.order,self.ticket(),edits=old["data"]["edits"],version=1),2)
        with self.assertRaises(Review):
            approve(self.db,self.order,self.ticket(),1,old["digest"])
        current=latest(self.db,self.source)
        approve(self.db,self.order,self.ticket(),2,current["digest"])
        self.assertEqual(self.host.paid_job(self.order,lambda *_:None)[0],"awaiting_confirmation")
        self.host.session.ship.assert_not_called()
        ticket=self.ticket()
        request_shipping(self.db,self.order,ticket,2,current["digest"])
        with self.assertRaises(Review):
            request_shipping(self.db,self.order,ticket,2,current["digest"])
        self.assertEqual(task(self.db,self.source)["phase"],Phase.WRITING)
        self.host.session.ship.assert_not_called()
        with self.db:
            self.db.execute("UPDATE agent_mappings SET data='{}' WHERE version=2")
        with self.assertRaisesRegex(Review,"映射"):
            self.host.paid_job(self.order,lambda *_:None)
        self.host.session.ship.assert_not_called()

    def test_shipment_must_revalidate_export_and_permanent_screens(self):
        paid_fixture.stage(self.host,self.order)
        self.case.line["qty"]="4"
        with self.assertRaisesRegex(Review,"签名"):
            self.host.paid_job(self.order,lambda *_:None)
        self.host.session.ship.assert_not_called()
        self.assertEqual(task(self.db,self.source)["phase"],Phase.VERIFIED)
        self.case.line["qty"]="5"
        doc=shipping_document(self.db,self.source)
        request_shipping(self.db,self.order,self.ticket(),doc["version"],doc["digest"])
        for p in (self.host.root/"evidence").glob("*.png"):
            p.write_bytes(b"invalid")
        with self.assertRaisesRegex(Review,"截图"):
            self.host.paid_job(self.order,lambda *_:None)
        self.host.session.ship.assert_not_called()

    def test_tamper_cannot_substitute_a_cart_amount(self):
        paid_fixture.stage(self.host,self.order)
        with self.db:
            self.db.execute("UPDATE manual_carts SET payload=json_set(payload,'$.doc.total','99')")
        with self.assertRaisesRegex(Review,"签名"):
            self.host.paid_job(self.order,lambda *_:None)
        self.host.session.ship.assert_not_called()

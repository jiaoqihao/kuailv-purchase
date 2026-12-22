"""用已确认的离线成交核对复购线索，禁止把推荐、未发货和错误替代当作实购。"""
import sqlite3
from unittest import TestCase

from purchase.agent import memory
from purchase.agent.checkpoint import initialize
from purchase.agent.reconciliation import reconcile
from purchase.agent.schemas import Phase, encode
from purchase.plan import fingerprint
from tests.receipt_fixtures import receipt


class RepeatHistoryTests(TestCase):
    def test_group_equivalence_requires_inner_count_unit_and_total_weight(self):
        spec = "4800g/组(6袋)"
        self.assertTrue(memory._same_package(spec, "0.8kg×6袋"))
        for other in ("0.8kg×5袋", "800g×6盒", "4800g", "4.8kg/组(5袋)",
                      "600g×8袋", "800g×6袋/箱", "1kg×6袋"):
            self.assertFalse(memory._same_package(spec, other), other)

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        initialize(self.db)
        self.line = dict(name="员工餐-大馒头", unit="个", qty="10", spec="", item_code="A")
        self.t = dict(store="演练店", source="new", original={"lines": [self.line]}, signature="demo")

    def buy(self, key, name="谷麦星馒头", *, corrected=False, confirmed=True, phase=Phase.DONE,
            store="演练店", code="A", mutate=None, spec="1kg/袋", pieces="10"):
        line = dict(self.line, item_code=code)
        old = dict(self.t, original={"lines": [line]}, store=store, source=key)
        prior = dict(name="别款" if corrected else name, code=code, spec=spec, count=1)
        sale = receipt([dict(name=name, spec=spec, count=1, net="4.28", supplier="甲")])
        part = dict(code=code, count="1", amount="4.28")
        if line["unit"] == "个":
            part["piecesPerPack"] = pieces
        data = reconcile(old, dict(packs=[prior]), [sale], {sale["reference"]+"/1": dict(allocations=[part])})
        self.assertEqual(data["problems"], [])
        if mutate:
            mutate(data)
        at = "2026-12-" + key
        self.db.execute("""INSERT INTO agent_tasks
            (source, order_id, store, engine, phase, original, signature, created, updated, declared)
            VALUES(?,?,?,'agent',?,?,?,?,?,?)""", (key,key,store,phase,encode(old["original"]),"demo",at,at,at))
        raw = encode(data)
        self.db.execute("INSERT INTO agent_reconciliation VALUES(?,?,?,?,?,?)",
                        (key, 1, at, raw, fingerprint([key, 1, raw]), at if confirmed else None))

    def choices(self):
        return memory.repeat_choices(memory.lookup_many(self.db, self.t)["A"])

    def test_manual_priority_reuses_real_approved_size_without_prices_or_new_tables(self):
        self.buy("01", corrected=True)
        self.buy("02", name="汇麦馒头")
        self.buy("03")
        memory.preference(self.db, self.t, "A", "优先原味")
        self.db.execute("PRAGMA query_only=1")
        rows = memory.lookup_many(self.db, self.t)["A"]
        self.assertEqual(rows[0]["detail"]["note"], "优先原味")
        first, second = memory.repeat_choices(rows)
        self.assertEqual((first["product"],first["occurrences"],first["day"]), ("谷麦星馒头",2,"2026-12-03"))
        self.assertEqual((first["size"],first["unit"],first["note"]), ("10","个","人工核实每袋10个"))
        self.assertNotIn("4.28", encode(rows))
        self.assertFalse(second["corrected"])
        card = dict(title="谷麦星馒头", package="2斤/袋", supplier="甲")
        self.assertEqual(memory.repeat_match(rows, card), first)
        self.assertEqual(memory.repeat_rank(rows, card), 1)
        self.assertEqual(memory.repeat_rank(rows, dict(card,title="汇麦馒头")), 2)
        for patch in [dict(package="2斤/盒"),dict(package="2kg/袋"),dict(supplier="乙"),dict(title="馒头")]:
            self.assertIsNone(memory.repeat_rank(rows, dict(card, **patch)))

    def test_scope_and_proof(self):
        self.buy("01", store="其他店")
        self.buy("02", code="B")
        self.buy("03", phase=Phase.VERIFIED)
        self.buy("04", confirmed=False)
        self.buy("05", mutate=lambda d: d["actual"][0]["item"].update(gift=True))
        self.buy("06", mutate=lambda d: d["actual"][0]["mapped"].update(exclude=True))
        self.buy("07", mutate=lambda d: d["lines"][0]["allocations"][0].update(size="0"))
        self.buy("08", mutate=lambda d: d["problems"].append("未核实"))
        self.buy("09")
        self.db.execute("UPDATE agent_reconciliation SET data='{}' WHERE source='09'")
        self.assertFalse(self.choices())
        self.buy("10")
        self.assertEqual(len(self.choices()), 1)
        self.line["spec"] = "12个/袋"
        self.assertFalse(self.choices())

    def test_conflicting_manual_counts_are_not_used_for_estimates(self):
        self.buy("01", pieces="10")
        self.buy("02", pieces="8")
        self.assertFalse(self.choices())

    def test_fixed_rice_only_approved_titles_and_25kg(self):
        self.line.update(name="皇家粮仓金丰年珍珠米或悦享东北大米", unit="袋", qty="1")
        self.t["original"]["store"] = dict(org="新区万枫综合体")
        self.buy("01", "第三款大米", spec="25kg/袋")
        self.buy("02", "悦享东北大米", spec="10kg/袋")
        self.buy("03", "皇家粮仓金丰年珍珠米", spec="25kg/袋")
        self.assertEqual([v["product"] for v in self.choices()], ["皇家粮仓金丰年珍珠米"])

    def test_rejected_card_and_wrong_product_never_replayed(self):
        self.line.update(name="员工餐-水芹", unit="斤", qty="2")
        self.buy("01", "小香芹")
        self.buy("02", "水芹")
        self.assertEqual([v["product"] for v in self.choices()], ["水芹"])
        self.db.execute("INSERT INTO agent_reviews VALUES('new','A',?)", (encode({"rejected":["old"]}),))
        self.db.execute("INSERT INTO agent_candidates VALUES('new','A','old',?)",
                        (encode(dict(title="水芹", package="1kg/袋")),))
        self.assertFalse(self.choices())

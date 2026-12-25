"""逐行候选库。跨屏合并报价，保留被排除候选及理由，不替模型做最终选择。"""

import json

from ..checkout import require
from ..device import Review
from .checkpoint import event
from .details import linked_details
from .identity import identifier, same_product, substantiate, norm, sku
from .schemas import encode


class Catalog:
    def __init__(self, db, source, line):
        self.db, self.source, self.line = db, source, line
        self.code = line["item_code"]
        self.cards = {k: json.loads(v) for k, v in db.execute(
            "SELECT id,data FROM agent_candidates WHERE source=? AND code=?", (source, self.code))}
        self.cards = {k: v for k, v in self.cards.items() if v.get("query")}
        self.visible = {}
        self.trace = None
        self.quotes = []
        self.quoted, self.selected = False, None
        self.locked_id = None
        self.blocked = set()
        self.unreadable = set()
        self.unavailable = set()
        self.filled = set()
        self.current_prices = None

    def exclude_portions(self, parts):
        self.filled = {(norm(v["title"]), norm(v["package"])) for v in parts}
        self.blocked.update(k for k, v in self.cards.items() if self._filled(v))

    def _filled(self, row):
        return (norm(row["title"]), norm(row["package"])) in self.filled

    def short(self):
        return [{k: row.get(k) for k in ("candidate_id", "title", "supplier", "package", "sale_price",
                 "quality", "monthly_sales", "promotion", "quantity", "query", "stock", "stock_evidence",
                 "purchase_label","appearance") if row.get(k) not in ("",None)}
                | {"visible": key in self.visible}
                for key, row in self.cards.items() if key not in self.blocked]

    def _store(self, row):
        key = row["candidate_id"]
        self.db.execute("INSERT OR REPLACE INTO agent_candidates VALUES(?,?,?,?)",
                        (self.source, self.code, key, encode(row)))
        self.cards[key] = row

    def _relink(self, row):
        # 供应商标识偶尔只在某一帧可见。恢复本次已加商品时保留原 SKU 和新增的证据。
        key = getattr(self, "locked_id", None)
        old = self.cards.get(key)
        if not old or not row.get("product_image") or not old.get("monthly_sales"):
            return
        if any(norm(old.get(k)) != norm(row.get(k)) for k in
               ("title","package","product_image","sale_price","product_id","spec_id")):
            return
        if norm(old["monthly_sales"]).removeprefix("月售") != norm(row["monthly_sales"]).removeprefix("月售"):
            return
        if any(old.get(k) and row.get(k) and norm(old[k]) != norm(row[k]) for k in ("supplier","quality")):
            return
        if not any(row.get(k) != old.get(k) for k in ("supplier","quality")):
            return
        if not old.get("supplier") and row.get("supplier"):
            row["observed_supplier"] = row["supplier"]
        row.update(supplier=old["supplier"], quality=old["quality"])
        event(self.db, self.source, "补充商品标识", {"id":key, "supplier":row.get("observed_supplier"),
              "observation_id":row["observation_id"]},self.code)

    def collect(self, seen, query):
        self.visible.clear()
        if seen.view["page"] not in {"results", "spec", "detail"}:
            return
        observed = {}
        with self.db:
            for c in seen.view["cards"]:
                if self._filled(c):
                    c["excluded"] = "本款已按可购数量核实，请选择其他款补足"
                    continue
                try:
                    row = substantiate(seen, c)
                except Review as exc:
                    c["excluded"] = str(exc)
                    event(self.db, self.source, "未采用", {"query": query, "observation_id": seen.id,
                          "title": c["title"], "package": c["package"], "reason": str(exc)}, self.code)
                    if c.get("stock") == "sold_out":
                        for key, old in self.cards.items():
                            if same_product(c, old):
                                self.blocked.add(key)
                                self.quoted = False
                    continue
                self._relink(row)
                key = identifier(self.source, self.code, row)
                if key in self.unreadable or sku(row) in self.unavailable:
                    c["excluded"] = ("购物车已标记该款缺货" if sku(row) in self.unavailable
                                     else "该规格点击前数量无法核实")
                    self.blocked.add(key)
                    continue
                c["candidate_id"] = key
                c["purchase_label"] = row["purchase_label"]
                observed.setdefault(key, []).append(row)
            for key, items in observed.items():
                if len(items) != 1:
                    self.blocked.add(key)
                    self.quoted = False
                    event(self.db, self.source, "同名报价冲突", {"id": key, "query": query}, self.code)
                    continue
                self.blocked.discard(key)
                row, old = items[0], self.cards.get(key)
                previous = old.get("observations", []) if old else []
                row.update(candidate_id=key, query=query or (old or {}).get("query", ""),
                           observations=previous + [{"query": query, "id": seen.id, "price": row["sale_price"]}])
                if (old and self.trace and (self.line.get("spec") or self.line.get("unit") in {"个", "箱", "盒", "袋", "包"}) and
                        (old.get("photo") or {}).get("sha256") and
                        old["photo"]["sha256"]==(row.get("photo") or {}).get("sha256")):
                    detail=linked_details(self.trace,self.code,row)
                    if detail:
                        row["detail"]=detail
                        row["piece_labels"]=list(dict.fromkeys([*row.get("piece_labels",()),*detail["labels"]]))
                        if old.get("detail",{}).get("screen")!=detail["screen"]:
                            event(self.db,self.source,"核实包装详情",detail,self.code)
                if (not old or any(row.get(k) != old.get(k) for k in
                                   ("sale_price", "promotion", "stock_evidence", "purchase_label")) or
                        self.line.get("unit") == "个" and
                        tuple(row.get("piece_labels") or ()) != tuple(old.get("piece_labels") or ())):
                    self.quoted = False
                    if old:
                        event(self.db, self.source, "报价变化", {"id": key, "before": old["sale_price"],
                              "after": row["sale_price"]}, self.code)
                        if self.selected and self.selected["candidate_id"] == key and not getattr(self,"locked_id",None):
                            self.selected = None
                self._store(row)
                self.visible[key] = row
                if self.current_prices is not None:
                    self.current_prices.add(key)

    def locate(self, key, seen):
        require(isinstance(key, str) and key in self.cards and key not in self.blocked,
                "候选编号未观察到或已失效")
        current = self.visible.get(key)
        require(current and current["observation_id"] == seen.id, "已选商品不在本屏，请重新定位")
        return current

    def compare(self):
        from .pricing import compare
        return compare(self)

    def choose(self, selection):
        from .pricing import choose
        return choose(self, selection)

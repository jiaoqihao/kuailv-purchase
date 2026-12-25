"""Business state and USB writes. Plans, click intents and readback survive a restart."""

import json
import re
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

from purchase import snapshots
from purchase.agent.cart import read_cart, rows_data, rows_from
from purchase.agent.checkpoint import bind_task, event, order_source, task
from purchase.agent.identity import _cart_display_name, norm, same_title
from purchase.agent.packaging import parse_package
from purchase.agent.schemas import encode
from purchase.checkout import Item, require
from purchase.device import Review
from purchase.download import fetch_day
from purchase.ledger import Ledger, request_hash, source_key
from purchase.mobile import _query_visible, _result_header
from purchase.packing import Bundle, Pack, Product
from purchase.plan import fingerprint, number, prepare

from .phone import DirectShop, OfferRow, screen_cards


def initialize(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS usb_orders (
        source TEXT PRIMARY KEY, address TEXT NOT NULL, baseline TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS usb_quotes (
        id TEXT PRIMARY KEY, source TEXT NOT NULL, code TEXT NOT NULL, data TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS usb_plans (
        source TEXT NOT NULL, code TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(source,code));
    """)


def import_day(host, day, state="未处理"):
    path=fetch_day(host.folder,day,session=host.session,state=state)
    return prepare(host.db,path)


def imported_order(plan, order):
    choices=[(s,[x for x in s["lines"] if x["order_id"]==order]) for s in plan["stores"]]
    matches=[(s,lines) for s,lines in choices if lines]
    require(len(matches)==1,"当天导出中未找到唯一门店的指定原单")
    store,lines=matches[0]
    require(not store.get("excluded") and len({x["item_code"] for x in lines})==len(lines)
            and all(x["item_code"] and not x.get("duplicate") for x in lines),"原单有重复品项或该仓库已排除")
    return store,lines


def start(host, order, day, app=""):
    db=host.db; source=order_source(order)
    existing=task(db,source)
    if existing and db.execute("SELECT 1 FROM usb_orders WHERE source=?",(source,)).fetchone():
        require(not app or norm(app)==norm(existing["store"]),"已登记订单的门店不能更换")
        return result(existing)
    require(not existing or existing["phase"]=="等待采购" and not existing["declared"],
            "本机该单已有处理记录，先核对已加商品或发货状态")
    store,lines=imported_order(import_day(host,day),order)
    stored=store["app"].strip()
    require(not stored or not app or norm(stored)==norm(app),"指定门店与本机已确认绑定不同")
    store=dict(store,app=stored or app.strip())
    require(store["app"],"缺少快驴现有门店全名，可先运行 stores 查找")
    shop=DirectShop(host.device(),store["app"])
    require(snapshots.pending_order(db,store["app"]) is None,"该店已有待付款或待回填的原单")
    require(snapshots.building_order(db,store["app"]) in {None,order},"该店有未完成的加购单")
    cart=read_cart(shop,switch=True)
    f=shop._cart_page(shop._read())
    address=shop._address(f)
    require(address,"现有购物车没有显示完整地址，无法登记原单")
    with db:
        bind_task(db,source,store,order,lines,"program",snapshots.signature(store,lines))
        snapshots.claim_build(db,store["app"],source,order)
        db.execute("INSERT INTO usb_orders VALUES(?,?,?)",(source,address,encode(rows_data(cart))))
        event(db,source,"直读保留原车",{"address":address,"rows":rows_data(cart)})
    return result(task(db,source)) | {"address":address,"existing":rows_data(cart)}


def result(t):
    return {"order":t["order_id"],"store":t["store"],"phase":t["phase"],"lines":t["original"]["lines"]}


def package_size(offer,line):
    from purchase.agent.unit_bridge import carton_size, piece_count
    p=parse_package(offer.spec)
    unit=line["unit"]
    if unit=="个" and (count:=piece_count(p,offer.title)):
        return count[0]
    try:
        return p.convert(unit)
    except Review:
        if unit=="件" and line.get("spec")=="360枚/件":
            return p.convert("枚")/360
        if converted:=carton_size(p,line,{},offer.title):
            return converted[0]
        if unit in {"包","袋"} and not line.get("spec"):
            if p.outer in {"包","袋","盒"} and p.pieces==1:
                return Fraction(1)
        raise


def row_from_data(obj):
    return OfferRow(obj["title"],obj["spec"],Decimal(obj["price"]),obj["sales_text"],obj["supplier"],
                    obj.get("recent", ""),-1,obj.get("limit"))


def package_label(text):
    value=norm(text)
    return re.sub(r"^(\d+(?:\.\d+)?(?:斤|kg|g))[,，](\d+(?:枚|只|个|瓶|罐))$",r"\1/\2",value)


class OrderSession:
    def __init__(self,host,order):
        self.host,self.db=host,host.db
        self.source=order_source(order)
        self.task=task(self.db,self.source)
        require(self.task,"先从商龙读取并登记指定订单")
        entry=self.db.execute("SELECT address,baseline FROM usb_orders WHERE source=?",(self.source,)).fetchone()
        require(entry,"本单没有本技能的购物车基线，请先登记")
        self.address,self.baseline=entry[0],rows_from(json.loads(entry[1]))
        self.store=self.task["original"]["store"]
        self.lines={x["item_code"]:x for x in self.task["original"]["lines"]}
        self.shop=DirectShop(host.device(),self.store["app"])
        self.ledger=Ledger(self.db)

    def key(self,code):
        return source_key("",self.store["key"],self.lines[code])

    def verify_cart_header(self):
        frame=self.shop._cart_page(self.shop._read())
        self.shop._verified_address=self.address
        frame=self.shop._ensure_store(frame,False)
        require(norm(self.shop._address(frame))==norm(self.address),"购物车现有地址已经变化，请先核对门店")
        self.shop._verified=True
        self.shop._verified_address=self.address
        return frame

    def open_search(self,query,category="",title="",target=None,observe=None):
        self.verify_cart_header()
        self.shop.to_home()
        return self.shop.quote(query,category=category,title=title,target=target,observe=observe)

    def resume_visible_quote(self,entry,offer):
        frame=self.verify_cart_header()
        arrows=[n for n in frame.nodes if n.text=="\ue005" and n.center[0]<.13*frame.width
                and n.center[1]<.14*frame.height]
        if len(arrows)!=1:
            return False
        self.shop._tap(frame,arrows[0])
        frame=self.shop._read()
        if not _result_header(frame) or not _query_visible(frame,entry["query"]):
            return False
        if not any(r.key==offer.key and r.price==offer.price
                   for _,rows,_ in screen_cards(frame,offer.title) for r in rows):
            return False
        self.shop._last_search=self.shop._ranked_query=entry["query"]
        return True

    def editable(self):
        require(not self.task["declared"] and not snapshots.pending_order(self.db,self.store["app"]),
                "本单已交接付款，不再写购物车")
        require(snapshots.building_order(self.db,self.store["app"])==self.task["order_id"],"本单没有占用对应购物车")

    def quote(self,code,query="",category="",title="",snapshots_root=None):
        self.editable()
        line=self.lines[code]
        query=query or line["query"]
        pictures=[]
        def photo(frame,image):
            if snapshots_root is None:
                return
            snapshots_root.mkdir(parents=True,exist_ok=True)
            file=snapshots_root/f"{self.task['order_id']}-{code}-{len(pictures)+1}.png"
            image.save(file)
            file.with_suffix(".json").write_text(encode([(n.text,n.bounds) for n in frame.nodes if n.text]),encoding="utf-8")
            pictures.append(str(file))
        offers=self.open_search(query,category,title,observe=photo if snapshots_root else None)
        rows=[]
        with self.db:
            self.db.execute("DELETE FROM usb_quotes WHERE source=? AND code=?",(self.source,code))
            for offer in offers:
                key=fingerprint([self.source,code,query,category,offer.key,str(offer.price)])[:18]
                data=offer.public() | {"id":key,"query":query,"category":category,"sales":offer.sales}
                try:
                    data["size_per_sale"]=str(package_size(offer,line))
                except (Review,ValueError):
                    data["size_per_sale"]=None
                self.db.execute("INSERT OR REPLACE INTO usb_quotes VALUES(?,?,?,?)",(key,self.source,code,encode(data)))
                rows.append(data)
        return {"original":line,"candidates":rows,"screenshots":pictures}

    def _product(self,entry):
        return Product(entry["title"],entry["supplier"],entry["spec"],Fraction(entry["size"]),
                       entry["unit"],Decimal(entry["price"]),bool(entry.get("recent")),sales=entry["sales"],
                       purchase_label=entry.get("recent", ""),stock_limit=entry.get("limit"))

    def _saved(self,code):
        row=self.db.execute("SELECT data FROM usb_plans WHERE source=? AND code=?",(self.source,code)).fetchone()
        return json.loads(row[0]) if row else None

    def _plan(self,code,selected):
        prior=self._saved(code)
        if selected is None:
            require(prior,"先提供本次核价的销售规格、份数和必要换算")
            return prior
        require(isinstance(selected,list) and selected and all(isinstance(x,dict) for x in selected),
                "加购方案应为包含候选编号与销售份数的 JSON 数组")
        line=self.lines[code]
        plans=[]
        for item in selected:
            key=item.get("id","")
            qty=item.get("count")
            require(type(qty) is int and 1<=qty<=400,"销售份数必须是 1 到 400 的整数")
            quote=self.db.execute("SELECT data FROM usb_quotes WHERE id=? AND source=? AND code=?",
                                  (key,self.source,code)).fetchone()
            require(quote,"方案引用的报价不在本品项的最近一次比价记录里")
            data=json.loads(quote[0]);size=item.get("size",data["size_per_sale"])
            require(size is not None and Fraction(size)>0,"包装无法换算，请保存已观察到的规格换算依据")
            if data["size_per_sale"] is None or Fraction(size)!=Fraction(data["size_per_sale"]):
                require(isinstance(item.get("note"),str) and bool(item["note"].strip()),"非标准换算必须记录原文和依据")
            require(data["limit"] is None or qty<=data["limit"],"方案超过已观察到的限购")
            plans.append(data | {"size":str(Fraction(size)),"unit":line["unit"],"count":qty,"note":item.get("note","")})
        bundle=self._bundle(plans)
        require(plans and len(bundle.quantities)==len(plans),"同一报价或同一规格重复使用")
        require(sum(Fraction(x["size"])*x["count"] for x in plans)>=Fraction(line["qty"]),
                "所选组合未覆盖原单数量，继续选规格或拆单")
        other=[p for c in self.lines if c!=code for p in (self._saved(c) or [])]
        require(not any(a in {self._product(x).sku for x in other} for a in bundle.quantities),
                "同款规格已归属同店其他原单行，先核对重复需求")
        require(not any(same_title(p["title"],r.name) and package_label(p["spec"])==package_label(r.spec)
                        for p in plans for r in self.baseline),"原车已有同款规格，保留原有数量")
        if prior and self.ledger.get(self.key(code)):
            require(prior==plans,"本品项已经有点击记录，只能继续原计划或核对现有车")
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO usb_plans VALUES(?,?,?)",(self.source,code,encode(plans)))
        return plans

    def _bundle(self,plans):
        return Bundle(tuple(Pack(self._product(e),e["count"]) for e in plans))

    def quantities(self):
        values={r.sku:r.count for r in self.baseline}
        for code in self.lines:
            progress=self.ledger.get(self.key(code))
            if progress:
                values.update(progress.confirmed)
        return values

    def cart_readback(self):
        self.verify_cart_header()
        view=read_cart(self.shop)
        plans=[p for code in self.lines for p in (self._saved(code) or [])]
        current={}
        for row in view.rows:
            candidates=[p for p in plans if package_label(p["spec"])==package_label(row.spec)
                        and not (row.supplier and p["supplier"] and norm(row.supplier)!=norm(p["supplier"]))
                        and (same_title(p["title"],row.name) or row.price is not None and
                             row.price==Decimal(p["price"]) and _cart_display_name(p["title"],row.name))]
            require(len(candidates)<=1,"购物车同款来自多个报价，请按供应商核对")
            sku=self._product(candidates[0]).sku if candidates else row.sku
            require(sku not in current,"购物车品项无法唯一识别")
            current[sku]=row.count
        return view,current

    def recover(self):
        view,current=self.cart_readback()
        keys=tuple(self.key(code) for code in self.lines)
        for code,line in self.lines.items():
            self.ledger.verify(self.key(code),request_hash(self.store,line),current,order_keys=keys)
        require(current==self.quantities(),"购物车和原车加本单的可核验增量不一致")
        return view

    def resolve_noop(self):
        self.editable()
        pending=[(c,p) for c in self.lines if (p:=self.ledger.get(self.key(c))) and p.pending]
        require(len(pending)==1,"没有唯一待核实的加购点击")
        code,state=pending[0]
        view,current=self.cart_readback()
        before=self.quantities()
        if current!=before:
            return self.recover()
        self.shop.device.settle()
        view,second=self.cart_readback()
        require(second==current==before,"两次完整购物车回读不一致，不能重放")
        key=self.key(code)
        with self.db:
            changed=self.db.execute("""UPDATE cart_progress SET pending='',expected_hash='',revision=revision+1
                WHERE source=? AND revision=? AND pending=?""",(key,state.revision,state.pending)).rowcount
            require(changed==1,"加购意图已变化")
            self.db.execute("DELETE FROM cart_batch_intents WHERE source=?",(key,))
            event(self.db,self.source,"待核实点击经两次完整回读确认未生效",{"sku":state.pending},code)
        return view

    def add(self,code,selected=None):
        self.editable()
        line=self.lines[code]
        key=self.key(code)
        request=request_hash(self.store,line)
        if any((p:=self.ledger.get(self.key(c))) and p.pending for c in self.lines):
            self.recover()
        plan=self._plan(code,selected)
        bundle=self._bundle(plan)
        values=self.quantities()
        for entry in plan:
            product=self._product(entry)
            if values.get(product.sku,0)>=entry["count"]:
                continue
            offer=row_from_data(entry)
            if not self.resume_visible_quote(entry,offer):
                candidates=self.open_search(entry["query"],entry["category"],offer.title,target=offer.key)
                require(any(x.key==offer.key and x.price==offer.price for x in candidates),"原报价已变化或目标规格未重新定位")
            while values.get(product.sku,0)<entry["count"]:
                before=values.get(product.sku,0)
                point=self.shop.point(entry["query"],offer,before)
                self.ledger.reserve(key,request,bundle,product.sku,values,self.ledger.get(key),
                                    before=lambda:event(self.db,self.source,"直读加购意图",entry | {"before":before},code))
                self.shop.device.tap(point)
                try:
                    self.shop.point(entry["query"],offer,before+1,after=point)
                except Review:
                    # Reaching a shelf limit can hide the plus or entire product. Confirm against the cart once.
                    self.recover();values=self.quantities()
                    if values.get(product.sku,0)<entry["count"]:
                        raise Review("本次点击已读回，继续原方案以加入剩余份数") from None
                    break
                values[product.sku]=before+1
                self.ledger.verify(key,request,values)
        return dict(code=code,item=line["name"],selection=plan,done=self.ledger.get(key).done)

    def finish(self):
        self.editable()
        missing=[x["name"] for code,x in self.lines.items() if not (p:=self.ledger.get(self.key(code))) or not p.done]
        require(not missing,"尚未完成："+"、".join(missing))
        view=self.recover()
        items=[]; supplied=[]
        for code,line in self.lines.items():
            parts=self._saved(code)
            quantity=sum(Fraction(x["size"])*x["count"] for x in parts)
            supplied.append(dict(line,supplied=number(Decimal(quantity.numerator)/Decimal(quantity.denominator))))
            items.extend(Item(x["title"],x["supplier"],x["spec"],x["count"],Decimal(x["price"]),code,"") for x in parts)
        snapshots.publish_program_selection(self.db,self.source,self.store,self.task["order_id"],list(self.lines.values()),supplied,items,())
        frame,image=self.shop.observe()
        path=Path(self.host.folder)/f"{self.task['order_id']}-购物车.png"
        image.save(path)
        footer=[n.text for n in frame.nodes if n.text and n.center[1]>.87*frame.height]
        return dict(order=self.task["order_id"],stored_items=len(self.lines),cart=rows_data(view),
                    estimate=str(sum(x.price*x.count for x in items)),footer=footer,screenshot=str(path))

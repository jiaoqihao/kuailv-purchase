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

from .phone import DirectShop, OfferRow, sale_spec, screen_cards


def initialize(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS usb_orders (
        source TEXT PRIMARY KEY, address TEXT NOT NULL, baseline TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS usb_quotes (
        id TEXT PRIMARY KEY, source TEXT NOT NULL, code TEXT NOT NULL, data TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS usb_plans (
        source TEXT NOT NULL, code TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(source,code));
    CREATE TABLE IF NOT EXISTS usb_retained (
        source TEXT NOT NULL, sku TEXT NOT NULL, code TEXT NOT NULL, size TEXT NOT NULL,
        PRIMARY KEY(source,sku));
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
    p=parse_package(sale_spec(offer.spec))
    unit=line["unit"]
    original=norm(line.get("spec"))
    carton=re.fullmatch(rf"(\d+(?:\.\d+)?(?:kg|g|克|斤))[×x*](\d+)([包袋])/{unit}",original)
    if unit in {"箱","件"} and carton:
        weight,number,inner=carton.groups()
        single=parse_package(weight).convert("g")
        grams=p.convert("g")
        actual=p.amounts.get(inner) or p.amounts.get({"包":"袋","袋":"包"}[inner])
        if actual is None and not p.outer and p.pieces==1 and grams==single:
            actual=Fraction(1)
        require(actual and grams==actual*single,"实际内装重量或包数与原单不符")
        return actual/int(number)
    if unit=="个" and (count:=piece_count(p,offer.title)):
        return count[0]
    try:
        return p.convert(unit)
    except Review:
        if unit=="件" and line.get("spec")=="360枚/件":
            return p.convert("枚")/360
        if converted:=carton_size(p,line,{},offer.title):
            return converted[0]
        if unit in {"包","袋","盒"} and not line.get("spec"):
            for inner in ("包","袋","盒"):
                if inner in p.amounts:
                    return p.convert(inner)
            if not p.outer and p.pieces==1 and re.fullmatch(r"\d+(?:\.\d+)?(?:g|kg|克|斤)",sale_spec(offer.spec)):
                if unit!="盒" or re.search(r"盒装|豆腐|蟹味菇",offer.title):
                    return Fraction(1)
        raise


def row_from_data(obj):
    return OfferRow(obj["title"],obj["spec"],Decimal(obj["price"]),obj["sales_text"],obj["supplier"],
                    obj.get("recent", ""),-1,obj.get("limit"))


def package_label(text):
    value=sale_spec(text)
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
        self.live_search=False

    def retained(self):
        return {sku:(code,Fraction(size)) for sku,code,size in self.db.execute(
            "SELECT sku,code,size FROM usb_retained WHERE source=?",(self.source,))}

    def retain(self, assignments):
        self.editable()
        existing={row.sku:row for row in self.baseline}
        retained=self.retained()
        added=[]
        for sku,code,size in assignments:
            require(sku in existing and code in self.lines and size>0,"原车归属、包装或数量无效")
            if sku in retained:
                require(retained[sku]==(code,size),"原车同款已归属其他品项")
                continue
            require(not self._saved(code),"该品项已有选购记录，请先核对本次归属")
            added.append((self.source,sku,code,str(size)))
        if added:
            with self.db:
                self.db.executemany("INSERT INTO usb_retained VALUES(?,?,?,?)",added)
                event(self.db,self.source,"保留原车并计入本单",{"rows":[a[1:] for a in added]})

    def retained_quantity(self,code):
        aliases=self.retained()
        return sum((row.count*aliases[row.sku][1] for row in self.baseline
                    if row.sku in aliases and aliases[row.sku][0]==code),Fraction())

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

    def open_search(self,query,category="",title="",target=None,observe=None,*,quick=False,usable=None):
        if not self.live_search or not self.shop._verified or self.shop._verified_address!=self.address:
            self.verify_cart_header()
            self.shop.to_home()
        return self.shop.quote(query,category=category,title=title,target=target,observe=observe,quick=quick,usable=usable)

    def resume_visible_quote(self,entry,offer):
        if self.live_search and self.shop._verified and self.shop._verified_address==self.address:
            return self._visible_quote(self.shop._read(),entry,offer)
        frame=self.verify_cart_header()
        arrows=[n for n in frame.nodes if n.text=="\ue005" and n.center[0]<.13*frame.width
                and n.center[1]<.14*frame.height]
        if len(arrows)!=1:
            return False
        self.shop._tap(frame,arrows[0])
        return self._visible_quote(self.shop._read(),entry,offer)

    def _visible_quote(self,frame,entry,offer):
        if not _result_header(frame):
            return False
        if _query_visible(frame,entry["query"]):
            self.shop._check_context(frame)
        elif self.live_search and self.shop._ranked_query==entry["query"]:
            self.shop._validate_results(frame,entry["query"])
        else:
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

    def quote(self,code,query="",category="",title="",snapshots_root=None,*,quick=False,usable=None):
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
        offers=self.open_search(query,category,title,observe=photo if snapshots_root else None,quick=quick,usable=usable)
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
        require(self.retained_quantity(code)+sum(Fraction(x["size"])*x["count"] for x in plans)>=Fraction(line["qty"]),
                "所选组合未覆盖原单数量，继续选规格或拆单")
        other=[p for c in self.lines if c!=code for p in (self._saved(c) or [])]
        require(not any(a in {self._product(x).sku for x in other} for a in bundle.quantities),
                "同款规格已归属同店其他原单行，先核对重复需求")
        retained=self.retained()
        for plan in plans:
            slots=[row for row in self.baseline if self._matches_row(plan,row)]
            require(len(slots)<=1 and all(retained.get(row.sku)==(code,Fraction(plan["size"])) for row in slots),
                    "原车同款须先确认归属和包装，或用其他规格补足")
            require(plan["limit"] is None or plan["count"]+sum(r.count for r in slots)<=plan["limit"],"补量超过可购上限")
        if prior and self.ledger.get(self.key(code)):
            require(prior==plans,"本品项已经有点击记录，只能继续原计划或核对现有车")
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO usb_plans VALUES(?,?,?)",(self.source,code,encode(plans)))
        return plans

    def _bundle(self,plans):
        return Bundle(tuple(Pack(self._product(e),e["count"]) for e in plans))

    @staticmethod
    def _matches_row(plan,row):
        return (package_label(plan["spec"])==package_label(row.spec)
                and not (row.supplier and plan["supplier"] and norm(row.supplier)!=norm(plan["supplier"]))
                and (same_title(plan["title"],row.name) or row.price is not None and
                     row.price==Decimal(plan["price"]) and _cart_display_name(plan["title"],row.name)))

    def _cart_quantities(self,rows,plans):
        values={}
        for row in rows:
            candidates=[p for p in plans if self._matches_row(p,row)]
            require(len(candidates)<=1,"购物车同款来自多个报价，请按供应商核对")
            sku=self._product(candidates[0]).sku if candidates else row.sku
            require(sku not in values,"购物车品项无法唯一识别")
            values[sku]=row.count
        return values

    def _planned_entries(self):
        return [p for code in self.lines for p in (self._saved(code) or [])]

    def _offsets(self):
        plans=self._planned_entries()
        slots={self._product(p).sku for p in plans}
        return {sku:n for sku,n in self._cart_quantities(self.baseline,plans).items() if sku in slots}

    def _ledger_quantities(self,values):
        result=dict(values)
        for sku,count in self._offsets().items():
            require(result.get(sku,0)>=count,"原车数量发生变化，暂停继续加购")
            result[sku]-=count
            if not result[sku]:
                del result[sku]
        return result

    def quantities(self):
        values=self._cart_quantities(self.baseline,self._planned_entries())
        for code in self.lines:
            progress=self.ledger.get(self.key(code))
            if progress:
                for sku,count in progress.confirmed.items():
                    values[sku]=values.get(sku,0)+count
        return values

    def cart_readback(self):
        self.verify_cart_header()
        view=read_cart(self.shop)
        self.live_search=False
        return view,self._cart_quantities(view.rows,self._planned_entries())

    def recover(self):
        view,current=self.cart_readback()
        delta=self._ledger_quantities(current)
        keys=tuple(self.key(code) for code in self.lines)
        for code,line in self.lines.items():
            self.ledger.verify(self.key(code),request_hash(self.store,line),delta,order_keys=keys)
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
        offsets=self._offsets()
        for entry in plan:
            product=self._product(entry)
            target=entry["count"]+offsets.get(product.sku,0)
            if values.get(product.sku,0)>=target:
                continue
            offer=row_from_data(entry)
            if not self.resume_visible_quote(entry,offer):
                candidates=self.open_search(entry["query"],entry["category"],offer.title,target=offer.key)
                require(any(x.key==offer.key and x.price==offer.price for x in candidates),"原报价已变化或目标规格未重新定位")
            while values.get(product.sku,0)<target:
                before=values.get(product.sku,0)
                point=self.shop.point(entry["query"],offer,before)
                self.ledger.reserve(key,request,bundle,product.sku,self._ledger_quantities(values),self.ledger.get(key),
                                    before=lambda:event(self.db,self.source,"直读加购意图",entry | {"before":before},code))
                self.shop.device.tap(point)
                try:
                    self.shop.point(entry["query"],offer,before+1,after=point)
                except Review:
                    # Reaching a shelf limit can hide the plus or entire product. Confirm against the cart once.
                    self.recover();values=self.quantities()
                    if values.get(product.sku,0)<target:
                        raise Review("本次点击已读回，继续原方案以加入剩余份数") from None
                    break
                values[product.sku]=before+1
                self.ledger.verify(key,request,self._ledger_quantities(values))
        return dict(code=code,item=line["name"],selection=plan,done=self.ledger.get(key).done)

    def finish(self):
        self.editable()
        missing=[x["name"] for code,x in self.lines.items()
                 if self.retained_quantity(code)<Fraction(x["qty"]) and
                 (not (p:=self.ledger.get(self.key(code))) or not p.done)]
        require(not missing,"尚未完成："+"、".join(missing))
        view=self.recover()
        items=[]; supplied=[]
        retained=self.retained()
        for code,line in self.lines.items():
            parts=self._saved(code) or []
            quantity=self.retained_quantity(code)+sum(Fraction(x["size"])*x["count"] for x in parts)
            supplied.append(dict(line,supplied=number(Decimal(quantity.numerator)/Decimal(quantity.denominator))))
            items.extend(Item(x["title"],x["supplier"],x["spec"],x["count"],Decimal(x["price"]),code,"") for x in parts)
        for row in self.baseline:
            if row.sku in retained and row.price is not None:
                items.append(Item(row.name,row.supplier,row.spec,row.count,row.price,retained[row.sku][0],""))
        snapshots.publish_program_selection(self.db,self.source,self.store,self.task["order_id"],list(self.lines.values()),supplied,items,())
        frame,image=self.shop.observe()
        path=Path(self.host.folder)/f"{self.task['order_id']}-购物车.png"
        image.save(path)
        footer=[n.text for n in frame.nodes if n.text and n.center[1]>.87*frame.height]
        return dict(order=self.task["order_id"],stored_items=len(self.lines),cart=rows_data(view),
                    estimate=str(sum(x.price*x.count for x in items)),footer=footer,screenshot=str(path))

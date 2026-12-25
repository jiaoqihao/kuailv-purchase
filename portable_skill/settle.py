"""Read actual paid detail, reconcile immutable evidence and use normal supplier shipping."""

from datetime import timedelta
from fractions import Fraction
import json
import re

from purchase import snapshots
from purchase.agent import reconciliation as rec
from purchase.agent.checkpoint import bind_task, event, order_source, task, transition
from purchase.agent.identity import norm
from purchase.agent.packaging import parse_package
from purchase.agent.receipt_reader import ReceiptReader, is_detail, is_listing, orders
from purchase.agent.receipts import PAID, time_value
from purchase.agent.recordbook import archive, begin_reread, declare, load_receipts, saved_cart, selectable
from purchase.agent.schemas import Phase
from purchase.agent.settlement import request_shipping, run_paid
from purchase.agent.trace import Trace
from purchase.cart_screen import is_cart
from purchase.checkout import require
from purchase.mobile import active_layer, _is_home, _search_inputs, _result_header, _tab_point

from .cart import import_day, imported_order


def attach(host,order,day,app=""):
    """Reconcile a purchase made elsewhere, without rebuilding the original cart."""
    db=host.db
    source=order_source(order)
    existing=task(db,source)
    if existing:
        require(not app or norm(app)==norm(existing["store"]),"已登记订单的门店不能更换")
        return existing
    store,lines=imported_order(import_day(host,day,state="全部"),order)
    require(not store["app"] or not app or norm(store["app"])==norm(app),"指定门店与已确认绑定不同")
    store=dict(store,app=store["app"] or app)
    require(store["app"],"请匹配快驴里的现有门店全名")
    with db:
        bind_task(db,source,store,order,lines,"program",snapshots.signature(store,lines),created=lines[0]["order_date"])
        snapshots.publish_demand(db,source,store,order,lines)
    return task(db,source)


def store_ticket(db,source):
    row=db.execute("SELECT ticket FROM manual_carts WHERE source=? AND confirmed IS NULL",(source,)).fetchone()
    require(row,"请先完成加购交接，或为已付款的原单登记成交回填")
    return row[0]


class DirectReceiptReader(ReceiptReader):
    def listing(self):
        for _ in range(8):
            f=self._read()
            if is_listing(f):
                return f
            if is_detail(f):
                self.device.back();continue
            active=active_layer(f)
            require(not set(active.page.texts)&{"提交订单","确认支付","支付密码","去支付","确认删除"},
                    "请在手机结束支付或确认页后回到订单列表")
            backs=[n for n in active.nodes if n.text=="\ue005" and n.center[0]<.12*active.width and
                   n.center[1]<.12*active.height]
            if backs and (is_cart(active) or _result_header(active) or _search_inputs(active)
                          or "历史搜索" in active.page.texts):
                self.device.tap(backs[0].center)
            elif _result_header(active):
                self.device.scroll(forward=False)
            elif is_cart(active) or _is_home(active):
                tabs=("分类","订单","购物车","我的") if _is_home(active) else ("首页","分类","订单","购物车","我的")
                try:
                    point=_tab_point(self.device,active,"订单",tabs)
                except RuntimeError:
                    # This release has no accessibility labels for the icons. The layout requires
                    # opening the Orders tab visibly once if the system does not recognize the footer.
                    raise ValueError("底栏图标未能核实，请在手机点「订单」进入「全部订单」后重试") from None
                self.device.tap(point)
            else:
                reached=self._open()
                if is_listing(reached):
                    return reached
        raise ValueError("未到达快驴全部订单列表")

    def paid_orders(self,t,*,since=""):
        frame=self.listing()
        self._top(False)
        cutoff=time_value(since or t["created"])-timedelta(minutes=1)
        known={}; last=None; reached=False
        def key(e):
            return (norm(e["store"]),e["at"],e["count"],e["total"],e["status"])
        for _ in range(16):
            frame=self._read()
            entries=orders(frame)
            signature=tuple(key(e) for e in entries)
            for e in entries:
                if norm(e["store"])==norm(t["store"]) and time_value(e["at"])>=cutoff and e["status"] in PAID:
                    require(signature.count(key(e))==1,"列表存在同时间、同金额的重复卡片，请从购买记录核对各单号")
                    known[key(e)]=e
            if (any(time_value(e["at"])<cutoff for e in entries) or
                    {"没有更多了","没有更多订单","暂无订单"} & set(frame.page.texts) or signature==last):
                reached=True;break
            last=signature
            self.device.scroll(forward=True)
        require(reached,"未读完指定时间范围，请提供本次购买的起始时间再读")
        require(known,"指定时间范围内没有核实该店的已付款成交记录")
        receipts={}
        for candidate in sorted(known,key=lambda x:x[1]):
            for _ in range(18):
                frame=self._read()
                matched=[e for e in orders(frame) if key(e)==candidate and
                         .15*frame.height<e["node"].center[1]<.93*frame.height]
                if len(matched)==1:
                    break
                self.device.scroll(forward=False)
            else:
                raise ValueError("订单卡片已找不到，请重新打开全部订单")
            self._tap(frame,matched[0]["node"],kind="time")
            self.device.settle()
            require(is_detail(self._read()),"未打开匹配的成交详情")
            receipt=self.detail(expected=matched[0])
            require(receipt["reference"] not in receipts,"同一成交详情重复，无法区分拆单")
            receipts[receipt["reference"]]=receipt
            if len(receipts)<len(known):
                self.device.back();self.device.settle()
        return list(receipts.values())


def receipt_data(host,order,*,since="",refresh=False,current=False):
    db=host.db;source=order_source(order);t=task(db,source)
    require(t,"先登记商龙原单")
    require(t["phase"] not in {Phase.WRITING,Phase.UNKNOWN,Phase.DONE},"本单已进入发货流程，请查状态")
    existing=load_receipts(db,source)
    if existing and not (refresh or current):
        return [x for x,_ in existing]
    reader=DirectReceiptReader(host.device(),Trace(host.root,db,source))
    if current:
        require(is_detail(reader._read()),"请打开本次已付订单详情；有拆单时从全部订单读取")
        receipt=reader.detail()
        require(not since or time_value(receipt["placed"])>=time_value(since),"打开的成交订单早于本次购买时间")
        receipts=[receipt]
    else:
        receipts=reader.paid_orders(t,since=since)
    require(any(x["state"]=="paid" and not x["issues"] and norm(x["store"])==norm(t["store"]) for x in receipts),
            "读取到的记录未通过已付状态、实付金额或门店核对")
    pinned=db.execute("SELECT address FROM usb_orders WHERE source=?",(source,)).fetchone()
    if pinned and pinned[0]:
        require(all(norm(x["address"]).endswith(norm(pinned[0])) for x in receipts),
                "成交的收货地址与本单核实过的购物车地址不同")
    if not db.execute("SELECT 1 FROM manual_carts WHERE source=? AND confirmed IS NULL",(source,)).fetchone():
        # The user may have paid from a partially filled or manually edited cart.
        # Keep the original demand and all existing click records, and hand off only after paid evidence.
        snapshots.publish_demand(db,source,t["original"]["store"],order,t["original"]["lines"],takeover=True)
        t=task(db,source)
    ticket=store_ticket(db,source)
    if not t["declared"]:
        declare(db,order,ticket)
    elif t["phase"]!=Phase.READING:
        begin_reread(db,order,ticket)
    archive(db,source,receipts)
    t=task(db,source);saved=saved_cart(db,source)
    return [r | {"match":selectable(db,t,saved,r)} for r in receipts]


def receipt_map(preview,mapping):
    require(isinstance(mapping,dict),"成交行映射须为 JSON 对象")
    rows={row["key"]:row for row in preview["actual"]}
    require(set(mapping)<=set(rows),"成交行映射有不属于本单的记录")
    edits={}
    for key, target in mapping.items():
        row=rows[key]
        item=row["item"]
        if item.get("gift") or target is None:
            require(not item.get("gift") or target is None,"赠品只能排除")
            require(not row["needsAllocation"],"有订单级优惠时请用 --edits 核对逐行净额")
            edits[key]={"exclude":True,"allocations":[]}
            continue
        part={"code":target} if isinstance(target,str) else target
        require(isinstance(part,dict) and set(part)<={"code","equivalent","piecesPerPack"} and part.get("code"),
                "映射须填品项编码、包装确认或每袋个数")
        require(not row["needsAllocation"] and row["net"] is not None,
                "有订单级优惠时请用 --edits 核对逐行净额")
        edits[key]={"exclude":False,"allocations":[part | {"count":str(item["count"]),"amount":row["net"]}]}
    return edits


def finish_reconciliation(host,order,refs=(),edits=None,*,mapping=None):
    db=host.db;source=order_source(order);t=task(db,source)
    require(t and t["declared"],"先读取快驴已付款详情")
    new=t["phase"]==Phase.SELECT
    if new or refs:
        if not refs:
            saved=saved_cart(db,source)
            refs=[x["reference"] for x,_ in load_receipts(db,source)
                  if selectable(db,t,saved,x)["eligible"]]
            require(len(refs)==1,"存在多笔可归属成交，请核对购买记录并指定本单全部成交单号")
        rec.select_preview(db,order,store_ticket(db,source),list(refs),model_ready=False)
    version=rec.latest(db,source)
    require(version,"缺少对账版本")
    if mapping is not None:
        require(edits is None,"只能使用 --map 或 --edits 之一")
        edits=receipt_map(version["data"],mapping)
    if edits is not None:
        required=set(version["data"]["edits"])
        require(isinstance(edits,dict) and set(edits)<=required,"对账文件有不属于本单的成交行")
        changes=version["data"]["edits"] | edits
        rec.edit(db,order,store_ticket(db,source),edits=changes,version=version["version"])
        version=rec.latest(db,source)
    return version


BASE_SIZE=rec.mapped_size


def receipt_size(item,line,equivalent,*,store=None,pieces=None):
    # A weight per chicken is an explicit parallel measure even if the vendor omits the numeral 1.
    if line["unit"]=="斤" and re.fullmatch(r"\d+(?:\.\d+)?斤/只",item["spec"]):
        unit=parse_package(item["spec"].replace("/只","/1只"))
        return unit.convert("斤"),"按成交明细每只净重乘实购只数"
    if line["unit"] in {"件","箱"}:
        label=re.fullmatch(rf"([1-9]\d{{0,5}})(枚|只|个)/{line['unit']}",norm(line.get("spec")))
        if label:
            pack=parse_package(item["spec"])
            if quantity:=pack.amounts.get(label[2]):
                return quantity/int(label[1]),"按已付规格的内装件数和原单箱规换算"
    if equivalent and line["unit"] in {"包","袋","盒"} and not line.get("spec"):
        pack=parse_package(item["spec"])
        if pack.outer in {"包","袋","盒"} and pack.pieces==1 and pack.convert(pack.outer)==1:
            return Fraction(1),f"核对为单一零售包装，按原单每{line['unit']}计量"
    if equivalent and line["unit"] in {"盒","袋","包","瓶"}:
        spec=re.match(rf"^(\d+(?:\.\d+)?(?:g|kg|克|斤))/{line['unit']}(?:[,，]|$)",norm(line.get("spec")))
        if spec and re.search(r"\d+(?:\.\d+)?(?:g|kg|克|斤)",norm(item["spec"])):
            paid=parse_package(item["spec"]).convert("g")
            ordered=parse_package(spec[1]).convert("g")
            return paid/ordered,"已核对同品，按成交规格净重折算原单计量单位"
    return BASE_SIZE(item,line,equivalent,store=store,pieces=pieces)


def ship(host,order,digest,report):
    db=host.db;source=order_source(order);t=task(db,source)
    require(t and t["phase"] in {Phase.DIFFERENCES,Phase.VERIFIED},"本单发货处理中或尚未对账，请先查状态")
    current=rec.latest(db,source)
    require(current and current["digest"]==digest and not current["data"]["problems"],"对账版本变化或存在未核实的成交行")
    require(all(x["allocations"] for x in current["data"]["lines"]),"原单有未归属品项，先核对是否还有分批付款")
    if not current["confirmed"]:
        rec.approve(db,order,store_ticket(db,source),current["version"],digest)
    request_shipping(db,order,store_ticket(db,source),current["version"],digest)
    return run_paid(host,order,report)


def resume_draft(host,order,digest,report):
    db=host.db;source=order_source(order);t=task(db,source)
    require(t and t["phase"]==Phase.UNKNOWN and t["message"].startswith("发货按钮未提交，"),
            "尚不能证明上次停在发货前，只能查询商龙状态")
    doc=rec.shipping_document(db,source,trace=Trace(host.root,db,source))
    require(doc["digest"]==digest,"成交已确认版本与指定摘要不同")
    remote=host.session.inspect_state(doc)
    require(remote in {"未处理","待发货"},"商龙已离开待发货状态，只能核查已发货明细")
    with db:
        require(task(db,source)["version"]==t["version"] and db.execute("""UPDATE purchase_runs SET stage='cart_ready'
                WHERE source=? AND stage='cart_filling'""",(source,)).rowcount==1,"发货记录已更新")
        event(db,source,"只读核实前次未提交发货后恢复",dict(state=remote,digest=digest))
        transition(db,source,Phase.WRITING,"商龙确认待发货，继续使用原成交版本")
    return run_paid(host,order,report)

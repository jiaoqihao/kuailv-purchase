"""Bounded, read-first navigation for the interactive USB workflow."""

from dataclasses import dataclass
from decimal import Decimal
import re

from purchase.agent.identity import norm
from purchase.agent.observation import safe_frame
from purchase.agent.packaging import parse_package
from purchase.availability import row_limit
from purchase.cards import _SALES, _is_title, monthly_sales, title_index, purchase_label
from purchase.cart_screen import is_cart
from purchase.checkout import require
from purchase.device import Review
from purchase.mobile import (MobileShop, _ResultWindow, _is_home, _query_visible, _result_header,
                             _search_inputs, active_layer)
from purchase.packing import clean, pack_measurement
from purchase.plus import plus_centers
from purchase.stores import picker_target


DELIVERY_LATE = re.compile(r"快递\s*\d|预计\d+天|预售|[2-9]\s*[-至]\s*\d+\s*日达")
STOCK_OUT = re.compile(r"售罄|缺货|无货|到货提醒|已下架")
PACK_PRICE = re.compile(r"(?:共|整包价)?[¥￥](\d+(?:\.\d{1,2})?)$")
PACK_TOTAL = re.compile(r"(?:^|[,， ]+)(?:共|整包价)[¥￥](\d+(?:\.\d{1,2})?)$")
EXPAND = {"选规格", "全部规格", "更多规格", "展开规格"}


@dataclass(frozen=True)
class OfferRow:
    title: str
    spec: str
    price: Decimal
    sales_text: str
    supplier: str
    recent: str
    node_index: int
    limit: int | None

    @property
    def sales(self):
        return monthly_sales(self.sales_text)

    @property
    def key(self):
        return tuple(norm(x) for x in (self.title, self.spec, self.sales_text, self.supplier))

    def public(self):
        return dict(title=self.title, spec=self.spec, price=str(self.price), sales_text=self.sales_text,
                    supplier=self.supplier, recent=self.recent, limit=self.limit)


def _price(fields):
    totals = [m[1] for label in fields if (m := PACK_TOTAL.search(label))]
    if totals:
        return Decimal(totals[0]) if len(totals) == 1 else None
    if len(fields) >= 2 and fields[0] in {"¥", "￥"}:
        fields = [fields[0]+fields[1], *fields[2:]]
    if not fields or (len(fields)>1 and fields[1].startswith("/")):
        return None
    match = PACK_PRICE.fullmatch(fields[0])
    return Decimal(match[1]) if match else None


def sale_spec(text):
    """The price card also uses volume and parallel count/weight labels."""
    value = norm(text)
    value = re.sub(r"^(约)?(\d+(?:\.\d+)?(?:斤|kg|g))/(?=[只个枚]$)", r"\2/1", value)
    value = re.sub(r"^(\d+(?:只|个|枚)),(\d+(?:\.\d+)?(?:斤|kg|g))$", r"\1/\2", value)
    return re.sub(r"^(\d+(?:\.\d+)?(?:斤|kg|g)),(\d+(?:只|个|枚))$", r"\1/\2", value)


def _sale_measure(text):
    if pack_measurement(text, allow_multi=True):
        return True
    try:
        return bool(parse_package(sale_spec(text)).amounts)
    except (Review, ValueError):
        return False


_PRODUCT_WORDS = re.compile(r"五花肉|小酥肉|三黄鸡")


def _card_title(texts, nodes, labels, idx, frame, hint):
    sale_y = nodes[labels[idx][0]].center[1]
    candidates = []
    for i in range(idx-1, max(-1, idx-12), -1):
        text = texts[i]
        node = nodes[labels[i][0]]
        if _SALES.fullmatch(text) or text in EXPAND | {"进店", "收起"}:
            break
        rise = sale_y-node.center[1]
        if 0 < rise < .105*frame.height and _is_title(text):
            if hint and norm(text)==norm(hint):
                return i
            if _PRODUCT_WORDS.search(text) and .27*frame.width < node.bounds[0] < .58*frame.width:
                candidates.append(i)
    return candidates[0] if candidates else title_index(texts,idx)


def screen_cards(frame, title_hint=""):
    """Parse only foreground cards. A result slot, including one with no price, takes one rank."""
    head = _result_header(frame)
    require(head, "当前不是快驴搜索结果")
    labels = [(i, clean(n.text)) for i,n in enumerate(frame.nodes) if n.text]
    texts = [t for _,t in labels]
    nodes = frame.nodes
    sales = []
    for idx,(absolute,text) in enumerate(labels):
        node = nodes[absolute]
        if not _SALES.fullmatch(text) or not head.bounds[3]<node.center[1]<.97*frame.height:
            continue
        start = _card_title(texts,nodes,labels,idx,frame,title_hint)
        if start>=0 and _is_title(texts[start]):
            sold_at = nodes[labels[start][0]].center[1]
            if 0<node.center[1]-sold_at<.105*frame.height:
                sales.append((start,idx))
    cards = []
    for j,(start,idx) in enumerate(sales):
        end = sales[j+1][0] if j+1<len(sales) else len(labels)
        end = next((i for i in range(idx+1,end) if texts[i] in {"首页", "帮我挑", "常买清单"}),end)
        title, sale = texts[start],texts[idx]
        body = labels[idx+1:end]
        recent = purchase_label(texts[max(0,start-2):idx+1])
        if not recent and any(t=="最常买" or re.fullmatch(r"买过\d+次",t)
                              for t in texts[max(0,start-2):idx+1]):
            recent="买过"
        shops = {texts[i-1] for i in range(idx+2,end) if texts[i]=="进店" and _is_title(texts[i-1])}
        sellers = next(iter(shops)) if len(shops)==1 else ""
        packs = [(i,k,t) for i,(k,t) in enumerate(body) if _sale_measure(t)
                 and .27*frame.width<nodes[k].bounds[0]<.61*frame.width]
        rows = []
        if not DELIVERY_LATE.search(title):
            for q,(i,k,spec) in enumerate(packs):
                y=nodes[k].center[1]
                if not head.bounds[3]+12<y<.94*frame.height:
                    continue
                stop=packs[q+1][0] if q+1<len(packs) else len(body)
                section = body[i+1:stop]
                same = [t for a,t in section if nodes[a].center[0]>nodes[k].center[0]
                        and abs(nodes[a].center[1]-y)<.025*frame.width]
                if any(STOCK_OUT.search(t) and abs(nodes[a].center[1]-y)<.045*frame.height for a,t in section):
                    continue
                totals = [t for a,t in section if PACK_TOTAL.search(t) and -.02*frame.width <= nodes[a].center[1]-y < .04*frame.height]
                price = _price(totals or same)
                if price and price>0:
                    seller = "自营" if any(t=="自营" for _,t in body[i+1:stop]) else sellers
                    rows.append(OfferRow(title,spec,price,sale,seller,recent,k,row_limit(frame,k)))
        controls=[nodes[i] for i,t in body if t in EXPAND and nodes[i].enabled
                  and head.bounds[3]+30<nodes[i].center[1]<.73*frame.height]
        cards.append(((norm(title), sale), rows, controls))
    return cards


class DirectShop(MobileShop):
    def _ensure_store(self,frame,switch):
        if is_cart(frame) and self._state(frame)=="match":
            self._verified_address=self._address(frame)
            return frame
        if is_cart(frame) and self._verified_address and norm(self._address(frame))==norm(self._verified_address):
            if self._state(frame) not in {"selection","conflict"}:
                return frame
        if not switch:
            return super()._ensure_store(frame,switch)
        picker=frame if self._state(frame)=="selection" else self._open_picker(frame)
        for _ in range(5):
            node,selected=picker_target(picker.page,self.store)
            if node and node.enabled and .09*picker.height < node.center[1] < .92*picker.height:
                break
            self.device.scroll(forward=True)
            picker=self._read()
            require(self._state(picker)=="selection","收货地址列表已变化")
        else:
            raise Review("没有找到可操作的快驴既有门店地址")
        index=picker.nodes.index(node)
        following=picker.nodes[index+1:index+3]
        unique=[n.text.split("(期望送达时间")[0].split("（期望送达时间")[0] for n in following
                if len(n.text)>10 and re.search(r"[路街巷弄道]|[号栋幢]",n.text)]
        address=norm(unique[0]) if len(unique)==1 else ""
        if selected:
            self.device.back()
        else:
            self._tap(picker,node)
        for _ in range(5):
            current=self._read()
            if _is_home(current):
                current=self._cart_page(current)
            actual=self._address(current)
            if is_cart(current) and actual:
                actual_key=norm(actual)
                if self._state(current)=="match" or (address and actual_key and address.endswith(actual_key)
                                                     and actual_key not in {"…","..."}):
                    self._verified_address=actual
                    return current
                break
        return super()._ensure_store(current,switch=False)

    def _cart_page(self,frame,**options):
        from purchase.agent.receipt_reader import is_detail,is_listing
        from purchase.mobile import _tab_point

        if is_detail(frame):
            self.device.back()
            frame=self._read()
        if is_listing(frame):
            try:
                point=_tab_point(self.device,frame,"购物车",("首页","分类","订单","购物车","我的"))
            except Review:
                self.device.back()
            else:
                self.device.tap(point)
            frame=self._read()
        return super()._cart_page(frame,**options)

    def observe(self):
        raw,image=self.device.observe()
        return active_layer(safe_frame(raw)),image

    def _open_search(self,frame,**options):
        if frame.nodes and frame.nodes[0].text=="首页" and _is_home(frame) and not _search_inputs(frame):
            button=[n for n in frame.nodes if n.text=="搜索" and n.center[0]>.78*frame.width
                    and .07*frame.height<n.center[1]<.14*frame.height]
            if len(button)==1:
                self.device.tap((round(.47*frame.width),button[0].center[1]))
                current=self._read()
                if _search_inputs(current):
                    return current
                frame=current
        if (len(frame.nodes)>2 and frame.nodes[0].text=="\ue005" and frame.nodes[2].text=="\ue000"
                and .035*frame.height<frame.nodes[1].center[1]<.085*frame.height
                and frame.nodes[2].center[0]<.57*frame.width):
            self.device.tap((round(.64*frame.width),frame.nodes[1].center[1]))
            current=self._read()
            if _search_inputs(current):
                return current
            frame=current
        return super()._open_search(frame,**options)

    def to_home(self):
        """Exit search under the old address after changing the selected existing store."""
        for _ in range(7):
            frame=self._read()
            if frame.nodes and frame.nodes[0].text=="首页" and _is_home(frame):
                return
            backs=[n for n in frame.nodes if n.text=="\ue005" and n.center[0]<.12*frame.width
                   and n.center[1]<.12*frame.height]
            if backs:
                self._tap(frame,backs[0])
            elif is_cart(frame):
                from purchase.mobile import _tab_point
                point=_tab_point(self.device,frame,"首页",("首页","分类","订单","购物车","我的"))
                self.device.tap(point)
            elif _result_header(frame):
                self.device.scroll(forward=False)
            else:
                raise Review("退出当前弹层后请将快驴停在首页")
        raise Review("旧店搜索返回栈尚未退出，请回快驴首页")

    def _ranked(self,frame,line,*,prefer_grade=True):
        """Use the native search entry, then apply All → optional category → sales."""
        aligned=[n for n in frame.nodes if n.text=="全部" and n.enabled and n.center[0]<.24*frame.width
                 and .07*frame.height<n.center[1]<.15*frame.height]
        other_channel=[n for n in frame.nodes if n.selected and n.text in {"快递发货","冻品大单","水果大单"}
                       and .07*frame.height<n.center[1]<.15*frame.height]
        if len(aligned)==1 and other_channel:
            self._tap(frame,aligned[0])
            frame=self._loaded_result(line["query"])
        if self.filter_category:
            chips=[n for n in frame.nodes if n.text==self.filter_category and
                   .20*frame.height<n.center[1]<.30*frame.height]
            require(len(chips)==1,"未看到唯一的分类快捷入口，先用截图或换同义词")
            x,y=chips[0].center
            self.device.tap((x,y-round(.038*frame.height)))
            frame=self._read()
            require(any(t.startswith("已选：") and self.filter_category in t for t in frame.page.texts),
                    "分类没有生效，先观察当前列表")
        head=_result_header(frame)
        sorts=[n for n in frame.nodes if n.text=="销量" and head and abs(n.center[1]-head.center[1])<.025*frame.height]
        require(len(sorts)==1,"销量入口未核实")
        if not sorts[0].selected:
            self._tap(frame,sorts[0])
            frame=self._loaded_result(line["query"])
        self._validate_results(frame,line["query"])
        return self._scan(frame,line["query"])

    def _loaded_result(self,term):
        for _ in range(5):
            frame=self._read()
            if _result_header(frame) and not set(frame.page.texts)&{"加载中","加载中...","加载中…","正在加载"}:
                self._validate_results(frame,term)
                return frame
            self.device.settle()
        raise Review("快驴结果仍在加载，请重读当前搜索")

    def quote(self,term,*,category="",title="",target=None,observe=None,quick=False,usable=None):
        self.filter_category=category
        self.title_hint=title
        self.target=target
        self.quote_image=observe
        self.quick=quick
        self.usable=usable
        return self.search(term,line={"query":term,"category":"员工餐","best_effort":True,"fill_missing":quick})

    def _scan(self,frame,term):
        found={}; ranks=_ResultWindow(); expanded=set(); repeat=False; admitted=set(); moved=False
        for _ in range(8):
            self._validate_results(frame,term)
            cards=screen_cards(frame,self.title_hint)
            count=ranks.admit(tuple(key for key,_,_ in cards),expanded=repeat)
            admitted.update(key for key,_,_ in cards[:count])
            visible=cards[:count] if count else [card for card in cards if card[0] in admitted]
            for _,rows,_ in visible:
                for row in rows:
                    found[(row.key,row.price)]=row
            if self.quote_image:
                self.quote_image(*self.observe())
            if self.target and any(row.key==self.target for _,rows,_ in visible for row in rows):
                return list(found.values())
            usable=[r for r in found.values() if not self.usable or self.usable(r.title)]
            if self.quick and len({(norm(r.title),norm(r.supplier),r.sales) for r in usable})>=2:
                return list(found.values())
            possible=[(key,control) for key,_,controls in visible for control in controls
                      if key not in expanded and (not self.title_hint or key[0]==norm(self.title_hint))
                      and (not self.usable or self.usable(key[0]))]
            if self.quick and usable and moved and not possible:
                return list(found.values())
            if possible and len(expanded)<3:
                k,control=possible[0];expanded.add(k)
                self._tap(frame,control);repeat=True
            elif ranks.complete:
                break
            else:
                self.device.scroll(forward=True);repeat=False;moved=True
            next_frame=self._read()
            if frame.nodes==next_frame.nodes:
                break
            frame=next_frame
        return list(found.values())

    def point(self, term, offer, expected, *, after=None):
        """The same validated card and row can use a disabled plus for post-click readback."""
        for _ in range(4 if after is None else 2):
            if after is None:
                frame,image=self.observe()
            else:
                frame,image=self._read(),None
            self._validate_results(frame,term)
            hits=[r for _,rows,_ in screen_cards(frame,offer.title) for r in rows
                  if r.key==offer.key and r.price==offer.price]
            if after is not None:
                hits=[r for r in hits if abs(frame.nodes[r.node_index].center[1]-after[1])<.026*frame.width]
            elif len(hits)>1 and offer.supplier:
                clickable=[r for r in hits if frame.nodes[r.node_index].center[1]<.71*frame.height
                           and len(plus_centers(image,frame.nodes[r.node_index].center[1]))==1]
                if clickable:
                    hits=clickable[:1]
            require(len(hits)<=1,"同商品规格和报价在屏幕上不唯一")
            if not hits:
                break
            row=hits[0];node=frame.nodes[row.node_index];y=node.center[1]
            if y>.71*frame.height and after is None:
                self.device.scroll(forward=True);continue
            plus=plus_centers(image,y) if image is not None else []
            if len(plus)==1:
                point=plus[0]
            elif after and abs(after[1]-y)<.026*frame.width:
                point=after
            else:
                break
            x,y=point
            fields=[int(n.text) for n in frame.nodes if n.kind=="EditText" and n.text.isdecimal() and
                    x-.15*frame.width<n.center[0]<x-.025*frame.width and abs(n.center[1]-y)<.027*frame.width]
            require(len(fields)<=1,"规格行份数不唯一")
            if after and not fields:
                continue
            if (fields[0] if fields else 0)==expected:
                require(after or row.limit is None or expected<row.limit,"达到当前库存或限购上限")
                return point
            if after is None:
                raise Review("商品行当前数量与本次记录不同，先核对购物车")
        raise Review("加号或份数未核实，请按当前状态回读购物车")

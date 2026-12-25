"""Bounded, read-first navigation for the interactive USB workflow."""

from dataclasses import dataclass
from decimal import Decimal
import re

from purchase.agent.identity import norm
from purchase.agent.observation import safe_frame
from purchase.availability import row_limit
from purchase.cards import _SALES, _is_title, monthly_sales, title_index, purchase_label
from purchase.cart_screen import is_cart
from purchase.checkout import require
from purchase.device import Review
from purchase.mobile import (MobileShop, _ResultWindow, _is_home, _query_visible, _result_header,
                             _search_inputs, active_layer)
from purchase.packing import clean, pack_measurement
from purchase.plus import plus_centers


DELIVERY_LATE = re.compile(r"快递\s*\d|预计\d+天|预售|[2-9]\s*[-至]\s*\d+\s*日达")
STOCK_OUT = re.compile(r"售罄|缺货|无货|到货提醒|已下架")
PACK_PRICE = re.compile(r"(?:共|整包价)?[¥￥](\d+(?:\.\d{1,2})?)$")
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
    totals = [m[1] for label in fields if label.startswith(("共", "整包价"))
              and (m := PACK_PRICE.fullmatch(label))]
    if totals:
        return Decimal(totals[0]) if len(totals) == 1 else None
    if len(fields) >= 2 and fields[0] in {"¥", "￥"}:
        fields = [fields[0]+fields[1], *fields[2:]]
    if not fields or (len(fields)>1 and fields[1].startswith("/")):
        return None
    match = PACK_PRICE.fullmatch(fields[0])
    return Decimal(match[1]) if match else None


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
        start = title_index(texts,idx)
        if title_hint:
            hints = [i for i in range(max(0,idx-12),idx) if norm(texts[i])==norm(title_hint)
                     and 0 < node.center[1]-nodes[labels[i][0]].center[1]<.105*frame.height]
            if len(hints)==1:
                start=hints[0]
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
        packs = [(i,k,t) for i,(k,t) in enumerate(body) if pack_measurement(t,allow_multi=True)
                 and .27*frame.width<nodes[k].bounds[0]<.61*frame.width]
        rows = []
        if not DELIVERY_LATE.search(title):
            for q,(i,k,spec) in enumerate(packs):
                y=nodes[k].center[1]
                if not head.bounds[3]+12<y<.94*frame.height:
                    continue
                stop=packs[q+1][0] if q+1<len(packs) else len(body)
                same = [t for a,t in body[i+1:stop] if nodes[a].center[0]>nodes[k].center[0]
                        and abs(nodes[a].center[1]-y)<.025*frame.width]
                if any(STOCK_OUT.search(t) for t in same):
                    continue
                price = _price(same)
                if price and price>0:
                    seller = "自营" if any(t=="自营" for _,t in body[i+1:stop]) else sellers
                    rows.append(OfferRow(title,spec,price,sale,seller,recent,k,row_limit(frame,k)))
        controls=[nodes[i] for i,t in body if t in EXPAND and nodes[i].enabled
                  and head.bounds[3]+30<nodes[i].center[1]<.73*frame.height]
        cards.append(((norm(title), sale), rows, controls))
    return cards


class DirectShop(MobileShop):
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
        if len(aligned)==1 and "快递发货" in frame.page.texts:
            self._tap(frame,aligned[0]);frame=self._read()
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
        sorts=[n for n in frame.nodes if n.text=="销量" and head and abs(n.center[1]-head.center[1])<35]
        require(len(sorts)==1,"销量入口未核实")
        self._tap(frame,sorts[0]);frame=self._read()
        self._validate_results(frame,line["query"])
        return self._scan(frame,line["query"])

    def quote(self,term,*,category="",title="",target=None,observe=None):
        self.filter_category=category
        self.title_hint=title
        self.target=target
        self.quote_image=observe
        return self.search(term,line={"query":term,"category":"员工餐","best_effort":True})

    def _scan(self,frame,term):
        found={}; ranks=_ResultWindow(); expanded=set(); repeat=False
        for _ in range(8):
            self._validate_results(frame,term)
            cards=screen_cards(frame,self.title_hint)
            count=ranks.admit(tuple(key for key,_,_ in cards),expanded=repeat)
            for _,rows,_ in cards[:count]:
                for row in rows:
                    found[row.key]=row
            if self.quote_image:
                self.quote_image(*self.observe())
            if self.target and any(row.key==self.target for _,rows,_ in cards[:count] for row in rows):
                return list(found.values())
            possible=[(key,control) for key,_,controls in cards[:count] for control in controls
                      if key not in expanded and (not self.title_hint or key[0]==norm(self.title_hint))]
            if possible and len(expanded)<3:
                k,control=possible[0];expanded.add(k)
                self._tap(frame,control);repeat=True
            elif ranks.complete:
                break
            else:
                self.device.scroll(forward=True);repeat=False
            next_frame=self._read()
            if frame.nodes==next_frame.nodes:
                break
            frame=next_frame
        return list(found.values())

    def point(self, term, offer, expected, *, after=None):
        """The same validated card and row can use a disabled plus for post-click readback."""
        for _ in range(4 if after is None else 2):
            frame,image=self.observe()
            self._validate_results(frame,term)
            hits=[r for _,rows,_ in screen_cards(frame,offer.title) for r in rows
                  if r.key==offer.key and r.price==offer.price]
            require(len(hits)<=1,"同商品规格和报价在屏幕上不唯一")
            if not hits:
                break
            row=hits[0];node=frame.nodes[row.node_index];y=node.center[1]
            if y>.71*frame.height and after is None:
                self.device.scroll(forward=True);continue
            plus=plus_centers(image,y)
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

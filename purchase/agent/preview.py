"""独立重选。使用现有观察、搜索及决策循环，在智能体准备首次加购时只保存意向。"""

from ..checkout import require
from ..mobile import MobileShop
from .cart import locate_current
from .catalog import Catalog
from .checkpoint import event,task
from .harness import Harness,validate_command
from .intent import requirement,understand
from .navigation import Navigator
from .observation import Observer
from .orchestrator import DecisionLoop
from .recovery import Budget


class PreviewHarness(Harness):
    def call(self, request):
        seen=self.seen
        validate_command(request,seen)
        button=self.buttons.get(request.get("args",{}).get("button"))
        if not button or button.kind!="plus":
            return super().call(request)
        require(self.search_verified and "selection" in request,"请同时给出选品理由和份数")
        card=self.catalog.locate(button.candidate,seen)
        _,point,count=locate_current(self.nav,seen,card,strict=True)
        require(point==button.point,"报价按钮已经变化")
        choice=self.catalog.choose(request["selection"])
        self.complete=True
        self.last_result=dict(choice=choice,card=card,existing=count,queries=sorted(self.verified_queries),
                              opened=sorted(self.opened_specs),clicked=False)
        with self.db:
            event(self.db,self.source,"独立重选意向",self.last_result,self.code)
        return self.last_result


def independent_preview(agent,store,row):
    """调用方持有手机锁。仅提供原始需求，留空候选、搜索词、历史价格和已选提示。"""
    code=row["item_code"]
    db,source=agent.db,agent.source
    current=task(db,source)
    require(current and not current["takeover"] and not current["declared"] and
            row in current["original"]["lines"],"本单已交给人工或原始需求变化")
    model=agent.model
    model.begin(code)
    original=requirement(store,row)
    budget=Budget(model.config)
    intent=understand(model,original,[])
    with db:
        event(db,source,"独立重选开始",dict(original=original,intent=intent,prior_candidates=0),code)
    shop=MobileShop(agent.host.device(),store["app"])
    f=shop._cart_page(shop._read())
    shop._ensure_store(f,False)
    shop._verified=True
    nav=Navigator(shop)
    observer=Observer(nav.device,nav.store,model,agent.trace)
    catalog=Catalog(db,source,row)
    catalog.cards.clear()
    h=PreviewHarness(observer,nav,budget,original,[],catalog=catalog)
    result=DecisionLoop(model,h,intent,{"goal":"从零选品。只按原始需求在当下页面独立挑选，选好后按常规提交点击加号和选品说明。系统会在实际加购之前停止，不改变当前购物车。"}).run()
    require(h.complete and result.get("choice"),result.get("review","没有选定商品"))
    return result

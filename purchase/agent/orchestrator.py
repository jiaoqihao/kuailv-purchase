"""模型从程序识别的本屏按钮中自主选择，程序自动提供可靠报价与断点。"""

from decimal import Decimal
from hashlib import sha256
import re

from ..device import Review
from .checkpoint import event, save_item
from .schemas import Phase, encode
from .harness import TOOLS, validate_command
from .recovery import BudgetExceeded, WriteUncertain, compact
from .stock import verify_partial
from .photos import comparison
from .identity import norm
from .pricing import calculate
from .receipt_matching import _name, _same_family


def order_context(shared):
    """逐行携带整单需求、已购概要和实车数量，完整历史留在回放中。"""
    data=dict(shared)
    if shared.get("selected"):
        data["selected"]={k:{f:line.get(f) for f in ("title","package","actual","unit","total")}
                          for k,line in shared["selected"].items()}
    if shared.get("cart"):
        data["cart"]=[{k:v for k,v in row.items() if k in {"name","spec","supplier","count","price"}}
                      for row in shared["cart"]]
    if shared.get("requirements"):
        data["requirements"]=[{k:v for k,v in row.items() if k in {"name","qty","unit","item_code","spec"}}
                              for row in shared["requirements"]]
    return data


def recent_options(catalog):
    """只重放本行已观察过、未失效且包装可行的检索线索。必须返回原页面重新核价。"""
    offers, _ = calculate(catalog.line, (c for k,c in catalog.cards.items() if k not in catalog.blocked),
                          memory=getattr(catalog,"memory",()), store=getattr(catalog,"store",None))
    return [dict(title=q["title"], package=q["package"], search=catalog.cards[q["candidate_id"]]["query"],
                 enough=not q["shortage"], within=q["within"], note=q["warning"])
            for q in offers if not q["blocked"]][:24]


class DecisionLoop:
    def __init__(self, model, harness, intent, shared):
        self.model, self.h = model, harness
        self.intent, self.shared = intent, shared
        self.history, self.problem = [], ""
        self.failed_steps = set()
        self.last_screen = None
        self.asked_for_review = False
        self.searched = set()
        self.retry_options = (recent_options(harness.catalog) if intent.get("replanned")
                              and harness.catalog and not harness.catalog.locked_id else [])
        self.unsubmitted=set()
        self.inspections = {}
        self.estimate_reminder = False
        self.empty_pages = {}
        self.return_to_search = set()
        self.recovery_moves = set()

    def _navigation(self, *, recovering=False):
        """明确的搜索步骤走同一套控件复核。商品判断仍由模型完成。"""
        h, obs = self.h, self.h.seen
        if not h.catalog or not h.cart or not h._free_browsing() or self.problem and not recovering:
            return None
        page, tools = obs.view["page"], obs.view["tools"]
        term = next((q for q in self.intent.get("queries", []) if q not in h.budget.searches), "")

        def click(kinds):
            choices = [i for i, button in h.buttons.items() if button.kind in kinds]
            if len(choices) == 1:
                return dict(observation_id=obs.id, tool="点击按钮", args={"button": choices[0]})
            return None

        if page == "editor":
            if h.nav.typed:
                return click({"submit", "keyboard"})
            if term and "输入文字" in tools and len(h.budget.searches) < h.budget.config.searches:
                return dict(observation_id=obs.id, tool="输入文字", args={"text": term})
        if term and not self.searched and page in {"home", "cart", "results", "spec"} and not h.search_verified:
            return click({"focus", "home", "tab"})
        if recovering and term and page == "detail" and "返回" in tools:
            return dict(observation_id=obs.id, tool="返回", args={})
        if not h.search_verified or page not in {"results", "spec"}:
            return None
        term_now = h.nav.last_query
        if not recovering and (any(not q.get("blocked") for q in h.comparison.get("quotes", []))
                               or h.comparison.get("estimate_options")):
            self.empty_pages.pop(term_now, None)
            return None
        self.empty_pages[term_now] = self.empty_pages.get(term_now, 0) + 1
        if self.empty_pages[term_now] == 2:
            h.cart.report(3, f"{h.requirement['name']} · 正在核实可购规格、净重和整包价")
        if self.empty_pages[term_now] < 4 and not recovering:
            return None
        if term and len(h.budget.searches) < h.budget.config.searches:
            change = click({"focus"})
            if change:
                h.cart.report(3, f"{h.requirement['name']} · 「{term_now}」未找到可核实报价，改搜「{term}」")
                return change
            if (term_now not in self.return_to_search and "滑动" in tools
                    and "下" in obs.view.get("swipe_directions", ("上", "下"))):
                self.return_to_search.add(term_now)
                return dict(observation_id=obs.id, tool="滑动", args={"direction": "下"})
        if not recovering:
            return dict(observation_id=obs.id, review=f"「{term_now}」多次查看仍无可核实报价，保留已购商品，先处理下一项。")
        return None

    def _fallback_offer(self):
        """模型无法继续时，只接手能从当前标题和原单确认是同类商品的实时加号。"""
        h = self.h
        if not h.cart or not h.catalog or not h._free_browsing() or not h.search_verified:
            return None
        names = [_name(v).split("(", 1)[0] for v in (
            h.requirement.get("name", ""), self.intent.get("food", ""), self.intent.get("variety", ""))]
        names = [n for n in names if len(n) >= 2]
        buttons = {b.candidate:i for i,b in h.buttons.items() if b.kind == "plus"}
        options = []
        for q in h.comparison.get("quotes", []):
            key = q["candidate_id"]
            if q.get("blocked") or key not in buttons or key not in h.catalog.visible:
                continue
            title = re.sub(r"^(?:\[[^]]+\]|【[^】]+】)|\d+(?:\.\d+)?(?:kg|g|克|斤)(?:/袋)?$", "", _name(q["title"]))
            title = title.removeprefix("原味").split("(", 1)[0]
            if any(_same_family(title, n) for n in names):
                options.append(q)
        if not options:
            return None
        brands = [norm(b) for b in self.intent.get("brands", []) if norm(b)]

        def rank(q):
            exact_brand = not brands or any(b in norm(q["title"]) for b in brands)
            whole_case = h.requirement.get("unit") in {"箱", "件"} and q.get("size") == "1"
            return (q["shortage"], not q["within"], not exact_brand, abs(Decimal(q["delta"])),
                    h.requirement.get("unit") in {"箱", "件"} and not whole_case,
                    Decimal(q["unit_price"]), Decimal(q["total"]))

        q = min(options, key=rank)
        difference = ("品牌替代" if brands and not any(b in norm(q["title"]) for b in brands)
                      else "包装替代" if q.get("warning") else "数量偏差" if Decimal(q["delta"]) else "同品异名")
        return dict(observation_id=h.seen.id, tool="点击按钮", args={"button":buttons[q["candidate_id"]]},
                    selection=dict(candidate_id=q["candidate_id"], count=q["count"], difference=difference,
                                   reason="已核实同类商品、包装、实时报价和加号，按可购份数选购，差异留在付款前清单"))

    def _recover(self):
        cmd = self._fallback_offer() or self._navigation(recovering=True)
        if not cmd:
            return None
        key = (self.h.nav.last_query, self.h.nav.typed, cmd["tool"], encode(cmd["args"]),
               cmd.get("selection", {}).get("candidate_id"))
        if key in self.recovery_moves:
            return None
        self.recovery_moves.add(key)
        return cmd

    def _next(self):
        h, obs = self.h, self.h.seen
        view = obs.context()
        view["cards"] = [{k: card.get(k) for k in ("title", "package", "sale_price", "stock", "supplier",
                         "monthly_sales", "quality", "promotion", "candidate_id", "excluded","purchase_label",
                         "appearance") if card.get(k)}
                         for card in view.get("cards", [])]
        view.pop("targets", None)
        context = {"original": h.requirement, "intent": self.intent, "memory": h.memory,
                   "order": order_context(self.shared), "available_tools": {k: TOOLS[k] for k in view["tools"]},
                   "current": view, "last_result": h.last_result, "operations": compact(self.history),
                   "unresolved": self.problem, "searches": sorted(h.budget.searches),
                   "remaining": h.budget.config.turns - h.budget.turns,
                   "untried_queries": [q for q in self.intent.get("queries", []) if q not in self.searched],
                   "last_attempt": self.intent.get("prior_problem","")}
        if view.get("swipe_directions"):
            context["available_tools"]["滑动"]={"direction":" 或 ".join(view["swipe_directions"])}
        images=[]
        if self.retry_options:
            context["previous_offers"]=self.retry_options
        if view["page"]=="detail" and self.history:
            last=self.history[-1].get("button","")
            title=last.removeprefix("商品详情 · ")
            labels=[n.text for n in obs.frame.nodes]
            if (last!=title and title and labels.count(title)==1
                    and {"加入收藏","加入购物车","购物车"}<=set(labels)):
                start=labels.index(title)
                attrs=[]
                for value in labels[start+1:start+23]:
                    if "相似商品" in value or value in {"加入收藏","加入购物车","购物车","进店"} or "送达" in value:
                        break
                    if value and not any(0xe000<=ord(c)<=0xf8ff for c in value):
                        attrs.append(value[:110])
                self.inspections[title]=dict(screen=obs.id,attributes=attrs,appearance=[
                    c.get("appearance") for c in view["cards"] if c.get("title")==title and c.get("appearance")][:1])
                images=[obs.image]
                context["image_hint"]="当前商品详情大图。只用于核对外观、包装、加工及图文是否一致。返回结果页后按实时可购报价选择。"
        if self.inspections:
            context["detail_checks"]=dict(list(self.inspections.items())[-4:])
        if h.catalog:
            quotes=h.comparison.get("quotes",[])
            context["comparison"] = dict(h.comparison,quotes=[{k:v for k,v in q.items() if k not in
                {"package_info","appearance"} and v not in ("",None)} for q in quotes])
            if not h.search_verified:
                context["comparison"].pop("estimate_options", None)
            elif not h.catalog.selected:
                context["preferred_on_screen"] = [q["candidate_id"] for q in quotes
                    if q["candidate_id"] in h.catalog.visible and q.get("repeat_preferred")
                    and q.get("quantity_preferred") and not q.get("shortage") and not q.get("blocked")]
            if self.intent.get("fixed_products"):
                context["remaining_fixed_searches"] = [q for q in self.intent["fixed_products"]
                                                       if q not in h.verified_queries]
            context["candidates"] = [{k:x.get(k) for k in ("candidate_id","title","quality","monthly_sales",
                                     "package","query","purchase_label","stock") if x.get(k)} for x in h.catalog.short()]
            context["selected"] = ({k:v for k,v in h.catalog.selected.items() if k not in
                                    {"package_info","photos"}} if h.catalog.selected else None)
            context["locked_id"] = getattr(h.catalog, "locked_id", None)
            if h.search_verified and not h.catalog.selected:
                valid = [q["candidate_id"] for q in [*quotes, *h.comparison.get("estimate_options", [])]
                         if not q.get("blocked")]
                keys = dict.fromkeys([*(k for k in valid if k in h.catalog.visible),
                                     *h.catalog.visible, *valid])
                cards = [h.catalog.cards[k] for k in keys]
                index, images = comparison(h.trace, cards, limit=4)
                h.catalog.photo_index=index
                obs.view["photographed"]=[k for p in index for k in p["candidate_ids"]]
                context["product_images"]=index
                if not images and view["cards"]:
                    images=[obs.image]
                    context["image_hint"]="当前列表原图，按卡片位置比较外观。可展开规格以取得商品图和报价。"
        role = "recovery" if self.problem else "buyer"
        return self.model.ask(role, context, images=images, thinking=bool(self.problem and view["page"] == "detail"),
                              validate=lambda obj: validate_command(obj, obs), max_tokens=1600)

    def run(self):
        h = self.h
        while not h.complete:
            h.budget.next(check_stale=False)
            step = None
            obs = None
            try:
                if not h.seen:
                    h.observe()
                obs = h.seen
                # 手机时钟和轮播图片会变，页面进展由控件、可用按钮和已核实份数判断。
                state = [obs.view["page"], [n.text for n in obs.frame.nodes], obs.view["buttons"],
                         h.nav.typed, h.nav.last_query, h.cart.order.current.quantities if h.cart else {}]
                screen = sha256(encode(state).encode()).hexdigest()
                if self.last_screen == screen:
                    h.budget.stale += 1
                    self.problem = self.problem or "上一步没有改变页面，请换一种操作"
                elif not self.problem:
                    h.budget.stale = 0
                self.last_screen = screen
                recovery = self._recover() if self.problem else None
                if recovery:
                    h.budget.stale = 0
                h.budget.check()
                direct = recovery or self._navigation()
                if direct and "review" in direct:
                    return h.call(direct)
                cmd = direct or self._next()
                if not direct and hasattr(h, "recover_navigation"):
                    cmd = h.recover_navigation(cmd)
                if "review" in cmd and not direct:
                    cmd = self._fallback_offer() or cmd
                if "review" in cmd:
                    if (h.search_verified and h.comparison.get("estimate_options") and not self.estimate_reminder
                            and any(x in cmd["review"] for x in ("件数", "个数", "按个", "包装数量", "缺少报价"))):
                        self.estimate_reminder = True
                        self.problem = ("可查看 comparison.estimate_options，在商品和重量合适时给出 "
                                        "selection.estimated_size，按袋选购并说明估算依据。")
                        self.history.append({"error":self.problem})
                        continue
                    if (obs.view["page"]=="editor" and h.nav.typed and h.nav.typed not in self.unsubmitted
                            and any(b.kind in {"submit","keyboard"} for b in h.buttons.values())):
                        self.unsubmitted.add(h.nav.typed)
                        self.problem="本次仅输入了搜索词，还未提交搜索。请核对搜索按钮并查看实际搜索结果，再判断线索是否足够。"
                        self.history.append({"error":self.problem})
                        continue
                    if (not self.asked_for_review and not self.searched and self.intent.get("queries")
                            and obs.view.get("navigation")):
                        self.asked_for_review=True
                        self.problem="本行尚未执行检索。" + obs.view["navigation"]
                        self.history.append({"error":self.problem})
                        continue
                    if not self.asked_for_review and not self.searched and self.intent.get("resume"):
                        self.asked_for_review=True
                        self.problem="当前只是续跑起点。先从购物车返回，重新搜索 intent.resume.query。加号仅在核实搜索后提供。"
                        continue
                    if (h.cart and self.searched and h.catalog.locked_id and h.catalog.selected
                            and h.catalog.locked_id not in h.catalog.visible and h.search_verified):
                        if len(self.searched) < 2 and h.budget.config.searches > 1:
                            self.problem = "原款未找到，请用品名的品牌加核心词重新搜索一次，再确认能否继续购买。"
                            continue
                        h.cart.order.recover()
                        h.cart.replan = verify_partial(h.cart.order, h.code,
                            issue="原规格多次检索未能续购，按实车数量补足", seen=obs.id)
                        if h.cart.replan:
                            return {"replan": True}
                        h.observer.current = None
                        return {"review": cmd["review"]}
                    if (not self.asked_for_review and self.searched and not getattr(h.catalog,"locked_id",None)
                            and len(self.searched) < h.budget.config.searches
                            and set(self.intent.get("queries",[])) - self.searched):
                        self.asked_for_review = True
                        self.problem = "还有未探索的搜索词，请点击搜索框，从 untried_queries 自选新词。" + cmd["review"]
                        self.history.append({"error":self.problem})
                        continue
                    return h.call(cmd)
                btn = h.buttons.get(cmd["args"].get("button"))
                plus = btn and btn.kind in {"plus","cart_plus"}
                if h.cart:
                    phase = (Phase.ADD if plus else Phase.SEARCH if cmd["tool"] == "输入文字"
                             or btn and btn.kind in {"focus", "submit", "keyboard"} else Phase.CANDIDATES)
                    save_item(h.db, h.source, h.code, phase, next_tool=cmd, query=h.nav.last_query)
                    if cmd["tool"] == "输入文字":
                        h.cart.report(3, f"{h.requirement['name']} · 搜索「{cmd['args']['text']}」")
                step = (screen, cmd["tool"], encode(cmd["args"]))
                if plus and "selection" in cmd and not getattr(h.catalog, "selected", None):
                    proposal = cmd["selection"]
                    step += (proposal["count"], proposal.get("estimated_size"))
                if step in self.failed_steps:
                    raise Review("同屏操作未生效，请换策略")
                if (cmd["tool"]=="输入文字" and cmd["args"]["text"] in self.searched and
                        len(self.searched) == 1 and not getattr(h.catalog,"locked_id",None)
                        and set(self.intent.get("queries",[]))-self.searched):
                    raise Review("本词已查过，请先换用 untried_queries 中的其他名称")
                result = h.call(cmd)
                if btn and btn.kind in {"submit","keyboard"} and h.nav.last_query:
                    self.searched.add(h.nav.last_query)
                self.history.append(dict(h.previous, confirmed=bool(plus)))
                self.problem = ""
                if h.complete or (isinstance(result,dict) and result.get("replan")):
                    return result
            except (BudgetExceeded, WriteUncertain):
                raise
            except (Review, ValueError, RuntimeError) as exc:
                self.problem = str(exc)[:300]
                if step and not any(t in self.problem for t in ("刷新","失效","已移动")):
                    self.failed_steps.add(step)
                if h.seen:
                    h.observer.current=None
                if self.last_screen is None or not step:
                    h.budget.stale += 1
                self.history.append({"error": self.problem})
                with h.db:
                    event(h.db, h.source, "异常恢复", {"problem": self.problem, "last": h.previous}, h.code)
                if any(word in self.problem for word in ("门店变化", "门店不明", "手机连接", "设备已变更", "前台应用")):
                    raise Review(self.problem) from None
                if obs is None:
                    h.budget.check()
        return h.last_result

"""智能体只能从这五个动作中选择。观察、计算、落盘和加购核实由程序完成。"""

import re
from uuid import uuid4

from ..checkout import require
from ..cart_screen import is_cart
from ..device import Review
from ..history import stamp
from .navigation import StaleNavigation, related_searches, result_matches
from ..packing import clean
from .checkpoint import event, task
from .intent import query
from .recovery import NavigationRecovery, WriteUncertain
from .schemas import encode, Phase


def search_anchors(seen):
    """折叠搜索栏后使用相同商品卡中平台原文的标题和月销量核对相邻屏。"""
    from .identity import norm
    nodes = seen.frame.nodes
    result=set()
    for card in seen.view["cards"]:
        title=norm(card.get("title"))
        sales=norm(card.get("monthly_sales")).removeprefix("月售")
        if not title or not sales or "…" in title or "..." in title:
            continue
        indices=[i for i,n in enumerate(nodes) if norm(n.text)==title]
        if len(indices)!=1:
            continue
        i=indices[0]
        for n in nodes[i+1:i+10]:
            if "月售" in n.text:
                if norm(n.text).removeprefix("月售")==sales and 0<=n.center[1]-nodes[i].center[1]<seen.frame.height*.16:
                    result.add((title,sales))
                break
    return result

TOOLS = {
    "点击按钮": {"button": "当前按钮编号，整数"},
    "滑动": {"direction": "上或下，指手指的方向"},
    "输入文字": {"text": "搜索词，覆盖当前内容"},
    "返回": {},
    "等待": {},
}


def validate_command(cmd, seen):
    require(isinstance(cmd, dict) and seen and cmd.get("observation_id") == seen.id, "观察已过期，请重新定位")
    if "review" in cmd:
        require(set(cmd) == {"observation_id", "review"} and isinstance(cmd["review"], str)
                and 0 < len(cmd["review"].strip()) <= 480, "请说明人工核对原因")
        return cmd
    tool, args = cmd.get("tool"), cmd.get("args")
    require(isinstance(tool, str) and tool in TOOLS and tool in seen.view.get("tools", TOOLS)
            and isinstance(args, dict) and set(args) == set(TOOLS[tool]), "未授权或当前不可用的操作")
    require(set(cmd) in ({"observation_id", "tool", "args"},
            {"observation_id", "tool", "args", "selection"}), "工具请求包含多余参数")
    if tool == "点击按钮":
        require(type(args["button"]) is int and any(x["id"] == args["button"]
                for x in seen.view.get("buttons", [])), "按钮不存在或不属于本屏")
    if tool == "滑动":
        require(args["direction"] in seen.view.get("swipe_directions", ("上", "下")),
                "请使用当前页面提供的滑动方向")
    if tool == "输入文字":
        query(args["text"])
    if "selection" in cmd:
        s = cmd["selection"]
        require(tool == "点击按钮" and isinstance(s, dict) and set(s)-{"visual","estimated_size"} ==
                {"candidate_id", "count", "reason", "difference"} and type(s["count"]) is int
                and 1 <= s["count"] <= 9999 and all(isinstance(s[k], str) and 0 < len(s[k].strip()) <= 480
                for k in ("candidate_id", "difference", "reason")), "选品说明格式有误")
        require(any(x["id"] == args["button"] and x.get("candidate_id") == s["candidate_id"]
                    for x in seen.view["buttons"]), "选品编号和加号不一致")
        if "estimated_size" in s:
            require(isinstance(s["estimated_size"], str) and re.fullmatch(r"[1-9][0-9]{0,5}", s["estimated_size"]),
                    "每销售份预估数量须为正整数字符串")
        if "visual" in s or s["candidate_id"] in seen.view.get("photographed",[]):
            require(isinstance(s.get("visual"),str) and 0<len(s["visual"].strip())<=400,
                    "需说明实看商品图片后的判断，图片无法判断时注明限制")
    return cmd


class Harness:
    def __init__(self, observer, navigator, budget, requirement, memory, *, catalog=None, cart=None):
        self.observer, self.nav = observer, navigator
        self.trace = observer.trace
        self.db, self.source = self.trace.db, self.trace.source
        self.code = requirement["item_code"]
        self.budget, self.requirement, self.memory = budget, requirement, memory
        self.catalog, self.cart = catalog, cart
        if self.catalog is not None:
            self.catalog.trace = self.trace
            self.catalog.memory = self.memory
            self.catalog.current_prices = set()
            self.catalog.store = dict(app=requirement.get("store"), org=requirement.get("organization"),
                                      warehouse=requirement.get("warehouse"))
        self.complete = self.search_verified = False
        self.previous = self.last_result = None
        self.buttons = {}
        self.comparison = {}
        self.verified_queries = set()
        self.opened_specs = set()
        self.seen_specs = set()
        self.anchor=None
        self.recovery = NavigationRecovery()
        self.fast = False
        self.inspect = False

    def _verify_results(self,seen):
        term=self.nav.last_query
        previous=self.anchor
        self.anchor=None
        if self.fast and seen.view["page"] in {"popup", "detail"}:
            self.anchor = previous
            return False
        if not term or seen.view["page"] not in {"results","spec"} or "综合排序" not in seen.frame.page.texts:
            return False
        anchors=search_anchors(seen)
        ok=result_matches(seen.frame,term)
        if (not ok and previous and previous[0]==term and self.previous and
                (self.previous["tool"] in {"滑动","等待"} or self.fast and self.previous["tool"] == "返回" or
                 self.previous.get("button","").startswith(("选规格","全部规格","展开规格","更多规格","收起","＋",
                                                           "关闭", "我知道了", "暂不", "取消"))) and
                not any(n.text=="\ue005" or n.kind=="EditText" for n in seen.frame.nodes
                        if n.center[1]<.1*seen.frame.height) and
                any(n.text=="\ue051" and n.center[1]<.14*seen.frame.height for n in seen.frame.nodes)):
            overlap=previous[1] & anchors
            ok=bool(overlap)
            if ok:
                with self.db:
                    event(self.db,self.source,"跨屏核实搜索",dict(query=term,anchor=sorted(overlap),
                        previous=previous[2],current=seen.id),self.code)
        if ok:
            self.anchor=(term,anchors,seen.id)
        return ok

    @property
    def seen(self):
        return self.observer.current

    def _free_browsing(self):
        return bool(self.catalog and not self.catalog.locked_id and not self.catalog.selected
                    and not self.catalog.filled and not self.requirement.get("acquired"))

    def observe(self):
        extra = {"fast": True, "force": self.inspect} if self.fast else {}
        seen = self.observer.read(self.code, previous=self.previous, goal=self.requirement,
                                  known=self.catalog.short() if self.catalog else (),
                                  local_navigation=bool(self.cart and (self.fast or self._free_browsing())), **extra)
        self.inspect = False
        self.nav.guard(seen.frame)
        self.search_verified = self._verify_results(seen)
        if self.catalog:
            self.catalog.visible.clear()
            if self.search_verified:
                seen.view["related_searches"]=related_searches(seen.frame)
                self.verified_queries.add(self.nav.last_query)
                self.catalog.collect(seen, self.nav.last_query)
                self.seen_specs.update(n.text for n in seen.frame.nodes if n.text in
                                       {"选规格", "全部规格", "更多规格", "选择规格", "展开规格"})
                if self.fast:
                    from .pricing import fast_compare
                    self.comparison = fast_compare(self.catalog)
                else:
                    from .pricing import explore
                    self.comparison = explore(self.catalog,self.verified_queries,self.seen_specs,
                                              self.opened_specs,self.budget.config.searches)
        allowed = {q["candidate_id"] for group in ("quotes", "estimate_options")
                   for q in self.comparison.get(group, []) if not q.get("blocked")}
        if getattr(self.catalog, "locked_id", None):
            allowed.intersection_update({self.catalog.locked_id})
        self.buttons = self.nav.buttons(seen, {k: v for k, v in self.catalog.visible.items() if k in allowed}
                                        if self.catalog else {})
        detail_sources = {}
        if self.catalog and self.search_verified:
            if self._free_browsing():
                self.buttons = self.recovery.prepare(self.nav.last_query, seen, self.buttons)
            for i, button in self.buttons.items():
                if button.kind == "detail":
                    ids = [k for k, card in self.catalog.visible.items()
                           if seen.frame.nodes[card["title_index"]] == button.node]
                    if len(ids) == 1:
                        detail_sources[str(i)] = ids[0]
        # 从购物车返回时，可能落在上一个品项的结果页中段，不能把它当成本行的检索。
        stale_results = self.catalog and not self.search_verified and seen.view["page"] in {"results","spec"}
        if stale_results:
            self.buttons = {i:b for i,b in self.buttons.items() if b.kind=="focus"}
            seen.view["navigation"] = ("点击搜索框，输入本行搜索词。" if self.buttons else
                "搜索栏已隐藏，本屏不是已核实的检索。向下滑动唤出搜索框或返回搜索页。")
        if self.catalog and seen.view["page"]=="detail" and not self.buttons:
            seen.view["navigation"] = "详情页仅供参考，请返回搜索结果继续。"
        if self.cart and seen.view["page"]=="cart" and (resume:=self.cart.resume_button(seen)):
            self.buttons[len(self.buttons)+1]=resume
        seen.view["buttons"] = [b.describe(i) for i, b in self.buttons.items()]
        seen.view["tools"] = self.nav.allowed(seen) + (["点击按钮"] if self.buttons else [])
        if stale_results:
            if self.buttons:
                seen.view["tools"] = [k for k in seen.view["tools"] if k!="滑动"]
            else:
                # 上个品项的推荐流无法核价，只能向下找回搜索框或返回。
                seen.view["swipe_directions"] = ["下"]
        if is_cart(seen.frame) and not getattr(self.catalog,"locked_id",None) and (
                self.buttons or "返回" in seen.view["tools"]):
            # 新选品需从搜索结果核价。推荐流不提供有效候选，无需向下无限浏览。
            seen.view["tools"] = [name for name in seen.view["tools"] if name!="滑动"]
            seen.view["navigation"]="从购物车点击首页或返回，进入商品搜索。购物车下方的推荐流不能用来选品。"
        seen.view["typed"] = self.nav.typed
        seen.view["verified_query"] = self.nav.last_query if self.search_verified else ""
        with self.db:
            event(self.db, self.source, "本页按钮", {"observation_id": seen.id, "buttons": seen.view["buttons"],
                  "tools": seen.view["tools"], "detail_sources": detail_sources}, self.code)
        return seen

    def recover_navigation(self, command):
        if "review" not in command or not self._free_browsing():
            return command
        validate_command(command, self.seen)
        cmd = self.recovery.recover(self.seen, self.nav.last_query, self.search_verified, self.buttons, command)
        if cmd is not command:
            validate_command(cmd, self.seen)
            with self.db:
                event(self.db, self.source, "异常恢复", dict(problem=command["review"], navigation=cmd), self.code)
        return cmd

    def _plus(self, seen, button, op, command):
        from .checkpoint import save_item
        if button.kind=="cart_plus":
            require(self.cart and self.cart.resume_button(seen)==button and "selection" not in command,
                    "只能续购已核实的商品，禁止改变计划")
            result=self.cart.add(self,seen,dict(self.cart.order.cards[self.code]),self.catalog.selected,
                                 op,cart_button=button)
            self.complete=self.cart.done
            return result
        require(self.cart and self.catalog and self.search_verified, "请重新搜索并核实商品")
        t = task(self.db, self.source)
        require(t and not t["takeover"] and not t["declared"], "人工已接管，本单禁止继续改车")
        key = button.candidate
        card = self.catalog.locate(key, seen)
        require(tuple(card["plus"]) == button.point, "加号位置已变化")
        choice = self.catalog.selected
        if "selection" in command:
            require(command["selection"]["candidate_id"] == key, "选品编号与本行不符")
            if not choice or choice["candidate_id"] != key:
                choice = self.catalog.choose(command["selection"])
                save_item(self.db, self.source, self.code, Phase.COMPARE, selected=choice)
                self.cart.report(3, f"已选 {choice['title']} · {choice['package']} × {choice['count']} · ¥{choice['total']}")
            else:
                require(choice["count"] == command["selection"]["count"], "不得更改已核实的计划份数")
        require(choice and key == choice["candidate_id"], "首次点加号请同时提供选品理由与计算好的份数")
        self.budget.check()
        try:
            result = self.cart.add(self, seen, card, choice, op)
        except Review as exc:
            # 点击前的数量不可读时，这个候选没有写入；释放选品锁，允许选择其他已核实规格。
            # 一旦存在本次写入意图或已有锁定商品，则沿用原有恢复流程，绝不重复点击。
            if (str(exc) == "商品页未能核对该规格的已加购份数" and not self.catalog.locked_id
                    and not self.db.execute("SELECT 1 FROM agent_writes WHERE id=?", (op,)).fetchone()):
                self.catalog.unreadable.add(key)
                self.catalog.blocked.add(key)
                self.catalog.selected = None
                self.catalog.quoted = False
                save_item(self.db, self.source, self.code, Phase.COMPARE, selected=None,
                          message="该规格点击前数量无法核实，请改选其他规格或商家")
                event(self.db, self.source, "候选数量不可读", {"id": key, "observation_id": seen.id}, self.code)
                raise Review("该规格点击前数量无法核实，尚未点击；请选择其他已核实规格或商家") from exc
            raise
        self.complete = self.cart.done
        return result

    def call(self, request):
        from ..cancellation import check
        check()
        seen = self.seen
        validate_command(request, seen)
        if "review" in request:
            with self.db:
                event(self.db, self.source, "请求复查", request, self.code)
            return {"review": request["review"]}
        op = uuid4().hex
        name, args = request["tool"], request["args"]
        button = self.buttons.get(args.get("button"))
        with self.db:
            self.db.execute("INSERT INTO agent_actions VALUES(?,?,?,?,?,?,?,NULL)",
                            (op, self.source, self.code, stamp(), name, "intent", encode(request)))
        self.previous = {"tool": name, "args": args, "button": button.label if button else ""}
        status, result = "failed", {"error": "操作中断"}
        try:
            self.budget.check()
            if button and button.kind in {"plus","cart_plus"}:
                result = self._plus(seen, button, op, request)
            else:
                if name == "输入文字":
                    self.budget.search(query(args["text"]), seen.digest)
                try:
                    result = self.nav.navigate(seen, name, args, button)
                except StaleNavigation:
                    self.recovery.record(self.nav.last_query, seen, button, stale=True)
                    raise
                self.recovery.record(self.nav.last_query, seen, button)
                if button and button.kind=="expand" and self.search_verified and "收起" not in button.label:
                    self.opened_specs.add((self.nav.last_query,button.label))
            status = "confirmed"
            return result
        except WriteUncertain as exc:
            status, result = "unknown", {"error": str(exc)}
            raise
        except (ValueError, RuntimeError) as exc:
            result = {"error": str(exc)[:300]}
            raise
        finally:
            self.observer.current = None
            self.buttons = {}
            self.last_result = result
            with self.db:
                self.db.execute("""UPDATE agent_actions SET result=?,status=?
                    WHERE id=? AND status='intent'""", (encode(result), status, op))

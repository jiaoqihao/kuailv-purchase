"""智能体采购入口。手机受单设备锁约束，业务状态由 SQLite 持久化。"""

from dataclasses import replace
import os
import time

from ..autocart import device_lock
from ..checkout import require
from ..device import Review
from ..mobile import MobileShop
from .cart import OrderCart, ItemCart, incomplete_cart, rows_data
from .catalog import Catalog
from .checkpoint import task, event, item_state, save_item, transition
from .harness import Harness
from .fast_buy import FastBuyer
from .intent import refresh_queries, requirement, understand
from .model import Model
from .memory import experience, lookup_many
from .navigation import Navigator
from .observation import Observer
from .orchestrator import DecisionLoop, recent_options
from .photos import comparison
from .recovery import Budget, WriteUncertain
from .schemas import Phase
from .trace import Trace
from .stock import actual_for, combined, remaining, retire_unavailable


class FinalCartIssue(Review):
    """初始门店及基线已核实，仅末次整车核对失败。"""


def read_final_cart(cart):
    """末屏单价偶发缺失时重读一次，不能用旧价替代实时证据。"""
    actual = cart.read()
    previous = {row.sku: row for row in cart.current.rows}
    if any(row.price is None and row.sku in previous and previous[row.sku].price is not None
           for row in actual.rows):
        cart.shop.device.settle()
        retry = cart.read()
        require(retry.quantities == actual.quantities, "重读购物车时商品数量发生变化，请核对")
        return retry
    return actual


class AgentPipeline:
    def __init__(self, host, source, report):
        self.host = host
        self.db = host.db
        self.source = source
        self.report = report
        self.task = task(self.db, source)
        require(self.task["engine"] == "agent" and host.mode == "direct",
                "非智能体任务或非人工付款工作台")
        self.model = Model(host.model_config, host.model_config.key(host.advisor_key),
                           db=self.db, source=source)
        self.trace = Trace(host.root, self.db, source)
        self.memories = lookup_many(self.db, self.task)

    def _line(self, cart, nav, row, shared, *, retrying=False):
        code = row["item_code"]
        original = requirement(cart.store, row)
        config = self.model.config
        if retrying:
            config = replace(config, seconds=min(config.seconds, 95), turns=min(config.turns, 16))
        budget = Budget(config)
        self.model.begin(code)
        prior = item_state(self.db, self.source, code)
        state = cart.ledger.get(cart.keys[code])
        if not (prior.get("designated") or prior.get("replacement") or
                state and not state.done and not cart.needs_more(code)):
            return self._fast_line(cart, nav, row, original, budget)
        memory = self.memories.get(code, [])
        save_item(self.db, self.source, code, Phase.INTENT)
        intent = prior.get("intent") or understand(self.model, original, memory)
        intent = {k: v for k, v in intent.items() if k not in {"prior_problem", "resume"}}
        if not intent.get("fixed_products") and "水芹" not in original["name"]:
            intent = refresh_queries(intent, original)
        save_item(self.db, self.source, code, Phase.SEARCH, intent=intent)
        while True:
            prior = item_state(self.db, self.source, code)
            shared["cart"] = rows_data(cart.current)
            rest = remaining(cart, code)
            goal = original
            if prior.get("portions"):
                goal = dict(original, qty=rest["qty"], original_qty=row["qty"], acquired=prior["portions"])
                self.report(3, f"{row['name']} · 库存分批，已核实部分保留，只补 {rest['qty']}{row['unit']}")
            result = self._portion(cart, nav, rest, shared, prior, goal, intent, budget, memory)
            if not result.get("replan"):
                return combined(cart, code)

    def _fast_line(self, cart, nav, row, original, budget):
        from ..plan import search_words
        from .intent import QUERY
        code = row["item_code"]
        base = search_words(original["name"], original["unit"])
        intent = refresh_queries({"queries": [base] if QUERY.fullmatch(base) else []}, original)
        if os.environ.get("KUAILV_FILL_MISSING") == "1":
            from ..advisor import quick_search_term
            term = quick_search_term(original["name"], base)
            if QUERY.fullmatch(term):
                intent["queries"] = [term]
        require(intent["queries"], "未找到可用的商品搜索词")
        save_item(self.db, self.source, code, Phase.SEARCH, intent=intent, message="")
        while True:
            rest = remaining(cart, code)
            nav.last_query = nav.typed = ""
            observer = Observer(nav.device, nav.store, self.model, self.trace)
            catalog = Catalog(self.db, self.source, rest)
            catalog.unavailable = set(item_state(self.db, self.source, code).get("unavailable", ()))
            item = ItemCart(cart, catalog, self.report)
            harness = Harness(observer, nav, budget, dict(original, qty=rest["qty"]), [], catalog=catalog, cart=item)
            harness.fast = harness.batch_enabled = True
            result = FastBuyer(self.model, harness).run(intent["queries"])
            if not result.get("replan"):
                return combined(cart, code)

    def _portion(self, cart, nav, row, shared, prior, original, intent, budget, memory):
        code = row["item_code"]
        resume = prior.get("selected") and code in cart.cards and not cart.needs_more(code)
        if resume:
            intent = dict(intent, prior_problem="", resume={"query":cart.cards[code].get("query"),
                "verified":list(prior.get("confirmed",{}).values()), "target":prior["selected"]["count"],
                "action":"购物车上滑查找已购商品，点击带有续购字样的本款加号直到达标。找不到再返回重新搜索同款。"})
        if prior.get("replacement"):
            intent = dict(intent, independent_decision=prior["replacement"],
                          instruction="已核实原规格撤回。重新使用独立选品时你自己选择的搜索词，展开对应规格，核实已选报价并点击加号。")
        save_item(self.db, self.source, code, Phase.SEARCH, message="")
        nav.last_query = nav.typed = ""
        observer = Observer(nav.device, nav.store, self.model, self.trace)
        catalog = Catalog(self.db, self.source, row)
        item = ItemCart(cart, catalog, self.report)
        if resume:
            catalog.selected = prior["selected"]
        if prior.get("designated") and not prior.get("portions"):
            catalog.locked_id = prior["designated"]
        if prior.get("message") and not (resume or catalog.locked_id or prior.get("replacement")):
            # 重新从本行实际观察与图片制定检索计划。旧模型的复查意见留在日志中。
            leads = recent_options(catalog)
            if leads:
                valid = {(c["title"], c["package"], c["search"]) for c in leads}
                photos, images = comparison(self.trace, [
                    card for k,card in catalog.cards.items() if k not in catalog.blocked and
                    (card["title"],card["package"],card["query"]) in valid])
                retry = {"previous_offers":leads, "product_images":photos}
                intent = understand(self.model,original,memory,retry=retry,images=images)
                intent["replanned"] = True
                with self.db:
                    event(self.db,self.source,"重拟检索计划",dict(observed=retry,plan=intent),code)
            else:
                intent = dict(intent, prior_problem=prior["message"][:180])
        harness = Harness(observer, nav, budget, original, memory, catalog=catalog, cart=item)
        harness.batch_enabled = True
        harness.fast = bool(resume and prior["selected"].get("fast"))
        loop = DecisionLoop(self.model, harness, intent, shared)
        result = loop.run()
        require(item.done or item.replan, result.get("review", "待人工核对"))
        return result

    def shop(self, plan, store, lines, *, only=None, expected_baseline=None, read_back=True):
        """选购阶段仅在门店核对后操作，保留接管前的所有既有商品。"""
        require(not self.task["takeover"] and not self.task["declared"], "本单已经交给人工处理")
        self.trace.prune()
        with device_lock(self.host.root / "device-lock.sqlite3"):
            for row in lines:
                self.host.workflow._validate(plan, store, row)
            shop = MobileShop(self.host.device(), store["app"])
            nav = Navigator(shop)
            cart = OrderCart(self.db, self.source, shop, store, lines, plan["batch"], trace=self.trace)
            cart.open()
            if expected_baseline is not None:
                from .retained_cart import check_same
                check_same(expected_baseline,cart.baseline)
                check_same(expected_baseline,[r for r in cart.current.rows if r.sku in
                           {old.sku for old in expected_baseline}])
            shared = {"requirements": [requirement(store, line) for line in lines], "selected": {}}
            steps = [(index, row, False) for index, row in enumerate(lines, 1)]
            for index, row, retrying in steps:
                code = row["item_code"]
                known = item_state(self.db, self.source, code)
                state = cart.ledger.get(cart.keys[code])
                if state and state.done and not cart.needs_more(code):
                    require(known.get("selected"), "已核实加购但选品记录缺失，请核对")
                    shared["selected"][code] = combined(cart,code)
                    self.report(4, row["name"] + " · 已有核实记录，跳过重复操作")
                    continue
                if only and code not in only:
                    continue
                self.report(3, f"{'复搜未购' if retrying else '智能体选购'} {index}/{len(lines)} · {row['name']}")
                started = time.monotonic()
                try:
                    shared["cart"] = rows_data(cart.current)
                    shared["selected"][code] = self._line(cart, nav, row, shared, retrying=retrying)
                except (ValueError, RuntimeError) as exc:
                    save_item(self.db, self.source, code, Phase.PAUSE, message=str(exc))
                    self.report(3, f"{row['name']} · {exc}")
                    if isinstance(exc, WriteUncertain) or any(term in str(exc) for term in
                            ("门店变化", "门店不明", "门店与", "设备已变更", "前台应用", "门店地址", "USB")):
                        break
                    if not retrying and code not in cart.cards and not str(exc).startswith("销量候选") and any(term in str(exc) for term in
                            ("报价", "没有进展", "未找到", "缺货", "待人工核对", "时间预算", "决策轮数")):
                        steps.append((index, row, True))
                finally:
                    with self.db:
                        event(self.db, self.source, "单品用时", {"seconds": round(time.monotonic()-started, 2)}, code)
                        experience(self.db,self.source,code)
            if not read_back:
                if not self.db.execute("SELECT 1 FROM agent_writes WHERE source=? AND status IN ('unknown','intent')",
                                       (self.source,)).fetchone():
                    try:
                        shop.open_cart()
                    except Review as exc:
                        self.report(4, f"未能返回快驴购物车 · {exc}")
                return cart, cart.current, cart.differences(cart.current)
            self.report(4, "正在回读完整购物车，核对本单增量和原有商品")
            with self.db:
                transition(self.db, self.source, Phase.AUDIT)
            try:
                actual = read_final_cart(cart)
            except Review as exc:
                if not (incomplete_cart(exc) or str(exc).startswith((
                        "重读购物车时商品数量发生变化", "购物车顶部未确认", "购物车末尾未确认",
                        "多个品项可能对应同一购物车商品", "购物车存在重复行"))):
                    raise
                raise FinalCartIssue(str(exc)) from exc
            if self.db.execute("SELECT 1 FROM agent_writes WHERE source=? AND status IN ('unknown','intent')",
                               (self.source,)).fetchone():
                actual = cart.recover(actual)
            repairs = {}
            while actual.unavailable:
                lost = retire_unavailable(cart, actual)
                if not lost:
                    break
                for code in lost:
                    row = cart.lines[code]
                    repairs[code] = repairs.get(code, 0) + 1
                    if repairs[code] > 2:
                        save_item(self.db, self.source, code, Phase.PAUSE,
                                  message="替代商品再次缺货，交接时请核对缺口")
                        continue
                    self.report(3, f"{row['name']} · 交接前发现缺货，正在补购")
                    try:
                        shared["selected"][code] = self._line(cart, nav, row, shared, retrying=True)
                    except WriteUncertain:
                        raise
                    except Review as exc:
                        save_item(self.db, self.source, code, Phase.PAUSE, message=str(exc))
                        self.report(3, f"{row['name']} · {exc}")
                with self.db:
                    transition(self.db, self.source, Phase.AUDIT)
                actual = read_final_cart(cart)
            differences = cart.differences(actual)
            with self.db:
                event(self.db, self.source, "完整购物车", {"rows": rows_data(actual), "differences": differences})
            return cart, actual, differences

    def purchase(self, plan, store, lines):
        from .audit import publish_cart_review, review_and_publish
        complete_cart = os.environ.get("KUAILV_FILL_MISSING") == "1"
        try:
            result = self.shop(plan, store, lines)
        except FinalCartIssue as exc:
            if complete_cart:
                raise
            return publish_cart_review(self.db, self.source, store, lines, str(exc))
        if complete_cart:
            cart, view, _ = result
            missing = [row["name"] for row in lines if not actual_for(cart, row["item_code"], view)[1]]
            require(not missing, "还有待补购品项，保留实车进度：" + "、".join(missing))
        return review_and_publish(self, store, lines, *result)

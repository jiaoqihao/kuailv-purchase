"""手动与定时共用的采购管线。支付与发货发生不确定结果时锁定原单。"""

from collections import defaultdict
import os
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from tempfile import TemporaryDirectory
from pathlib import Path

from .autocart import CartWorkflow, device_lock
from .checkout import Item, cart_shipment, checkout, require
from . import advisor, snapshots, cancellation
from .agent import checkpoint
from .agent.model import Config, Model
from .agent.schemas import Phase, engine_name
from .device import Review, UsbDevice
from .download import DownloadSession, fetch_today, fetch_day
from .history import History
from .mobile import MobileShop
from .plan import CATEGORIES, bind, fingerprint, number, open_db, prepare
from .stores import match_store


def today():
    return datetime.now(timezone(timedelta(hours=8))).date().isoformat()


class Pipeline:
    def __init__(self, data, folder, adb, *, mode="cart", limit=None, order_only=None):
        self.mode = mode
        self.review = None
        self.wait_for_payment = None
        self.advisor_key = ""
        self.model_config = Config()
        self.purchase_engine = "program"
        self.auto_purchase = True
        self.on_engine = lambda engine: None
        self.order_only = order_only
        self.temp = TemporaryDirectory() if mode == "rehearsal" else None
        self.root = Path(self.temp.name) if self.temp else data
        self.folder = self.root if self.temp else folder
        self.root.mkdir(exist_ok=True, parents=True)
        self.history = History(data, bool(self.temp))
        self.payment = "manual"
        self.session = DownloadSession(mode=mode)
        self.adb = adb
        self.phone = None
        self.limit = Decimal("100") if self.temp else limit
        self.db = open_db(self.root / "local.sqlite3")
        snapshots.initialize(self.db)
        checkpoint.initialize(self.db)
        self.workflow = CartWorkflow(self.db, self.device, self.root / "device-lock.sqlite3")
        self.workflow.batch_enabled = mode == "direct"

    def device(self):
        cancellation.check()
        if self.phone is None:
            if self.temp:
                from .rehearsal_phone import RehearsalPhone

                self.phone = RehearsalPhone()
            else:
                self.phone = UsbDevice(self.adb)
        return self.phone

    def close(self):
        self.session.close()
        self.db.close()
        if self.temp:
            self.temp.cleanup()

    def run(self, report, *, confirmed_order=None):
        if self.purchase_engine == "agent" and not confirmed_order:
            require(self.mode == "direct", "智能体采购仅支持人工付款")
        # 每轮演练使用独立的模拟订单、浏览器和购物车。
        if self.temp:
            self.session.close()
            with self.db:
                require(self.mode=="rehearsal" and self.root==Path(self.temp.name),"演练目录变化")
                self.db.execute("DELETE FROM purchase_runs")
                self.db.execute("DELETE FROM cart_progress")
                self.db.execute("DELETE FROM manual_carts")
                for table in ("agent_events","agent_receipt_items","agent_receipts","agent_reconciliation",
                              "agent_mappings","agent_items","agent_tasks","agent_observations"):
                    self.db.execute(f"DELETE FROM {table}")
        self.phone = None
        self.workflow.invalidate()
        with device_lock(self.root / "scan-lock.sqlite3"):
            if confirmed_order:
                return self.paid_job(confirmed_order, report)
            if self.mode in ("production", "direct") and self.db.execute(
                    """SELECT 1 FROM purchase_runs WHERE stage NOT IN ('shipped','test_shipped','cart_shipped')
                       AND NOT (stage IN ('cart_ready','cart_filling') AND ?='direct') LIMIT 1""",
                    (self.mode,)).fetchone():
                raise Review("有尚未核清付款或发货结果的订单，已暂停，请核对快驴与供货商记录")
            report(1, "正在查询今日未处理订单，自动登录或复用已有会话")
            try:
                path = fetch_today(self.folder, session=self.session)
            except ValueError as e:
                if str(e) == "今天暂无未处理订单":
                    return "empty", "查询完成，今天暂无未处理订单"
                raise
            report(2, "已导出并核对订单编号和订货日期")
            plan = prepare(self.db, path, use_local=not self.temp)
            if self.temp:
                for group in plan["stores"]:
                    for row in group["lines"]:
                        row["category"] = "员工餐"
            return self.process(plan, report)

    def export_day(self, day):
        try:
            path=fetch_day(self.folder, day, session=self.session)
        except ValueError as exc:
            # 已有人工保存/发起过发货的单据可能从“未处理”转为“待发货”，仍需允许回读原单核验。
            if "今天暂无未处理订单" not in str(exc): raise
            # 首次查询把页面留在“未处理”筛选；关掉该会话重新登录，避免复用旧筛选状态。
            self.session.close()
            path=fetch_day(self.folder, day, session=self.session, state="待发货")
        return prepare(self.db, path, use_local=True)

    def paid_job(self, order, report):
        from .agent.settlement import run_paid
        if getattr(self.phone, "_abandoned", False) is True:
            self.phone = None
        try:
            result, message = run_paid(self,order,report)
        except Exception as exc:
            self.history.settle(order,5,str(exc),"awaiting_confirmation")
            raise
        self.history.settle(order,6 if result=="done" else 5,message,
                            "cart_shipped" if result=="done" else "awaiting_confirmation")
        return result,message

    def process(self, plan, report, *, confirmed_order=None):
        if confirmed_order:
            return self.paid_job(confirmed_order, report)
        manual = self.mode == "direct" and not self.auto_purchase
        groups = defaultdict(list)
        for store in plan["stores"]:
            for line in store["lines"]:
                require(line["order_id"] and line["item_code"], "自动采购要求有效的订单号与品项编码")
                groups[line["order_id"]].append((store, line))
        if self.order_only:
            require(self.order_only in groups, "今日未处理订单中没有指定测试单，已停止")
            groups = {self.order_only: groups[self.order_only]}
        control = cancellation.current()
        retry = control.retry if control else None
        skipped_orders = cancellation.blocked(self.db)
        if control and control.resume_build:
            target, ticket = control.resume_build
            require(self.mode == "direct" and not manual and not retry, "请开启自动采购后恢复本单")
            current = snapshots.require_build(self.db, target, ticket)
            require(current["today"] and target in groups, "今日未处理订单中没有原单，未恢复加购")
            groups = {target: groups[target]}
        if retry:
            target, archive = retry
            require(self.mode == "direct" and skipped_orders.get(target) == archive,
                    "撤销记录已变化，请刷新后重试")
            require(target in groups, "今日未处理订单中没有该单，未重新采购")
            groups = {target: groups[target]}
        elif skipped_orders:
            groups = {key: entries for key, entries in groups.items() if key not in skipped_orders}
            if not groups:
                return "empty", "已跳过撤销的订单，没有其他待采购单"
        cancellation.check()
        tested_model = False
        mode = {
            "cart": "仅加购",
            "direct": "人工付款 · 成交明细回填",
            "production": "真实采购",
            "rehearsal": "隔离演练",
        }[self.mode]
        if self.mode not in ("cart", "direct"):
            mode += " · " + ("自动付款" if self.payment == "auto" else "人工校对")
        engines = {key: checkpoint.bound_engine(self.db, checkpoint.order_source(key),
                   self.purchase_engine) if self.mode == "direct" else "program" for key in groups}
        pending_modes = dict(self.db.execute(
            """SELECT order_id,CASE WHEN json_valid(payload) THEN json_extract(payload,'$.doc.basis') END
               FROM manual_carts WHERE confirmed IS NULL"""
        )) if self.mode == "direct" else {}
        batch = self.history.begin(groups, {
            key: ("人工采购" if pending_modes.get(key, "demand" if manual else "cart") == "demand"
                  else engine_name(engines[key])) + " · " + mode for key in groups
        })

        def update(order, stage, message, state="running"):
            cancellation.check()
            self.history.update(batch, order, stage, message, state)
            report(stage, message)

        completed = skipped = 0
        awaiting = {}
        issues = []
        ready = {row[0] for row in self.db.execute("SELECT source FROM purchase_runs WHERE stage='cart_ready'")}
        queue = sorted(groups, key=lambda key: fingerprint(["restaurant", key]) not in ready)

        # 多个商龙机构共用快驴门店时，共用同一份待付款保护。
        def available(key):
            store = groups[key][0][0]
            return (store.get("excluded") or not store["app"]
                    or (snapshots.pending_order(self.db, store["app"]) in (None, key)
                        and snapshots.building_order(self.db, store["app"]) in (None, key)))

        for index in range(1, len(groups) + 1):
            order = next((key for key in queue if available(key)), queue[0])
            engine = engines[order]
            self.on_engine(engine)
            queue.remove(order)
            entries = groups[order]
            source = fingerprint(["restaurant", order])
            state = self.db.execute(
                "SELECT stage FROM purchase_runs WHERE source=?", (source,)
            ).fetchone()
            resume = state and state[0] == "cart_ready" and self.mode == "direct"
            if state and not resume:
                if state[0] in ("shipped", "test_shipped", "cart_shipped"):
                    update(order, 6, "此前已处理，跳过重复单据", "skipped")
                    skipped += 1
                    continue
                update(order, None, "已有付款或发货记录，已阻止重复下单", "review")
                issues.append("已有订单处于提交、付款或发货待核实状态，已阻止重复下单，请核对交易记录")
                continue
            store = entries[0][0]
            lines = [line for _, line in entries]
            focused = False
            try:
                cancellation.check()
                if any(s.get("excluded") for s, _ in entries):
                    message = "例外仓库 " + next(s["warehouse"] for s,_ in entries if s.get("excluded")) + "，已跳过，请人工处理"
                    update(order, 2, message, "skipped")
                    skipped += 1
                    issues.append(message)
                    continue
                require(
                    all(s["key"] == store["key"] for s, _ in entries), "同一单据包含多个收货仓库，请核对"
                )
                require(
                    len({row["item_code"] for row in lines}) == len(lines), "同一单据存在重复品项编码"
                )
                require(
                    all(row["order_date"][:10] == today() for row in lines),
                    "订货日期与今天不一致，已暂停",
                )
                if resume:
                    require(store["app"], "快照门店绑定缺失，不能恢复回填")
                    self.history.resume(batch, order)
                update(order, 3, f"第 {index}/{len(groups)} 单 · 匹配收货门店，核对 {len(lines)} 个品项")
                if not store["app"]:
                    require(not manual, "请先配置该收货机构对应的快驴门店，未操作手机")
                    with device_lock(self.root / "device-lock.sqlite3"):
                        names = MobileShop(self.device(), store["org"]).store_names()
                        target = match_store(store["org"], store["warehouse"], names)
                        require(target, "无法唯一匹配收货机构与快驴门店，请核对门店配置")
                        bind(self.db, store["key"], target)
                        store["app"] = target

                def progress(stage, message):
                    update(order, stage, message)

                if not resume:
                    building = snapshots.building_order(self.db, store["app"])
                    require(not (manual and building), f"该门店有未核实的加购进度，请先核对原单 {building}")
                    require(building in (None, order), f"该门店有部分加购的订单 {building}，请先完成原单")
                    prior = snapshots.pending_order(self.db, store["app"])
                    if prior:
                        note = f"{store['app']} · 等待 {prior} 人工付款确认、成交对账及发货核实，保留购物车"
                        update(order, 3, note, "awaiting_payment")
                        require(self.wait_for_payment is not None and prior != order, note)
                        while snapshots.pending_order(self.db, store["app"]):
                            self.wait_for_payment(lambda: not snapshots.pending_order(self.db, store["app"])
                                                  or today() != lines[0]["order_date"][:10])
                            require(today() == lines[0]["order_date"][:10], "等待期间已跨日，请重新查询")
                        if prior in cancellation.blocked(self.db):
                            raise cancellation.Interrupted()
                        if prior in awaiting:
                            del awaiting[prior]
                            completed += 1
                    if self.mode == "direct":
                        if control:
                            control.focus(order)
                            focused = True
                        if retry:
                            with self.db:
                                require(self.db.execute("""UPDATE withdrawn_purchases SET active=0
                                    WHERE order_id=? AND archive=? AND active=1""", retry).rowcount == 1,
                                    "已发起重新采购，请勿重复操作")
                                cancellation.archive_lines(self.db,store,lines,retry[1])
                        if not manual and engine == "agent":
                            key = self.model_config.key(self.advisor_key)
                            require(key, "智能体采购需要配置 API Key，未启动本单")
                            if not tested_model:
                                progress(3, "正在验证多模态模型连接和图像识别能力")
                                Model(self.model_config,key,db=self.db,source="@preflight").test()
                                tested_model = True
                        cancellation.check()
                        checkpoint.bind_task(self.db, source, store, order, lines, engine,
                                             snapshots.signature(store, lines))
                    if manual:
                        snapshots.publish_demand(self.db, source, store, order, lines)
                    elif engine == "agent":
                        from .agent.pipeline import AgentPipeline
                        AgentPipeline(self, source, progress).purchase(plan, store, lines)
                    else:
                        self.purchase(plan, store, order, source, lines, progress)
                    if focused:
                        control.focus("")
                        focused = False
                if self.mode == "direct":
                    doc = snapshots.load_document(self.db, source, store, order, today(), lines)
                    if snapshots.confirmed(self.db, source):
                        completed += 1
                        continue
                    awaiting[order] = source
                    progress_task = checkpoint.task(self.db,source) or {}
                    note = progress_task.get("phase", Phase.PAYMENT)
                    if doc["basis"] == "demand":
                        msg = f"已读取 {len(lines)} 项采购需求 · {note}，按成交订单对账"
                    elif doc["total"] is None:
                        msg = f"{order} · 等待人工付款，回填以快驴已付款记录为准"
                    else:
                        msg = f"采购建议合计 {doc['total']} 元 · {note}，按成交订单对账"
                    update(order, 5, msg, "awaiting_confirmation")
                    continue
                elif self.mode == "cart":
                    update(order, 4, "已核对加购，未付款、未发货", "cart")
                else:
                    update(
                        order, 6, "模拟付款与回填完成" if self.temp else "已核验实付并确认发货", "done"
                    )
                completed += 1
            except cancellation.Interrupted:
                return self._interrupted(batch,order,store,lines,focused,queue)
            except (Review, ValueError, RuntimeError) as exc:
                if control and (focused or control.requested):
                    try:
                        control.focus("")
                    except cancellation.Interrupted:
                        return self._interrupted(batch,order,store,lines,focused,queue)
                issues.append(f"第 {index} 单 · {exc}")
                update(order, None, issues[-1], "review")
                if self.db.execute(
                    "SELECT 1 FROM purchase_runs WHERE source=? OR (?='direct' AND stage='cart_filling')",
                    (source, self.mode),
                ).fetchone():
                    break
        if issues:
            for waiting in queue:
                self.history.update(batch, waiting, None, "前序订单需要核实，本单未执行", "skipped")
            return "review", f"已处理 {completed} 单，需核对 {len(issues)} 单。{issues[0]}"
        if self.mode == "direct":
            if awaiting:
                return "awaiting_confirmation", f"已发货 {completed} 单，{len(awaiting)} 单等待确认付款，跳过 {skipped} 单"
            return "done", f"已按成交订单回填并核实发货 {completed} 单，跳过 {skipped} 单"
        if self.mode == "cart":
            return "cart", f"已核对 {completed} 单购物车，跳过 {skipped} 单。未下单、支付或发货"
        return (
            "done",
            f"{'演练完成' if self.temp else '采购完成'} · 已核验付款并发货 {completed} 单，跳过 {skipped} 单",
        )

    def _interrupted(self,batch,order,store,lines,focused,queue):
        for waiting in queue:
            self.history.update(batch,waiting,None,"本次扫描已停止，未执行","skipped")
        if focused:
            self.workflow.invalidate()
            control = cancellation.current()
            if control.takeover:
                source = checkpoint.order_source(order)
                try:
                    engine = checkpoint.bound_engine(self.db, source, self.purchase_engine)
                    checkpoint.bind_task(self.db, source, store, order, lines, engine,
                                         snapshots.signature(store, lines))
                    snapshots.publish_demand(self.db, source, store, order, lines, takeover=True)
                except (Review, ValueError) as exc:
                    note = f"已停止自动采购，转人工待核对：{exc}"
                    self.history.update(batch, order, None, note, "review")
                    return "paused", f"{order} · {note}"
                note = "已转人工采购。请先核对快驴购物车，付款后点「已付款 · 一键回填商龙」"
                self.history.update(batch, order, 5, note, "awaiting_confirmation")
                return "taken_over", f"{order} · {note}"
            if control.preserve:
                if snapshots.building_order(self.db, store["app"]) == order:
                    note = "已暂停，保留加购进度。可恢复本单加购或转待付款"
                elif snapshots.pending_order(self.db, store["app"]) == order:
                    note = "已保留本单清单，请先核对快驴和付款状态"
                else:
                    note = "已暂停，尚未登记加购。请先核对手机，再重新扫描"
                self.history.update(batch, order, None, note, "review")
                return "paused", f"{order} · {note}"
            message = cancellation.withdraw(self.root,order,running=(store,lines))
            return "withdrawn", f"{order} · {message}"
        self.history.update(batch,order,None,"本次扫描已停止，原单保留","skipped")
        return "withdrawn", "已停止本次扫描，保留快驴购物车"

    def program_order(self, plan, store, order, source, lines, report, *, retention=None):
        """两种运行环境共用的程序选购，止于逐项加购。只在真实业务流程中继续确认和付款。"""
        drafts, items, supplied = [], [], []
        problems = []
        self.workflow.match_names = (
            lambda requested, candidates: advisor.match_names(self.advisor_key, requested, candidates)
        ) if self.advisor_key and not self.temp else None
        from .plan import _parse_name
        usb_resume = self.mode == "direct" and self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='usb_orders'").fetchone() and self.db.execute(
            "SELECT 1 FROM usb_orders WHERE source=?", (source,)).fetchone()
        ungraded = {line["item_code"] for line in lines if usb_resume and not line.get("category")
                    and not _parse_name(line["name"])[1]}
        fill_missing = self.mode == "direct" and os.environ.get("KUAILV_FILL_MISSING") == "1"
        if fill_missing:
            tried = {code for code, in self.db.execute(
                "SELECT code FROM agent_events WHERE source=? AND event='请求复查'", (source,))}
            lines = sorted(lines, key=lambda line: line["item_code"] not in tried)
            self.workflow.match_substitutes = (
                lambda name, candidates: advisor.match_substitutes(self.advisor_key, name, candidates)
            ) if self.advisor_key else None
            self.workflow.batch_enabled = True
        for line in lines:
            require(line.get("category") in CATEGORIES or line["item_code"] in ungraded,
                    line["name"] + " 用餐类别缺失或冲突，请核对")
        report(3, "核对门店和本单购物车")
        has_pending = self.db.execute(
            "SELECT 1 FROM manual_carts WHERE confirmed IS NULL LIMIT 1"
        ).fetchone()
        report(3, self.workflow.prepare_order(plan, store, lines, protect_phone=bool(has_pending), retention=retention,
                                             order_ref=(source, order) if self.mode == "direct" else None,
                                             preserve_cart=fill_missing))
        for line in lines:
            code=line["item_code"]
            if code in ungraded:
                line = dict(line, usb_no_grade=True)
            started=time.monotonic()
            try:
                with advisor.monitor(self.db,source,code):
                    if self.mode == "direct":
                        line = dict(line, best_effort=True)
                    if fill_missing:
                        line = dict(line, fill_missing=True)
                    key = self.workflow._validate(plan, store, line)
                    if self.advisor_key and not self.temp and not self.workflow.ledger.get(key) and not fill_missing:
                        report(3, "DeepSeek 正在核对商品搜索词")
                        try:
                            term = advisor.suggest(self.advisor_key, line["name"], line["query"])
                        except Review as exc:
                            if not line.get("best_effort"):
                                raise
                            report(3, f"{exc}，继续使用原搜索词")
                            term = line["query"]
                        line = dict(
                            line,
                            original_query=line["query"],
                            query=line["query"] if line["query"] in {"牛心菜", "大土豆", "长豆角"} else term,
                        )
                    bundle = self.workflow.add_order_line(plan, store, line, report, skip_done=self.mode == "cart")
                    if bundle is None:
                        continue
            except (Review, ValueError) as exc:
                problem = f"{line['name']} · {exc}"
                problems.append(problem)
                report(3, problem)
                with self.db:
                    checkpoint.event(self.db,source,"请求复查",{"review":problem},code)
                if self.workflow.order_cart is None:
                    break
                continue
            finally:
                with self.db:
                    checkpoint.event(self.db,source,"单品用时",dict(seconds=round(time.monotonic()-started,2)),code)
            option = bundle.info()
            amount = bundle.supplied_for(line)
            actual = Decimal(amount.numerator) / Decimal(amount.denominator)
            extra = actual - Decimal(line["qty"])
            nearest_packs = []
            if abs(extra) * 5 > Decimal(line["qty"]):
                for pack in bundle.packs:
                    size = pack.product.size_for(line)
                    nearest_packs.append(dict(sku=pack.product.sku, count=pack.count,
                                              size=number(Decimal(size.numerator) / Decimal(size.denominator))))
            option["supplied"] = number(actual)
            items.extend(
                Item(
                    option["title"],
                    option["supplier"],
                    p["spec"],
                    p["count"],
                    Decimal(p["price"]),
                    line["item_code"],
                    option["quality"],
                )
                for p in option["packs"]
            )
            supplied.append({**line, "supplied": option["supplied"], "nearest_packs": nearest_packs})
            drafts.append((line, option))
            with self.db:
                checkpoint.event(self.db,source,"程序选品",dict(original=line,selection=option),code)
            packs = " + ".join(f"{p['spec']} × {p['count']}" for p in option["packs"])
            report(
                4,
                f"{line['name']} · 需求 {line['qty']}{line['unit']}，采购 {option['supplied']}{line['unit']}"
                + (f"（{'多' if extra > 0 else '少'} {abs(extra)}{line['unit']}）" if extra else ""),
            )
            report(4, f"{option['title']} · {packs} · 标价合计 {option['total']} 元")
        return drafts, items, supplied, problems

    def purchase(self, plan, store, order, source, lines, report):
        drafts, items, supplied, problems = self.program_order(plan,store,order,source,lines,report)
        if self.mode == "direct":
            require(all(row["order_date"][:10] == today() for row in lines), "已跨日，请核对原单")
            if self.workflow.order_cart is None:
                raise Review("本单有未核实的加购结果，可恢复或转待付款")
            if os.environ.get("KUAILV_FILL_MISSING") == "1":
                actual = {line["item_code"]: Decimal(line["supplied"]) for line in supplied}
                missing = [line["name"] for line in lines if actual.get(line["item_code"], 0) < Decimal(line["qty"])]
                require(not missing, "还有待补购品项，保留实车进度：" + "、".join(missing))
            with device_lock(self.root / "device-lock.sqlite3"):
                try:
                    self.workflow.order_shop.open_cart()
                except Review as exc:
                    report(4, f"未能返回快驴购物车 · {exc}")
            cancellation.check()
            snapshots.publish_program_selection(self.db, source, store, order, lines, supplied, items, problems)
            ready = "选购已结束，等待人工付款" if problems else "加购完成，可以人工付款"
            report(5, f"{order} · {ready}")
            return
        if problems:
            raise Review(f"已核对 {len(supplied)} 个品项，{len(problems)} 个品项需核对。{problems[0]}")
        require(len({i.sku for i in items}) == len(items), "多个品项指向同一商品，请核实")
        cart = self.workflow.finish_order()
        if self.mode == "cart":
            report(4, "购物车数量已逐项回读")
            return
        day = today()
        require(all(row["order_date"][:10] == day for row in lines), "已跨日，请核对购物车")

        if self.advisor_key and not self.temp:
            report(4, "DeepSeek 正在独立复核购物车品种、等级与数量")
            with advisor.monitor(self.db, source, "@review"):
                advisor.audit(self.advisor_key, supplied, items, cart)
            report(4, "DeepSeek 购物车复核通过")

        def reserve():
            require(today() == day, "已跨日，未提交订单")
            report(5, "结算明细复核通过，正在提交并核验支付结果")
            with self.db:
                ok = self.db.execute(
                    "INSERT OR IGNORE INTO purchase_runs(source,stage) VALUES(?,'submitting')", (source,)
                ).rowcount
                require(ok == 1, "该单已提交或需核实，禁止重复下单")

        def approve(quote):
            require(self.review, "付款模式未初始化")
            details = []
            for line, option in drafts:
                for item in (x for x in items if x.code == line["item_code"]):
                    rate = Decimal(option["total"]) / Decimal(option["supplied"])
                    details.append(
                        f"{line['name']} · 需求 {line['qty']}{line['unit']} / 实购 {option['supplied']}{line['unit']} · "
                        f"{item.name}（{item.supplier}）· {item.spec} × {item.count} · 每包 {item.price} 元 · 折合 {rate:.4f} 元/{line['unit']} · 商品应付 {quote.amounts[item.sku]} 元"
                    )
            report(
                5,
                f"应付 {quote.total} 元（运费 {quote.freight} 元）· "
                + ("自动付款" if self.payment == "auto" else "等待人工确认"),
            )
            self.review(
                dict(
                    order=order,
                    store=store["app"],
                    items=details,
                    total=str(quote.total),
                    freight=str(quote.freight),
                )
            )
            require(today() == day, "已跨日，未提交订单")

        from .agent.balance import balance_document
        checkpoint.bind_task(self.db, source, store, order, lines, "program", snapshots.signature(store,lines))
        preview=cart_shipment(order,day,supplied,items,cart)
        payload=snapshots.capture(store,lines,items,cart,preview)
        with device_lock(self.root / "device-lock.sqlite3"):
            require(
                cart.quantities == {i.sku: i.count for i in items}, "购物车与本单明细不一致，禁止结算"
            )
            report(5, "正在核对余额支付方式、应付金额和运费")
            receipt = checkout(
                self.device(), store["app"], items, reserve, max_total=self.limit, approve=approve
            )
            doc = balance_document(self,source,payload,receipt,report)
        report(6, f"已打开订单详情并核对实付 {doc['paidTotal']} 元（含运费 {doc['freight']} 元），正在回填发货")
        self.writeback(doc, source, report, stage="shipped")

    def writeback(self, doc, source, report, *, stage):
        for row in doc["lines"]:
            report(
                6,
                f"{row['name']} · 发货 {row['qty']}{row['unit']} · 含税单价 {row['price']} 元 · 价税合计 {row['amount']} 元",
            )
        require(stage=="shipped" and self.mode in {"production","rehearsal"} and doc["paid"] is True
                and doc.get("receipt") and doc.get("basis")=="receipt", "必须提供核实后的实际成交凭据")
        from .agent.reconciliation import shipping_document
        from .agent.trace import Trace
        with self.db:
            require(doc==shipping_document(self.db,source,trace=Trace(self.root,self.db,source)),
                    "成交凭据与回填内容已改变")
            checkpoint.transition(self.db,source,Phase.WRITING)
            checkpoint.event(self.db,source,"余额模式回填发货",dict(version=doc["version"],digest=doc["digest"]))
            checkpoint.event(self.db,source,"商龙提交意图",doc)
        self.session.ship(doc)
        with self.db:
            self.db.execute("UPDATE purchase_runs SET stage=? WHERE source=?", (stage, source))
            self.db.execute("UPDATE manual_carts SET confirmed=CURRENT_TIMESTAMP WHERE source=?",(source,))
            checkpoint.transition(self.db,source,Phase.DONE,"已核对商龙发货状态")
            checkpoint.event(self.db,source,"发货凭据",doc)
            from .agent.memory import feedback
            from .agent.reconciliation import latest
            feedback(self.db,checkpoint.task(self.db,source),latest(self.db,source)["data"],doc["version"])
        report(6, "已核对发货数量、含税单价和发货状态")

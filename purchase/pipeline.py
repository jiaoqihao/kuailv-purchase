"""手动与定时共用的采购管线。支付与发货发生不确定结果时锁定原单。"""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from tempfile import TemporaryDirectory
from pathlib import Path

from .autocart import CartWorkflow, device_lock
from .checkout import Item, cart_shipment, checkout, shipment, require
from . import advisor, snapshots
from .device import Review, UsbDevice
from .download import DownloadSession, fetch_today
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
        self.workflow = CartWorkflow(self.db, self.device, self.root / "device-lock.sqlite3")

    def device(self):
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
        # 每轮演练使用独立的模拟订单、浏览器和购物车。
        if self.temp:
            self.session.close()
            with self.db:
                self.db.execute("DELETE FROM purchase_runs")
                self.db.execute("DELETE FROM cart_progress")
        self.phone = None
        self.workflow.invalidate()
        with device_lock(self.root / "scan-lock.sqlite3"):
            if confirmed_order:
                source = fingerprint(["restaurant", confirmed_order])
                state = self.db.execute("SELECT stage FROM purchase_runs WHERE source=?", (source,)).fetchone()
                require(self.mode == "direct" and snapshots.confirmed(self.db, source) and state,
                        "未找到已确认付款的购物车快照")
                if state[0] == "cart_shipped":
                    report(6, f"{confirmed_order} · 此前已回填并发货")
                    return "done", "已回填并发货，跳过重复确认"
                require(state[0] == "cart_ready", "该单发货结果需核对，已阻止重复发送")
            if (
                self.mode in ("production", "direct")
                and self.db.execute(
                    """SELECT 1 FROM purchase_runs WHERE stage NOT IN ('shipped','test_shipped','cart_shipped')
                       AND NOT (stage='cart_ready' AND ?='direct') LIMIT 1""", (self.mode,)
                ).fetchone()
            ):
                raise Review("有尚未核清付款或发货结果的订单，正式采购已暂停，请核对快驴与供货商记录")
            ready = {source} if confirmed_order else {row[0] for row in self.db.execute(
                """SELECT p.source FROM purchase_runs p JOIN manual_carts m ON m.source=p.source
                   WHERE p.stage='cart_ready' AND m.confirmed IS NOT NULL"""
            )}
            report(1, "正在查询今日未处理订单，自动登录或复用已有会话")
            try:
                path = fetch_today(self.folder, session=self.session)
            except ValueError as e:
                if str(e) == "今天暂无未处理订单":
                    require(not ready, "存在未回填快照，但今日未处理列表为空，请核对商龙订单")
                    return "empty", "查询完成，今天暂无未处理订单"
                raise
            report(2, "已导出并核对订单编号和订货日期")
            plan = prepare(self.db, path, use_local=not self.temp)
            if self.temp:
                for group in plan["stores"]:
                    for row in group["lines"]:
                        row["category"] = "员工餐"
            if ready:
                exported = {fingerprint(["restaurant", line["order_id"]])
                            for store in plan["stores"] for line in store["lines"]
                            if not self.order_only or line["order_id"] == self.order_only}
                require(self.mode == "direct" and ready <= exported,
                        "未回填快照与今日订单不一致，请核对商龙状态")
            return self.process(plan, report, confirmed_order=confirmed_order)

    def process(self, plan, report, *, confirmed_order=None):
        groups = defaultdict(list)
        for store in plan["stores"]:
            for line in store["lines"]:
                require(line["order_id"] and line["item_code"], "自动采购要求有效的订单号与品项编码")
                groups[line["order_id"]].append((store, line))
        if self.order_only:
            require(self.order_only in groups, "今日未处理订单中没有指定测试单，已停止")
            groups = {self.order_only: groups[self.order_only]}
        if confirmed_order:
            require(confirmed_order in groups, "今日未处理列表中找不到已确认付款的订单，请核对商龙")
            groups = {confirmed_order: groups[confirmed_order]}
        mode = {
            "cart": "仅加购",
            "direct": "人工付款 · 快照回填",
            "production": "真实采购",
            "rehearsal": "隔离演练",
        }[self.mode]
        if self.mode not in ("cart", "direct"):
            mode += " · " + ("自动付款" if self.payment == "auto" else "人工校对")
        batch = self.history.begin(groups, mode)

        def update(order, stage, message, state="running"):
            self.history.update(batch, order, stage, message, state)
            report(stage, message)

        def finish(order, source, doc):
            def progress(stage, message):
                update(order, stage, message)

            progress(5, f"已确认付款，按购物车快照 {doc['total']} 元回填")
            self.writeback(doc, source, progress, stage="cart_shipped")
            update(order, 6, "已确认付款，商龙已按快照回填并确认发货", "cart_shipped")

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

        def finish_confirmed():
            nonlocal completed
            for key, (pending_source, doc) in list(awaiting.items()):
                if not snapshots.confirmed(self.db, pending_source):
                    continue
                try:
                    finish(key, pending_source, doc)
                except (Review, ValueError, RuntimeError) as exc:
                    update(key, None, str(exc), "review")
                    raise
                del awaiting[key]
                completed += 1

        for index in range(1, len(groups) + 1):
            order = next((key for key in queue if available(key)), queue[0])
            queue.remove(order)
            entries = groups[order]
            source = fingerprint(["restaurant", order])
            state = self.db.execute(
                "SELECT stage FROM purchase_runs WHERE source=?", (source,)
            ).fetchone()
            resume = state and state[0] == "cart_ready" and self.mode == "direct"
            if confirmed_order:
                require(resume and snapshots.confirmed(self.db, source), "此订单尚未确认付款或快照已失效")
            if state and not resume:
                if state[0] in ("shipped", "test_shipped", "cart_shipped"):
                    update(order, 6, "此前已处理，跳过重复单据", "skipped")
                    skipped += 1
                    continue
                update(order, None, "已有付款或发货记录，已阻止重复下单", "review")
                issues.append("已有订单处于提交、付款或发货待核实状态，已阻止重复下单，请核对交易记录")
                break
            store = entries[0][0]
            lines = [line for _, line in entries]
            try:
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
                    require(building in (None, order), f"该门店有部分加购的订单 {building}，请先完成原单")
                    prior = snapshots.pending_order(self.db, store["app"])
                    if prior:
                        note = f"{store['app']} · 等待 {prior} 人工付款确认，保留购物车"
                        update(order, 3, note, "awaiting_payment")
                        require(self.wait_for_payment is not None and prior != order, note)
                        while snapshots.pending_order(self.db, store["app"]):
                            self.wait_for_payment(lambda: not snapshots.pending_order(self.db, store["app"])
                                                  or today() != lines[0]["order_date"][:10]
                                                  or any(snapshots.confirmed(self.db, key) for key, _ in awaiting.values()))
                            require(today() == lines[0]["order_date"][:10], "等待付款期间已跨日，请重新查询")
                            finish_confirmed()
                    finish_confirmed()
                    self.purchase(plan, store, order, source, lines, progress)
                if self.mode == "direct":
                    doc = snapshots.load_document(self.db, source, store, order, today(), lines)
                    if not snapshots.confirmed(self.db, source):
                        awaiting[order] = (source, doc)
                        update(order, 5, f"已保存购物车快照，商品合计 {doc['total']} 元，等待确认付款", "awaiting_confirmation")
                        continue
                    finish(order, source, doc)
                elif self.mode == "cart":
                    update(order, 4, "已核对加购，未付款、未发货", "cart")
                else:
                    update(
                        order, 6, "模拟付款与回填完成" if self.temp else "已核验实付并确认发货", "done"
                    )
                completed += 1
            except (Review, ValueError, RuntimeError) as exc:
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
            return "done", f"已按快照回填并确认发货 {completed} 单，跳过 {skipped} 单"
        if self.mode == "cart":
            return "cart", f"已核对 {completed} 单购物车，跳过 {skipped} 单。未下单、支付或发货"
        return (
            "done",
            f"{'演练完成' if self.temp else '采购完成'} · 已核验付款并发货 {completed} 单，跳过 {skipped} 单",
        )

    def purchase(self, plan, store, order, source, lines, report):
        drafts, items, supplied = [], [], []
        problems = []
        self.workflow.match_names = (
            lambda requested, candidates: advisor.match_names(self.advisor_key, requested, candidates)
        ) if self.advisor_key and not self.temp else None
        for line in lines:
            require(line.get("category") in CATEGORIES, line["name"] + " 用餐类别缺失或冲突，请核对")
        report(3, "核对门店和本单购物车")
        has_pending = self.db.execute(
            "SELECT 1 FROM manual_carts WHERE confirmed IS NULL LIMIT 1"
        ).fetchone()
        report(3, self.workflow.prepare_order(plan, store, lines, protect_phone=bool(has_pending),
                                             order_ref=(source, order) if self.mode == "direct" else None))
        for line in lines:
            try:
                if self.mode == "direct":
                    line = dict(line, best_effort=True)
                if self.advisor_key and not self.temp:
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
                if self.workflow.order_cart is None:
                    break
                continue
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
            packs = " + ".join(f"{p['spec']} × {p['count']}" for p in option["packs"])
            report(
                4,
                f"{line['name']} · 需求 {line['qty']}{line['unit']}，采购 {option['supplied']}{line['unit']}"
                + (f"（{'多' if extra > 0 else '少'} {abs(extra)}{line['unit']}）" if extra else ""),
            )
            report(4, f"{option['title']} · {packs} · 标价合计 {option['total']} 元")
        if problems:
            raise Review(f"已核对 {len(supplied)} 个品项，{len(problems)} 个品项需核对。{problems[0]}")
        require(len({i.sku for i in items}) == len(items), "多个品项指向同一商品，请核实")
        cart = self.workflow.finish_order()
        if self.mode == "cart":
            report(4, "购物车数量已逐项回读")
            return
        day = today()
        require(all(row["order_date"][:10] == day for row in lines), "已跨日，请核对购物车")

        review_note = ""
        if self.advisor_key or self.mode == "direct":
            if self.mode == "direct":
                doc = cart_shipment(order, day, supplied, items, cart)
                report(4, "已读取购物车快照，正在核对，请暂勿操作手机")
            if self.advisor_key and not self.temp:
                report(4, "DeepSeek 正在独立复核购物车品种、等级与数量")
                try:
                    advisor.audit(self.advisor_key, supplied, items, cart)
                except Review as exc:
                    if self.mode != "direct":
                        raise
                    review_note = f"{exc}。请采购员对照实际加购明细后决定是否付款。"
                    report(4, review_note)
                else:
                    report(4, "DeepSeek 购物车复核通过")
        if self.mode == "direct":
            require(today() == day, "已跨日，不能自动回填")
            payload = snapshots.capture(store, lines, items, cart, doc, review_note=review_note)
            snapshots.publish(self.db, source, store, order, payload)
            report(5, f"{order} · 加购完成，可以人工付款")
            return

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

        with device_lock(self.root / "device-lock.sqlite3"):
            require(
                cart.quantities == {i.sku: i.count for i in items}, "购物车与本单明细不一致，禁止结算"
            )
            report(5, "正在核对余额支付方式、应付金额和运费")
            receipt = checkout(
                self.device(), store["app"], items, reserve, max_total=self.limit, approve=approve
            )
        doc = shipment(order, day, supplied, items, receipt)
        with self.db:
            self.db.execute(
                "UPDATE purchase_runs SET stage='paid',receipt=? WHERE source=?",
                (fingerprint(receipt.reference), source),
            )
        report(6, f"已核对实付 {doc['total']} 元（含运费 {doc['freight']} 元），正在回填发货")
        self.writeback(doc, source, report, stage="shipped")

    def writeback(self, doc, source, report, *, stage):
        for row in doc["lines"]:
            report(
                6,
                f"{row['name']} · 发货 {row['qty']}{row['unit']} · 含税单价 {row['price']} 元 · 价税合计 {row['amount']} 元",
            )
        if stage == "cart_shipped":
            # 发货请求发出前的中断可以从快照续跑。请求结果不明时禁止重发。
            require(doc["day"] == today(), "已跨日，不能自动回填")
            with self.db:
                changed = self.db.execute(
                    """UPDATE purchase_runs SET stage='cart_filling' WHERE source=? AND stage='cart_ready'
                       AND EXISTS (SELECT 1 FROM manual_carts m
                                   WHERE m.source=purchase_runs.source AND m.confirmed IS NOT NULL)""",
                    (source,),
                ).rowcount
                require(changed == 1, "本单尚未确认付款或已经开始发货，请核实订单状态")
        self.session.ship(doc)
        with self.db:
            self.db.execute("UPDATE purchase_runs SET stage=? WHERE source=?", (stage, source))
        report(6, "已核对发货数量、含税单价和发货状态")

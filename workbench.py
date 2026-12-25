"""快驴采购助手。本机订单核对、离线演练和快驴购物车工作台。"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import socket
import sys
import webbrowser
from contextlib import closing
from dataclasses import asdict
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from threading import Lock
from pathlib import Path

from purchase import android, advisor, cancellation, model_key
from purchase.agent.checkpoint import Settings, order_source, task
from purchase.agent.model import Config, Model, DEFAULT_BUYER_PROMPT, PROMPT_LIMIT, buyer_prompt
from purchase.autocart import CartWorkflow
from purchase.cards import read_cards
from purchase.device import Review, UsbDevice
from purchase.matching import Offer
from purchase.mobile import active_layer
from purchase.plan import bind, local_stores, private_dir, open_db, prepare, price_preview
from purchase.stores import store_check
from purchase.download import DownloadSession, fetch_today
from purchase.simulation import VirtualDevice, sample_plan
from purchase.pipeline import Pipeline
from purchase.scanner import Scanner
from purchase.history import History
from purchase.snapshots import ManualCarts

ROOT = Path(__file__).resolve().parent


class WorkbenchServer(HTTPServer):
    """避免 Windows 上新旧工作台同时绑定同一个端口。"""
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class HomeServer(ThreadingMixIn, WorkbenchServer):
    """慢请求不阻塞进度和停止操作。旧版 Desk 的 SQLite 连接仍只在主线程使用。"""
    daemon_threads = True
    request_queue_size = 16


DOWNLOADS = Path.home() / "Downloads"
DATA = Path(os.getenv("LOCALAPPDATA", str(Path.home()))) / "KuailvHelper"
PATTERN = re.compile(r"餐企订单-(?:订货数据导出-)?\d{4}-\d{2}-\d{2}(?:-\d{6}(?:-\d+)?)?(?: ?\(\d+\))?\.(?:xlsx|zip)", re.I)


def exports(folder=DOWNLOADS):
    files = [p for p in folder.glob("餐企订单-*") if PATTERN.fullmatch(p.name) and p.is_file() and not p.is_symlink()]
    return sorted(files, key=lambda p: p.stat().st_mtime_ns, reverse=True)


def read_phone(stores, adb=None, expected=""):
    return phone_report(android.screen(adb), stores, expected)


def phone_report(page, stores, expected):
    report = android.diagnose(page, [s["app"] for s in stores if s["app"]])
    report["check"] = store_check(page, expected)
    cards = read_cards(tuple(n.text for n in page.nodes if n.kind == "TextView"))
    report["cards"] = [asdict(card) for card in cards]
    return report


def parse_offer(item, i):
    def decimal(key):
        raw = str(item.get(key, ""))
        if not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,4})?", raw) or Decimal(raw) <= 0:
            raise ValueError("请填写正数形式的每份数量和整份价格，最多四位小数")
        return Decimal(raw)
    return Offer(sku=str(i), title=str(item.get("title", "")).strip(), unit=str(item.get("unit", "")),
                 size=decimal("size"), price=decimal("price"), bought=item.get("bought") is True,
                 approved=item.get("approved") is True)


class Desk:
    def __init__(self, db, path=None, adb=None, downloads=DOWNLOADS, *, demo_only=False):
        self.db = db
        self.folder = downloads
        self.download_session = DownloadSession()
        self.adb = adb
        self.demo_only = demo_only
        self.plan = prepare(db, path) if path and not demo_only else None
        self.token = secrets.token_urlsafe(24)
        self.usb = None
        self.live = None if demo_only else CartWorkflow(db, self._connect, DATA / "device-lock.sqlite3")
        self.sample = sample_plan()
        self.demo_db = None
        self._reset_demo()

    def _reset_demo(self):
        if self.demo_db is not None:
            self.demo_db.close()
        self.demo_db = open_db(":memory:")
        self.virtual = VirtualDevice()
        self.demo = CartWorkflow(self.demo_db, lambda: self.virtual)

    def _connect(self):
        if self.demo_only:
            raise Review("演练工作台仅支持模拟设备")
        if self.usb is None:
            self.usb = UsbDevice(self.adb)
        return self.usb

    def _cart(self, action, data):
        if data.get("mode") == "demo":
            plan, workflow = self.sample, self.demo
        elif data.get("mode") == "usb" and not self.demo_only:
            plan, workflow = self.plan, self.live
        else:
            raise ValueError("请先选择演练或手机模式")
        if not plan or data.get("batch") != plan["batch"]:
            raise ValueError("当前清单已更新，请刷新后再试")
        store = next((s for s in plan["stores"] if s["key"] == data.get("store")), None)
        if not store or data.get("app") != store["app"]:
            raise ValueError("门店绑定已变化，请重新核对")
        row = data.get("row")
        line = next((x for x in store["lines"] if x["row"] == row), None)
        if not line or type(row) is not int:
            raise ValueError("当前门店中找不到该订货行")
        try:
            if action == "cart/preview":
                return workflow.preview(plan, store, line, multi_store=data.get("multi") is True)
            if action == "cart/step" and isinstance(data.get("ticket"), str):
                return workflow.step(plan, store, line, data["ticket"], data.get("selection"),
                                     enter_store=data.get("enterStore") is True)
            raise ValueError("缺少有效的加购预览")
        except RuntimeError as exc:
            if workflow is self.live:
                self.usb = None
            return {"status": "review", "message": str(exc), "halt": not isinstance(exc, Review)}

    def dispatch(self, action, data):
        if not isinstance(data, dict):
            raise ValueError("请求内容需要是对象")
        if action == "demo":
            if data.get("reset") is True:
                self._reset_demo()
            return self.sample
        if action in {"cart/preview", "cart/step"}:
            return self._cart(action, data)
        if self.demo_only:
            raise ValueError("请在演练清单中操作")
        if action == "download":
            self.live.invalidate()
            self.plan = None
            self.plan = prepare(self.db, fetch_today(self.folder, session=self.download_session))
            return self.plan
        if action == "files":
            return [p.name for p in exports(self.folder)]
        if action == "import":
            selected = next((p for p in exports(self.folder) if p.name == data["file"]), None)
            if not selected:
                raise ValueError("未找到对应的餐企订单，请检查下载目录")
            self.live.invalidate()
            self.plan = prepare(self.db, selected)
            return self.plan
        stores = self.plan["stores"] if self.plan else []
        if action == "phone":
            expected = next((s["app"] for s in stores if s["key"] == data.get("store")), "")
            if self.usb:
                return phone_report(active_layer(self.usb.capture()).page, stores, expected)
            return read_phone(stores, self.adb, expected)
        if not self.plan or data.get("batch") != self.plan["batch"]:
            raise ValueError("当前清单已更新，请刷新后再试")
        store = next((s for s in stores if s["key"] == data["store"]), None)
        if store is None:
            raise ValueError("门店不在当前批次中")
        if action == "bind":
            if store.get("configured"):
                raise ValueError("该机构使用已确认的本机配置，请核对门店配置表")
            name = data["name"].strip()
            bind(self.db, store["key"], name)
            self.live.invalidate()
            store["app"] = name
            return self.plan
        if action == "compare":
            line = next((x for x in store["lines"] if x["row"] == data["row"]), None)
            if not line:
                raise ValueError("找不到该门店的订货行")
            offers = [parse_offer(item, i) for i, item in enumerate(data["offers"])]
            return price_preview(line, offers)
        raise ValueError("无法识别本地操作")

    def html(self, static=False):
        data = json.dumps({"plan": self.sample if self.demo_only else self.plan,
                           "demoOnly": self.demo_only, "token": "" if static else self.token},
                          ensure_ascii=False).replace("<", "\\u003c")
        html = (ROOT / "desk.html").read_text("utf-8")
        script = (ROOT / "cart-ui.js").read_text("utf-8")
        return html.replace("/*CART_UI*/", script).replace("/*DATA*/null", data)


class Home:
    def __init__(self, mode, adb, limit, order_only=None):
        self.token = secrets.token_urlsafe(24)
        self.mode = mode
        self.api_key = ""
        self.command_lock = Lock()
        self.key_root = DATA
        self.key_remembered = False
        self.key_notice = ""
        self.limit = limit
        self.history=History(DATA,mode=="rehearsal")
        self.carts = ManualCarts(DATA) if mode == "interactive" else None
        self.settings = Settings(DATA) if self.carts else None
        self.model_config = Config.local(self.settings.read("model", {})) if self.carts else None
        self.remember_supported = bool(self.model_config and self.model_config.provider == "deepseek"
                                       and model_key.windows_supported())
        if self.model_config and self.model_config.provider == "deepseek":
            self.api_key = advisor.environment_key()
            if self.remember_supported:
                try:
                    remembered = model_key.load(self.key_root)
                    self.key_remembered = bool(remembered)
                    if not self.api_key:
                        self.api_key = remembered
                    elif remembered:
                        self.key_notice = "启动时优先使用环境变量中的密钥。"
                except ValueError as error:
                    self.key_notice = str(error)
        self.order_only=order_only
        def create_runner():
            selected = "direct" if mode == "interactive" else mode
            return Pipeline(DATA, DOWNLOADS, adb, mode=selected, limit=limit, order_only=order_only)
        self.scanner = Scanner(create_runner, payments=mode in ("production", "rehearsal"),
                               interactive=mode=="interactive", settings=self.settings,
                               get_key=lambda:self.api_key)
        if self.settings:
            self.scanner.get_config = lambda: self.model_config

    def html(self):
        init = json.dumps(dict(token=self.token, mode=self.mode, direct=self.mode=="interactive", dailySchedule=True, quantityRule=2, recordDelete=True, cartSnapshot=True, order=self.order_only, limit=str(self.limit or "")))
        return ((ROOT / "home.html").read_text("utf-8").replace("/*DATA*/null", init)
                .replace("/*PROCUREMENT*/", (ROOT / "procurement-ui.js").read_text("utf-8")))

    def dispatch(self, action, data):
        if not isinstance(data,dict):
            raise ValueError("参数格式有误")
        if action in {"status", "records", "stores", "candidates", "purchase-trace", "replay-screen",
                      "stop-purchase", "pause-purchase", "takeover-purchase"} or (action == "deepseek" and data.get("op") == "test"):
            return self._dispatch(action, data)
        # 互斥范围包括验票、提交本地事务和入队，不能把超时的点击排队到稍后执行。
        if not self.command_lock.acquire(blocking=False):
            raise ValueError("上一项操作正在处理，请等状态更新后再核对")
        try:
            return self._dispatch(action, data)
        finally:
            self.command_lock.release()

    def _dispatch(self, action, data):
        if action == "buyer-prompt" and self.settings:
            prompt = buyer_prompt(data.get("prompt"), self.model_config.key(self.api_key) or "")
            self.settings.save("buyer_prompt", prompt)
            return {"prompt": prompt}
        if action == "auto-purchase" and self.settings:
            self.scanner.set_auto_purchase(data.get("enabled"))
            action = "status"
        if action == "purchase-engine" and self.settings:
            if "purchase_engine" in data:
                self.scanner.set_engine(data["purchase_engine"])
            action = "status"
        if action == "model-config" and self.settings:
            with self.scanner.lock:
                if self.scanner.state["running"]:
                    raise ValueError("采购任务正在执行，暂时无法修改模型配置")
                values = data.get("values")
                if not isinstance(values, dict) or set(values) - {
                    "model", "timeout", "calls", "turns", "seconds", "stagnant",
                    "searches", "retries", "supplements"
                }:
                    raise ValueError("模型供应商和接口地址请在本机配置文件中设置")
                config = Config.local(values)
                self.settings.save("model", values)
                self.model_config = config
            action = "status"
        if action in {"purchase-trace","replay-screen"} and self.carts:
            from purchase.agent.replay import view
            return view(self.carts.path.parent,data.get("order"),
                        data.get("observation") if action=="replay-screen" else None)
        if action in {"review-line", "candidates"} and self.carts:
            from purchase.agent.audit import candidates, decide
            from purchase.agent.trace import Trace
            source = order_source(data.get("order"))
            code = data.get("code", "")
            with closing(open_db(self.carts.path)) as db:
                current = task(db, source)
                if not current:
                    raise ValueError("本单没有可复核的品项")
                trace = Trace(self.carts.path.parent, db, source)
                if action == "candidates":
                    for line in current["original"]["lines"]:
                        if line["item_code"] == code:
                            return candidates(db, source, line, preview_trace=trace)
                    raise ValueError("未找到该品项")
                op = data.get("op")
                model = (Model(self.model_config, self.model_config.key(self.api_key), db=db, source=source)
                         if op == "reselect" and not current["declared"] else None)
                decide(db, source, data.get("ticket"), op, code, data.get("candidate"),
                       model=model, note=data.get("note", ""), trace=trace)
            action = "status"
        if action in {"stop-purchase", "pause-purchase", "takeover-purchase"} and self.carts:
            self.scanner.stop_purchase(data.get("token"), preserve=action == "pause-purchase",
                                       takeover=action == "takeover-purchase")
            action = "status"
        if action == "withdraw-purchase" and self.carts:
            with self.scanner.lock:
                order = data.get("order")
                control = self.scanner.control
                if control and control.order == order:
                    raise ValueError("采购正在收尾，请刷新后核对")
                msg = cancellation.withdraw(self.carts.path.parent,order,ticket=data.get("ticket"))
                if not self.scanner.state["running"]:
                    self.scanner.state.update(result="withdrawn",stage=0)
                self.scanner.report(None, f"{order} · {msg}")
                self.scanner.lock.notify_all()
            action = "status"
        if action in {"resume-build", "review-build"} and self.carts:
            from purchase.snapshots import require_build
            order, ticket = data.get("order"), data.get("ticket")
            with self.scanner.lock:
                if self.scanner.state["running"]:
                    raise ValueError("请等当前任务结束，再处理保留的购物车")
                if action == "resume-build":
                    with closing(open_db(self.carts.path)) as db:
                        current = require_build(db, order, ticket)
                    if not current["today"]:
                        raise ValueError("订单已跨日，请核实原单后转人工复查")
                    return self.scanner.start(expected_auto=True, resume_build=(order, ticket))
                self.carts.manual_payment(order, ticket)
                note = f"{order} · 等待人工付款，回填以快驴已付款记录为准"
                self.history.settle(order, 5, note, "awaiting_confirmation")
                self.scanner.state.update(result="awaiting_confirmation")
                self.scanner.report(5, note)
            action = "status"
        if action == "retry-purchase" and self.carts:
            order,archive = data.get("order"),data.get("archive")
            with closing(open_db(self.carts.path)) as db:
                if not isinstance(order,str) or not archive or cancellation.blocked(db).get(order)!=archive:
                    raise ValueError("撤销记录已过期，请刷新后核对")
            if type(data.get("auto_purchase")) is not bool:
                raise ValueError("请刷新后再重新采购")
            with self.scanner.lock:
                if data.get("engine") != self.scanner.state["purchase_engine"]:
                    raise ValueError("采购模式已改变，请刷新后核对")
                return self.scanner.start(expected_auto=data["auto_purchase"], retry=(order,archive))
        if action in {"manual-paid", "one-click-backfill"} and self.carts:
            order = data.get("order")
            with self.scanner.lock:
                if self.scanner.control and self.scanner.control.order == order:
                    raise ValueError("本单正在收尾，请稍后再确认付款")
            if self.carts.confirm(order, data.get("ticket"), one_click=action == "one-click-backfill"):
                self.scanner.queue_writeback(order)
            else:
                with self.scanner.lock:
                    self.scanner.lock.notify_all()
            action = "status"
        if action in {"reread", "choose-receipts", "map-items", "approve-deal", "ship-deal",
                      "query-shipment", "resume-deal", "auto-fill", "auto-reconcile"} and self.carts:
            from purchase.agent.recordbook import authorize, begin_reread, request_auto_fill
            from purchase.agent.reconciliation import edit, approve, select_preview
            from purchase.agent.schemas import Phase
            from purchase.agent.settlement import request_shipping
            order, ticket = data.get("order"), data.get("ticket")
            version,digest = data.get("version"),data.get("digest")
            queued = False
            if order in self.scanner.status().get("writebackOrders", ()):
                raise ValueError("本单正在排队或处理中，请等结果更新，勿重复操作")
            with closing(open_db(self.carts.path)) as db:
                if action=="reread":
                    begin_reread(db,order,ticket)
                    queued=True
                elif action=="choose-receipts":
                    queued = select_preview(db, order, ticket, data.get("references"),
                                            model_ready=bool(self.model_config.key(self.api_key)))
                elif action=="map-items":
                    edit(db,order,ticket,edits=data.get("edits"),version=version)
                elif action=="approve-deal":
                    approve(db,order,ticket,version,digest)
                elif action=="ship-deal":
                    request_shipping(db,order,ticket,version,digest)
                    queued=True
                elif action=="resume-deal":
                    _,_,_,stage,_,_,_ = authorize(db,order,ticket,{Phase.WRITING})
                    if stage!="cart_ready":
                        raise ValueError("处理结果待核实，请只读查询商龙")
                    queued=True
                elif action in {"auto-fill", "auto-reconcile"}:
                    request_auto_fill(db, order, ticket, preview=action == "auto-reconcile")
                    queued=True
                else:
                    _,_,_,stage,_,_,_ = authorize(db,order,ticket,{Phase.UNKNOWN,Phase.WRITING})
                    if stage not in {"cart_filling","paid"}:
                        raise ValueError("该订单尚未向商龙发起发货")
                    queued=True
            if queued:
                self.scanner.queue_writeback(order)
            action = "status"
        if action == "status":
            status = dict(self.scanner.status(),configured=bool(self.api_key))
            if self.carts:
                status["manualCarts"] = self.carts.pending()
                busy = status.get("writebackOrders")
                for cart in status["manualCarts"]:
                    cart["processing"] = cart["order"] in busy if busy is not None else bool(status.get("running"))
                    if not cart["processing"]:
                        cart.pop("matching", None)
                status["interruptedBuilds"] = [] if status.get("running") else self.carts.interrupted()
                status["buyerPrompt"] = self.settings.read("buyer_prompt", DEFAULT_BUYER_PROMPT)
                status["promptDefault"] = DEFAULT_BUYER_PROMPT
                status["promptLimit"] = PROMPT_LIMIT
                status["modelConfig"] = self.model_config.public()
                status["modelReady"] = bool(self.model_config.key(self.api_key))
                status.update(rememberSupported=self.remember_supported, keyRemembered=self.key_remembered,
                              keyNotice=self.key_notice)
            return status
        if action == "stores" and self.mode == "interactive":
            path = private_dir() / "addresses.json"
            rows = json.loads(path.read_text("utf-8-sig")) if path.is_file() else []
            listing = {r["app"]: dict(app=r["app"], address=r["address"], sources=[]) for r in rows}
            mapping = local_stores()
            for (org, warehouse), app in mapping.items():
                if not app:
                    continue
                entry = listing.setdefault(app, dict(app=app, address="", sources=[]))
                excluded = [w for (o,w),target in mapping.items() if o == org and not target]
                entry["sources"].append(org + ("" if warehouse == "*" else " · " + warehouse)
                                        + ("（" + "、".join(excluded) + "跳过，人工处理）" if excluded else ""))
            return {"stores": list(listing.values())}
        if action=="deepseek" and self.mode=="interactive":
            op=data.get("op")
            key=data.get("key") or ""
            if not isinstance(key,str) or (key and not re.fullmatch(r"[A-Za-z0-9_.-]{12,200}",key)):
                raise ValueError("API Key 格式不正确")
            if op=="test":
                if not self.model_config.key(key or self.api_key):
                    raise ValueError("请先填写 API Key")
                model = Model(self.model_config, self.model_config.key(key or self.api_key))
                tested = model.test()
            elif op in ("save","clear"):
                if self.model_config.provider != "deepseek":
                    raise ValueError("兼容接口请单独配置 KUAILV_AGENT_API_KEY")
                remember = data.get("remember", False)
                if type(remember) is not bool or (remember and not self.remember_supported):
                    raise ValueError("请核对本机加密保存选项")
                with self.scanner.lock:
                    if self.scanner.state["running"] or self.scanner.state["scheduled"]:
                        raise ValueError("先关闭定时扫描并等待采购完成")
                    if op=="save" and not key:
                        raise ValueError("请填写 API Key")
                    persist = op == "save" and remember
                    if persist:
                        model_key.save(self.key_root, key)
                    elif self.key_remembered or self.key_notice or op == "clear":
                        model_key.clear(self.key_root)
                    self.api_key = key if op == "save" else ""
                    self.key_remembered = persist
                    self.key_notice = ("环境变量仍有密钥，下次启动会重新载入。"
                                       if not persist and advisor.environment_key() else "")
            else:
                raise ValueError("未知操作")
            result = self.dispatch("status", {})
            if op == "test":
                result["modelTest"] = tested
            return result
        if action == "start":
            return self.scanner.start(expected_auto=data.get("auto_purchase"))
        if action == "start-manual-purchase" and self.carts:
            return self.scanner.start(manual=True)
        if action == "delete-record":
            return self.history.delete(data.get("batch"), data.get("id"))
        if action == "records":
            records = self.history.records(data.get("offset",0))
            return self.carts.annotate(records) if self.carts else records
        if action == "decide":
            return self.scanner.decide(data.get("ticket"),data.get("accept"))
        if action == "schedule":
            return self.scanner.schedule(data.get("scan_time"), data.get("enabled"))
        raise ValueError("无效操作")


class Handler(BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, *args):
        pass

    def send_body(self, body, status=200, mime="application/json"):
        payload = body if mime == "text/html" else json.dumps(body, ensure_ascii=False, default=str)
        raw = payload.encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def correct_host(self):
        return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

    def do_GET(self):
        if self.path == "/" and self.correct_host():
            self.send_body(self.server.desk.html(), mime="text/html")
        else:
            self.send_error(404)

    def do_POST(self):
        if not self.correct_host() or self.headers.get("X-Desk") != self.server.desk.token:
            return self.send_error(403)
        try:
            length = int(self.headers["Content-Length"])
            if not 0 < length < 200000:
                raise ValueError("请求大小异常")
            data = json.loads(self.rfile.read(length))
            result = self.server.desk.dispatch(self.path[1:], data)
            status = 200
        except (RuntimeError, ValueError) as error:
            result, status = {"error": str(error)}, 400
        except Exception:
            result, status = {"error": "本地读取失败，请检查文件是否完整以及手机连接状态"}, 400
        try:
            self.send_body(result, status)
        except (ConnectionError, TimeoutError):
            # 浏览器已断线，已执行的命令不得重放。
            return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", nargs="?", type=Path)
    parser.add_argument("--adb", default=os.environ.get("KUAILV_ADB"))
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--html", type=Path, help="只导出可离线打开的分店预览")
    parser.add_argument("--phone", action="store_true", help="只读检查快驴控件和可识别商品")
    parser.add_argument("--demo", action="store_true", help="仅使用内存中的演练订单和模拟手机")
    parser.add_argument("--rehearsal", action="store_true", help="使用隔离网页、模拟手机和模拟余额演练全流程")
    parser.add_argument("--interactive",action="store_true",help="人工付款后读取快驴订单，按核实的成交明细回填并发货")
    parser.add_argument("--production", action="store_true", help="正式下单、余额支付和发货，必须指定单笔限额")
    parser.add_argument("--order-only",help="只允许指定订单号进入正式流程")
    parser.add_argument("--max-total", type=Decimal, help="正式模式单笔实付上限（元，含运费）")
    parser.add_argument("--review", action="store_true", help="打开原分店核对工作台")
    args = parser.parse_args()
    if sum(map(bool,[args.demo,args.production,args.rehearsal,args.review,args.interactive])) > 1 or (
            (args.production or args.rehearsal or args.interactive) and (args.phone or args.html or args.file)):
        parser.error("请只选择一种工作模式")
    if args.order_only is not None and (not args.production or not re.fullmatch("[A-Za-z0-9_-]{1,80}",args.order_only)):
        parser.error("--order-only 仅适用于正式模式，请指定单个订单号")
    if args.production and (args.max_total is None or not args.max_total.is_finite() or args.max_total<=0):
        parser.error("正式模式需要用 --max-total 指定单笔实付上限（元）")
    if args.max_total is not None and not args.production:
        parser.error("--max-total 仅用于正式模式")
    if args.demo and (args.phone or args.html or args.file):
        parser.error("--demo 使用独立示例清单，请单独运行")
    if args.phone:
        print(json.dumps(read_phone([], args.adb), ensure_ascii=False, default=str))
        return
    if not (args.demo or args.review or args.file or args.html):
        mode = "rehearsal" if args.rehearsal else "production" if args.production else "interactive" if args.interactive else "cart"
        with HomeServer(("127.0.0.1", args.port), Handler) as http:
            http.desk = Home(mode, args.adb, args.max_total,args.order_only)
            try:
                serve(http,args.no_browser)
            finally:
                http.desk.scanner.close()
        return
    source = None if args.demo else args.file or next(iter(exports()), None)
    if args.html:
        if not source:
            raise ValueError("找不到可预览的 Excel")
        db = open_db(":memory:")
        if (DATA / "local.sqlite3").is_file():
            import sqlite3
            from contextlib import closing
            with closing(sqlite3.connect((DATA / "local.sqlite3").as_uri() + "?mode=ro", uri=True)) as prior:
                for key, name in prior.execute("SELECT key, name FROM sites"):
                    bind(db, key, name)
        args.html.parent.mkdir(parents=True, exist_ok=True)
        args.html.write_text(Desk(db, source).html(static=True), encoding="utf-8")
        db.close()
        return
    if args.demo:
        db = open_db(":memory:")
    else:
        DATA.mkdir(parents=True, exist_ok=True)
        db = open_db(DATA / "local.sqlite3")
    with WorkbenchServer(("127.0.0.1", args.port), Handler) as http:
        http.desk = Desk(db, source, args.adb, demo_only=args.demo)
        try:
            serve(http,args.no_browser)
        finally:
            http.desk.download_session.close()
            http.desk.demo_db.close()
            db.close()


def serve(http,no_browser):
    url = f"http://127.0.0.1:{http.server_port}/"
    print(f"快驴采购助手  {url}  关闭此窗口可退出。", flush=True)
    if not no_browser:
        webbrowser.open(url)
    try:
        http.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError) as exc:
        sys.exit(str(exc))

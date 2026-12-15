"""快驴采购助手。本机订单核对、离线演练和快驴购物车工作台。"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
import webbrowser
from dataclasses import asdict
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from purchase import android
from purchase.autocart import CartWorkflow
from purchase.cards import read_cards
from purchase.device import Review, UsbDevice
from purchase.matching import Offer
from purchase.mobile import active_layer
from purchase.plan import bind, open_db, prepare, price_preview
from purchase.stores import store_check
from purchase.download import fetch_today
from purchase.simulation import VirtualDevice, sample_plan

ROOT = Path(__file__).resolve().parent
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
            self.plan = prepare(self.db, fetch_today(self.folder))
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


class Handler(BaseHTTPRequestHandler):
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
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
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
            self.send_body(result)
        except (RuntimeError, ValueError) as error:
            self.send_body({"error": str(error)}, 400)
        except Exception:
            self.send_body({"error": "本地读取失败，请检查文件是否完整以及手机连接状态"}, 400)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", nargs="?", type=Path)
    parser.add_argument("--adb", default=os.environ.get("KUAILV_ADB"))
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--html", type=Path, help="只导出可离线打开的分店预览")
    parser.add_argument("--phone", action="store_true", help="只读检查快驴控件和可识别商品")
    parser.add_argument("--demo", action="store_true", help="仅使用内存中的演练订单和模拟手机")
    args = parser.parse_args()
    if args.demo and (args.phone or args.html or args.file):
        parser.error("--demo 使用独立示例清单，请单独运行")
    if args.phone:
        print(json.dumps(read_phone([], args.adb), ensure_ascii=False, default=str))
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
    with HTTPServer(("127.0.0.1", args.port), Handler) as http:
        http.desk = Desk(db, source, args.adb, demo_only=args.demo)
        url = f"http://127.0.0.1:{http.server_port}/"
        print(f"快驴采购助手  {url}  关闭此窗口可退出。", flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        try:
            http.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            http.desk.demo_db.close()
            db.close()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError) as exc:
        sys.exit(str(exc))

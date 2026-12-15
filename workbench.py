"""快驴采购助手。本机工作台，无下单功能。"""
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
from purchase.cards import read_cards
from purchase.matching import Offer
from purchase.plan import bind, open_db, prepare, price_preview
from purchase.stores import store_check
from purchase.download import fetch_today

ROOT = Path(__file__).resolve().parent
DOWNLOADS = Path.home() / "Downloads"
DATA = Path(os.getenv("LOCALAPPDATA", str(Path.home()))) / "KuailvHelper"
PATTERN = re.compile(r"餐企订单-(?:订货数据导出-)?\d{4}-\d{2}-\d{2}(?:-\d{6}(?:-\d+)?)?(?: ?\(\d+\))?\.(?:xlsx|zip)", re.I)


def exports(folder=DOWNLOADS):
    files = [p for p in folder.glob("餐企订单-*") if PATTERN.fullmatch(p.name) and p.is_file() and not p.is_symlink()]
    return sorted(files, key=lambda p: p.stat().st_mtime_ns, reverse=True)


def read_phone(stores, adb=None, expected=""):
    page = android.screen(adb)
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
    def __init__(self, db, path=None, adb=None, downloads=DOWNLOADS):
        self.db = db
        self.folder = downloads
        self.adb = adb
        self.plan = prepare(db, path) if path else None
        self.token = secrets.token_urlsafe(24)

    def dispatch(self, action, data):
        if action == "download":
            self.plan = None
            self.plan = prepare(self.db, fetch_today(self.folder))
            return self.plan
        if action == "files":
            return [p.name for p in exports(self.folder)]
        if action == "import":
            selected = next((p for p in exports(self.folder) if p.name == data["file"]), None)
            if not selected:
                raise ValueError("未找到对应的餐企订单，请检查下载目录")
            self.plan = prepare(self.db, selected)
            return self.plan
        stores = self.plan["stores"] if self.plan else []
        if action == "phone":
            expected = next((s["app"] for s in stores if s["key"] == data.get("store")), "")
            return read_phone(stores, self.adb, expected)
        if not self.plan or data.get("batch") != self.plan["batch"]:
            raise ValueError("当前清单已更新，请刷新后再试")
        store = next((s for s in stores if s["key"] == data["store"]), None)
        if store is None:
            raise ValueError("门店不在当前批次中")
        if action == "bind":
            name = data["name"].strip()
            bind(self.db, store["key"], name)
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
        data = json.dumps({"plan": self.plan, "token": "" if static else self.token},
                          ensure_ascii=False).replace("<", "\\u003c")
        return (ROOT / "desk.html").read_text("utf-8").replace("/*DATA*/null", data)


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
    args = parser.parse_args()
    if args.phone:
        print(json.dumps(read_phone([], args.adb), ensure_ascii=False, default=str))
        return
    source = args.file or next(iter(exports()), None)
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
    DATA.mkdir(parents=True, exist_ok=True)
    db = open_db(DATA / "local.sqlite3")
    with HTTPServer(("127.0.0.1", args.port), Handler) as http:
        http.desk = Desk(db, source, args.adb)
        url = f"http://127.0.0.1:{http.server_port}/"
        print(f"快驴采购助手  {url}  关闭此窗口可退出。", flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        try:
            http.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            db.close()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError) as exc:
        sys.exit(str(exc))

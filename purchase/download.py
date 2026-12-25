"""当天订单下载桥接及本地分页包验收。所有页面核对成功后才保存文件。"""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import BytesIO
from itertools import count
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from threading import Event, Thread
from time import monotonic
from zipfile import BadZipFile, ZipFile

from . import cancellation
from .orders import OrderLine, load_orders
from .verify import verify_download


_ZONE = timezone(timedelta(hours=8))
_SCRIPT = Path(__file__).resolve().parents[1] / "edi.cjs"
_MANIFEST = "manifest.json"
_SESSION_TIMEOUT = 600
_NODE = str(_SCRIPT.with_name("node.exe")) if getattr(sys, "frozen", False) else "node"


def _error_message(directory: Path) -> str:
    try:
        msg = (directory / "error.txt").read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError):
        msg = ""
    # 只转达下载器生成的简短中文说明，绝不显示 Node 堆栈、网址或原始日志。
    if (len(msg) <= 240 and re.search(r"[一-龥]", msg)
            and not re.search(r"[\r\n\t<>\\/@]|[0-9]{6,}|[A-Za-z0-9_-]{24,}", msg)):
        return msg
    return "订单下载失败，请检查网页登录状态后重试"


def _run_download(directory: Path, day: str, login: bytes = b"") -> None:
    try:
        result = subprocess.run(
            [_NODE, str(_SCRIPT), day, str(directory)], shell=False, timeout=600, input=login,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise ValueError("订单下载超时，请检查网页登录状态后重试") from None
    except OSError:
        raise ValueError("无法启动下载器，请检查 Node.js 是否已安装") from None
    if result.returncode or (directory / "error.txt").exists():
        raise ValueError(_error_message(directory))


class DownloadSession:
    """每个工作台有一个按需启动的下载器，浏览器会话只在运行期间保留。"""

    def __init__(self, *, mode="cart"):
        if mode not in ("cart", "rehearsal", "production","direct"):
            raise ValueError("未知的采购模式")
        self.mode = mode
        self.process = None

    def close(self):
        proc, self.process = self.process, None
        if proc is None:
            return
        with proc:
            try:
                proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def run(self, directory: Path, day: str, state: str = "未处理") -> None:
        if self.mode == "rehearsal":
            from .rehearsal import workbook
            workbook(directory, day)
        self._request(directory, day, state=state)

    def ship(self, document):
        if self.mode == "cart":
            raise ValueError("加购模式不允许同意或发货")
        if (document.get("paid") is not True or not document.get("receipt")
                or document.get("basis")!="receipt" or not document.get("references")
                or not document.get("digest")):
            raise ValueError("仅接受已核实的快驴订单成交凭据")
        with tempfile.TemporaryDirectory() as temp:
            self._request(Path(temp), document["day"], document)

    def status(self, document):
        return self._supplier_state(document)

    def inspect_state(self, document):
        """Read the exact order's current state without accepting it as shipped."""
        return self._supplier_state(dict(document, inspectState=True))

    def _supplier_state(self, document):
        if self.mode not in {"direct","production"} or document.get("basis")!="receipt":
            raise ValueError("查询需要已核实的订单号和成交依据")
        with tempfile.TemporaryDirectory() as temp:
            self._request(Path(temp), document["day"], query=document)
            path=Path(temp)/"status.json"
            if not path.is_file():
                raise ValueError("未收到商龙状态，禁止重发")
            result=json.loads(path.read_text("utf-8"))
            if result.get("order")!=document["order"] or result.get("day")!=document["day"]:
                raise ValueError("商龙查询单号或日期不符")
            return result["state"]

    def _request(self, directory, day, shipment=None, query=None, state=None):
        # 仅订单扫描响应“停止”。查询和发货必须等待原请求收尾，不能沿用扫描的撤销令牌。
        control = cancellation.current() if shipment is None and query is None else None
        if control:
            cancellation.check()
        if self.process is None or self.process.poll() is not None:
            self.close()
            if shipment:
                raise ValueError("登录窗口已退出，请人工核对已付款订单")
            script = _SCRIPT.with_name("rehearsal.cjs") if self.mode == "rehearsal" else _SCRIPT
            try:
                self.process = subprocess.Popen(
                    [_NODE, str(script), "--session", self.mode], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except OSError:
                raise ValueError("无法启动下载器，请检查 Node.js 是否已安装") from None
        proc = self.process
        finished = Event()
        deadline = monotonic() + _SESSION_TIMEOUT
        expired = False

        def interrupt():
            nonlocal expired
            while True:
                remaining = deadline - monotonic()
                if finished.wait(min(0.25, remaining) if control else remaining):
                    return
                if control and control.requested:
                    break
                if monotonic() >= deadline:
                    expired = True
                    break
            proc.kill()  # 只结束本次专用下载器，唤醒阻塞在管道上的扫描线程。

        watcher = Thread(target=interrupt, name="supplier-session-watch", daemon=True)
        watcher.start()
        try:
            request = json.dumps({"day": day, "dir": str(directory), "shipment": shipment, "query": query, "state": state})
            proc.stdin.write((request + "\n").encode("ascii"))
            proc.stdin.flush()
            result = proc.stdout.readline()
        except OSError:
            result = b""
        finally:
            finished.set()
            watcher.join()
        if control and control.requested:
            self.close()
            raise cancellation.Interrupted()
        if expired or result not in (b"ok\n", b"error\n"):
            self.close()
            if shipment is not None or query is not None:
                reason = "超时" if expired else "连接中断"
                raise ValueError(f"商龙{reason}，发货状态待核实，请只查询状态，不要重复提交")
            raise ValueError("订单下载超时，请核对商龙登录后重试" if expired else "下载器已退出，请重新点击下载")
        if result == b"error\n" or (directory / "error.txt").exists():
            raise ValueError(_error_message(directory))


def _manifest(data: bytes, today: str | None = None) -> tuple[str, dict[str, list[str]]]:
    try:
        doc = json.loads(data)
    except (ValueError, RecursionError):
        raise ValueError("无法读取下载清单") from None
    if (not isinstance(doc, dict) or not isinstance(doc.get("day"), str)
            or not isinstance(doc.get("pages"), list)):
        raise ValueError("下载清单格式错误")
    if today is not None and doc["day"] != today:
        raise ValueError("下载清单日期与今天不一致")
    if not doc["pages"]:
        raise ValueError("今天暂无未处理订单" if today else "分页文件没有订单")
    pages = {}
    for i, page in enumerate(doc["pages"], 1):
        # 文件名只由当前页码生成，不直接拼接清单中的路径。
        name = f"batch-{i}.xlsx"
        if not isinstance(page, dict) or page.get("file") != name or not isinstance(page.get("ids"), list):
            raise ValueError("下载清单的页码、文件名或订单列表有误")
        pages[name] = page["ids"]
    return doc["day"], pages


def _verify_pages(day: str, pages: dict[str, list[str]], read) -> list[OrderLine]:
    lines = []
    seen = set()
    for name, ids in pages.items():
        page = verify_download(BytesIO(read(name)), day, ids)
        page_ids = {line.order_id for line in page}
        if seen & page_ids:
            raise ValueError("不同页面含有重复订单，请重新核对网页列表")
        seen.update(page_ids)
        for line in page:
            lines.append(replace(line, row=len(lines) + 2))
    return lines


def load_batch(path: Path) -> list[OrderLine]:
    """仅读取原始 XLSX 或本程序保存的分页 ZIP，不解压到磁盘。"""
    path = Path(path)
    if path.suffix.lower() == ".xlsx":
        return load_orders(path)
    if path.suffix.lower() != ".zip":
        raise ValueError("请选择订货清单 XLSX 或分页 ZIP 文件")
    try:
        with ZipFile(path) as archive:
            names = archive.namelist()
            if len(set(names)) != len(names) or _MANIFEST not in names:
                raise ValueError("分页文件缺少清单或含重复文件")
            day, pages = _manifest(archive.read(_MANIFEST))
            if set(names) != {_MANIFEST, *pages}:
                raise ValueError("分页文件与下载清单不一致")
            return _verify_pages(day, pages, archive.read)
    except (BadZipFile, OSError, RuntimeError, KeyError, EOFError):
        raise ValueError("无法读取分页文件，请重新下载") from None


def _publish(folder: Path, stamp: str, files: dict[str, bytes], manifest: bytes) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    suffix = ".xlsx" if len(files) == 1 else ".zip"
    temp = tempfile.NamedTemporaryFile(dir=folder, suffix=".tmp", delete=False)
    staged = Path(temp.name)
    try:
        with temp:
            if suffix == ".xlsx":
                temp.write(files["batch-1.xlsx"])
            else:
                with ZipFile(temp, "w") as archive:
                    archive.writestr(_MANIFEST, manifest)
                    for name, data in files.items():
                        archive.writestr(name, data)
        # Windows 的 rename 和 POSIX 的 link 均不会替换已存在的目标。
        for i in count(1):
            extra = "" if i == 1 else f"-{i}"
            dest = folder / f"餐企订单-{stamp}{extra}{suffix}"
            try:
                if os.name == "nt":
                    staged.rename(dest)
                else:
                    os.link(staged, dest)
                return dest
            except FileExistsError:
                continue
    finally:
        staged.unlink(missing_ok=True)


def fetch_today(folder: Path, login: bytes = b"", *, session: DownloadSession | None = None) -> Path:
    """只接受本次运行在 UTC+8 当天生成并逐页验收通过的文件。"""
    day = datetime.now(_ZONE).date().isoformat()
    return fetch_day(folder,day,login,session=session,current=True)


def fetch_day(folder,day,login=b"",*,session=None,current=False,state="未处理"):
    """回填复查原单按订货日导出。普通扫描仍强制使用今天。"""
    if not re.fullmatch(r"\d{4}-\d\d-\d\d",day) or not current and (
            datetime.fromisoformat(day).date()>datetime.now(_ZONE).date()):
        raise ValueError("商龙原订单日期无效")
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp)
        if session is None:
            _run_download(directory, day, login)
        else:
            session.run(directory, day, state)
        try:
            manifest = (directory / _MANIFEST).read_bytes()
            _, pages = _manifest(manifest, day)
            if {p.name for p in directory.glob("batch-*.xlsx")} != set(pages):
                raise ValueError("下载文件与清单页数不一致，请重新下载")
            files = {name: (directory / name).read_bytes() for name in pages}
        except OSError:
            raise ValueError("未收到完整的下载清单和分页文件，请重新下载") from None
        _verify_pages(day, pages, files.__getitem__)
        now = datetime.now(_ZONE)
        if current and now.date().isoformat() != day:
            raise ValueError("下载期间已跨日，请重新下载今天的订单")
        try:
            return _publish(Path(folder), day+now.strftime("-%H%M%S"), files, manifest)
        except OSError:
            raise ValueError("订单已核对，但保存失败，请检查目标文件夹权限和磁盘空间") from None

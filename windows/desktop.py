"""Windows tray entry point. The web server is local to this instance."""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading

import workbench as app

TITLE = "快驴采购助手"
ROOT = app.ROOT
KERNEL = ctypes.WinDLL("kernel32", use_last_error=True)
KERNEL.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
KERNEL.CreateEventW.restype = wintypes.HANDLE
KERNEL.SetEvent.argtypes = [wintypes.HANDLE]
KERNEL.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
KERNEL.CloseHandle.argtypes = [wintypes.HANDLE]
KERNEL.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
KERNEL.CreateMutexW.restype = wintypes.HANDLE
NAME = "Local\\KuailvHelper.Desktop"


def message(text):
    ctypes.windll.user32.MessageBoxW(None, text, TITLE, 0x40)


def configure():
    os.environ["KUAILV_DESKTOP"] = "1"
    os.environ["PYSTRAY_BACKEND"] = "win32"
    os.environ.pop("NODE_OPTIONS", None)
    os.environ.pop("NODE_PATH", None)
    adb = str(ROOT / "adbutils" / "binaries" / "adb.exe")
    os.environ["KUAILV_ADB"] = os.environ["ADBUTILS_ADB_PATH"] = adb
    os.chdir(ROOT)


def self_test():
    # Isolated loopback checks, no supplier login or USB device operations.
    import adbutils
    import uiautomator2
    from purchase.download import DownloadSession, fetch_today
    from purchase.orders import load_orders
    from purchase.agent.model import PROMPTS
    from purchase.agent.packaging import parse_package
    from purchase.agent.receipt_reader import ReceiptReader
    from purchase.agent.orchestrator import DecisionLoop
    from purchase.agent.reconciliation import shipping_document
    from purchase.agent.replay import view
    from purchase.agent.audit import audit
    from purchase.agent.photos import comparison
    from importlib.resources import files

    assert files("uiautomator2").joinpath("assets/u2.apk").is_file()
    assert Path(adbutils.adb_path()).is_file()
    subprocess.run([os.environ["KUAILV_ADB"], "version"], timeout=12, check=True,
                   capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    assert (ROOT / "defaults" / "stores.json").is_file()
    assert (ROOT / "procurement-ui.js").is_file()
    assert parse_package("1kg×6袋/箱").convert("斤")==12
    for name in ("intent","observer","buyer","recovery","reviewer","reselect"):
        assert (PROMPTS/(name+".md")).read_text("utf-8").strip()
    with tempfile.TemporaryDirectory() as temp:
        app.DATA=Path(temp)
        os.environ["LOCALAPPDATA"]=temp
        desk=app.Home("interactive",None,None)
        try:
            html=desk.html()
            assert all(term in html for term in ("程序采购","智能体采购","自动采购","autoPurchase",
                                                  "智能体系统提示词","orderTable","购买记录","tracePanel",
                                                  "撤销本次采购","stopPurchase"))
            assert desk.dispatch("status",{})["purchase_engine"]=="program"
            assert desk.dispatch("purchase-engine",{"purchase_engine":"agent"})["purchase_engine"]=="agent"
            assert desk.dispatch("purchase-engine",{"purchase_engine":"program"})["purchase_engine"]=="program"
        finally:
            desk.scanner.close()
        session = DownloadSession(mode="rehearsal")
        try:
            assert len(load_orders(fetch_today(Path(temp), session=session))) == 2
        finally:
            session.close()


def launch(show, quit_event):
    import pystray
    from PIL import Image
    try:
        http = app.WorkbenchServer(("127.0.0.1", 8775), app.Handler)
    except OSError:
        http = app.WorkbenchServer(("127.0.0.1", 0), app.Handler)
    with http:
        desk = http.desk = app.Home("interactive", None, None)
        url = f"http://127.0.0.1:{http.server_port}/"

        def open_page():
            os.startfile(url)

        def stop():
            with desk.scanner.lock:
                if desk.scanner.state["running"]:
                    message("采购任务尚未结束，请先在工作台核对进度，完成后再退出。")
                    return
                desk.scanner.stopping = True
                desk.scanner.lock.notify_all()
            icon.stop()

        def listen():
            while True:
                if KERNEL.WaitForSingleObject(show, 200) == 0:
                    open_page()
                if KERNEL.WaitForSingleObject(quit_event, 0) == 0:
                    stop()
                    return

        def setup(icon):
            icon.visible = True
            threading.Thread(target=listen, daemon=True).start()
            if "--no-browser" not in sys.argv:
                open_page()

        icon = pystray.Icon("KuailvHelper", Image.open(ROOT / "app.ico"), TITLE,
                            pystray.Menu(pystray.MenuItem("打开采购助手", open_page, default=True),
                                         pystray.MenuItem("退出并停止定时扫描", stop)))
        server = threading.Thread(target=http.serve_forever, daemon=True)
        server.start()
        try:
            icon.run(setup)
        finally:
            http.shutdown()
            server.join()
            desk.scanner.close()


def main():
    configure()
    if "--self-test" in sys.argv:
        self_test()
        return
    handle = KERNEL.CreateMutexW(None, False, NAME)
    exists = ctypes.get_last_error() == 183
    if not handle:
        raise ctypes.WinError()
    show = KERNEL.CreateEventW(None, False, False, NAME + ".Show")
    quit_event = KERNEL.CreateEventW(None, False, False, NAME + ".Quit")
    try:
        if exists:
            KERNEL.SetEvent(quit_event if "--quit" in sys.argv else show)
        elif "--quit" not in sys.argv:
            folder = app.private_dir()
            folder.mkdir(parents=True, exist_ok=True)
            for name in ("addresses.json", "stores.json"):
                if not (folder / name).exists():
                    shutil.copyfile(ROOT / "defaults" / name, folder / name)
            launch(show, quit_event)
    finally:
        for obj in (show, quit_event, handle):
            KERNEL.CloseHandle(obj)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        if "--self-test" in sys.argv:
            import traceback
            with (Path(tempfile.gettempdir()) / "Kuailv-self-test.log").open("w", encoding="utf-8") as log:
                traceback.print_exc(file=log)
        else:
            message("启动失败，请检查安装文件和本机端口，或重新安装。\n" + type(exc).__name__)
        sys.exit(1)

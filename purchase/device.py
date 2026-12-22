"""USB 手机接口。只有在用户明确选择手机预览时才连接设备。"""

from __future__ import annotations

from dataclasses import dataclass, field
from threading import Event, Thread
from typing import Protocol
import time

from . import android, cancellation
from .android import PACKAGE, Node, Screen

Point = tuple[int, int]
_UI_READ_TIMEOUT = 20
_UI_CONNECT_TIMEOUT = 45


class Review(RuntimeError):
    """当前页面不能支持可靠的下一步操作。"""


@dataclass(frozen=True)
class Frame:
    page: Screen = field(repr=False)
    width: int
    height: int

    @property
    def nodes(self) -> tuple[Node, ...]:
        return self.page.nodes

    def contains(self, point: Point) -> bool:
        return 0 < point[0] < self.width and 0 < point[1] < self.height


class Device(Protocol):
    identity: str

    def capture(self) -> Frame: ...
    def image(self): ...
    def tap(self, point: Point) -> None: ...
    def back(self) -> None: ...
    def enter_query(self, text: str) -> None: ...
    def scroll(self, *, forward: bool) -> None: ...
    def settle(self) -> None: ...


class _IncompleteRead(Review):
    """控件或图片传输不完整，允许重新取一次完整画面。"""


class UsbDevice:
    """UIAutomator2 负责中文输入和层级读取。点击使用单次 ADB 命令，避免 RPC 自动重放。"""

    def __init__(self, adb: str | None = None):
        self._abandoned = False
        self.adb = android._executable(adb)
        self.identity = self._snapshot(self._serial)
        self._guard()
        try:
            import uiautomator2
        except ImportError:
            raise Review("请先安装 requirements.txt 中的安卓依赖") from None

        def connect():
            ui = uiautomator2.connect_usb(self.identity)
            return ui, ui.window_size()

        self.ui, (self.width, self.height) = self._ui_read(
            connect, "无法连接安卓界面服务，请检查 USB 调试授权并解锁手机", _UI_CONNECT_TIMEOUT)
        self._guard()

    def _ui_read(self, read, problem, timeout=None):
        # UIAutomator2 在部分 RPC 上默认等 300 秒。这里只包连接和读取，禁止放入点击或输入。
        # 超时或取消后整条连接作废，迟到的读数不能再参与定位，后台不会发出业务写操作。
        done = Event()
        result = []

        def run():
            try:
                result.append(read())
            except Exception:
                pass  # 原始错误可能含设备标识、输入框内容，统一由前台输出脱敏提示。
            finally:
                done.set()

        cancellation.check()
        deadline = time.monotonic() + (_UI_READ_TIMEOUT if timeout is None else timeout)
        Thread(target=run, name="usb-interface-read", daemon=True).start()
        try:
            while not done.wait(min(0.25, deadline - time.monotonic())):
                cancellation.check()
                if time.monotonic() >= deadline:
                    self._abandoned = True
                    raise Review("手机连接超时，已停止操作。请检查 USB、解锁手机，回到快驴后重试")
            cancellation.check()
        except cancellation.Interrupted:
            self._abandoned = True
            raise
        if not result:
            raise _IncompleteRead(problem)
        return result[0]

    def _serial(self) -> str:
        raw = android._read(self.adb, "-d", "get-serialno").decode("utf-8", "ignore").strip()
        if not raw or raw == "unknown" or any(c.isspace() for c in raw):
            raise Review("无法唯一识别 USB 手机")
        return raw

    def _guard(self) -> None:
        cancellation.check()
        if self._abandoned:
            raise Review("手机连接已超时或取消，请检查 USB 并重新连接")
        if self._serial() != self.identity:
            raise Review("USB 设备已变更，请重新预览")
        android._check_foreground(self.adb)

    def _snapshot(self, read):
        # 每次都重新核对 USB 身份与前台。只在读取时重试，不能套在 _input 或 _guard 上。
        try:
            return read()
        except (_IncompleteRead, android.TransportInterrupted):
            cancellation.check()
            self.settle()
            return read()

    def _hierarchy(self, *, with_size=False):
        def read():
            raw = self.ui.dump_hierarchy(compressed=False, root_in_active=True)
            return raw, self.ui.window_size() if with_size else None

        raw, size = self._ui_read(read, "无法读取安卓控件，请检查 USB 手机连接并保持快驴在前台")
        if not with_size and "<hierarchy" in raw and "<node" not in raw and "</hierarchy>" in raw:
            return Screen(PACKAGE, (), 0), size
        try:
            return android.parse_screen(raw), size
        except RuntimeError as exc:
            raise _IncompleteRead(str(exc)) from None

    def capture(self) -> Frame:
        return self._snapshot(self._capture)

    def _capture(self) -> Frame:
        self._guard()
        page, size = self._hierarchy(with_size=True)
        self._guard()
        if page.package != PACKAGE or tuple(size) != (self.width, self.height):
            raise Review("手机窗口或屏幕方向变化，请返回快驴后重试")
        if self.height <= self.width:
            raise Review("请保持手机竖屏")
        return Frame(page, self.width, self.height)

    def image(self):
        return self._snapshot(self._image)

    def _image(self):
        self._guard()
        raw = android._read(self.adb, "-s", self.identity, "exec-out", "screencap", "-p")
        self._guard()
        return self._bitmap(raw)

    def _bitmap(self, raw):
        from io import BytesIO
        from PIL import Image

        try:
            with Image.open(BytesIO(raw)) as bitmap:
                if bitmap.size != (self.width, self.height):
                    raise Review("画面尺寸变化，无法定位加号")
                return bitmap.convert("RGB")
        except OSError:
            raise _IncompleteRead("无法读取快驴页面图标") from None

    def observe(self):
        """连续取层级与截图，前后校验设备。空树只可用于视觉观察，不能直接点击。"""
        return self._snapshot(self._observe)

    def _observe(self):
        self._guard()
        page, _ = self._hierarchy()
        if page.package != PACKAGE or page.sensitive or self.width >= self.height:
            raise Review("请退出登录、验证或其他应用，保持快驴竖屏")
        png = android._read(self.adb, "-s", self.identity, "exec-out", "screencap", "-p")
        self._guard()
        return Frame(page, self.width, self.height), self._bitmap(png)

    def _input(self, *args: str) -> None:
        self._guard()
        cancellation.check()
        android._read(self.adb, "-s", self.identity, "shell", "input", *args)
        self.settle()

    def tap(self, point: Point) -> None:
        x, y = point
        if not (0 < x < self.width and 0 < y < self.height):
            raise Review("目标控件超出可见区域")
        self._input("tap", str(x), str(y))

    def back(self) -> None:
        self._input("keyevent", "KEYCODE_BACK")

    def submit_search(self) -> None:
        self._input("keyevent", "KEYCODE_SEARCH")

    def scroll(self, *, forward: bool) -> None:
        # 控制移动幅度，给下一屏保留重叠商品，避开顶部筛选区和底部结算区。
        x = str(self.width // 2)
        low, high = str(int(self.height * 0.73)), str(int(self.height * 0.42))
        start, end = (low, high) if forward else (high, low)
        self._input("swipe", x, start, x, end, "530")

    def enter_query(self, text: str) -> None:
        """Unicode 始终使用原生输入框，避免拼接 shell 命令或覆盖用户剪贴板。"""
        def locate():
            field = self.ui(packageName=PACKAGE, className="android.widget.EditText", focused=True)
            return field if field.count == 1 and not field.info.get("password") else None

        self._guard()
        field = self._ui_read(locate, "无法读取搜索框，请检查 USB 手机连接和快驴前台页面")
        if field is None:
            raise Review("无法唯一定位搜索输入框")
        self._guard()
        try:
            cancellation.check()
            field.set_text(text, timeout=2)
        except (Review, cancellation.Interrupted):
            raise
        except Exception:
            raise Review("输入中文搜索词失败，请检查手机上的搜索框") from None
        self.settle()

    def settle(self) -> None:
        time.sleep(0.5)

"""只读查看 Android 当前窗口。由工作流单独管理本机诊断与订单证据。"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path


PACKAGE = "com.sjst.xgfe.android.kmall"


@dataclass(frozen=True)
class Node:
    text: str = field(repr=False)
    bounds: tuple[int, int, int, int] = field(repr=False)
    kind: str = field(repr=False)
    enabled: bool = True
    selected: bool = False
    focused: bool = False
    clickable: bool = False
    resource_id: str = field(default="", repr=False)

    @property
    def center(self) -> tuple[int, int]:
        x1, y1, x2, y2 = self.bounds
        return (x1 + x2) // 2, (y1 + y2) // 2


@dataclass(frozen=True)
class Screen:
    package: str
    texts: tuple[str, ...] = field(repr=False)
    count: int
    nodes: tuple[Node, ...] = field(default=(), repr=False)
    tree: tuple = field(default=(), repr=False, compare=False)
    sensitive: bool = field(default=False, repr=False)


def _executable(adb: str | None) -> str:
    adb = adb or os.environ.get("KUAILV_ADB")
    if adb:
        explicit = shutil.which(adb)
        if explicit:
            return explicit
        raise RuntimeError("指定的 adb 不可用，请检查 adb 可执行文件路径。")
    found = shutil.which("adb")
    if found:
        return found
    roots = [Path(__file__).resolve().parents[1] / "tools"]
    for key in ("ANDROID_SDK_ROOT", "ANDROID_HOME"):
        if os.environ.get(key):
            roots.append(Path(os.environ[key]))
    if os.environ.get("LOCALAPPDATA"):
        roots.append(Path(os.environ["LOCALAPPDATA"]) / "Android" / "Sdk")
    roots.extend([Path.home() / "Android" / "Sdk", Path.home() / "Library" / "Android" / "sdk"])
    for root in roots:
        path = root / "platform-tools" / ("adb.exe" if os.name == "nt" else "adb")
        if path.is_file():
            return str(path)
    raise RuntimeError("未找到 adb，请将 Android SDK 平台工具放到项目的 tools/platform-tools 目录或加入 PATH。")


class TransportInterrupted(RuntimeError):
    """ADB 短时离线。调用方只可重读页面，不可重放输入命令。"""


def _read(executable: str, *args: str) -> bytes:
    # 不透传原始输出和异常，避免错误日志泄露设备序列号或当前窗口文字。
    # Capture to temp files instead of pipes: on Windows the long-lived adb server can inherit pipe
    # handles, making subprocess.run(timeout=...) block forever after killing a timed-out client.
    try:
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            try:
                result = subprocess.run(
                    [executable, *args],
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=err,
                    timeout=20,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except subprocess.TimeoutExpired:
                raise RuntimeError("手机连接超时，请检查 USB 和快驴前台，先核对当前页面再继续。") from None
            except OSError:
                raise RuntimeError("无法启动 adb，请检查平台工具路径和运行权限。") from None
            out.seek(0); stdout = out.read()
            err.seek(0); stderr = err.read()
            # Existing tests patch subprocess.run and return CompletedProcess with bytes in .stdout/.stderr.
            if not stdout and getattr(result, "stdout", None):
                stdout = result.stdout
            if not stderr and getattr(result, "stderr", None):
                stderr = result.stderr
    except RuntimeError:
        raise
    except OSError:
        raise RuntimeError("无法启动 adb，请检查平台工具路径和运行权限。") from None
    if result.returncode:
        if b"more than one" in stderr:
            raise RuntimeError("检测到多台 USB 设备，请只保留目标手机连接。")
        if b"unauthorized" in stderr:
            raise RuntimeError("请解锁手机并在手机端允许本机 USB 调试。")
        if any(reason in stderr.lower() for reason in
               (b"device offline", b"connection reset", b"transport error", b"error: closed")):
            raise TransportInterrupted("手机连接中断，请检查 USB 并解锁手机，返回快驴后重试。")
        raise RuntimeError("adb 读取失败，请检查手机连接、USB 调试授权及页面状态。")
    return stdout


def devices(adb: str | None = None) -> dict[str, str]:
    """返回设备序列号到 adb 状态的映射，仅供选择设备，不应用作报告。"""
    raw = _read(_executable(adb), "devices")
    _, sep, entries = raw.partition(b"List of devices attached")
    if not sep:
        raise RuntimeError("无法识别 adb 返回的设备列表，请检查平台工具版本。")
    result: dict[str, str] = {}
    for line in entries.decode("utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) >= 2:
            result[parts[0]] = parts[1]
    return result


def parse_screen(xml: str | bytes) -> Screen:
    """处理 UIAutomator 在 XML 前后附带的提示，跳过密码控件。"""
    if isinstance(xml, bytes):
        xml = xml.decode("utf-8", errors="replace")
    start, end = xml.find("<hierarchy"), xml.rfind("</hierarchy>")
    if start < 0 or end <= start:
        raise RuntimeError("无法读取界面层级，请解锁手机并保持页面静止后重试。")
    try:
        root = ET.fromstring(xml[start : end + len("</hierarchy>")])
    except ET.ParseError:
        raise RuntimeError("界面层级不完整，请等待页面稳定后重试。") from None
    nodes = list(root.iter("node"))
    if root.tag != "hierarchy" or not nodes:
        raise RuntimeError("当前页面没有可读取的控件，请检查是否允许读取界面。")
    package = nodes[0].get("package", "")
    if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", package, re.ASCII):
        package = ""
    texts: list[str] = []
    labels: list[Node] = []
    tree = []
    sensitive = False
    pending = [(n, -1) for n in reversed(root.findall("node"))]
    while pending:
        node, parent = pending.pop()
        if node.get("password", "").lower() == "true":
            sensitive = True
        if (node.get("password", "").lower() == "true"
                or node.get("visible-to-user", "").lower() == "false"
                or node.get("package", package) != package):
            continue
        pending.extend((child, len(tree)) for child in reversed(node.findall("node")))
        for key in ("text", "content-desc", "hint"):
            value = node.get(key, "").strip()
            if value:
                texts.append(value)
        label = node.get("text", "").strip() or node.get("content-desc", "").strip()
        bounds = re.fullmatch(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", node.get("bounds", ""))
        kind = node.get("class", "").rsplit(".", 1)[-1]
        clickable = node.get("clickable") == "true"
        resource = node.get("resource-id", "")
        tree.append((parent, kind, label, node.get("bounds", ""), clickable, resource))
        if (label or kind == "EditText") and bounds:
            x1, y1, x2, y2 = map(int, bounds.groups())
            if x1 < x2 and y1 < y2:
                labels.append(Node(
                    label, (x1, y1, x2, y2), kind,
                    enabled=node.get("enabled", "true") == "true",
                    selected=node.get("selected") == "true" or node.get("checked") == "true",
                    focused=node.get("focused") == "true",
                    clickable=clickable, resource_id=resource,
                ))
    return Screen(package, tuple(texts), len(nodes), tuple(labels), tuple(tree), sensitive)


def _check_foreground(executable: str) -> None:
    # -d 由 adb 强制限定唯一 USB 设备，同时排除无线连接和模拟器。
    raw = _read(executable, "-d", "shell", "dumpsys", "activity", "activities")
    packages = set()
    for line in raw.decode("utf-8", errors="replace").splitlines():
        match = re.match(r"\s*\*?\s*(?:mResumedActivity|topResumedActivity)\s*[:=](.*)", line)
        if not match:
            continue
        component = re.search(r"(?<![\w.])([A-Za-z_][\w.]*)/[.\w$]+", match[1])
        if component:
            packages.add(component[1])
    if packages != {PACKAGE}:
        raise RuntimeError("无法确认快驴是唯一前台应用，请在 USB 手机上全屏打开快驴后重试。")


def screen(adb: str | None = None) -> Screen:
    """仅读取唯一 USB 真机的快驴页面，前台发生变化时丢弃结果。"""
    executable = _executable(adb)
    _check_foreground(executable)
    command = ("uiautomator", "dump", "/dev/tty")
    raw = _read(executable, "-d", "shell", "-tt", *command)
    _check_foreground(executable)
    if b"</hierarchy>" not in raw:
        raw = _read(executable, "-d", "exec-out", *command)
        _check_foreground(executable)
    page = parse_screen(raw)
    if page.package != PACKAGE:
        raise RuntimeError("当前窗口不属于快驴，请关闭遮挡窗口后重试。")
    return page


_FEATURES = {
    "搜索": ("搜索", "搜商品", "搜一搜"),
    "切店": ("切换门店", "切换店铺", "选择门店", "切换收货地址", "选择收货地址"),
    "购物车": ("购物车", "去结算"),
    "规格": ("规格", "净含量", "包装规格"),
    "加购": ("加入购物车", "加购", "加入采购车"),
    "买过": ("买过", "常买", "历史采购", "再次购买", "曾购"),
    "缺货": ("缺货", "已售罄", "无货", "暂时售罄"),
}


def _normalized(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split()).casefold()


def diagnose(screen: Screen, store_names: list[str]) -> dict:
    """仅汇报调用方提供的门店名及固定关键词，不能据此确定当前选中的门店。"""
    texts = tuple(_normalized(text) for text in screen.texts)
    matches = []
    for name in dict.fromkeys(store_names):
        key = _normalized(name)
        if key and any(key in text for text in texts):
            matches.append(name)
    features = [
        label for label, words in _FEATURES.items()
        if any(word in text for text in texts for word in words)
    ]
    return {"package": screen.package, "count": screen.count, "store_matches": matches, "features": features}

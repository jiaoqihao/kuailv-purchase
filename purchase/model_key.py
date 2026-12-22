"""只在用户选择记住密钥时使用 Windows 当前账户的 DPAPI。"""

from contextlib import suppress
import ctypes
import os
from pathlib import Path
import re
import tempfile


_NAME = "deepseek-key.dpapi"
_KEY = re.compile(r"[A-Za-z0-9_.-]{12,200}")
_MAX_BYTES = 16384
_UNSUPPORTED = "当前系统不支持 Windows 本机密钥保护，请使用仅本次有效的密钥。"


def windows_supported() -> bool:
    return os.name == "nt" and hasattr(ctypes, "WinDLL")


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def _dpapi(data: bytes, *, protect: bool) -> bytes:
    # 不设置 CRYPTPROTECT_LOCAL_MACHINE，密文只供当前 Windows 账户使用。
    # 独立用途标识防止其他 DPAPI 凭据被误用为模型密钥。
    crypt = ctypes.WinDLL("crypt32")
    operation = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    pointer = ctypes.POINTER(_Blob)
    operation.argtypes = [pointer, ctypes.c_void_p, pointer, ctypes.c_void_p,
                          ctypes.c_void_p, ctypes.c_uint32, pointer]
    operation.restype = ctypes.c_int
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    purpose = b"KuailvHelper/DeepSeek/v1"
    context = ctypes.create_string_buffer(purpose)
    entropy = _Blob(len(purpose), ctypes.addressof(context))
    buffer = ctypes.create_string_buffer(data)
    source = _Blob(len(data), ctypes.addressof(buffer))
    output = _Blob()
    try:
        no_ui = 1  # CRYPTPROTECT_UI_FORBIDDEN
        ok = operation(ctypes.byref(source), None, ctypes.byref(entropy), None, None,
                       no_ui, ctypes.byref(output))
        if not ok or not output.data or not 0 < output.size <= _MAX_BYTES:
            raise OSError("DPAPI")
        return ctypes.string_at(output.data, output.size)
    finally:
        ctypes.memset(source.data, 0, source.size)
        if output.data:
            ctypes.memset(output.data, 0, output.size)
            free(output.data)


def load(root: Path) -> str:
    path = root / _NAME
    try:
        with path.open("rb") as stream:
            encrypted = stream.read(_MAX_BYTES + 1)
    except FileNotFoundError:
        return ""
    except OSError:
        raise ValueError("无法读取本机 DeepSeek 密钥，请检查文件权限。") from None
    if not windows_supported():
        raise ValueError(_UNSUPPORTED)
    try:
        if not 0 < len(encrypted) <= _MAX_BYTES:
            raise ValueError
        key = _dpapi(encrypted, protect=False).decode("ascii")
        if not _KEY.fullmatch(key):
            raise ValueError
        return key
    except (OSError, ValueError, AttributeError, ctypes.ArgumentError):
        raise ValueError("当前 Windows 账户无法解密本机 DeepSeek 密钥，请重新保存或清除。") from None


def save(root: Path, key: str) -> None:
    if not windows_supported():
        raise ValueError(_UNSUPPORTED)
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        raise ValueError("DeepSeek API Key 格式不正确。")
    temp = None
    try:
        raw = key.encode("ascii")
        encrypted = _dpapi(raw, protect=True)
        if not encrypted or raw in encrypted:
            raise ValueError
        root.mkdir(parents=True, exist_ok=True)
        # 仅在同一目录写密文，校验临时文件可解密后再原子替换。
        with tempfile.NamedTemporaryFile(dir=root, prefix=".deepseek-", delete=False) as stream:
            temp = Path(stream.name)
            stream.write(encrypted)
            stream.flush()
            os.fsync(stream.fileno())
            stream.seek(0)
            if _dpapi(stream.read(), protect=False) != raw:
                raise ValueError
        os.replace(temp, root / _NAME)
        temp = None
    except (OSError, ValueError, AttributeError, ctypes.ArgumentError):
        raise ValueError("无法加密保存本机 DeepSeek 密钥，请检查当前 Windows 账户和目录权限。") from None
    finally:
        if temp is not None:
            with suppress(OSError):
                temp.unlink(missing_ok=True)


def clear(root: Path) -> None:
    try:
        (root / _NAME).unlink(missing_ok=True)
    except OSError:
        raise ValueError("无法清除本机 DeepSeek 密钥，请检查文件权限。") from None

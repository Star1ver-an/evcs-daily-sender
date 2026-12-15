"""Per-user credentials. Windows DPAPI or owner-only Linux state files."""

import json
import os
from pathlib import Path
import stat

from agent_wechat import AgentWechat

_FILES = {"worker.dpapi": "worker.json", "wechat.dpapi": "wechat.json"}
_MAX_BYTES = 32768


def _check_private(st, *, folder=False):
    if folder:
        regular, mode = stat.S_ISDIR(st.st_mode), 0o700
    else:
        regular, mode = stat.S_ISREG(st.st_mode) and st.st_nlink == 1, 0o600
    if not regular or st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != mode:
        raise PermissionError("运行目录或文件的所有者、类型或权限不正确")


def directory():
    custom = os.environ.get("EVCS_DAILY_HOME")
    if custom is not None:
        path = Path(custom)
    elif os.name == "nt":
        path = Path(os.environ["LOCALAPPDATA"]) / "EVCS" / "DailySender"
    else:
        path = Path.home() / ".local" / "state" / "evcs-daily-sender"
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("运行目录应为绝对路径")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        if path.resolve(strict=True) != path:
            raise PermissionError("运行目录不能含符号链接")
        _check_private(path.lstat(), folder=True)
        for filename in ("worker.lock", "outbox.sqlite", "outbox.sqlite-wal", "outbox.sqlite-shm",
                         "outbox.sqlite-journal", *_FILES.values()):
            try:
                metadata = (path / filename).lstat()
            except FileNotFoundError:
                continue
            _check_private(metadata)
    elif os.name != "nt" or path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise PermissionError("不支持的系统或运行目录")
    return path


def config_path(name):
    if name not in _FILES:
        raise ValueError("未识别的配置文件")
    return directory() / (name if os.name == "nt" else _FILES[name])


def _dpapi(data, protect):
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("pointer", ctypes.c_void_p)]

    buf = ctypes.create_string_buffer(data)
    source, dest = Blob(len(data), ctypes.cast(buf, ctypes.c_void_p)), Blob()
    codec = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    if not codec(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(dest)):
        raise OSError("Windows 用户密钥保护失败")
    try:
        return ctypes.string_at(dest.pointer, dest.length)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dest.pointer))


def seal(name, settings):
    """Create only. An existing binding must never be reset by bootstrap."""
    path = config_path(name)
    data = json.dumps(settings, ensure_ascii=False).encode()
    blob = _dpapi(data, True) if os.name == "nt" else data
    if len(blob) > _MAX_BYTES or (os.name == "nt" and _dpapi(blob, False) != data):
        raise ValueError("配置过长或加密复核失败")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            if os.name == "posix":
                _check_private(os.fstat(f.fileno()))
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("配置字段重复")
    return obj


def unseal(name):
    path = config_path(name)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as f:
        if os.name == "posix":
            _check_private(os.fstat(f.fileno()))
        blob = f.read(_MAX_BYTES + 1)
    if len(blob) > _MAX_BYTES:
        raise ValueError("配置文件过长")
    result = json.loads(_dpapi(blob, False) if os.name == "nt" else blob, object_pairs_hook=_unique)
    if type(result) is not dict:
        raise ValueError("配置文件无效")
    return result


def client(*, live=False):
    d = unseal("wechat.dpapi")
    # Both the machine's worker and this individual account/group binding must opt in.
    return AgentWechat(d["token"], d["account"], d["thread"], own_username=d["own"], group_name=d["name"],
                       allow_daily_reports=live is True and d.get("allow_daily_reports") is True)

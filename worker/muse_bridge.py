"""Optional loopback status bridge. No external listener, forwarding or arbitrary jobs.

Create a private directory outside this checkout. Use a password manager to
generate an independent 32-byte random value (64 lowercase hexadecimal
characters) for each permitted operation. Keep originals in the credential
store. The init command takes them via hidden terminal prompts only.

    python -B worker/muse_bridge.py init /absolute/private/bridge.json
    python -B worker/muse_bridge.py serve /absolute/private/bridge.json

Append --with-recheck to BOTH commands for the second capability. Rotate
credentials by creating a new file and restarting with its path.
"""

from datetime import date
from hashlib import sha256
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import sys

import local_settings


ADDRESS = ("127.0.0.1", 6189)
_HEX = re.compile(r"[0-9a-f]{64}")
_STATES = frozenset(("accepted", "simulated", "failed", "uncertain", "awaiting_ack", "offline",
                     "stale", "disabled", "no_task", "unlinked", "before_window", "overdue", "unavailable"))
_ACTIONS = frozenset(("none", "poll", "reconcile", "cooldown", "limit", "blocked", "error"))
_FIELDS = frozenset(("date", "state", "retry_count", "checked_ms", "action"))
_HEADERS = frozenset(("host", "authorization", "accept", "connection", "content-type", "content-length",
                      "user-agent", "cache-control", "accept-encoding"))


def _digest(token):
    if type(token) is not str or not _HEX.fullmatch(token):
        raise ValueError("invalid key format")
    return sha256(token.encode("ascii")).hexdigest()


def _path_checks(path):
    source = Path(__file__).resolve().parent
    checkout = source.parent if source.name == "worker" and source.parent != source.parent.parent else source
    if (not path.is_absolute() or ".." in path.parts or path.parent.resolve(strict=True) != path.parent
            or path.is_relative_to(checkout)):
        raise PermissionError("private path required")
    if os.name == "posix":
        local_settings._check_private(path.parent.lstat(), folder=True)
    elif os.name != "nt" or path.is_symlink():
        raise PermissionError("invalid path")


def _verify_keys(keys, recheck):
    if (type(keys) is not dict or set(keys) not in ({"status"}, {"status", "recheck"})
            or any(type(d) is not str or not _HEX.fullmatch(d) for d in keys.values())
            or keys["status"] == keys.get("recheck") or (recheck and "recheck" not in keys)):
        raise ValueError("invalid capabilities")
    return keys if recheck else {"status": keys["status"]}


def initialize(path, recheck=False):
    from bootstrap import _private_input

    _path_checks(path)
    if path.exists():
        raise FileExistsError()
    keys = {"status": _digest(_private_input("查询专用随机值（64 位小写十六进制）"))}
    if recheck:
        keys["recheck"] = _digest(_private_input("独立重查随机值（64 位小写十六进制）"))
    data = json.dumps(_verify_keys(keys, recheck)).encode()
    if os.name == "nt":
        data = local_settings._dpapi(data, True)
    flags = os.O_WRONLY | os.O_EXCL | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, 0o600), "wb") as f:
        if os.name == "posix":
            local_settings._check_private(os.fstat(f.fileno()))
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def load(path, recheck=False):
    _path_checks(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as f:
        if os.name == "posix":
            local_settings._check_private(os.fstat(f.fileno()))
        raw = f.read(4097)
    if len(raw) > 4096:
        raise ValueError("invalid file")
    if os.name == "nt":
        raw = local_settings._dpapi(raw, False)
    return _verify_keys(json.loads(raw, object_pairs_hook=local_settings._unique), recheck)


def _inspect(retry):
    # Fail closed if a package with the same name shadows this checkout.
    import watchdog
    if Path(watchdog.__file__).resolve() != Path(__file__).resolve().with_name("watchdog.py"):
        raise ImportError()
    return watchdog.inspect_day(retry=retry)


def _public(value):
    if (type(value) is not dict or value.keys() != _FIELDS
            or type(value["date"]) is not str or date.fromisoformat(value["date"]).isoformat() != value["date"]
            or type(value["state"]) is not str or value["state"] not in _STATES
            or type(value["action"]) is not str or value["action"] not in _ACTIONS
            or type(value["retry_count"]) is not int or not 0 <= value["retry_count"] <= 2
            or type(value["checked_ms"]) is not int or not 0 < value["checked_ms"] < 10**14):
        raise ValueError("invalid status")
    return {field: value[field] for field in _FIELDS}


class Handler(BaseHTTPRequestHandler):
    timeout = 5
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _reply(self, status, value=None):
        self.close_connection = True
        body = json.dumps(value or {"error": "unavailable" if status >= 500 else "denied"},
                          separators=(",", ":")).encode()
        self.send_response_only(status)
        self.send_header("Connection", "close")
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error(self, code, *args, **kwargs):
        self._reply(405 if code == 501 else 400)

    def handle_expect_100(self):
        self._reply(417)
        return False

    def _handle(self, retry):
        line = b"POST /v1/recheck HTTP/1.1\r\n" if retry else b"GET /v1/status HTTP/1.1\r\n"
        if self.raw_requestline != line or self.headers.defects:
            return self._reply(400)
        headers = {}
        for key, value in self.headers.raw_items():
            name = key.lower()
            if (name not in _HEADERS or name in headers or len(value) > 512
                    or not value.isascii() or not value.isprintable()):
                return self._reply(400)
            headers[name] = value
        if (headers.get("host") != "127.0.0.1:6189"
                or headers.get("connection", "close").lower() not in ("close", "keep-alive")):
            return self._reply(400)
        secret = self.server.keys.get("recheck" if retry else "status")
        match = re.fullmatch(r"Bearer ([0-9a-f]{64})", headers.get("authorization", ""))
        if not secret or not match or not hmac.compare_digest(secret, _digest(match[1])):
            return self._reply(403)
        if retry and "content-length" not in headers:
            return self._reply(411)
        length = headers.get("content-length", "0")
        if length not in (("0", "2") if retry else ("0",)):
            return self._reply(413)
        if "content-type" in headers and headers["content-type"].lower() != "application/json":
            return self._reply(415)
        if length == "2" and ("content-type" not in headers or self.rfile.read(2) != b"{}"):
            return self._reply(400)
        try:
            result = _public(_inspect(retry))
        except Exception:
            return self._reply(503)
        self._reply(200, result)

    def do_GET(self):
        self._handle(False)

    def do_POST(self):
        self._handle(True)


class Bridge(HTTPServer):
    def __init__(self, keys):
        self.keys = keys
        super().__init__(ADDRESS, Handler)

    def handle_error(self, request, client_address):
        # Suppress handler traces, including failures due to client disconnects.
        pass


def main(argv):
    if (len(argv) not in (2, 3) or argv[0] not in ("init", "serve")
            or (len(argv) == 3 and argv[2] != "--with-recheck")):
        print("muse_bridge.py init|serve ABSOLUTE_PATH [--with-recheck]")
        return 2
    try:
        path, retry = Path(argv[1]), len(argv) == 3
        if argv[0] == "init":
            initialize(path, retry)
            print("已创建独立凭据摘要，尚未启动服务。")
        else:
            with Bridge(load(path, retry)) as service:
                service.serve_forever()
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception:
        print("配置或启动失败，请核对文件、权限和本机端口。")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

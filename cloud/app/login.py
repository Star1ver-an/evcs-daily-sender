"""Opt-in, local-only QR reauthentication for the already bound account."""

import base64
import json
import os
import re
import secrets
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
from collections import deque
from pathlib import Path
from zlib import crc32

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from observer import Reader, credentials, read_small, unique
from settings import PLAN

UID, PEER = 24362, 1000
SOCK = Path("/bridge/login.sock")
TOKEN = Path("/run/login/token")
TMP = Path("/tmp")
WX = "/usr/local/bin/wx"
QR_LIMIT = 256 * 1024
TIMEOUT, STABLE, INTERVAL = 240, 30, 2
ACTIVE = {"waiting", "scanned", "syncing"}
SESSION = re.compile(r"[0-9a-f]{32}")


def require(ok):
    if not ok:
        raise ValueError("invalid login request")


def parse(data):
    require(0 < len(data) < 256 and data.endswith(b"\n") and data.count(b"\n") == 1 and b"\r" not in data)
    obj = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    if obj == {"action": "start"}:
        return "start", None
    require(type(obj) is dict and set(obj) == {"action", "session"})
    require(obj["action"] in ("status", "cancel"))
    require(type(obj["session"]) is str and SESSION.fullmatch(obj["session"]))
    return obj["action"], obj["session"]


def qr_payload(path):
    """Only a complete, bounded PNG. Do not forward arbitrary CLI output or PNG metadata."""
    data = read_small(path, QR_LIMIT)
    require(data.startswith(b"\x89PNG\r\n\x1a\n"))
    output = bytearray(data[:8])
    pos, image = 8, False
    while pos + 12 <= len(data):
        size, tag = struct.unpack_from(">I4s", data, pos)
        end = pos + size + 12
        require(end <= len(data) and crc32(data[pos + 4:end - 4]) == int.from_bytes(data[end - 4:end], "big"))
        if pos == 8:
            require(tag == b"IHDR" and size == 13)
            width, height = struct.unpack_from(">II", data, pos + 8)
            require(0 < width == height <= 2048)
        else:
            require(tag != b"IHDR")
        if tag in (b"IHDR", b"PLTE", b"tRNS", b"IDAT", b"IEND"):
            output.extend(data[pos:end])
        else:
            require(tag[:1].islower())
        if tag == b"IDAT" and size:
            image = True
        if tag == b"IEND":
            require(image and size == 0 and end == len(data))
            return base64.b64encode(output).decode("ascii")
        pos = end
    raise ValueError("incomplete image")


def launch(path):
    meta = TOKEN.lstat()
    require(stat.S_ISREG(meta.st_mode) and meta.st_uid == UID and stat.S_IMODE(meta.st_mode) == 0o400)
    require(0 < meta.st_size <= 4097)
    # No user-supplied switches, environment, stdin, output streams, or shell.
    return subprocess.Popen(
        [WX, "--server", "http://127.0.0.1:6174", "--token-file", str(TOKEN), "--account",
         PLAN.account, "--json", "auth", "login", "--strategy", "qr", "--qr-refresh", "manual",
         "--timeout", str(TIMEOUT), "--qr-output", str(path)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        shell=False, close_fds=True, umask=0o077, cwd=path.parent,
        # The unprivileged UID has no passwd home. Resolve all CLI state inside this QR's tmpfs.
        env={"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
             "XDG_CONFIG_HOME": str(path.parent), "XDG_DATA_HOME": str(path.parent)},
    )


class Login:
    """All mutations, CLI supervision and probes run in one server loop."""

    def __init__(self):
        self.target = credentials()["target"]  # permit token rotation, never a changed binding
        self.starts = deque()
        self.session = self.proc = self.folder = self.qr = None
        self.state = "expired"

    def probe(self):
        cfg = credentials()
        if cfg["target"] != self.target or cfg["account"] != PLAN.account:
            return "mismatch"
        require(cfg["expiry"] > time.time())
        account = Reader(cfg).get("")
        if account.get("id") != PLAN.account:
            return "mismatch"
        owner = account.get("ownUsername")
        if owner and owner != cfg["own"]:
            return "mismatch"
        disconnected = account.get("connection") in ("offline", "disconnected")
        if account.get("authenticated") is True:
            if disconnected:
                return "disconnected"
            if (owner == cfg["own"] and account.get("connection") == "online"
                    and account.get("profileRecoveryPending") is False
                    and account.get("incomingTransport") in ("native_push", "heartbeat_polling")):
                return "online"
            return "syncing"
        require(account.get("authenticated") is False)
        if account.get("loginStatus") == "scanned":
            return "scanned"
        require(owner == cfg["own"] and disconnected and account.get("profileRecoveryPending") is False)
        return "offline"

    def close(self):
        try:
            if self.proc is not None and self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=2)
        finally:
            self.proc = self.qr = None
            if self.folder is not None:
                self.folder.cleanup()
                self.folder = None

    def finish(self, state):
        self.state = state
        self.close()

    def start(self):
        now = time.monotonic()
        while self.starts and now - self.starts[0] >= 300:
            self.starts.popleft()
        if (self.state in ACTIVE or len(self.starts) >= 3 or
                (self.starts and now - self.starts[-1] < 15)):
            return {"state": "busy"}
        self.starts.append(now)
        current = self.probe()
        if current in ("online", "mismatch"):
            return {"state": current}
        if current != "offline":
            return {"state": "busy"}
        self.session = secrets.token_hex(16)
        self.started = time.monotonic()
        self.until = self.started + TIMEOUT
        self.expires_ms = int((time.time() + TIMEOUT) * 1000)
        self.next_probe = self.started + INTERVAL
        self.last_good = self.since = self.disconnected_since = None
        self.state = "waiting"
        try:
            self.folder = tempfile.TemporaryDirectory(prefix="wx-qr-", dir=TMP)
            path = Path(self.folder.name) / (secrets.token_hex(16) + ".png")
            self.proc = launch(path)
            # The start response must contain a complete image, never a partially
            # written file. The CLI may still be writing it when the path appears.
            for _ in range(120):
                if self.proc.poll() is not None or time.monotonic() >= self.started + 12:
                    break
                try:
                    self.qr = qr_payload(path)
                except (OSError, ValueError):
                    time.sleep(0.1)
                    continue
                path.unlink()
                self.tick()
                return self.snapshot()
            self.finish("failed")
        except Exception:
            self.finish("failed")
        return self.snapshot()

    def tick(self):
        if self.state not in ACTIVE:
            return
        now = time.monotonic()
        if now >= self.until:
            return self.finish("expired")
        rc = self.proc.poll()
        if rc is not None and self.state != "syncing":
            if rc != 0:
                return self.finish("failed")
            self.state, self.qr = "syncing", None
        if now < self.next_probe:
            return
        try:
            observed = self.probe()
        except Exception:
            # An unreadable account is not evidence of a successful login.
            return self.finish("failed")
        now = time.monotonic()
        self.next_probe = now + INTERVAL
        if now >= self.until:
            return self.finish("expired")
        if observed == "mismatch":
            return self.finish("mismatch")
        if self.state == "syncing" and observed in ("offline", "disconnected"):
            if self.disconnected_since is None:
                self.disconnected_since = now
            elif now - self.disconnected_since >= 6:
                return self.finish("failed")
        else:
            self.disconnected_since = None
        if observed in ("online", "syncing"):
            self.state, self.qr = "syncing", None
        elif observed == "scanned" and self.state == "waiting":
            self.state, self.qr = "scanned", None
        if observed != "online":
            self.last_good = self.since = None
            return
        if self.last_good is None or now - self.last_good > 3 * INTERVAL:
            self.since = now
        self.last_good = now
        if now - self.since >= STABLE:
            self.finish("online")

    def snapshot(self):
        result = {"state": self.state}
        if self.state in ACTIVE:
            result.update(session=self.session, expiresMs=self.expires_ms)
            if self.state == "waiting":
                result["qr"] = self.qr
        return result

    def request(self, data):
        action, session = parse(data)
        if action == "start":
            return self.start()
        if not self.session or not secrets.compare_digest(session, self.session):
            return {"state": "expired"}
        if action == "cancel":
            if self.state in ACTIVE:
                self.finish("cancelled")
        else:
            self.tick()
        return self.snapshot()


def receive(conn):
    raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
    require(struct.unpack("iII", raw)[1] == PEER)
    end = time.monotonic() + 2
    data = b""
    while len(data) < 256:
        conn.settimeout(max(0.001, end - time.monotonic()))
        chunk = conn.recv(256 - len(data))
        require(time.monotonic() <= end)
        if not chunk:
            return data
        data += chunk
    raise ValueError("frame too large")


def handle(conn, login):
    try:
        reply = login.request(receive(conn))
    except Exception:
        reply = {"state": "failed"}
    try:
        conn.settimeout(2)
        conn.sendall((json.dumps(reply, separators=(",", ":")) + "\n").encode("ascii"))
    except OSError:
        pass


def bind(server):
    directory = SOCK.parent.lstat()
    require(stat.S_ISDIR(directory.st_mode) and directory.st_uid == UID and directory.st_gid == PEER
            and stat.S_IMODE(directory.st_mode) == 0o2750)
    try:
        previous = SOCK.lstat()
    except FileNotFoundError:
        pass
    else:
        require(stat.S_ISSOCK(previous.st_mode) and previous.st_uid == UID)
        SOCK.unlink()
    server.bind(str(SOCK))
    SOCK.chmod(0o660)
    meta = SOCK.lstat()
    require(stat.S_ISSOCK(meta.st_mode) and meta.st_uid == UID and meta.st_gid == PEER
            and stat.S_IMODE(meta.st_mode) == 0o660)
    server.listen(4)
    server.settimeout(0.5)


def serve():
    import fcntl

    require(os.environ.get("EVCS_WECHAT_LOGIN") == "1" and os.getuid() == UID)
    require(os.statvfs("/").f_flag & os.ST_RDONLY)
    require(any(line.split()[1:3] == [str(TMP), "tmpfs"]
                for line in Path("/proc/self/mounts").read_text().splitlines()))
    lock = os.open(SOCK.parent, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        login = Login()
        with socket.socket(socket.AF_UNIX) as server:
            bind(server)
            try:
                while True:
                    login.tick()  # owner disappearance must not leave a QR or child behind
                    try:
                        conn, _ = server.accept()
                    except TimeoutError:
                        continue
                    with conn:
                        handle(conn, login)
            finally:
                login.close()
                SOCK.unlink(missing_ok=True)
    finally:
        os.close(lock)


def shutdown(*_):
    raise SystemExit(0)


if __name__ == "__main__":
    try:
        require(sys.argv[1:] == ["serve"])
        os.umask(0o077)
        signal.signal(signal.SIGTERM, shutdown)
        signal.signal(signal.SIGINT, shutdown)
        serve()
    except Exception:
        # Never log a QR, identifier, credential, command or upstream exception.
        raise SystemExit(1) from None

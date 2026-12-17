"""Confirm one preview for a saved room. The peer cannot supply text or a thread ID."""

import json
import os
import re
import signal
import socket
import sqlite3
import stat
import struct
import sys
import time
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import managed
from agent_wechat import AgentWechat, AgentWechatError
from daily_sender import BEIJING, review
from delivery import ACTIVE, Journal, digest
from settings import PLAN, cutoff
from trial_source import read_snapshot

HOME = Path("/records")
SOCK = Path("/bridge/manual.sock")
BINDING = Path("/run/secrets/binding.json")
UID, PEER = 24362, 1000
ROOM = PLAN.room
EXPIRY = PLAN.expiry
START = PLAN.start
END = PLAN.end


def reserved(now, day, plan=None):
    if plan is not None:
        end = plan.cutoff(day)
        return end is not None and now < end
    return PLAN.scheduled and PLAN.covers(day) and now < cutoff(day)


HASH = re.compile(r"[a-f0-9]{64}")
MAX_ATTEMPT = 999_999_999
# A save may contain 20 names and the primary name, each up to 64 Unicode
# characters (12 ASCII bytes each in JSON surrogate-pair form).
MAX_FRAME = 24 * 1024
CHECK_TEXT = "【微信日报自检】这是一条测试消息，用于确认群消息发送正常。"
CHECK_COOLDOWN = 15
REQUEST_ID = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}")


def require(ok):
    if not ok:
        raise ValueError("invalid manual test")


def restrict(event, args):
    if event == "socket.connect" and args[1] not in (("127.0.0.1", 3011), ("127.0.0.1", 6174)):
        raise PermissionError("loopback only")
    if event == "socket.bind" and (args[1] != str(SOCK) or args[0].family != socket.AF_UNIX):
        raise PermissionError("private socket only")
    if event in ("subprocess.Popen", "os.system"):
        raise PermissionError("not permitted")


def unique(pairs):
    value = dict(pairs)
    require(len(value) == len(pairs))
    return value


def clock():
    return datetime.now(BEIJING)


def available(now, day):
    return (
        PLAN.manual
        and PLAN.start <= now
        and (PLAN.end is None or now < PLAN.end)
        and day < now.date()
    )


def allowed(now, day, expires):
    remaining = expires - int(now.timestamp() * 1000)
    return available(now, day) and 0 < remaining <= 310000


def decode_frame(data):
    require(
        0 < len(data) < MAX_FRAME
        and data.endswith(b"\n")
        and data.count(b"\n") == 1
        and b"\r" not in data
    )
    request = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    require(type(request) is dict and (len(data) < 512 or request.get("action") == "saveCloud"))
    return request


def revision(value):
    return type(value) is int and 1 <= value <= 9_007_199_254_740_991


def parse_report(request):
    require(type(request.get("date")) is str)
    day = date.fromisoformat(request["date"])
    require(day.isoformat() == request["date"])
    if set(request) == {"action", "date"} and request["action"] == "inspect":
        return day, None, None, None
    attempt = request.get("attempt", 1)
    fields = {"date", "hash", "expires"}
    if "attempt" in request:
        require(PLAN.continuous and type(attempt) is int and 2 <= attempt <= MAX_ATTEMPT)
        fields.add("attempt")
    require(
        set(request) == fields
        and type(request["expires"]) is int
        and type(request["hash"]) is str
        and HASH.fullmatch(request["hash"])
    )
    return day, request["hash"], request["expires"], attempt


def key_for(day, target, attempt=1):
    require(type(attempt) is int and 1 <= attempt <= MAX_ATTEMPT)
    base = f"evcs:daily:{day.isoformat()}:{target}"
    return base if attempt == 1 else f"{base}:repeat:{attempt}"


def attempt_for(key, base):
    if key == base:
        return 1
    if key.startswith(base + ":repeat:"):
        suffix = key[len(base + ":repeat:") :]
        if re.fullmatch(r"[1-9][0-9]{0,8}", suffix) and int(suffix) >= 2:
            return int(suffix)
    return None


class ManualHub(AgentWechat):
    def __init__(self, config, plan=None):
        room = ROOM if plan is None else plan.group_name
        require(
            config["name"] == room
            and (plan is None or config["target"] == plan.target)
            and config["account"] == PLAN.account
            and type(config["expiry"]) is int
            and PLAN.accepts_expiry(config["expiry"], clock())
        )
        super().__init__(
            config["token"],
            config["account"],
            config["thread"],
            own_username=config["own"],
            group_name=room,
        )
        require(config["target"] == self.binding_hash())
        self.expiry = config["expiry"]
        self.permit = None

    def check_target(self):
        super().check_target()
        g = self._request("/groups/" + quote(self._thread, safe=""))
        if (
            not g
            or g.get("id") != self._thread
            or g.get("roomId") != self._thread
            or g.get("displayName") != self.group_name
            or g.get("name") != self.group_name
            or g.get("isInGroup") is not True
            or g.get("accountId", self._account) != self._account
        ):
            raise AgentWechatError("room changed")

    def target_hash(self):
        if self.permit is None or not self.permit[2]():
            raise AgentWechatError("locked")
        return self.binding_hash()

    def send_text(self, text, key, *, valid):
        if not self.permit:
            raise AgentWechatError("locked")
        day, expected, authorized, attempt = self.permit
        if (
            valid is not authorized
            or key != key_for(day, self.binding_hash(), attempt)
            or digest(text) != expected
            or not text.startswith(f"{day.month}月{day.day}日运营日报\n")
            or not valid()
        ):
            raise AgentWechatError("locked")
        return super().send_text(text, key, valid=valid)


class CheckHub(ManualHub):
    """Only the fixed self-check text is allowed, independently of report permissions."""

    def send_text(self, text, key, *, valid):
        if not self.permit or self.permit != (key, CHECK_TEXT, valid) or text != CHECK_TEXT or not valid():
            raise AgentWechatError("locked")
        return AgentWechat.send_text(self, text, key, valid=valid)


def base_config():
    meta = BINDING.lstat()
    require(
        stat.S_ISREG(meta.st_mode)
        and meta.st_uid == UID
        and stat.S_IMODE(meta.st_mode) == 0o400
        and meta.st_size <= 16384
    )
    return json.loads(BINDING.read_bytes(), object_pairs_hook=unique)


def client():
    return ManualHub(base_config())


def scheduled(path, key):
    # Opening the scheduler's database must never create it or take ownership of its receipts.
    require(stat.S_ISREG(path.lstat().st_mode))
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        require(not db.execute(
            "SELECT 1 FROM deliveries WHERE business_key GLOB ? LIMIT 1", (key + ":*",)
        ).fetchone())
        return db.execute(
            "SELECT status,content_hash,receipt FROM deliveries WHERE business_key=?", (key,)
        ).fetchone()


def state(row, expected):
    status, content, receipt = row
    if not isinstance(content, str) or not HASH.fullmatch(content):
        return "uncertain"
    if content != expected:
        return "changed"
    if status in ("failed", "cancelled"):
        return "failed"
    if status in ("queued", "submitting"):
        return "pending"
    if (
        status == "accepted"
        and isinstance(receipt, str)
        and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", receipt)
    ):
        return "accepted"
    return "uncertain"


def self_check(cfg, plan, request_id, path):
    """Caller owns the shared plan lock. A distinct ledger keeps tests out of daily history."""
    hub = CheckHub(plan.config(cfg), plan)
    prefix = f"evcs:cloud-test:{request_id}:"
    key = f"{prefix}{plan.revision}:{plan.target}"
    started = clock().timestamp()

    def valid():
        now = clock().timestamp()
        return started <= now < min(started + 20, hub.expiry)

    with closing(Journal(path)) as journal:
        journal.db.execute("PRAGMA trusted_schema=OFF")
        journal.db.execute("PRAGMA synchronous=FULL")
        previous = journal.db.execute(
            "SELECT business_key FROM deliveries WHERE business_key GLOB ?", (prefix + "*:" + plan.target,)
        ).fetchall()
        if previous and previous != [(key,)]:
            return {"state": "blocked", "code": "stale"}
        if not previous:
            recent = journal.db.execute(
                "SELECT 1 FROM deliveries WHERE created > ? AND business_key GLOB ? LIMIT 1",
                (int(started) - CHECK_COOLDOWN, "*:" + plan.target),
            ).fetchone()
            if recent:
                return {"state": "blocked", "code": "cooldown"}
            hub.permit = key, CHECK_TEXT, valid
            try:
                journal.submit_once(hub, key, CHECK_TEXT, valid=valid)
            except AgentWechatError:
                if not journal.read(key):
                    return {"state": "blocked", "code": "offline"}
            finally:
                hub.permit = None
        # A lost response authorizes only lookups using this original key, including on restart.
        row = journal.read(key)
        if not row or row[1] != digest(CHECK_TEXT):
            return {"state": "uncertain"}
        for delay in (0, 0.4, 0.8):
            if row[0] not in ACTIVE or not valid():
                break
            if delay:
                time.sleep(delay)
            try:
                journal.reconcile(hub, key)
            except AgentWechatError:
                return {"state": "uncertain"}
            row = journal.read(key)
        return {"state": state(row, digest(CHECK_TEXT))}


class Bridge:
    def __init__(self, hub, journal, outbox, cfg=None):
        self.hub, self.journal, self.outbox = hub, journal, outbox
        self.cfg = cfg
        self.base_target = hub.binding_hash()
        self.cursor = ""

    def refresh(self, cfg):
        hub = ManualHub(cfg)
        require(hub.binding_hash() == self.base_target)
        self.cfg, self.hub = cfg, hub

    def original(self, key, expected):
        row = self.journal.read(key)
        if row[0] in ACTIVE and row[1] == expected:
            try:
                self.journal.reconcile(self.hub, key)
            except AgentWechatError:
                return "uncertain"
            row = self.journal.read(key)
        return state(row, expected)

    def history(self, base):
        # A scheduled or a manual first delivery, followed by contiguous, manual-only repeats.
        # Read the full day, independently of the observer's bounded history projection.
        auto = scheduled(self.outbox, base)
        rows = [auto] if auto else []
        for key, status, content, receipt in self.journal.db.execute(
            """SELECT business_key,status,content_hash,receipt FROM deliveries
            WHERE business_key=? OR business_key GLOB ? ORDER BY length(business_key),business_key""",
            (base, base + ":*"),
        ):
            require(attempt_for(key, base) == len(rows) + 1)
            rows.append((status, content, receipt))
        require(all(state(row, row[1]) == "accepted" for row in rows[:-1]))
        return auto, rows

    def inspect(self, day, now, plan=None):
        # Preview is read-only: do not reconcile, touch the journal or fetch a message.
        if not PLAN.continuous or not available(now, day) or now.timestamp() >= self.hub.expiry:
            return {"state": "blocked", "attempt": 0}
        try:
            _, rows = self.history(key_for(day, self.hub.binding_hash()))
        except (OSError, sqlite3.Error, ValueError):
            return {"state": "uncertain", "attempt": 0}
        status = state(rows[-1], rows[-1][1]) if rows else "new"
        if reserved(now, day, plan):
            status = "reserved"
        return {"state": status, "attempt": len(rows)}

    def confirm(self, data):
        request = decode_frame(data)
        if not managed.enabled():
            return self.report(request)
        require(PLAN.continuous and self.cfg is not None)
        action = request.get("action")
        if action == "saveCloud":
            require(set(request) == {"action", "plan"})
            body = request["plan"]
            with managed.lock():
                # A pre-multi-room client cannot show or confirm dropping other recipients.
                if type(body) is dict and "groupNames" not in body:
                    if len(managed.load(self.cfg).public()["groupNames"]) > 1:
                        return {"state": "blocked", "code": "stale"}
                now = clock()
                plan = managed.save(self.cfg, body, now)
                return {"state": "saved", "plan": plan.public(), "nextMs": plan.next_ms(now)}
        group_index = request.pop("groupIndex", 0)
        require(type(group_index) is int and 0 <= group_index < 20)
        if action == "testCloud":
            require(set(request) == {"action", "revision", "requestId"})
            require(type(request["requestId"]) is str and REQUEST_ID.fullmatch(request["requestId"]))
            version = request["revision"]
        else:
            version = request.pop("planRevision", None)
        require(revision(version))
        with managed.lock():
            plan = managed.load(self.cfg)
            if version != plan.revision:
                return {"state": "blocked", "code": "stale"}
            plan = plan.for_room(group_index)
            if action == "testCloud":
                return self_check(self.cfg, plan, request["requestId"], self.outbox.with_name("cloud-tests.sqlite"))
            self.hub = ManualHub(plan.config(self.cfg), plan)
            return self.report(request, plan)

    def report(self, request, plan=None):
        day, expected, expires, attempt = parse_report(request)
        now = clock()
        if attempt is None:
            return self.inspect(day, now, plan)
        require(allowed(now, day, expires))
        if reserved(now, day, plan):
            return "reserved"
        target = self.hub.binding_hash()
        base = key_for(day, target)
        key = key_for(day, target, attempt)
        try:
            auto, rows = self.history(base)
        except ValueError:
            return "uncertain"
        if attempt <= len(rows):
            if attempt == 1 and auto:
                return state(auto, expected)
            return self.original(key, expected)
        require(attempt == len(rows) + 1)
        if rows:
            previous = state(rows[-1], rows[-1][1])
            if previous != "accepted":
                return previous

        report = read_snapshot(day, preview=True)
        candidate = review(report, day, preview=True)
        require(candidate.day == day.isoformat() and report["text"] == candidate.text)
        text = candidate.text
        if digest(text) != expected:
            return "changed"

        def valid():
            now = clock()
            current_auto, current = self.history(base)
            return (
                allowed(now, day, expires)
                and not reserved(now, day, plan)
                and now.timestamp() < self.hub.expiry
                and abs(now.timestamp() * 1000 - report["asOfMs"]) <= 90000
                and current_auto == auto
                and current[: attempt - 1] == rows
                and len(current) <= attempt
            )

        require(valid())
        self.hub.permit = day, expected, valid, attempt
        try:
            self.journal.submit_once(self.hub, key, text, valid)
        except AgentWechatError:
            if not self.journal.read(key):
                return "blocked"
        finally:
            self.hub.permit = None
        # Includes a lost POST response. Only the original idempotency key can be looked up.
        return self.original(key, expected)

    def poll(self):
        if managed.enabled():
            with managed.lock():
                plan = managed.load(self.cfg)
                views = (plan.for_room(i) for i in range(len(plan.public()["groupNames"])))
                self.poll_current({view.target: view for view in views})
        else:
            self.poll_current({self.hub.binding_hash(): None})

    def poll_current(self, rooms):
        # One lookup per interval, including after a restart. Never resubmit an unresolved row.
        now = clock()
        if now < PLAN.start or (PLAN.end and now >= PLAN.end + timedelta(minutes=10)):
            return
        # Keep the single lookup budget across every configured room. The selected
        # row's target, not the last active UI tab, determines receipt validation.
        scope = " OR ".join("business_key GLOB ?" for _ in rooms)
        patterns = ["evcs:daily:*:" + target + "*" for target in rooms]
        row = self.journal.db.execute(
            f"""SELECT business_key,content_hash FROM deliveries
            WHERE status IN ('queued','submitting','unconfirmed') AND created >= ?
            AND ({scope}) ORDER BY business_key <= ?, business_key LIMIT 1""",
            (int(now.timestamp()) - 600, *patterns, self.cursor),
        ).fetchone()
        if row:
            self.cursor, content = row
            try:
                fields = self.cursor.split(":")
                day = date.fromisoformat(fields[2])
                view = rooms[fields[3]]
            except (IndexError, KeyError, ValueError):
                return
            if view is not None:
                self.hub = ManualHub(view.config(self.cfg), view)
            attempt = attempt_for(self.cursor, key_for(day, self.hub.binding_hash()))
            if attempt and day < now.date():
                self.original(self.cursor, content)


def receive(conn):
    raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
    require(struct.unpack("iII", raw)[1] == PEER)
    # The platform half-closes after its single line. Do not act on a partial or multi-line frame.
    end = time.monotonic() + 2
    data = b""
    while len(data) < MAX_FRAME:
        conn.settimeout(max(0.001, end - time.monotonic()))
        chunk = conn.recv(MAX_FRAME - len(data))
        require(time.monotonic() <= end)
        if not chunk:
            return data
        data += chunk
    raise ValueError("frame too large")


def handle(conn, bridge):
    try:
        result = bridge.confirm(receive(conn))
    except managed.PlanError as exc:
        result = {"state": "blocked", "code": exc.code}
    except sqlite3.Error:
        result = "uncertain"
    except Exception:
        result = "blocked"
    try:
        conn.settimeout(1)
        payload = result if isinstance(result, dict) else {"state": result}
        conn.sendall((json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
    except OSError:
        pass


def bind(server):
    directory = SOCK.parent.lstat()
    require(
        stat.S_ISDIR(directory.st_mode)
        and directory.st_gid == PEER
        and directory.st_mode & stat.S_ISGID
    )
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
    require(
        stat.S_ISSOCK(meta.st_mode)
        and meta.st_uid == UID
        and meta.st_gid == PEER
        and stat.S_IMODE(meta.st_mode) == 0o660
    )
    server.listen(4)
    server.settimeout(2)


def serve():
    import fcntl

    require(PLAN.manual)
    cfg = base_config()
    hub = ManualHub(cfg)
    with (HOME / "manual-web.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with (
            closing(Journal(HOME / "manual-web.sqlite")) as journal,
            socket.socket(socket.AF_UNIX) as server,
        ):
            journal.db.execute("PRAGMA trusted_schema=OFF")
            journal.db.execute("PRAGMA synchronous=FULL")
            bridge = Bridge(hub, journal, HOME / "outbox.sqlite", cfg)
            bind(server)
            next_poll = 0
            print('{"manual":"listening"}', flush=True)
            while True:
                signal.alarm(75)
                if time.monotonic() >= next_poll:
                    next_poll = time.monotonic() + 30
                    bridge.refresh(base_config())
                    try:
                        bridge.poll()
                    except managed.PlanError:
                        print('{"manual":"plan_unavailable"}', flush=True)
                try:
                    conn, _ = server.accept()
                except TimeoutError:
                    continue
                with conn:
                    bridge.refresh(base_config())
                    handle(conn, bridge)


if __name__ == "__main__":
    try:
        os.umask(0o077)
        sys.addaudithook(restrict)
        require(
            sys.argv[1:] == ["serve"]
            and os.getuid() == UID
            and os.statvfs("/").f_flag & os.ST_RDONLY
        )
        serve()
    except Exception as exc:
        print(json.dumps({"manual": type(exc).__name__}), flush=True)
        raise SystemExit(1)

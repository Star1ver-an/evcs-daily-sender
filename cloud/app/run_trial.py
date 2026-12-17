"""Scheduled reporting to one verified group. No arbitrary message input."""

import fcntl
import json
import os
import signal
import sqlite3
import stat
import sys
import threading
import time
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote


def restrict(event, args):
    if event == "socket.connect" and args[1] not in (("127.0.0.1", 3011), ("127.0.0.1", 6174)):
        raise PermissionError("loopback only")
    if event in ("socket.bind", "subprocess.Popen", "os.system"):
        raise PermissionError("outbound only")


sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent_wechat import AgentWechat, AgentWechatError
from daily_sender import BEIJING, business_day, review
from delivery import ACTIVE, Journal, digest
from settings import PLAN, cutoff
from trial_source import TrialSourceError, read_snapshot

END = None if PLAN.continuous else PLAN.end + timedelta(minutes=10)
ROOM = PLAN.room
HOME = Path("/records")
DB = HOME / "outbox.sqlite"


def ensure(value):
    if not value:
        raise ValueError("invalid trial")


def clock():
    return datetime.now(BEIJING)


def slot(t):
    d = business_day(t)
    return d if PLAN.scheduled and PLAN.covers(d) else None


def checked(day):
    r = read_snapshot(day)
    c = review(r, day)
    ensure(abs(clock().timestamp() * 1000 - r["asOfMs"]) <= 90000)
    return c, r["asOfMs"]


def key_for(day, target):
    return "evcs:daily:" + day.isoformat() + ":" + target


class TrialHub(AgentWechat):
    """send_text() remains locked unless the approved, freshly rendered job is in progress."""

    def __init__(self, config):
        ensure(
            config["name"] == ROOM
            and config["account"] == PLAN.account
            and type(config["expiry"]) is int
            and PLAN.accepts_expiry(config["expiry"], clock())
        )
        super().__init__(
            config["token"],
            config["account"],
            config["thread"],
            own_username=config["own"],
            group_name=ROOM,
        )
        ensure(config["target"] == self.binding_hash())
        self.expiry = config["expiry"]
        self.permit = None

    def check_target(self):
        super().check_target()
        group = self._request("/groups/" + quote(self._thread, safe=""))
        if (
            not group
            or group.get("accountId", self._account) != self._account
            or group.get("name") != ROOM
            or group.get("displayName") != ROOM
            or group.get("id") != self._thread
            or group.get("roomId") != self._thread
            or group.get("isInGroup") is not True
        ):
            raise AgentWechatError("room changed")

    def target_hash(self):
        if self.permit is None or slot(clock()) != self.permit[0]:
            raise AgentWechatError("outside authorized trial")
        return self.binding_hash()

    def send_text(self, text, key, *, valid):
        if not self.permit:
            raise AgentWechatError("locked")
        day, expected, authorized = self.permit
        if (
            valid is not authorized
            or key != key_for(day, self.binding_hash())
            or digest(text) != expected
            or not text.startswith(f"{day.month}月{day.day}日运营日报\n")
            or not valid()
        ):
            raise AgentWechatError("locked")
        return super().send_text(text, key, valid=valid)


def unique(pairs):
    value = dict(pairs)
    ensure(len(pairs) == len(value))
    return value


def publish_expiry(expiry):
    path = HOME / "sender-expiry"
    if not path.is_file() or path.read_text() != str(expiry):
        import tempfile

        with tempfile.NamedTemporaryFile(dir=HOME, delete=False) as f:
            f.write(str(expiry).encode("ascii"))
        os.replace(f.name, path)


def client():
    config = Path("/run/secrets/binding.json")
    st = config.lstat()
    ensure(
        stat.S_ISREG(st.st_mode)
        and st.st_size <= 16384
        and st.st_uid == 24362
        and stat.S_IMODE(st.st_mode) == 0o400
    )
    return TrialHub(json.loads(config.read_bytes(), object_pairs_hook=unique))


def transmit(day, hub, journal):
    ensure(PLAN.scheduled and PLAN.covers(day) and slot(clock()) == day)
    key = key_for(day, hub.binding_hash())
    if journal.read(key):
        return journal.reconcile(hub, key)
    # A previous plan might already have used the same key in the manual ledger.
    other = HOME / "manual-web.sqlite"
    if other.exists():
        with closing(
            sqlite3.connect(other.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
        ) as db:
            if db.execute("SELECT 1 FROM deliveries WHERE business_key=?", (key,)).fetchone():
                return "manual_exists"
    c, asof = checked(day)
    text = c.text

    def valid():
        now = clock()
        return (
            now.timestamp() < hub.expiry
            and slot(now) == day
            and abs(now.timestamp() * 1000 - asof) <= 90000
        )

    ensure(
        valid()
        and c.day == day.isoformat()
        and text.startswith(f"{day.month}月{day.day}日运营日报\n")
    )
    hub.permit = (day, digest(text), valid)
    try:
        state = journal.submit_once(hub, key, text, valid)
    finally:
        hub.permit = None
    for _ in range(3):
        if state not in ACTIVE:
            break
        time.sleep(2)
        state = journal.reconcile(hub, key)
    return state


def summary(db):
    rows = db.execute(
        "SELECT business_key,status,receipt,updated FROM deliveries ORDER BY business_key DESC LIMIT 100"
    ).fetchall()
    history = [
        dict(
            day=k.split(":")[2],
            status=s,
            receipt_confirmed=bool(r and s == "accepted"),
            updated=datetime.fromtimestamp(u, BEIJING).isoformat(timespec="seconds"),
        )
        for k, s, r, u in rows
    ]
    last = db.execute("SELECT t,state FROM ticks ORDER BY rowid DESC LIMIT 1").fetchone()
    ts = clock()
    pending = [
        str(d)
        for d in PLAN.recent(ts.date())
        if PLAN.scheduled
        and ts >= cutoff(d)
        and not any(r["day"] == str(d) and r["receipt_confirmed"] for r in history)
    ]
    return dict(
        time=ts.isoformat(timespec="seconds"),
        phase="continuous" if END is None else ("finished" if ts >= END else "trial"),
        last=datetime.fromtimestamp(last[0], BEIJING).isoformat(timespec="seconds")
        if last
        else None,
        last_state=last[1] if last else None,
        worker_ok=bool(
            last and ((END is not None and ts >= END) or 0 <= ts.timestamp() - last[0] < 185)
        ),
        results=history,
        unconfirmed=pending,
        checks=db.execute("SELECT COUNT(*) FROM ticks").fetchone()[0],
    )


def step(now, hub, journal, first):
    day = slot(now)
    for old in PLAN.recent(now.date()) if now.minute % 5 == 0 else ():
        key = key_for(old, hub.binding_hash())
        row = journal.read(key)
        if old != day and row and row[0] in ACTIVE and now.minute % 5 == 0:
            try:
                journal.reconcile(hub, key)
            except AgentWechatError:
                pass
    if day:
        return transmit(day, hub, journal)
    if first or now.minute % 5 == 0:
        hub.check_target()
        return "room_verified"
    return "waiting"


def serve():
    stop = threading.Event()
    for sn in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sn, lambda *_: stop.set())
    binding = None
    with (HOME / "trial.lock").open("a+b") as lock, closing(Journal(DB)) as j:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db = j.db
        db.execute("PRAGMA synchronous=FULL")
        db.execute("CREATE TABLE IF NOT EXISTS ticks(t INTEGER,state TEXT)")
        first = True
        while not stop.is_set():
            now = clock()
            if END is not None and now >= END:
                print(json.dumps(summary(db)), flush=True)
                stop.wait()
                break
            signal.alarm(85)
            try:
                hub = client()
                if binding is None:
                    binding = hub.binding_hash()
                ensure(binding == hub.binding_hash())
                if PLAN.continuous:
                    publish_expiry(hub.expiry)
                result = step(now, hub, j, first)
            except TrialSourceError:
                result = "platform_not_ready"
            except AgentWechatError:
                result = "check_wechat"
            except ValueError:
                result = "data_not_ready"
            except Exception:
                result = "error"
            with db:
                db.execute("INSERT INTO ticks VALUES(?,?)", (int(now.timestamp()), result))
                if now.minute == 0:
                    db.execute(
                        "DELETE FROM ticks WHERE t < ?", (int(now.timestamp()) - 30 * 86400,)
                    )
            if first or result != "waiting":
                print(
                    json.dumps(dict(time=now.isoformat(timespec="seconds"), state=result)),
                    flush=True,
                )
            signal.alarm(0)
            first = False
            stop.wait(60 - (time.time() % 60))


def main():
    os.umask(0o077)
    ensure(os.getuid() == 24362 and os.statvfs("/").f_flag & os.ST_RDONLY)
    if sys.argv[1:] == ["status"]:
        with closing(
            sqlite3.connect("file:/records/outbox.sqlite?mode=ro", uri=True, timeout=4)
        ) as db:
            state = summary(db)
            print(json.dumps(state))
            return 0 if state["worker_ok"] else 1
    if sys.argv[1:2] == ["check"] and len(sys.argv) in (2, 3):
        hub = client()
        hub.check_target()
        day = (
            date.fromisoformat(sys.argv[2])
            if len(sys.argv) == 3
            else clock().date() - timedelta(days=1)
        )
        c, _ = checked(day)
        ensure(hub.permit is None)
        print(
            json.dumps(
                dict(
                    verified=True,
                    scheduled=PLAN.scheduled,
                    manual=PLAN.manual,
                    day=c.day,
                    rev=c.revision,
                    missing_pv=c.missing_pv,
                    contains_pending="待更新" in c.text,
                    trial_send=False,
                )
            )
        )
    elif sys.argv[1:] == ["serve"]:
        serve()
    else:
        return 2
    return 0


if __name__ == "__main__":
    sys.addaudithook(restrict)
    try:
        raise SystemExit(main())
    except Exception as e:
        print(json.dumps({"error": type(e).__name__}), flush=True)
        raise SystemExit(1)

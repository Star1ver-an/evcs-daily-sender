"""Scheduled reporting to verified groups. No arbitrary message input."""

import fcntl
import json
import os
import signal
import sqlite3
import stat
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote


def restrict(event, args):
    if event == "socket.connect" and args[1] not in (("127.0.0.1", 3011), ("127.0.0.1", 6174)):
        raise PermissionError("loopback only")
    if event in ("socket.bind", "subprocess.Popen", "os.system"):
        raise PermissionError("outbound only")


sys.path.insert(0, str(Path(__file__).resolve().parent))
import managed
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


def slot(t, plan=None):
    if plan is not None:
        ensure(t.utcoffset() is not None)
        day = t.astimezone(BEIJING).date() - timedelta(days=1)
        if PLAN.covers(day):
            start, end = plan.start(day), plan.cutoff(day)
            if start and end and start <= t < end:
                return day
        return None
    d = business_day(t)
    return d if PLAN.scheduled and PLAN.covers(d) else None


def checked(day):
    if managed.enabled():
        r = read_snapshot(day, preview=True)
        c = review(r, day, preview=True)
    else:
        r = read_snapshot(day)
        c = review(r, day)
    ensure(abs(clock().timestamp() * 1000 - r["asOfMs"]) <= 90000)
    return c, r["asOfMs"]


def key_for(day, target):
    return "evcs:daily:" + day.isoformat() + ":" + target


class TrialHub(AgentWechat):
    """send_text() remains locked unless the approved, freshly rendered job is in progress."""

    def __init__(self, config, *, selection=None):
        ensure(
            config["name"] == ROOM
            and config["account"] == PLAN.account
            and type(config["expiry"]) is int
            and PLAN.accepts_expiry(config["expiry"], clock())
            and config["target"] == digest(config["own"] + "\n" + config["thread"])
        )
        self.base_target = config["target"]
        self.base_config = config
        self._verified_version = None
        self.plan = (selection or managed.load(config)) if managed.enabled() else None
        if self.plan is not None:
            config = self.plan.config(config)
            ensure(config["target"] == self.plan.target and config["name"] == self.plan.group_name)
        super().__init__(
            config["token"],
            config["account"],
            config["thread"],
            own_username=config["own"],
            group_name=config["name"],
        )
        ensure(config["target"] == self.binding_hash())
        self.expiry = config["expiry"]
        self.permit = None

    def still_current(self):
        if self.plan is None:
            return not managed.enabled()
        # The plan writer holds our lock and replaces the whole file atomically.
        # Cache the validated inode per tick, never across independent selections.
        meta = managed.PATH.lstat()
        version = (meta.st_dev, meta.st_ino, meta.st_size, meta.st_mtime_ns)
        if self._verified_version == version:
            return True
        current = managed.load(self.base_config)
        valid = (
            current.revision == self.plan.revision
            and current.for_room(self.plan.index).target == self.binding_hash()
            and current.public() == self.plan.public()
        )
        if valid:
            self._verified_version = version
        return valid

    def check_target(self):
        super().check_target()
        group = self._request("/groups/" + quote(self._thread, safe=""))
        if (
            not group
            or group.get("accountId", self._account) != self._account
            or group.get("name") != self.group_name
            or group.get("displayName") != self.group_name
            or group.get("id") != self._thread
            or group.get("roomId") != self._thread
            or group.get("isInGroup") is not True
        ):
            raise AgentWechatError("room changed")

    def target_hash(self):
        if self.permit is None or slot(clock(), self.plan) != self.permit[0]:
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


def binding_config():
    config = Path("/run/secrets/binding.json")
    st = config.lstat()
    ensure(
        stat.S_ISREG(st.st_mode)
        and st.st_size <= 16384
        and st.st_uid == 24362
        and stat.S_IMODE(st.st_mode) == 0o400
    )
    return json.loads(config.read_bytes(), object_pairs_hook=unique)


def client():
    return TrialHub(binding_config())


def transmit(day, hub, journal, *, snapshot=None, polls=3):
    ensure(day is not None and slot(clock(), hub.plan) == day and hub.still_current())
    key = key_for(day, hub.binding_hash())
    if journal.read(key):
        return journal.reconcile(hub, key)
    # A manual confirmation consumes this room's first send only. The plan's
    # effective dates prevent a later edit from re-arming the completed day.
    other = HOME / "manual-web.sqlite"
    if other.exists():
        with closing(
            sqlite3.connect(other.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
        ) as db:
            if db.execute("SELECT 1 FROM deliveries WHERE business_key=?", (key,)).fetchone():
                return "manual_exists"
    c, asof = snapshot if snapshot is not None else checked(day)
    text = c.text

    def valid():
        now = clock()
        return (
            now.timestamp() < hub.expiry
            and slot(now, hub.plan) == day
            and abs(now.timestamp() * 1000 - asof) <= 90000
            and hub.still_current()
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
    for _ in range(polls):
        if state not in ACTIVE:
            break
        time.sleep(2)
        state = journal.reconcile(hub, key)
    return state


def summary(db):
    plan = managed.load(binding_config()) if managed.enabled() else None
    rows = db.execute(
        "SELECT business_key,status,receipt,updated FROM deliveries ORDER BY business_key DESC LIMIT ?",
        (90 * 20 if plan else 100,),
    ).fetchall()
    history = [
        dict(
            day=k.split(":")[2],
            status=s,
            receipt_confirmed=bool(r and s == "accepted"),
            updated=datetime.fromtimestamp(u, BEIJING).isoformat(timespec="seconds"),
            **({"groupName": plan.rooms[k.split(":")[3]]} if plan else {}),
        )
        for k, s, r, u in rows[:100]
    ]
    last = db.execute("SELECT t,state FROM ticks ORDER BY rowid DESC LIMIT 1").fetchone()
    ts = clock()
    confirmed = {k for k, s, receipt, _ in rows if s == "accepted" and receipt}
    manual = HOME / "manual-web.sqlite"
    recent = PLAN.recent(ts.date())
    if plan and recent and manual.exists():
        with closing(
            sqlite3.connect(manual.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
        ) as other:
            for key, receipt in other.execute(
                "SELECT business_key, receipt FROM deliveries WHERE business_key >= ? "
                "AND business_key < ? AND status='accepted'",
                (f"evcs:daily:{recent[0]}:", f"evcs:daily:{ts.date()}:"),
            ):
                parts = key.split(":")
                if len(parts) == 4 and parts[-1] in plan.rooms and receipt:
                    confirmed.add(key)
    pending = []
    for d in recent:
        deadline = plan.cutoff(d) if plan else (cutoff(d) if PLAN.scheduled else None)
        if deadline and ts >= deadline:
            if plan:
                missing = any(key_for(d, room) not in confirmed for room in plan.active_rooms(d))
            else:
                missing = not any(r["day"] == str(d) and r["receipt_confirmed"] for r in history)
            if missing:
                pending.append(str(d))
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


def step_one(now, hub, journal, first, *, snapshot=None, batch=False):
    day = slot(now, hub.plan)
    # Reconcile prior days outside the active multi-room window so a stale
    # receipt cannot delay this round of fresh reports.
    reconcile = now.minute % 5 == 0 and not (batch and day)
    for old in PLAN.recent(now.date()) if reconcile else ():
        key = key_for(old, hub.binding_hash())
        row = journal.read(key)
        if old != day and row and row[0] in ACTIVE:
            try:
                journal.reconcile(hub, key)
            except AgentWechatError:
                pass
    if day:
        return transmit(day, hub, journal, snapshot=snapshot, polls=1 if batch else 3)
    if first or now.minute % 5 == 0:
        hub.check_target()
        return "room_verified"
    return "waiting"


def step(now, hub, journal, first):
    if not hub.plan or len(hub.plan.active_rooms()) == 1:
        return step_one(now, hub, journal, first)
    day = slot(now, hub.plan)
    if not day and not first and now.minute % 5:
        return "waiting"
    # All rooms see one verified snapshot. The same-day ledger is keyed by full
    # binding hash, so a prior receipt in one room never masks another room.
    targets = hub.plan.active_rooms()
    if day:
        ensure(hub.plan.active_rooms(day) == targets)
    snapshot = None
    if day and any(not journal.read(key_for(day, target)) for target in targets):
        snapshot = checked(day)
    path = journal.db.execute("PRAGMA database_list").fetchone()[2]

    def one(index):
        try:
            room = TrialHub(hub.base_config, selection=hub.plan.for_room(index))
            # sqlite3 connections must stay on the thread that created them.
            with closing(Journal(path)) if path else nullcontext(journal) as local:
                if path:
                    local.db.execute("PRAGMA synchronous=FULL")
                return step_one(now, room, local, first, snapshot=snapshot, batch=True)
        except (AgentWechatError, TimeoutError):
            return "check_wechat"
        except Exception:
            return "error"

    if path:
        with ThreadPoolExecutor(max_workers=10) as pool:
            outcomes = list(pool.map(one, range(len(targets))))
    else:
        outcomes = [one(i) for i in range(len(targets))]
    if "error" in outcomes:
        return "error"
    if "check_wechat" in outcomes:
        return "check_wechat"
    if not day:
        return "room_verified"
    if all(value in ("accepted", "manual_exists") for value in outcomes):
        return "accepted"
    return next(value for value in outcomes if value not in ("accepted", "manual_exists"))


def verify_rooms(hub):
    if not hub.plan:
        hub.check_target()
        return {}

    def check(index):
        selection = hub.plan.for_room(index)
        try:
            TrialHub(hub.base_config, selection=selection).check_target()
            verified = True
        except (AgentWechatError, OSError, ValueError):
            verified = False
        return {"groupName": selection.group_name, "verified": verified}

    with ThreadPoolExecutor(max_workers=10) as pool:
        rooms = list(pool.map(check, range(len(hub.plan.active_rooms()))))
    ensure(any(item["verified"] for item in rooms))
    return {"rooms": rooms}


def cycle(journal, first, binding):
    # This is the same exclusive lock used by the configuration writer. Never reuse
    # a hub across ticks: the service credential is pinned, the managed room is not.
    with managed.lock() if managed.enabled() else nullcontext():
        hub = client()
        ensure(binding is None or binding == hub.base_target)
        if PLAN.continuous:
            publish_expiry(hub.expiry)
        return hub.base_target, step(clock(), hub, journal, first)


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
                binding, result = cycle(j, first, binding)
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
        checks = verify_rooms(hub)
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
                    scheduled=hub.plan.public()["enabled"] if hub.plan else PLAN.scheduled,
                    manual=PLAN.manual,
                    day=c.day,
                    rev=c.revision,
                    missing_pv=c.missing_pv,
                    contains_pending="待更新" in c.text,
                    trial_send=False,
                    **checks,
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

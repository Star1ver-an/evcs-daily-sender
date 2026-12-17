"""Observe one bound account and its local ledgers. No message body or send authority."""

import json
import os
import re
import signal
import sqlite3
import stat
import sys
import tempfile
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from datetime import time as wall_time
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from urllib.parse import quote

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from settings import PLAN

READER = Path("/run/secrets/reader.json")
HISTORY = Path("/run/secrets/history.json")
RECORDS = Path("/records")
OUTPUT = Path("/export/status.json")
BEIJING = timezone(timedelta(hours=8))
EXPIRE_MS = 150_000
WINDOW_MS = 30 * 60 * 1000
RENEWAL_MS = 3 * 24 * 60 * 60 * 1000
JOB_STATES = {"pending", "accepted", "failed", "uncertain", "missed"}
ALERT_CODES = {
    "worker",
    "wechat",
    "group",
    "probe",
    "ledger",
    "platform",
    "data",
    "error",
    "failed",
    "uncertain",
    "missed",
    "collector",
    "renewal",
}
SOURCE_ERROR = (
    OSError,
    HTTPException,
    TypeError,
    ValueError,
    KeyError,
    RecursionError,
    OverflowError,
)
STORE_ERROR = (OSError, sqlite3.Error, TypeError, ValueError, KeyError, OverflowError)
LIMIT = 1024 * 1024


def require(ok):
    if not ok:
        raise ValueError("invalid observation")


def unique(pairs):
    data = dict(pairs)
    require(len(data) == len(pairs))
    return data


def day(value):
    require(type(value) is str and date.fromisoformat(value).isoformat() == value)
    return value


def stamp(value):
    require(type(value) is int and 0 < value < 10**14)
    return value


def validate(c):
    require(
        type(c) is dict
        and set(c) == {"account", "name", "expiry", "own", "thread", "token", "target"}
    )
    require(c["account"] == PLAN.account and c["name"] == PLAN.room)
    require(type(c["expiry"]) is int)
    if PLAN.continuous:
        require(10**9 <= c["expiry"] < 10**10)
    else:
        require(c["expiry"] == PLAN.expiry)
    require(type(c["own"]) is str and c["own"].strip() == c["own"] and c["own"])
    require(
        type(c["thread"]) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,247}@chatroom", c["thread"])
    )
    require(type(c["token"]) is str and re.fullmatch(r"[!-~]{1,4096}", c["token"]))
    require(c["target"] == sha256((c["own"] + "\n" + c["thread"]).encode()).hexdigest())
    return c


def read_small(path, limit, *, secret=False):
    """Pin the inode while a credential or its public expiry may be rotating."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    require(stat.S_ISREG(path.lstat().st_mode))
    with os.fdopen(os.open(path, flags), "rb") as f:
        meta = os.fstat(f.fileno())
        require(stat.S_ISREG(meta.st_mode) and 0 < meta.st_size <= limit)
        if secret:
            require(meta.st_uid == os.getuid() and stat.S_IMODE(meta.st_mode) == 0o400)
        data = f.read(limit + 1)
        require(len(data) == meta.st_size)
        return data


def credentials():
    return validate(json.loads(read_small(READER, 16384, secret=True), object_pairs_hook=unique))


def earliest_expiry(path, reader, instant):
    if reader is None:
        return None
    try:
        seconds = read_small(path, 10)
        require(re.fullmatch(rb"[1-9][0-9]{9}", seconds))
        require(int(seconds) <= instant.timestamp() or PLAN.accepts_expiry(int(seconds), instant))
    except SOURCE_ERROR:
        return None
    return min(reader.c["expiry"], int(seconds)) * 1000


class Reader:
    """Only the two account-scoped GETs available to the read-only credential."""

    def __init__(self, config):
        self.c = validate(config)
        self.base = "/v1/accounts/" + quote(self.c["account"], safe="")

    def get(self, suffix):
        with closing(HTTPConnection("127.0.0.1", 6174, timeout=4)) as conn:
            conn.request(
                "GET",
                self.base + suffix,
                headers={
                    "Authorization": "Bearer " + self.c["token"],
                    "Accept": "application/json",
                },
            )
            with conn.getresponse() as res:
                require(res.status == 200 and res.headers.get_content_type() == "application/json")
                data = res.read(LIMIT + 1)
                require(len(data) <= LIMIT and res.length in (None, 0))
        obj = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
        require(type(obj) is dict)
        return obj

    def online(self):
        obj = self.get("")
        require(obj["id"] == self.c["account"] and type(obj["authenticated"]) is bool)
        if not obj["authenticated"]:
            return False
        require(obj["ownUsername"] == self.c["own"])
        if obj.get("connection") == "offline":
            return False
        require(
            obj["connection"] == "online"
            and obj["profileRecoveryPending"] is False
            and obj["incomingTransport"] in ("native_push", "heartbeat_polling")
        )
        return True

    def member(self):
        obj = self.get("/groups/" + quote(self.c["thread"], safe=""))
        return (
            obj.get("accountId", self.c["account"]) == self.c["account"]
            and obj.get("name") == obj.get("displayName") == self.c["name"]
            and obj.get("id") == obj.get("roomId") == self.c["thread"]
            and obj.get("isInGroup") is True
        )


def validate_job(j, sampled):
    require(type(j) is dict)
    keys = {"date", "kind", "state", "createdMs", "updatedMs", "receiptVerified"}
    if "legacy" in j:
        keys.add("legacy")
        require(j["legacy"] is True and j["kind"] == "manual" and j["state"] == "accepted")
    elif "attempt" in j:
        keys.add("attempt")
        require(j["kind"] == "manual")
        require(type(j["attempt"]) is int and 2 <= j["attempt"] <= 999_999_999)
    require(set(j) == keys)
    require(j["state"] in JOB_STATES and j["kind"] in ("manual", "scheduled") and day(j["date"]))
    require(stamp(j["createdMs"]) <= stamp(j["updatedMs"]) <= sampled)
    require(j["receiptVerified"] is False)
    require(j["state"] != "missed" or j["kind"] == "scheduled")


def job_identity(j):
    return j["kind"], j["date"], j.get("attempt", 1)


def job_recency(j):
    return j["updatedMs"], j.get("attempt", 1)


def read_history(path, now):
    """Two externally verified, redacted receipts from the previous room, if migrated."""
    try:
        raw = read_small(path, 4096)
    except FileNotFoundError:
        return []
    jobs = json.loads(raw, object_pairs_hook=unique)
    require(type(jobs) is list and len(jobs) == 2)
    for j in jobs:
        validate_job(j, now)
        require(j.get("legacy") is True)
    require(jobs[0]["date"] != jobs[1]["date"])
    return jobs


def load_previous(path, target, now):
    """Validate fields preserved during temporary ledger outages."""
    if not path.exists():
        return {}
    meta = path.lstat()
    require(stat.S_ISREG(meta.st_mode) and meta.st_size <= 131072)
    prev = json.loads(path.read_bytes(), object_pairs_hook=unique)
    require(type(prev) is dict and prev["schema"] == 1)
    require(re.fullmatch(r"[a-f0-9]{64}", prev["targetHash"]))
    require(target is None or prev["targetHash"] == target)
    sampled = stamp(prev["sampledMs"])
    require(sampled <= now and (prev["lastTickMs"] is None or stamp(prev["lastTickMs"]) <= sampled))
    require(type(prev["jobs"]) is list and type(prev["alerts"]) is list)
    require(len(prev["jobs"]) <= 100 and len(prev["alerts"]) <= 100)
    seen = set()
    for j in prev["jobs"]:
        validate_job(j, sampled)
        ident = job_identity(j), j.get("legacy", False)
        require(ident not in seen)
        seen.add(ident)
    for a in prev["alerts"]:
        require(type(a) is dict and set(a) == {"date", "code", "startedMs", "recoveredMs"})
        require(a["code"] in ALERT_CODES and (a["date"] is None or day(a["date"])))
        require(stamp(a["startedMs"]) <= sampled)
        require(a["recoveredMs"] is None or a["startedMs"] <= stamp(a["recoveredMs"]) <= sampled)
    return prev


def read_ledger(path, kind, target, now):
    require(stat.S_ISREG(path.lstat().st_mode))
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        tick = None
        if kind == "scheduled":
            t, state = db.execute(
                "SELECT t,state FROM ticks ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            require(type(t) is int and stamp(t * 1000) <= now + 5000 and type(state) is str)
            tick = (min(t * 1000, now), state)
        # Sort scheduled jobs by their ISO business day so an old receipt update
        # cannot displace a day in the active 90-day window.
        # Manual keys have a fixed-length base. Sort equal-second repeats by numeric
        # suffix length first, so attempt 10 is not dropped ahead of attempt 9.
        order = "business_key DESC" if kind == "scheduled" else (
            "updated DESC, length(business_key) DESC, business_key DESC"
        )
        rows = db.execute(
            "SELECT business_key, status, created, updated, receipt, content_hash "
            "FROM deliveries ORDER BY " + order + " LIMIT 100"
        ).fetchall()
    jobs = {}
    for key, state, created, updated, ref, content_hash in rows:
        require(type(key) is str)
        prefix, channel, d, proof, *suffix = key.split(":")
        require(prefix == "evcs" and channel == "daily" and proof == target and day(d))
        if suffix:
            require(kind == "manual" and len(suffix) == 2 and suffix[0] == "repeat")
            require(re.fullmatch(r"[1-9][0-9]{0,8}", suffix[1]) and int(suffix[1]) >= 2)
        require(
            state
            in (
                "unconfirmed",
                "queued",
                "submitting",
                "accepted",
                "needs_review",
                "failed",
                "cancelled",
            )
        )
        require(
            type(created) is int
            and type(updated) is int
            and 0 < created <= updated <= now // 1000 + 5
        )
        # A read-only token cannot independently verify /sends. Only report local evidence.
        if state == "accepted":
            if not (
                type(content_hash) is str
                and re.fullmatch(r"[0-9a-f]{64}", content_hash)
                and type(ref) is str
                and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", ref)
            ):
                state = "uncertain"
        elif state in ("failed", "cancelled"):
            state = "failed"
        else:
            state = (
                "uncertain"
                if state == "needs_review" or now - created * 1000 > EXPIRE_MS
                else "pending"
            )
        job = dict(
            date=d,
            kind=kind,
            state=state,
            createdMs=min(created * 1000, now),
            updatedMs=min(updated * 1000, now),
            receiptVerified=False,
        )
        if suffix:
            job["attempt"] = int(suffix[1])
        ident = job_identity(job)
        require(ident not in jobs)
        jobs[ident] = job
    return tick, jobs


def incidents(old, issues, now):
    records = list(old.get("alerts", ()))
    if old and now - old["sampledMs"] > EXPIRE_MS:
        records.append(
            dict(
                code="collector", date=None, startedMs=old["sampledMs"] + EXPIRE_MS, recoveredMs=now
            )
        )
    new = set(issues)
    for a in records:
        if a["recoveredMs"] is None:
            k = a["code"], a["date"]
            if k in new:
                new.remove(k)
            else:
                a["recoveredMs"] = now
    for code, d in sorted(new, key=lambda pair: (pair[0], pair[1] or "")):
        records.append(dict(code=code, date=d, startedMs=now, recoveredMs=None))
    # Keep open account-wide incidents visible even during a prolonged data outage.
    return sorted(
        records,
        key=lambda a: (
            a["recoveredMs"] is None,
            a["recoveredMs"] is None and a["date"] is None,
            a["startedMs"],
        ),
        reverse=True,
    )[:100]


class Observer:
    def __init__(self, records=RECORDS, output=OUTPUT, history=HISTORY, reader_factory=None):
        self.reader_factory = reader_factory or (lambda: Reader(credentials()))
        self.target = None
        self.records, self.output, self.history = records, output, history
        self.migrated = []
        self.history_expected = False
        self.end_ms = None if PLAN.continuous else int(PLAN.end.timestamp()) * 1000 + 600_000

    def collect(self, now):
        active = self.end_ms is None or now < self.end_ms
        instant = datetime.fromtimestamp(now / 1000, BEIJING)
        self.windows = {
            d.isoformat(): int(
                datetime.combine(d + timedelta(days=1), wall_time(7), BEIJING).timestamp()
            )
            * 1000
            for d in PLAN.recent(instant.date())
        }
        issues = set()
        # Rotate in place, but never accept a different identity or reuse stale authorization.
        try:
            reader = self.reader_factory()
            require(self.target is None or reader.c["target"] == self.target)
            expiry = reader.c["expiry"]
            require(expiry <= instant.timestamp() or PLAN.accepts_expiry(expiry, instant))
            self.target = reader.c["target"]
        except SOURCE_ERROR:
            reader = None
        try:
            old = load_previous(self.output, self.target, now)
        except SOURCE_ERROR:
            old = {}
            issues.add(("error", None))
        # On a cold start without credentials, an earlier valid sample can only identify
        # the ledger to report as unavailable. It never authorizes a network request.
        target = self.target or old.get("targetHash")
        require(target)

        extra = {}
        if PLAN.continuous:
            expiry = earliest_expiry(self.records / "sender-expiry", reader, instant)
            extra = dict(
                continuous=True, scheduled=PLAN.scheduled, manual=PLAN.manual, tokenExpiryMs=expiry
            )
            if expiry is None or expiry - now <= RENEWAL_MS:
                issues.add(("renewal", None))

        wechat, group = "unknown", "unknown"
        try:
            require(reader is not None and now < reader.c["expiry"] * 1000)
            if reader.online():
                wechat = "online"
                group = "verified" if reader.member() else "mismatch"
                if group == "mismatch":
                    issues.add(("group", None))
            else:
                wechat = "offline"
                issues.add(("wechat", None))
        except SOURCE_ERROR:
            issues.add(("probe", None))

        last = old.get("lastTickMs")
        # Keep the old room outside the active ledger index. A receipt there must not
        # reserve a day, close a current alarm, or mask a same-day job in this room.
        self.history_expected |= any(j.get("legacy") for j in old.get("jobs", ()))
        try:
            migrated = read_history(self.history, now)
            require(migrated or not self.history_expected)
            if migrated:
                migrated.sort(key=lambda j: j["date"])
                require(not self.migrated or self.migrated == migrated)
                self.migrated = migrated
                self.history_expected = True
        except SOURCE_ERROR:
            issues.add(("ledger", None))
        jobs = {
            job_identity(j): j
            for j in old.get("jobs", ())
            if not j.get("legacy") and (j["state"] != "missed" or j["date"] in self.windows)
        }
        tick = None
        for kind, name in (("scheduled", "outbox.sqlite"), ("manual", "manual-web.sqlite")):
            path = self.records / name
            try:
                if kind == "manual" and not path.exists() and not any(k[0] == kind for k in jobs):
                    continue  # Manual confirmation is optional.
                current, rows = read_ledger(path, kind, target, now)
                if current:
                    tick = current
                    last, state = tick
                    if active and now - last <= EXPIRE_MS:
                        cause = {
                            "platform_not_ready": "platform",
                            "data_not_ready": "data",
                            "error": "error",
                        }.get(state)
                        if cause:
                            affected = next(
                                (
                                    d
                                    for d, start in self.windows.items()
                                    if start <= last < start + WINDOW_MS
                                ),
                                None,
                            )
                            issues.add((cause, affected))
                # A pruned result is normal at the 100-row limit. Unexpected loss of recent
                # records otherwise means audit evidence may be unavailable.
                if len(rows) < 100 and any(
                    k[0] == kind and k not in rows and j["state"] != "missed"
                    for k, j in jobs.items()
                ):
                    issues.add(("ledger", None))
                jobs.update(rows)
            except STORE_ERROR:
                issues.add(("ledger", None))

        stale = not last or now - last > EXPIRE_MS
        if active and stale:
            issues.add(("worker", None))
        # Do not resolve an incident just because its source has become unreadable.
        for a in old.get("alerts", ()):
            if a["recoveredMs"] is not None:
                continue
            code = a["code"]
            if (
                (code == "wechat" and wechat == "unknown")
                or (code == "group" and group == "unknown")
                or (code in ("data", "platform") and active and (not tick or stale))
            ):
                issues.add((code, a["date"]))
        if tick and PLAN.scheduled:
            for d, start in self.windows.items():
                end = start + WINDOW_MS
                if now >= end and ("scheduled", d, 1) not in jobs:
                    jobs["scheduled", d, 1] = dict(
                        date=d,
                        kind="scheduled",
                        state="missed",
                        createdMs=start,
                        updatedMs=end,
                        receiptVerified=False,
                    )
        # Keep current scheduled attempts in view even when old or manual jobs are numerous.
        ordered = sorted(
            jobs.values(),
            key=lambda j: (j["kind"] == "scheduled" and j["date"] in self.windows, job_recency(j)),
            reverse=True,
        )[: 100 - len(self.migrated)]
        ordered.extend(self.migrated)
        ordered.sort(key=job_recency, reverse=True)
        # The display cap must not clear a known failure in the monitored ledgers.
        for j in jobs.values():
            if j["state"] in ("missed", "failed", "uncertain"):
                issues.add((j["state"], j["date"]))
        return dict(
            schema=1,
            targetHash=target,
            sampledMs=now,
            lastTickMs=last,
            wechat=wechat,
            group=group,
            jobs=ordered,
            alerts=incidents(old, issues, now),
            **extra,
        )

    def publish(self, now):
        sample = self.collect(now)
        with tempfile.NamedTemporaryFile(
            "wb", dir=self.output.parent, prefix=".status-", delete=False
        ) as f:
            name = f.name
            try:
                f.write(json.dumps(sample, separators=(",", ":")).encode("ascii"))
                f.flush()
                os.fsync(f.fileno())
                f.close()
                os.chmod(name, 0o640)
                os.replace(name, self.output)
            finally:
                Path(name).unlink(missing_ok=True)
        return sample


def restrict(event, args):
    if event == "socket.connect" and args[1] != ("127.0.0.1", 6174):
        raise PermissionError()
    if event in ("socket.bind", "subprocess.Popen", "os.system"):
        raise PermissionError()


def main():
    if sys.argv[1:] not in ([], ["--once"]):
        return 2
    os.umask(0o077)
    sys.addaudithook(restrict)
    observer = Observer()
    while True:
        before = time.monotonic()
        signal.alarm(29)
        try:
            observer.publish(time.time_ns() // 1_000_000)
        except Exception:
            print("observation unavailable", flush=True)
            if sys.argv[1:]:
                return 1
        finally:
            signal.alarm(0)
        if sys.argv[1:]:
            return 0
        time.sleep(max(0.1, before + 30 - time.monotonic()))


if __name__ == "__main__":
    raise SystemExit(main())

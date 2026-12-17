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
RECORDS = Path("/records")
OUTPUT = Path("/export/status.json")
BEIJING = timezone(timedelta(hours=8))
EXPIRE_MS = 150_000
WINDOW_MS = 30 * 60 * 1000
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
    require(type(c["expiry"]) is int and c["expiry"] == PLAN.expiry)
    require(type(c["own"]) is str and c["own"].strip() == c["own"] and c["own"])
    require(
        type(c["thread"]) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,247}@chatroom", c["thread"])
    )
    require(type(c["token"]) is str and re.fullmatch(r"[!-~]{1,4096}", c["token"]))
    require(c["target"] == sha256((c["own"] + "\n" + c["thread"]).encode()).hexdigest())
    return c


def credentials():
    meta = READER.lstat()
    require(
        stat.S_ISREG(meta.st_mode)
        and meta.st_uid == os.getuid()
        and stat.S_IMODE(meta.st_mode) == 0o400
        and meta.st_size <= 16384
    )
    return validate(json.loads(READER.read_bytes(), object_pairs_hook=unique))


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
        if not obj["authenticated"] or obj.get("connection") != "online":
            return False
        require(obj["ownUsername"] == self.c["own"])
        return obj["profileRecoveryPending"] is False and obj["incomingTransport"] in (
            "native_push",
            "heartbeat_polling",
        )

    def member(self):
        obj = self.get("/groups/" + quote(self.c["thread"], safe=""))
        return (
            obj.get("accountId", self.c["account"]) == self.c["account"]
            and obj.get("name") == obj.get("displayName") == self.c["name"]
            and obj.get("id") == obj.get("roomId") == self.c["thread"]
            and obj.get("isInGroup") is True
        )


def load_previous(path, target, now):
    """Validate fields preserved during temporary ledger outages."""
    if not path.exists():
        return {}
    meta = path.lstat()
    require(stat.S_ISREG(meta.st_mode) and meta.st_size <= 131072)
    prev = json.loads(path.read_bytes(), object_pairs_hook=unique)
    require(type(prev) is dict and prev["schema"] == 1 and prev["targetHash"] == target)
    sampled = stamp(prev["sampledMs"])
    require(sampled <= now and (prev["lastTickMs"] is None or stamp(prev["lastTickMs"]) <= sampled))
    require(type(prev["jobs"]) is list and type(prev["alerts"]) is list)
    require(len(prev["jobs"]) <= 100 and len(prev["alerts"]) <= 100)
    seen = set()
    for j in prev["jobs"]:
        require(
            type(j) is dict
            and set(j) == {"date", "kind", "state", "createdMs", "updatedMs", "receiptVerified"}
        )
        require(
            j["state"] in JOB_STATES and j["kind"] in ("manual", "scheduled") and day(j["date"])
        )
        ident = j["kind"], j["date"]
        require(ident not in seen)
        seen.add(ident)
        require(stamp(j["createdMs"]) <= stamp(j["updatedMs"]) <= sampled)
        require(j["receiptVerified"] is False)
        require(j["state"] != "missed" or j["kind"] == "scheduled")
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
        rows = db.execute("""SELECT business_key, status, created, updated, receipt, content_hash
                             FROM deliveries ORDER BY updated DESC, business_key DESC LIMIT 100""").fetchall()
    jobs = {}
    for key, state, created, updated, ref, content_hash in rows:
        require(type(key) is str)
        prefix, channel, d, proof = key.split(":")
        require(prefix == "evcs" and channel == "daily" and proof == target and day(d))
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
        require((kind, d) not in jobs)
        jobs[kind, d] = dict(
            date=d,
            kind=kind,
            state=state,
            createdMs=min(created * 1000, now),
            updatedMs=min(updated * 1000, now),
            receiptVerified=False,
        )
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
    return sorted(records, key=lambda a: (a["recoveredMs"] is None, a["startedMs"]), reverse=True)[
        :100
    ]


class Observer:
    def __init__(self, reader, records=RECORDS, output=OUTPUT):
        self.reader = reader
        self.target = reader.c["target"]
        self.records, self.output = records, output
        self.windows = {
            d.isoformat(): int(
                datetime.combine(d + timedelta(days=1), wall_time(7), BEIJING).timestamp()
            )
            * 1000
            for d in PLAN.days
        }
        self.end_ms = int(PLAN.end.timestamp()) * 1000 + 10 * 60 * 1000

    def collect(self, now):
        issues = set()
        try:
            old = load_previous(self.output, self.target, now)
        except SOURCE_ERROR:
            old = {}
            issues.add(("error", None))

        wechat, group = "unknown", "unknown"
        try:
            require(now < self.reader.c["expiry"] * 1000)
            if self.reader.online():
                wechat = "online"
                group = "verified" if self.reader.member() else "mismatch"
                if group == "mismatch":
                    issues.add(("group", None))
            else:
                wechat = "offline"
                issues.add(("wechat", None))
        except SOURCE_ERROR:
            issues.add(("probe", None))

        last = old.get("lastTickMs")
        jobs = {(j["kind"], j["date"]): j for j in old.get("jobs", ())}
        tick = None
        for kind, name in (("scheduled", "outbox.sqlite"), ("manual", "manual-web.sqlite")):
            path = self.records / name
            try:
                if kind == "manual" and not path.exists() and not any(k[0] == kind for k in jobs):
                    continue  # Manual confirmation is optional.
                current, rows = read_ledger(path, kind, self.target, now)
                if current:
                    tick = current
                    last, state = tick
                    if now < self.end_ms and now - last <= EXPIRE_MS:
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
        if now < self.end_ms and stale:
            issues.add(("worker", None))
        # Do not resolve an incident just because its source has become unreadable.
        for a in old.get("alerts", ()):
            if a["recoveredMs"] is not None:
                continue
            code = a["code"]
            if (
                (code == "wechat" and wechat == "unknown")
                or (code == "group" and group == "unknown")
                or (code in ("data", "platform") and now < self.end_ms and (not tick or stale))
            ):
                issues.add((code, a["date"]))
        if tick and PLAN.scheduled:
            for d, start in self.windows.items():
                end = start + WINDOW_MS
                if now >= end and ("scheduled", d) not in jobs:
                    jobs["scheduled", d] = dict(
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
            key=lambda j: (j["kind"] == "scheduled" and j["date"] in self.windows, j["updatedMs"]),
            reverse=True,
        )[:100]
        ordered.sort(key=lambda j: j["updatedMs"], reverse=True)
        for j in ordered:
            if j["state"] in ("missed", "failed", "uncertain"):
                issues.add((j["state"], j["date"]))
        return dict(
            schema=1,
            targetHash=self.target,
            sampledMs=now,
            lastTickMs=last,
            wechat=wechat,
            group=group,
            jobs=ordered,
            alerts=incidents(old, issues, now),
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
    try:
        observer = Observer(Reader(credentials()))
    except Exception:
        print("reader unavailable", flush=True)
        return 1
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

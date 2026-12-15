"""One scheduled poll of the EVCS daily push API, with a durable result outbox.

No workbench login or credentials on the command line. The only supported
remote actions are polling and reporting the outcome of a claimed job.
"""

from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta
from http.client import HTTPSConnection, HTTPException
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass
import json
import os
import re
import sys
import time

import local_settings
import audit
from agent_wechat import AgentWechatError
from daily_sender import BEIJING, review
from delivery import Journal, digest

HOST = "evcs-data-console.hztgwm.com"
PATH = "/daily-sender/v1"
MAX_RESPONSE = 65536
CLOCK_SKEW_MS = 120_000


class WorkerError(RuntimeError):
    pass


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate field")
    return obj


def _matches(value, pattern):
    return type(value) is str and re.fullmatch(pattern, value) is not None


def platform_connection():
    # Respect the office's local forward proxy. CONNECT is followed by a normal
    # certificate-checked TLS handshake for the fixed platform host.
    route = getproxies().get("https")
    if route and not proxy_bypass(HOST):
        proxy = urlsplit(route)
        if (proxy.scheme != "http" or proxy.hostname not in ("127.0.0.1", "localhost", "::1")
                or proxy.username or proxy.password or not proxy.port):
            raise WorkerError("unexpected proxy for platform")
        tunnel = HTTPSConnection(proxy.hostname, proxy.port, timeout=18)
        tunnel.set_tunnel(HOST, 443)
        return tunnel
    return HTTPSConnection(HOST, timeout=18)


class PushAPI:
    """Use a fixed TLS endpoint. Never follow remote locations or log responses."""

    def __init__(self, token):
        if not _matches(token, r"[0-9a-f]{64}"):
            raise WorkerError("invalid local worker credential")
        self._token = token

    def post(self, payload):
        conn = platform_connection()
        try:
            conn.request("POST", PATH, body=json.dumps(payload, ensure_ascii=False, allow_nan=False).encode(),
                         headers={"Authorization": "Bearer " + self._token, "Content-Type": "application/json",
                                  "Accept": "application/json", "Cache-Control": "no-store"})
            response = conn.getresponse()
            if response.status != 200 or response.headers.get_content_type() != "application/json":
                raise WorkerError("push API request rejected")
            raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE or response.length not in (None, 0):
                raise WorkerError("invalid push API response size")
            decoded = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
            if type(decoded) is not dict:
                raise WorkerError("invalid push API response")
            return decoded
        except (OSError, HTTPException, ValueError, RecursionError):
            raise WorkerError("push API response not confirmed") from None
        finally:
            conn.close()


def _now_ms():
    return time.time_ns() // 1_000_000


def _outcome(row):
    """Use exclusively the local ledger's receipt, never a remote job field."""
    if not row:
        return "failed", "transport", ""
    status, _, receipt = row
    if status == "accepted":
        return "accepted", "ok", receipt
    if status in ("failed", "cancelled"):
        return "failed", "rejected", receipt or ""
    return "uncertain", "unknown", receipt or ""


class Worker:
    def __init__(self, api, agent, journal, *, now_ms=_now_ms):
        self.api = api
        self.agent = agent
        self.target = agent.binding_hash()
        self.name = agent.group_name
        self.journal = journal
        self.now_ms = now_ms
        try:
            self.live = self.target == agent.target_hash()
        except AgentWechatError:
            self.live = False
        # A result is durable before any API acknowledgement. Only the claim reference,
        # task key and receipt are persisted here, never daily report text or a bearer.
        self.db = journal.db
        with self.db:
            audit.initialize(self.db)
            self.db.execute("""CREATE TABLE IF NOT EXISTS worker_results (
                id TEXT PRIMARY KEY, claim TEXT NOT NULL, business_key TEXT,
                state TEXT NOT NULL, code TEXT NOT NULL, receipt TEXT NOT NULL,
                checked_ms INTEGER NOT NULL)""")

    def _record(self, job_id, state, code, receipt=""):
        with self.db:
            self.db.execute("""UPDATE worker_results SET state=?,code=?,receipt=?,checked_ms=?
                                WHERE id=?""", (state, code, receipt, self.now_ms(), job_id))

    def _return(self, job_id):
        claim, state, code, receipt = self.db.execute(
            "SELECT claim,state,code,receipt FROM worker_results WHERE id=?", (job_id,)).fetchone()
        if state not in ("accepted", "simulated", "failed", "uncertain"):
            raise WorkerError("result is not ready")
        response = self.api.post(dict(action="result", id=job_id, claim=claim, state=state,
                                      code=code, receipt=receipt))
        if response.get("ok") is not True:
            raise WorkerError("result was not acknowledged")
        with self.db:
            audit.acknowledged(self.db, job_id, self.target, state, receipt, self.now_ms())
            if state == "uncertain":
                # The server can later receive accepted/failed against this same claim.
                self.db.execute("UPDATE worker_results SET state='lookup' WHERE id=?", (job_id,))
            else:
                self.db.execute("DELETE FROM worker_results WHERE id=?", (job_id,))
        return state

    def recover(self, only=None):
        """Retry at most one old receipt per pass so a failing task cannot starve polling."""
        row = self.db.execute("""SELECT id,business_key,state FROM worker_results
            WHERE (? IS NULL OR id=?) ORDER BY checked_ms, id LIMIT 1""", (only, only)).fetchone()
        if not row:
            return "idle"
        job_id, key, state = row
        with self.db:
            self.db.execute("UPDATE worker_results SET checked_ms=? WHERE id=?", (self.now_ms(), job_id))
        if state in ("prepared", "lookup"):
            # A crash before a local reservation cannot have submitted anything.
            # After a reservation, even an absent receipt permits lookup only.
            if key and key.endswith(":" + self.target):
                try:
                    self.journal.reconcile(self.agent, key)
                except AgentWechatError:
                    pass
            outcome = _outcome(self.journal.read(key) if key else None)
            if state == "lookup" and outcome[0] == "uncertain":
                return "uncertain"
            self._record(job_id, *outcome)
        return self._return(job_id)

    def _prepare(self, job, server_ms, ready):
        mode = job.get("mode")
        if mode not in ("simulate", "live") or type(job.get("requirePv")) is not bool:
            return "invalid"
        if job.get("groupName") != self.name or job.get("targetHash") != self.target:
            return "mismatch"
        if mode == "live" and not self.live:
            return "locked"
        if not ready:
            return "offline"
        deadline = job.get("deadlineMs")
        if type(deadline) is not int or type(server_ms) is not int:
            return "invalid"

        if abs(self.now_ms() - server_ms) > CLOCK_SKEW_MS:
            return "expired"
        today = datetime.fromtimestamp(server_ms / 1000, BEIJING).date()

        def valid():
            now = self.now_ms()
            return (abs(now - server_ms) <= CLOCK_SKEW_MS and now < deadline and server_ms < deadline
                    and datetime.fromtimestamp(now / 1000, BEIJING).date() == today)

        if not valid():
            return "expired"
        try:
            day = date.fromisoformat(job.get("date", ""))
            if day >= today or job["date"] != day.isoformat():
                return "invalid"
            if mode == "live" and day != today - timedelta(days=1):
                return "expired"
            if mode == "live" and job["id"] != "daily-" + day.isoformat():
                return "invalid"
            report = review(job.get("report"), day)
            if mode == "live" and abs(job["report"]["asOfMs"] - server_ms) > CLOCK_SKEW_MS:
                return "expired"
            if job["requirePv"] and report.missing_pv:
                return "invalid"
        except (ValueError, TypeError, OverflowError):
            return "invalid"
        if mode == "simulate":
            # No dispatch client, delivery reservation or WeChat lookup for simulation.
            return "simulated"
        return report, valid

    def handle(self, job, server_ms, ready):
        if (type(job) is not dict or not _matches(job.get("id"), r"[A-Za-z0-9_:.~-]{1,160}")
                or not _matches(job.get("claim"), r"[a-f0-9]{32}")):
            raise WorkerError("invalid task identifier")
        job_id = job["id"]
        result = self._prepare(job, server_ms, ready)
        key = None
        if isinstance(result, str):
            state, code = ("simulated", "ok") if result == "simulated" else ("failed", result)
        else:
            report, valid = result
            key = f"evcs:daily:{report.day}:{self.target}"
            state, code = "prepared", "unknown"
            previous = self.journal.read(key)
            if previous and previous[1] != digest(report.text):
                key, state, code = None, "failed", "mismatch"
        with self.db:
            n = self.db.execute("""INSERT INTO worker_results(id,claim,business_key,state,code,receipt,checked_ms)
                VALUES(?,?,?,?,?,'',?) ON CONFLICT(id) DO NOTHING""",
                (job_id, job["claim"], key, state, code, self.now_ms())).rowcount
            if n == 1:
                audit.received(self.db, job, self.target, digest(report.text) if key else None, self.now_ms())
        if n != 1:
            # The previous pass is solely responsible for finishing a persisted claim.
            raise WorkerError("claim already in progress")
        if key is not None:
            # Retry only a preflight failure *before* any durable send reservation.
            # The journal reserves the key before it can enter the WeChat POST path.
            for delay in (0, 2, 6):
                if delay and valid():
                    time.sleep(delay)
                if not valid():
                    self._record(job_id, "failed", "expired")
                    return self._return(job_id)
                try:
                    self.journal.submit_once(self.agent, key, report.text, valid=valid)
                    break
                except AgentWechatError:
                    existing = self.journal.read(key)
                    if existing is None:
                        if delay < 6 and valid():
                            continue
                        self._record(job_id, "failed", "offline" if valid() else "expired")
                        return self._return(job_id)
                    if existing[1] != digest(report.text):
                        self._record(job_id, "failed", "mismatch")
                        return self._return(job_id)
                    break
            self._record(job_id, *_outcome(self.journal.read(key)))
        return self._return(job_id)

    def run_once(self):
        try:
            recovered = self.recover()
        except WorkerError:
            # Keep the result queued if the service didn't acknowledge it.
            recovered = "retry"
        try:
            self.agent.check_target()
            ready = True
        except AgentWechatError:
            ready = False
        response = self.api.post(dict(action="poll", groupName=self.name, targetHash=self.target,
                                      wechatReady=ready, live=self.live))
        if "job" not in response or type(response.get("nowMs")) is not int:
            raise WorkerError("invalid poll response")
        with self.db:
            audit.heartbeat(self.db, self.target, self.now_ms(), ready)
        if response["job"] is not None:
            return self.handle(response["job"], response["nowMs"], ready)
        if not ready:
            return "offline"
        return recovered


@contextmanager
def _single_process(path):
    """Only one worker can access this host's private queue at a time."""
    if os.name == "posix":
        import fcntl
        # The single-threaded CLI also creates SQLite journals during this block.
        old_mask = os.umask(0o077)
        try:
            flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(path, flags, 0o600), "r+b") as lock:
                local_settings._check_private(os.fstat(lock.fileno()))
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                yield  # closing the descriptor also releases the advisory lock
        finally:
            os.umask(old_mask)
        return
    import msvcrt
    with path.open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def main():
    try:
        root = local_settings.directory()
        with _single_process(root / "worker.lock"):
            config = local_settings.unseal("worker.dpapi")
            api = PushAPI(config["token"])
            agent = local_settings.client(live=config.get("live") is True)
            with closing(Journal(root / "outbox.sqlite")) as journal:
                result = Worker(api, agent, journal).run_once()
    except Exception:
        # Nothing from an HTTP exception, binding or DPAPI input may reach logs.
        result = "worker_error"
    print(result)
    return 0 if result in ("idle", "simulated", "accepted") else 1


if __name__ == "__main__":
    sys.exit(main())

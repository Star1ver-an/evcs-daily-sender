"""Redacted status for yesterday's scheduled task. No arbitrary recipient, date or text."""
from contextlib import closing
from datetime import datetime, timedelta
import json
import sys
import time

from daily_sender import BEIJING
from daily_worker import Worker, PushAPI, _single_process
from delivery import Journal
import local_settings

# These match the current platform defaults. The platform remains authoritative.
START_MINUTE = 8 * 60 + 30
END_MINUTE = 9 * 60
MAX_ATTEMPTS = 2
COOLDOWN = 300_000


def _date(ms):
    return (datetime.fromtimestamp(ms / 1000, BEIJING).date() - timedelta(days=1)).isoformat()


def _status(worker, ms, action="none"):
    day = _date(ms)
    jid = "daily-" + day
    db, target = worker.db, worker.target
    slot = db.execute("SELECT attempts,last_ms FROM inspection_budget WHERE day=? AND target=?",
                      (day, target)).fetchone() or (0, 0)
    key = "evcs:daily:" + day + ":" + target
    evidence = db.execute("""SELECT mode,body_hash,result,receipt FROM scheduled_evidence
                             WHERE job_id=? AND target=?""", (jid, target)).fetchone()
    pending = db.execute("SELECT state FROM worker_results WHERE id=?", (jid,)).fetchone()
    health = db.execute("SELECT last_poll_ms,ready FROM worker_health WHERE target=?", (target,)).fetchone()
    local = worker.journal.read(key)
    bj = datetime.fromtimestamp(ms / 1000, BEIJING)
    minute = bj.hour * 60 + bj.minute
    if evidence:
        mode, body_hash, result, receipt = evidence
        if result == "accepted":
            # Both the agent receipt and the platform result acknowledgment must match.
            ok = (mode == "live" and receipt and body_hash and not pending
                  and local == ("accepted", body_hash, receipt))
            state = "accepted" if ok else "uncertain"
        elif result == "simulated" and mode == "simulate":
            state = "simulated"
        elif result == "failed":
            state = "failed"
        elif result == "uncertain" or (local and local[0] != "accepted"):
            state = "uncertain"
        else:
            state = "awaiting_ack" if pending else "uncertain"
    elif local or pending:
        # A manual test for this day is not evidence of the scheduled delivery.
        state = "unlinked"
    elif not worker.live:
        state = "disabled"
    elif minute < START_MINUTE:
        state = "before_window"
    elif minute >= END_MINUTE:
        state = "overdue"
    elif not health or not 0 <= ms - health[0] <= 150000:
        state = "stale"
    elif not health[1]:
        state = "offline"
    else:
        state = "no_task"
    return dict(date=day, state=state, retry_count=slot[0], checked_ms=ms, action=action)


def inspect_worker(worker, retry=False):
    ms = worker.now_ms()
    result = _status(worker, ms)
    if retry is not True:
        return result
    day, state = result["date"], result["state"]
    if state in ("no_task", "offline", "stale") and worker.live:
        action = "poll"
    elif state in ("uncertain", "awaiting_ack"):
        action = "reconcile"
    else:
        return result | {"action": "blocked"}
    if result["retry_count"] >= MAX_ATTEMPTS:
        return result | {"action": "limit"}
    # Take the budget before doing I/O. The host lock serializes this with the normal timer.
    with worker.db:
        n = worker.db.execute("""INSERT INTO inspection_budget VALUES(?,?,1,?)
           ON CONFLICT(day,target) DO UPDATE SET attempts=attempts+1,last_ms=excluded.last_ms
           WHERE attempts<? AND last_ms<=?""", (day, worker.target, ms, MAX_ATTEMPTS, ms - COOLDOWN)).rowcount
    if n != 1:
        return result | {"action": "cooldown"}
    try:
        if action == "poll":
            # Only the normal, authenticated API can hand out a never-claimed task.
            # No new message is constructed from a missing receipt.
            if _status(worker, worker.now_ms())["state"] not in ("no_task", "offline", "stale"):
                return _status(worker, worker.now_ms(), "blocked")
            worker.run_once()
        else:
            # Recovery only queries the original receipt and/or replays its result.
            worker.recover(only="daily-" + day)
    except Exception:
        return _status(worker, worker.now_ms(), "error")
    return _status(worker, worker.now_ms(), action)


def inspect_day(retry=False):
    try:
        root = local_settings.directory()
        with _single_process(root / "worker.lock"):
            config = local_settings.unseal("worker.dpapi")
            agent = local_settings.client(live=config.get("live") is True)
            with closing(Journal(root / "outbox.sqlite")) as journal:
                return inspect_worker(Worker(PushAPI(config["token"]), agent, journal), retry)
    except Exception:
        ms = time.time_ns() // 1_000_000
        return dict(date=_date(ms), state="unavailable", checked_ms=ms, retry_count=0, action="error")


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["--retry"]):
        raise SystemExit("usage: watchdog.py [--retry]")
    result = inspect_day(retry=bool(sys.argv[1:]))
    print(json.dumps(result, separators=(",", ":")))
    raise SystemExit(0 if result["state"] == "accepted" else 2 if result["state"] == "unavailable" else 1)

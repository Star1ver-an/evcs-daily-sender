"""Evidence for the scheduled delivery only. Never store report text or account names."""
from datetime import date


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS scheduled_evidence(
        job_id TEXT PRIMARY KEY, target TEXT NOT NULL, mode TEXT NOT NULL,
        body_hash TEXT, result TEXT NOT NULL, receipt TEXT NOT NULL, updated_ms INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS worker_health(
        target TEXT PRIMARY KEY, last_poll_ms INTEGER NOT NULL, ready INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS inspection_budget(
        day TEXT NOT NULL, target TEXT NOT NULL, attempts INTEGER NOT NULL,
        last_ms INTEGER NOT NULL, PRIMARY KEY(day,target))""")


def received(db, job, target, body_hash, now):
    day = job.get("date")
    if (not isinstance(day, str) or job.get("id") != "daily-" + day
            or job.get("targetHash") != target or job.get("mode") not in ("live", "simulate")):
        return
    try:
        if date.fromisoformat(day).isoformat() != day:
            return
    except ValueError:
        return
    db.execute("""INSERT INTO scheduled_evidence VALUES(?,?,?,?,'pending','',?)
        ON CONFLICT(job_id) DO NOTHING""", (job["id"], target, job["mode"], body_hash, now))


def acknowledged(db, job_id, target, state, receipt, now):
    # Called in the same transaction that retires the result outbox record.
    db.execute("""UPDATE scheduled_evidence SET result=?,receipt=?,updated_ms=?
                  WHERE job_id=? AND target=? AND result IN ('pending','uncertain')""",
               (state, receipt, now, job_id, target))


def heartbeat(db, target, now, ready):
    db.execute("""INSERT INTO worker_health VALUES(?,?,?)
        ON CONFLICT(target) DO UPDATE SET last_poll_ms=excluded.last_poll_ms,ready=excluded.ready""",
               (target, now, int(ready)))

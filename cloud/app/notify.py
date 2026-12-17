"""Independent incident journal. No network calls unless --external is explicitly set."""

import hmac
import http.client
import json
import os
import sqlite3
import stat
import sys
import time
import uuid
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

HOME = Path("/events")
SAMPLE = Path("/export/status.json")
CHANNEL = Path("/channel/notify.json")
LABELS = {
    "wechat": ("微信专号已掉线，请核查专号登录状态。", "微信专号已重新上线。"),
    "renewal": ("微信运行令牌即将到期或状态不可读，请检查续期服务。", "微信运行令牌有效期已恢复。"),
    "probe": ("微信状态监控异常，暂时无法确认连接。", "微信状态监控已恢复。"),
}


def observe(sample, now):
    # Never infer logout or recovery from a missing/stale sample.
    try:
        stamp = sample["sampledMs"] // 1000
        if type(stamp) is not int or not 0 <= now - stamp <= 150:
            raise ValueError()
        wechat = sample["wechat"]
        if wechat not in ("online", "offline", "unknown"):
            raise ValueError()
        renewal = any(a["code"] == "renewal" and a["recoveredMs"] is None for a in sample["alerts"])
        return dict(
            probe=wechat == "unknown",
            renewal=renewal,
            wechat=None if wechat == "unknown" else wechat == "offline",
        )
    except (ValueError, TypeError, KeyError):
        return dict(probe=True, renewal=None, wechat=None)


def open_log(path):
    db = sqlite3.connect(path, timeout=4)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS active(code TEXT PRIMARY KEY, raised INTEGER, pending INTEGER);
    CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, code TEXT, phase TEXT,
        stamp INTEGER, state TEXT, attempts INTEGER, due INTEGER);
    """)
    return db


def update(db, sample, now, external=False):
    with db:
        for code, state in observe(sample, now).items():
            row = db.execute("SELECT raised,pending FROM active WHERE code=?", (code,)).fetchone()
            raised, since = row or (0, None)
            if state is None or state == bool(raised):
                since = None
            elif since is None or since > now:
                since = now
            elif now - since >= (90 if code == "probe" else 60):
                raised, since = int(state), None
                phase = "raised" if state else "recovered"
                db.execute(
                    "UPDATE events SET state='superseded' WHERE code=? AND state='pending'", (code,)
                )
                db.execute(
                    "INSERT INTO events VALUES(?,?,?,?,?,0,?)",
                    (uuid.uuid4().hex, code, phase, now, "pending" if external else "local", now),
                )
                print(
                    json.dumps(
                        dict(code=code, phase=phase, channel="https" if external else "local")
                    ),
                    flush=True,
                )
            db.execute("INSERT OR REPLACE INTO active VALUES(?,?,?)", (code, raised, since))
        db.execute("DELETE FROM events WHERE stamp<? AND state!='pending'", (now - 180 * 86400,))


def send(message):
    meta = CHANNEL.lstat()
    if not (
        stat.S_ISREG(meta.st_mode)
        and stat.S_IMODE(meta.st_mode) == 0o400
        and meta.st_uid == os.getuid()
        and meta.st_size < 8192
    ):
        raise ValueError()
    cfg = json.loads(CHANNEL.read_bytes())
    url = urlsplit(cfg["url"])
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or url.fragment
        or not isinstance(cfg["secret"], str)
        or len(cfg["secret"]) < 32
    ):
        raise ValueError()
    raw = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode()
    sig = hmac.new(cfg["secret"].encode(), raw, sha256).hexdigest()
    with closing(http.client.HTTPSConnection(url.hostname, url.port or 443, timeout=8)) as conn:
        conn.request(
            "POST",
            url.path + ("?" + url.query if url.query else "") or "/",
            body=raw,
            headers={
                "Content-Type": "application/json",
                "X-Daily-Signature": sig,
                "Idempotency-Key": message["id"],
            },
        )
        with conn.getresponse() as r:
            if not 200 <= r.status < 300:
                raise ValueError()


def dispatch(db, now, external=False):
    # Local incidents will never become outbound on later activation.
    with db:
        if not external:
            db.execute("UPDATE events SET state='local' WHERE state='pending'")
            return
        db.execute(
            "UPDATE events SET state='expired' WHERE state='pending' AND stamp<?", (now - 3600,)
        )
        row = db.execute(
            "SELECT id,code,phase,stamp,attempts FROM events "
            "WHERE state='pending' AND due<=? ORDER BY stamp LIMIT 1",
            (now,),
        ).fetchone()
        if not row:
            return
        key, code, phase, stamp, attempt = row
        try:
            send(
                dict(
                    id=key,
                    code=code,
                    phase=phase,
                    at=stamp,
                    message=LABELS[code][int(phase == "recovered")],
                )
            )
            result = "accepted"
        except Exception:
            print("notification unavailable", flush=True)
            result = "failed" if attempt >= 4 else "pending"
        db.execute(
            "UPDATE events SET state=?,attempts=attempts+1,due=? WHERE id=?",
            (result, now + min(600, 60 * 2**attempt), key),
        )


def main(args):
    os.umask(0o077)
    if args == ["status"]:
        with closing(sqlite3.connect("file:/events/alerts.sqlite?mode=ro", uri=True)) as db:
            print(
                json.dumps(
                    [
                        dict(code=k, phase=p, time=t, channel=s)
                        for k, p, t, s in db.execute(
                            "SELECT code,phase,stamp,state FROM events ORDER BY stamp DESC LIMIT 20"
                        )
                    ]
                )
            )
        return
    if args not in ([], ["--external"]):
        raise SystemExit(2)
    with closing(open_log(HOME / "alerts.sqlite")) as db:
        while True:
            now = int(time.time())
            try:
                data = json.loads(SAMPLE.read_bytes()) if SAMPLE.stat().st_size <= 131072 else {}
            except (ValueError, OSError, RecursionError):
                data = {}
            update(db, data, now, bool(args))
            dispatch(db, now, bool(args))
            (HOME / "heartbeat").touch()
            time.sleep(30)


if __name__ == "__main__":
    main(sys.argv[1:])

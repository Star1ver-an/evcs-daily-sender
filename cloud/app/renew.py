"""Rotate the two bounded Hub grants. Never start a session, send a message or revoke a grant."""

import argparse
import fcntl
import json
import os
import re
import signal
import stat
import sys
import tempfile
import threading
import time
from contextlib import closing
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from urllib.parse import quote

OWNER = Path("/run/secrets/wechat-api-token")
LEASES = Path("/leases")
UID = 24362
DAY = 86400
LIFETIME = 30 * DAY
LEAD = 7 * DAY
ROLES = {"monitor": ("reader.json", ["read"]), "sender": ("binding.json", ["read", "send"])}
IDENTITY = ("account", "name", "own", "thread", "target")
MAX_BYTES = 1024 * 1024


class RenewalError(Exception):
    """Messages are constant status codes, never Hub responses or user input."""


def check(ok, code="invalid_binding"):
    if not ok:
        raise RenewalError(code)


def unique(pairs):
    obj = dict(pairs)
    check(len(obj) == len(pairs), "duplicate_field")
    return obj


def printable(token):
    return isinstance(token, str) and re.fullmatch(r"[!-~]{1,4096}", token)


def request(token, path, data=None):
    # No proxy, redirects, arbitrary endpoint or exception detail in logs.
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
    method, body = "GET", None
    if data is not None:
        check(path == "/v1/tokens", "endpoint")
        method, body = "POST", json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    try:
        with closing(HTTPConnection("127.0.0.1", 6174, timeout=8)) as conn:
            conn.request(method, path, body=body, headers=headers)
            with conn.getresponse() as res:
                check(res.status not in (401, 403), "permission_denied")
                check(
                    res.status == 200 and res.headers.get_content_type() == "application/json",
                    "hub_response",
                )
                raw = res.read(MAX_BYTES + 1)
                check(len(raw) <= MAX_BYTES and res.length in (0, None), "hub_response")
        result = json.loads(raw.decode(), object_pairs_hook=unique)
        check(type(result) is dict, "hub_response")
        return result
    except (ValueError, HTTPException, OSError, RecursionError):
        raise RenewalError("hub_unavailable") from None


def secure_read(path, uid):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as src:
        st = os.fstat(src.fileno())
        check(
            stat.S_ISREG(st.st_mode)
            and st.st_nlink == 1
            and stat.S_IMODE(st.st_mode) == 0o400
            and st.st_uid == st.st_gid == uid
            and 0 < st.st_size <= 16384,
            "permissions",
        )
        return src.read(16385)


def save(path, data, uid):
    # The new inode is only published after the full content and metadata reach disk.
    fd, tmp = tempfile.mkstemp(prefix=".rotate-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(json.dumps(data, separators=(",", ":")).encode())
            out.flush()
            os.fchmod(fd, 0o400)
            os.fchown(fd, uid, uid)
            os.fsync(fd)
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(tmp).unlink(missing_ok=True)


def binding(path, plan):
    data = json.loads(secure_read(path, UID), object_pairs_hook=unique)
    check(type(data) is dict and set(data) == {*IDENTITY, "expiry", "token"})
    check(data["account"] == plan.account and data["name"] == plan.room)
    own, thread = data["own"], data["thread"]
    check(isinstance(own, str) and own and own.isprintable() and own == own.strip())
    check(isinstance(thread, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,247}@chatroom", thread))
    check(data["target"] == sha256(f"{own}\n{thread}".encode()).hexdigest())
    check(printable(data["token"]) and type(data["expiry"]) is int and data["expiry"] > 0)
    return data


def verify_account(token, bound):
    info = request(token, "/v1/accounts/" + quote(bound["account"], safe=""))
    check(
        info.get("id") == bound["account"]
        and info.get("ownUsername") == bound["own"]
        and info.get("authenticated") is True
        and info.get("profileRecoveryPending") is False
        and info.get("connection") == "online",
        "account_unverified",
    )


def grants(owner):
    result = request(owner, "/v1/tokens")
    rows = result.get("items")
    check(
        type(rows) is list and not result.get("nextCursor") and all(type(g) is dict for g in rows),
        "grant_list",
    )
    return rows


def validate(grant, name, account, scopes, expiry):
    check(
        type(grant) is dict
        and grant.get("name") == name
        and grant.get("accounts") == [account]
        and type(grant.get("scopes")) is list
        and sorted(grant["scopes"]) == sorted(scopes)
        and grant.get("revoked") is False
        and printable(grant.get("id"))
        and type(grant.get("expiresAt")) is int
        and grant["expiresAt"] == expiry,
        "grant_mismatch",
    )


def rotate(role, path, old, plan, owner, now):
    scopes = ROLES[role][1]
    # A stable label lets us recognize an ambiguous POST even across a crash.
    proof = sha256(json.dumps(old, sort_keys=True).encode()).hexdigest()[:24]
    label = f"wx-{role}-{proof}"
    stage = path.with_name(".renew-pending")
    verify_account(owner, old)
    pending = None
    if os.path.lexists(stage):
        candidate = json.loads(secure_read(stage, 0), object_pairs_hook=unique)
        if candidate["grant"]["name"] == label and candidate["grant"]["expiresAt"] > now + LEAD:
            pending = candidate
        else:
            stage.unlink()  # stale after a committed rotation, or itself due for replacement
    if not pending:
        # Native 4.8.0 does not deduplicate token creation. If the reply was lost,
        # the secret cannot be recovered from the grant list. Rate-limit replacements.
        for grant in grants(owner):
            if grant.get("name") == label and grant.get("revoked") is False:
                expiry = grant["expiresAt"]
                check(type(expiry) is int, "grant_list")
                cooldown = DAY if old["expiry"] > now + DAY else 3600
                check(expiry - LIFETIME + cooldown <= now, "unknown_grant_cooldown")
        expiry = now + LIFETIME
        data = dict(name=label, accounts=[plan.account], scopes=scopes, expiresAt=expiry)
        pending = request(owner, "/v1/tokens", data)
        validate(pending.get("grant"), label, plan.account, scopes, expiry)
        check(
            printable(pending.get("token")) and pending["token"] not in (old["token"], owner),
            "token_response",
        )
        save(stage, pending, 0)
    token, grant = pending["token"], pending["grant"]
    expiry = grant["expiresAt"]
    check(
        printable(token)
        and token not in (old["token"], owner)
        and now + LEAD < expiry <= now + LIFETIME,
        "staged_grant",
    )
    validate(grant, label, plan.account, scopes, expiry)
    verify_account(token, old)
    matching = [g for g in grants(owner) if g.get("id") == grant["id"]]
    check(len(matching) == 1, "grant_unconfirmed")
    validate(matching[0], label, plan.account, scopes, expiry)
    check(binding(path, plan) == old, "binding_changed")
    save(path, dict(old, token=token, expiry=expiry), UID)
    stage.unlink()
    return "renewed"


def status_code(exc):
    if isinstance(exc, RenewalError):
        return str(exc)
    if isinstance(exc, OSError):
        return "filesystem"
    return "invalid_data"


def run(plan, *, health=False):
    check(plan.continuous is True and plan.expiry is None, "continuous_only")
    now = int(time.time())
    paths = {k: LEASES / k / filename for k, (filename, _) in ROLES.items()}
    for path in paths.values():
        st = path.parent.lstat()
        check(stat.S_ISDIR(st.st_mode) and not st.st_mode & 0o022, "permissions")
    lock = os.open(paths["sender"].parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        if not health:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        saved = {role: binding(path, plan) for role, path in paths.items()}
        check(
            all(saved["sender"][key] == saved["monitor"][key] for key in IDENTITY)
            and saved["sender"]["token"] != saved["monitor"]["token"],
            "binding_mismatch",
        )
        result = {}
        for role, path in paths.items():
            old = saved[role]
            if old["expiry"] > now + LEAD:
                result[role] = "current"
            elif health:
                result[role] = "expired" if old["expiry"] <= now else "due"
            else:
                try:
                    owner = secure_read(OWNER, 10001).decode().strip()
                    check(
                        printable(owner)
                        and owner not in (saved["sender"]["token"], saved["monitor"]["token"]),
                        "owner",
                    )
                    result[role] = rotate(role, path, old, plan, owner, now)
                except Exception as exc:
                    result[role] = status_code(exc)
        return result
    finally:
        os.close(lock)


def tick(plan, health=False):
    try:
        result = run(plan, health=health)
    except Exception as exc:
        result = {"error": status_code(exc)}
    ok = all(v in ("current", "renewed") for v in result.values())
    print(json.dumps({"ok": ok, "time": int(time.time()), **result}), flush=True)
    return 0 if ok else 1


def restrict(event, args):
    if event == "socket.connect" and args[1] != ("127.0.0.1", 6174):
        raise PermissionError("loopback only")
    if event in ("subprocess.Popen", "os.system", "socket.bind"):
        raise PermissionError("client only")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--once", action="store_true")
    modes.add_argument("--check", action="store_true")
    opts = parser.parse_args()
    os.umask(0o077)
    sys.addaudithook(restrict)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        from settings import PLAN

        check(
            os.getuid() == 0 and PLAN.continuous is True and PLAN.expiry is None, "continuous_only"
        )
    except Exception:
        print('{"ok":false,"error":"configuration"}', flush=True)
        return 2
    if opts.check or opts.once:
        return tick(PLAN, health=opts.check)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    while not stop.is_set():
        tick(PLAN)
        stop.wait(3600)
    return 0


if __name__ == "__main__":
    sys.exit(main())

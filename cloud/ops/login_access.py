"""在已绑定的 Linux 主机上显式签发或轮换单一专号的扫码登录授权。不会登录或发消息。"""

import fcntl
import json
import os
import stat
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from urllib.parse import quote

OPS = Path(__file__).resolve().parent
sys.path[:0] = [str(OPS), str(OPS.parent / "app")]
import renew
import setup as bootstrap

UID = renew.UID
# The pinned wx 4.8 CLI resolves --account via GET /v1/accounts before starting the QR flow.
LOGIN_SCOPES = ["read", "login"]
COMMANDS = {"issue": "签发登录授权", "rotate": "轮换登录授权"}


def directory(path, uid, gid, mode):
    meta = path.lstat()
    renew.check(stat.S_ISDIR(meta.st_mode) and
                (meta.st_uid, meta.st_gid, stat.S_IMODE(meta.st_mode)) == (uid, gid, mode), "permissions")


def verify(plan, private):
    # Match both independently bound roles, including the original account and thread.
    records = {}
    for role, (filename, _) in renew.ROLES.items():
        directory(private / role, 0, UID, 0o710)
        records[role] = renew.binding(private / role / filename, plan)
    reader, sender = records["monitor"], records["sender"]
    renew.check(all(reader[k] == sender[k] for k in renew.IDENTITY), "binding_mismatch")
    renew.check(min(reader["expiry"], sender["expiry"]) > time.time(), "expired_binding")
    owner = renew.secure_read(private / "owner", bootstrap.HUB_UID).decode("ascii").strip()
    renew.check(renew.printable(owner) and len({owner, reader["token"], sender["token"]}) == 3, "owner")
    info = renew.request(reader["token"], "/v1/accounts/" + quote(plan.account, safe=""))
    # A disconnected account still needs to be able to obtain its sign-in grant.
    renew.check(info.get("id") == plan.account and info.get("ownUsername") == reader["own"], "account_unverified")
    return owner, reader, sender


def current(path):
    if path.parent.exists():
        # The entire directory is exposed read-only to the login service.
        renew.check(all(p.name == "token" for p in path.parent.iterdir()), "unexpected_file")
    if not os.path.lexists(path):
        return None
    raw = renew.secure_read(path, UID).decode("ascii")
    token = raw.removesuffix("\n")
    renew.check(renew.printable(token), "invalid_login_token")
    return token


def publish(path, token):
    # Publish a raw, one-line wx token by atomic rename. Only this directory is mounted.
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".login-")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(token.encode("ascii") + b"\n")
            out.flush()
            os.fchmod(fd, 0o400)
            os.fchown(fd, UID, UID)
            os.fsync(fd)
        os.replace(name, path)
        folder = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)
    finally:
        Path(name).unlink(missing_ok=True)


def issue(plan, private, saved, previous):
    owner, reader, sender = saved
    now = int(time.time())
    # A lost POST response must not create a stream of fresh grants on retries.
    label = "wx-login-" + sha256((reader["target"] + "\n" + (previous or "")).encode()).hexdigest()[:24]
    stage = private / ".login-pending"
    pending = None
    if os.path.lexists(stage):
        pending = json.loads(renew.secure_read(stage, 0), object_pairs_hook=renew.unique)
        renew.check(type(pending) is dict, "pending")
        # Interrupted after the atomic replacement but before deleting the stage.
        # The published login token is already the sole copy needed for rotation.
        if previous and pending.get("token") == previous:
            stage.unlink()
            pending = None
    if pending is not None:
        expiry = pending["grant"]["expiresAt"]
        renew.check(type(expiry) is int and now < expiry <= now + renew.LIFETIME, "pending")
    else:
        for grant in renew.grants(owner):
            if grant.get("name") == label and grant.get("revoked") is not True:
                renew.check(type(grant.get("expiresAt")) is int and grant["expiresAt"] <= now, "unknown_grant")
        expiry = now + renew.LIFETIME
        pending = renew.request(owner, "/v1/tokens", dict(
            name=label, accounts=[plan.account], scopes=LOGIN_SCOPES, expiresAt=expiry,
        ))
    grant, token = pending["grant"], pending["token"]
    renew.validate(grant, label, plan.account, LOGIN_SCOPES, expiry)
    renew.check(renew.printable(token) and token not in (owner, reader["token"], sender["token"], previous),
                "token_response")
    if not os.path.lexists(stage):
        # Only root may recover the pending result; it is never inside the login mount.
        renew.save(stage, {"grant": grant, "token": token}, 0)
    # Verify the exact scopes via the admin endpoint,
    # never by starting an actual QR session with the candidate token.
    matching = [g for g in renew.grants(owner) if g.get("id") == grant["id"]]
    renew.check(len(matching) == 1, "grant_unconfirmed")
    renew.validate(matching[0], label, plan.account, LOGIN_SCOPES, expiry)
    renew.check(verify(plan, private) == saved and time.time() < expiry, "binding_changed")
    path = private / "login" / "token"
    directory(path.parent, 0, UID, 0o710)
    renew.check(current(path) == previous, "token_changed")
    publish(path, token)
    stage.unlink()
    return expiry


def run(plan, command):
    renew.check(command in COMMANDS and sys.platform.startswith("linux") and os.geteuid() == 0, "admin_required")
    root = bootstrap.RUNTIME
    private = root / "private"
    directory(root, 0, 0, 0o700)
    directory(private, 0, 0, 0o700)
    lock = os.open(private, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        bootstrap.check_owner()
        saved = verify(plan, private)
        folder, bridge = private / "login", root / "login-bridge"
        if os.path.lexists(folder):
            directory(folder, 0, UID, 0o710)
        token = current(folder / "token")
        renew.check((token is None) == (command == "issue"), "wrong_command")
        renew.check(token not in (saved[0], saved[1]["token"], saved[2]["token"]), "token_mismatch")
        phrase = COMMANDS[command]
        print("仅为本机已绑定专号签发 30 天 read 和 login 权限，不含发送及管理权限。旧授权按原期限到期。")
        renew.check(input(f"确认请完整输入「{phrase}」：") == phrase, "cancelled")
        renew.check(verify(plan, private) == saved, "binding_changed")
        bootstrap.ensure_dir(folder, 0, UID, 0o710)
        bootstrap.ensure_dir(bridge, UID, 1000, 0o2750)
        renew.check(current(folder / "token") == token, "token_changed")
        expiry = issue(plan, private, saved, token)
        until = datetime.fromtimestamp(expiry, timezone(timedelta(hours=8))).isoformat(timespec="seconds")
        print(f"登录授权已保存，有效期至 {until}。未触发微信登录；到期前请执行 rotate。")
    finally:
        os.close(lock)


def main(args):
    if len(args) != 1 or args[0] not in COMMANDS:
        print("用法：python3 -IB ops/login_access.py issue|rotate", file=sys.stderr)
        return 2
    try:
        from settings import PLAN
        run(PLAN, args[0])
        return 0
    except (EOFError, KeyboardInterrupt):
        print("操作已中止，请核对本机授权状态后再试。", file=sys.stderr)
    except Exception as exc:
        errors = {
            "admin_required": "请在已绑定的 Linux 主机使用 root 执行。",
            "wrong_command": "首次签发用 issue，已有登录授权请用 rotate。",
            "cancelled": "未确认，不签发授权。",
            "unknown_grant": "上次签发结果不明，拒绝重复签发，请先核对 Hub 中本实例的登录授权。",
        }
        message = errors.get(str(exc)) if isinstance(exc, renew.RenewalError) else None
        print(message or "操作未完成，请检查原专号绑定、凭据权限、Hub 授权和待核验记录。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    os.umask(0o077)
    sys.addaudithook(renew.restrict)
    sys.exit(main(sys.argv[1:]))

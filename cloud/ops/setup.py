"""在独立 Linux 主机上初始化 Agent-WeChat。此工具不启动发送程序，也不发消息。"""

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import shlex
import stat
import subprocess
import sys
import time
from pathlib import Path

CLOUD = Path(__file__).resolve().parents[1]
RUNTIME = CLOUD / "runtime"
EXEC = ["docker", "compose", "exec", "-T", "hub"]
WX = EXEC + ["wx", "--json", "--token-file", "/run/secrets/wechat-api-token"]
HUB_UID, WORKER_UID = 10001, 24362


class SetupError(Exception):
    """只向操作员展示预先定义的错误，不输出上游响应或凭据。"""


def require(condition, message):
    if not condition:
        raise SetupError(message)


def ensure_dir(path, uid, gid, mode):
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    else:
        os.chown(path, uid, gid)
        path.chmod(mode)  # chown 可能清除 setgid
    st = path.lstat()
    require(
        stat.S_ISDIR(st.st_mode)
        and (st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)) == (uid, gid, mode),
        f"{path.name} 目录类型、所有者或权限不符，请先核查。",
    )


def write_new(path, data, uid):
    """独占创建。写完并同步后才交给容器用户。"""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
            os.fchown(out.fileno(), uid, uid)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def check_owner():
    st = (RUNTIME / "private/owner").lstat()
    require(
        stat.S_ISREG(st.st_mode)
        and stat.S_IMODE(st.st_mode) == 0o400
        and st.st_uid == HUB_UID
        and st.st_nlink == 1
        and st.st_size >= 44,
        "owner 文件异常，请检查原始备份，切勿随意替换。",
    )


def init():
    ensure_dir(RUNTIME, 0, 0, 0o700)
    ensure_dir(RUNTIME / "private", 0, 0, 0o700)
    for name in ("wx-data", "wx-cache"):
        ensure_dir(RUNTIME / name, HUB_UID, HUB_UID, 0o700)
    ensure_dir(RUNTIME / "records", WORKER_UID, WORKER_UID, 0o700)
    for name in ("input", "bridge", "export"):
        ensure_dir(RUNTIME / name, WORKER_UID, 1000, 0o2750)
    owner = RUNTIME / "private/owner"
    if not os.path.lexists(owner):
        require(
            not any((RUNTIME / "wx-data").iterdir()) and not any(owner.parent.iterdir()),
            "已有微信数据或凭据但缺少 owner，请恢复备份。",
        )
        write_new(owner, base64.b64encode(secrets.token_bytes(32)) + b"\n", HUB_UID)
    check_owner()
    for role in ("sender", "monitor"):
        ensure_dir(RUNTIME / "private" / role, 0, WORKER_UID, 0o710)
    ensure_dir(RUNTIME / "notifications", 24363, 24363, 0o700)
    ensure_dir(RUNTIME / "channel", 24363, 24363, 0o700)
    print("运行目录检查通过。请启动 docker compose up -d hub，再执行 login。")


def wx(*args):
    result = subprocess.run(
        WX + list(args),
        cwd=CLOUD,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=30,
    )
    require(result.returncode == 0, "微信命令失败，请检查 hub 状态、授权和网络后重试。")
    value = json.loads(result.stdout)
    require(type(value) is dict, "微信服务响应格式异常。")
    return value


def account(plan, *, create=False):
    rows = wx("accounts", "list")["items"]
    if create and rows == []:
        wx("accounts", "create", plan.account)
        rows = wx("accounts", "list")["items"]
    require(
        len(rows) == 1 and rows[0]["id"] == plan.account,
        "需要一个独立的账号槽位，且与计划中的账号一致。",
    )
    return rows[0]


def online(row):
    return (
        row.get("authenticated") is True
        and row.get("connection") == "online"
        and row.get("profileRecoveryPending") is False
    )


def scan(account_id):
    # 仅在 hub 的 /tmp 内存盘生成。不要把二维码或登录响应放进日志。
    png = f"/tmp/wx-login-{secrets.token_hex(12)}.png"
    remote = f"cd {shlex.quote(str(CLOUD))} && docker compose exec -T hub cat {png}"
    print(
        "请在 270 秒内用项目专号扫码并在手机确认。等待约 5 秒后，"
        "在可信电脑的另一终端执行以下示例（Bash，将 HOST 换为有 Docker 权限的 SSH 目标）。\n"
        f"umask 077\nssh -T HOST {shlex.quote(remote)} > {Path(png).name}\n"
        "打开生成的 PNG 文件，确认后立即删除电脑上的文件。"
        "请勿转发、上传或在共享屏幕中展示二维码。",
        flush=True,
    )
    try:
        result = subprocess.run(
            WX
            + [
                "--account",
                account_id,
                "auth",
                "login",
                "--strategy",
                "qr",
                "--qr-refresh",
                "manual",
                "--timeout",
                "270",
                "--qr-output",
                png,
            ],
            cwd=CLOUD,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=290,
        )
        require(result.returncode == 0, "扫码未完成或二维码已过期，请重新执行 login。")
    finally:
        cleanup = subprocess.run(
            EXEC + ["rm", "-f", png],
            cwd=CLOUD,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
        require(cleanup.returncode == 0, "二维码清理未确认，请检查 hub 临时目录。")


def login(plan):
    row = account(plan, create=True)
    if row.get("authenticated") is not True or row.get("connection") != "online":
        scan(plan.account)
    for _ in range(15):
        if online(account(plan)):
            print("账号已在线。首次部署请核对计划后执行 bind，原账号复登无需重新绑定。")
            return
        time.sleep(2)
    raise SetupError("账号仍离线或正在同步，稍后重新执行 login 检查。")


def resolve(plan):
    row = account(plan)
    own = row.get("ownUsername")
    require(
        online(row)
        and row.get("contactSyncReady") is not False
        and isinstance(own, str)
        and own.isprintable()
        and own.strip(),
        "账号未在线或通讯录未同步，请先检查登录状态。",
    )
    prefix = ["--account", plan.account, "groups"]
    matches = []
    cursor = []
    for _ in range(100):
        page = wx(*prefix, "list", "--limit", "100", *cursor)
        matches.extend(
            g["id"] for g in page["items"] if plan.room in (g.get("name"), g.get("displayName"))
        )
        if not page.get("nextCursor"):
            break
        cursor = ["--cursor", page["nextCursor"]]
    else:
        raise SetupError("群列表查询未结束，拒绝绑定。")
    require(len(matches) == 1, "群名无匹配或有重名，须先确保该群名称唯一。")
    thread = matches[0]
    require(re.fullmatch(r"[A-Za-z0-9_-]{6,247}@chatroom", thread), "群会话格式异常。")
    group = wx(*prefix, "get", thread)
    require(
        group.get("name") == group.get("displayName") == plan.room
        and group.get("roomId") == group.get("id") == thread
        and group.get("accountId", plan.account) == plan.account
        and group.get("isInGroup") is True,
        "群身份或成员资格不匹配，拒绝绑定。",
    )
    return own, thread


def revoke(names):
    """签发或写入中断时只撤销本次随机命名的授权。"""
    try:
        for item in wx("tokens", "list")["items"]:
            if item.get("name") in names:
                wx("tokens", "revoke", item["id"])
                names.remove(item["name"])
    except Exception:
        pass
    if names:
        print("请用 tokens list 核查并撤销本次可能残留的授权", *names, file=sys.stderr)


def bind(plan):
    private = RUNTIME / "private"
    paths = {
        "reader": private / "monitor" / "reader.json",
        "binding": private / "sender" / "binding.json",
    }
    expiry = int(time.time()) + 30 * 86400 if plan.expiry is None else plan.expiry
    grants = [
        ("reader", ["--scopes", "read"]),
        ("binding", ["--scopes", "read", "--scopes", "send"]),
    ]
    require(
        not any(
            os.path.lexists(private / f"{role}.json") or os.path.lexists(paths[role])
            for role, _ in grants
        ),
        "已有授权文件，拒绝覆盖。请先停用旧实例、核对并撤销原授权。",
    )
    require(expiry > time.time(), "计划授权已过期。")
    own, thread = resolve(plan)
    tail = thread.split("@")[0][-6:]
    print(
        f"目标群「{plan.room}」，群 ID 末六位 {tail}。将签发只读和读发授权，"
        "群限制由发送程序执行。此步骤不会发送消息。"
    )
    require(
        input(f"核对无误后请输入 绑定 {tail} 并回车：") == f"绑定 {tail}",
        "未确认绑定，未创建授权。",
    )
    require(
        resolve(plan) == (own, thread) and expiry > time.time(),
        "确认期间身份或授权发生变化，请重新核对。",
    )
    record = dict(
        account=plan.account,
        own=own,
        name=plan.room,
        thread=thread,
        expiry=expiry,
        target=hashlib.sha256(f"{own}\n{thread}".encode()).hexdigest(),
    )
    created, names = [], []
    run = secrets.token_hex(8)
    try:
        for role, scopes in grants:
            name = f"wx-daily-{run}-{role}"
            names.append(name)
            result = wx(
                "tokens",
                "create",
                name,
                "--accounts",
                plan.account,
                *scopes,
                "--expires-at",
                str(expiry),
            )
            token = next(
                (
                    result.get(k)
                    for k in ("token", "secret", "value", "apiKey")
                    if isinstance(result.get(k), str)
                ),
                None,
            )
            require(token and re.fullmatch(r"[!-~]{1,4096}", token), "签发响应异常。")
            path = paths[role]
            write_new(path, json.dumps(dict(record, token=token)).encode(), WORKER_UID)
            created.append(path)
    except BaseException:
        revoke(names)
        for path in created:
            path.unlink(missing_ok=True)
        raise
    print("已绑定。凭据仅写入 runtime/private，尚未启动发送程序。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("init", "login", "bind"))
    action = parser.parse_args().command
    require(
        sys.platform.startswith("linux") and os.geteuid() == 0,
        "请在独立 Linux 主机上以 root 执行。",
    )
    os.umask(0o077)
    if action == "init":
        init()
        return
    check_owner()
    sys.path.insert(0, str(CLOUD / "app"))
    from settings import PLAN

    if action == "login":
        login(PLAN)
    else:
        bind(PLAN)


if __name__ == "__main__":
    try:
        main()
    except SetupError as exc:
        sys.exit(str(exc))
    except (KeyboardInterrupt, EOFError):
        sys.exit("操作已取消。")
    except Exception as exc:
        sys.exit(f"操作未完成（{type(exc).__name__}），请检查计划、运行目录、Docker 和 hub。")

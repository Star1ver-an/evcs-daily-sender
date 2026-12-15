"""First-device setup and simulation. No scheduled work or messages are submitted here."""

from contextlib import closing
from datetime import datetime
import getpass
import os
import re
import secrets
import sys
import warnings

from agent_wechat import AgentWechat, AgentWechatError
from daily_sender import BEIJING, STATIONS
from daily_worker import PushAPI, Worker, _single_process
from delivery import Journal, digest
import local_settings


def _private_input(label):
    # Don't let getpass fall back to echoing input or read secrets from a pipe.
    if not sys.stdin.isatty():
        raise PermissionError("需要交互式终端")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        value = getpass.getpass(label + "（隐藏输入）> ")
    if not value or value.strip() != value or len(value) > 4096 or not value.isprintable():
        raise ValueError("输入无效")
    return value


def _initialize(root):
    if any(local_settings.config_path(name).exists() for name in ("worker.dpapi", "wechat.dpapi")):
        raise FileExistsError("已配置本设备")
    if (root / "outbox.sqlite").exists():
        raise FileExistsError("发现原任务账本")
    print("请在新设备的本机终端输入专号限定令牌及已核实的绑定信息。不要使用所有者令牌。")
    token = _private_input("Agent-WeChat 专号令牌")
    account = _private_input("本机账号 ID")
    own = _private_input("专号 ownUsername")
    thread = _private_input("已核实的普通群会话 ID")
    name = _private_input("该群当前完整显示名称")
    if len(name.encode("utf-16-le")) > 128 or len(own) > 128 or re.search(r"\s", own):
        raise ValueError("群名或账号格式无效")
    probe = AgentWechat(token, account, thread, own_username=own, group_name=name)
    probe.check_target()  # Only GET account and group on loopback.
    binding = dict(token=token, account=account, thread=thread, own=own, name=name, allow_daily_reports=False)
    config = dict(token=secrets.token_hex(32), live=False)
    # Exclusive creation under the worker lock. Never overwrite an existing credential.
    created = []
    try:
        for filename, settings in (("wechat.dpapi", binding), ("worker.dpapi", config)):
            path = local_settings.config_path(filename)
            local_settings.seal(filename, settings)
            created.append(path)
            if local_settings.unseal(filename) != settings:
                raise RuntimeError("配置写入复核失败")
    except BaseException:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    if os.name == "posix":
        print("已创建仅当前账户可读写的 Linux 配置文件。请使用受保护的持久卷，文件内容未额外加密。")
    else:
        print("已使用 Windows 当前用户的 DPAPI 保护配置。")
    print("绑定核验通过，已关闭本机和群会话的正式发送授权。")
    return config, probe


def _check():
    config = local_settings.unseal("worker.dpapi")
    PushAPI(config["token"])  # Format check only. Never contacts the platform.
    agent = local_settings.client(live=config.get("live") is True)
    agent.check_target()
    print("账号和群绑定核验通过。未领取任务，未提交消息。")
    try:
        agent.target_hash()
    except AgentWechatError:
        print("正式发送仍被本机或群绑定限制。")
    else:
        print("本机与绑定均具备正式发送授权，请另行核实平台侧开关。")
    return config, agent


def _selftest():
    """Exercise poll, full text validation, simulation and acknowledgement using only memory."""
    stamp = int(datetime(2026, 1, 2, 8, 30, tzinfo=BEIJING).timestamp() * 1000)
    rows = [dict(stationId=code, name=name, coverage="complete", pendingCount=0, amountMismatch=False,
                 orderCount=1, energyWh="1000", totalFen="100", electricityFen="80", serviceFen="20")
            for code, name in STATIONS]
    manual = [dict(stationId=code, generationKwh="0", saleYuan="0", chargingNote="", solarNote="")
              for code, _ in STATIONS]
    body = "场站\n1.充电量：1度\n2.充电次数：1次\n3.收入：1.00元\n4.电费：0.80元\n5.服务费：0.20元\n光伏发电量0度，售电收入0元"
    report = dict(date="2026-01-01", ready=True, changed=False, revision=1, asOfMs=stamp, updatedMs=stamp,
                  stations=rows, manual=manual, text="1月1日运营日报\n" + "\n\n".join(n + body for _, n in STATIONS))

    class FakeHub:
        group_name = "offline"

        def binding_hash(self):
            return digest("offline")

        def target_hash(self):
            raise AgentWechatError("仅演练")

        def check_target(self):
            pass

    agent = FakeHub()
    job = dict(id="selftest", claim="0"*32, mode="simulate", date=report["date"], report=report, requirePv=True,
               deadlineMs=stamp+60000, targetHash=agent.binding_hash(), groupName=agent.group_name)

    class FakeAPI:
        confirmed = False

        def post(self, payload):
            if payload.get("action") == "poll" and payload.get("live") is False:
                return {"nowMs": stamp, "job": job}
            if payload == dict(action="result", id=job["id"], claim=job["claim"], state="simulated",
                               code="ok", receipt=""):
                self.confirmed = True
                return {"ok": True}
            raise RuntimeError("模拟状态异常")

    api = FakeAPI()
    with closing(Journal(":memory:")) as journal:
        outcome = Worker(api, agent, journal, now_ms=lambda: stamp).run_once()
        if outcome != "simulated" or not api.confirmed or journal.db.execute("SELECT 1 FROM deliveries").fetchone():
            raise RuntimeError("模拟校验失败")
    print("本机离线模拟通过，未读取设备配置，未联网。")


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] not in ("init", "check", "selftest"):
        print("用法  python -B -X utf8 bootstrap.py init | check | selftest")
        return 2
    try:
        if args[0] == "selftest":
            _selftest()
            return 0
        root = local_settings.directory()
        with _single_process(root / "worker.lock"):
            config, agent = _initialize(root) if args[0] == "init" else _check()
            print("请由数据平台管理员配置以下两项 SHA-256 摘要，并保持正式目标未启用。")
            print("JIEDIAN_PRODUCTION_DAILY_AGENT_SHA256=" + digest(config["token"]))
            print("JIEDIAN_PRODUCTION_DAILY_GROUP_SHA256=" + agent.binding_hash())
        return 0
    except FileExistsError:
        print("已有配置或账本，未覆盖。请用 check 复核，迁移前先处理所有未完成的原任务。")
    except AgentWechatError:
        print("专号或群身份未核实，请检查本机客户端、限定令牌及群绑定。")
    except (Exception, KeyboardInterrupt):
        print("操作未完成，请核对终端、输入、运行目录权限及设备锁。")
    return 1


if __name__ == "__main__":
    sys.exit(main())

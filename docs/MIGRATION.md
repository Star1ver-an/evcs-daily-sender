# 从 Windows 迁移发送设备

> 历史方案使用占位域名 `console.example.invalid` 和合成站点。新版部署请阅读 [长期运行手册](../cloud/README.md)。如需单独维护旧版，请在私有部署副本中配置 `worker/daily_worker.py`、`worker/report_reader.py` 和 `tools/muse_probe.py` 的目标域名，以及 `worker/daily_sender.py` 的站点映射。完成配置后再执行网络检查。

## 1. 确定运行位置

首选组织可管理的常开 Linux 主机，建议独立非特权用户、受保护的持久卷、稳定的出口和可信系统时钟。也可用长期保持当前用户登录的 Windows 电脑。不要默认将微信聊天资料放到共享业务服务器或第三方智能体的文件区。

平台工作台的入口受办公网络准入限制。请在候选机器运行以下命令。

```sh
git clone https://github.com/Star1ver-an/evcs-daily-sender.git "$HOME/evcs-daily-sender"
cd "$HOME/evcs-daily-sender"
python3 -B -X utf8 worker/bootstrap.py selftest
python3 -B tools/muse_probe.py --network
```

匿名空请求返回 401 表示通过了网络层并到达需要身份校验的入口。它不能证明设备已绑定。403、意外重定向、时钟偏差或连接异常应先由网络管理员核实。保留现有访问限制，使用批准的出口；不要改为全网放行。当前工作程序仅允许直连或本机无凭据 HTTP 正向代理的 HTTPS 隧道，目的地址固定。Agent-WeChat 始终走本机回环。

## 2. 安全切换

1. 在工作台保持“关闭定时任务”，处理所有已领取、回执待查及失败任务。记录最后一个已确认的正式营业日。旧机器留存加密配置和账本供核查。
2. 确认新机的运行条件后，在旧电脑停用任务 `EVCS-DailyReport-Sender`。待当前进程退出并核对未决消息后，再切换专号登录。Windows 用户密钥保护文件不能直接迁往 Linux。
3. 在新机器安装经核准的 [Agent-WeChat](https://github.com/thisnick/agent-wechat/releases) 版本。本项目按 v4.8.0 接口编写。参阅[环境要求](https://thisnick.github.io/agent-wechat/zh-cn/setup/requirements/)和[服务器运行指南](https://thisnick.github.io/agent-wechat/zh-cn/start/run/)。可采用 Linux 原生守护进程或 Docker 部署，二选一。核实监听在 127.0.0.1 的 6174 端口，不能公开对外服务。
4. 由专号持有人在新设备确认登录。核对账号 ID、ownUsername、群会话 ID、完整群名和成员资格。为该专号签发独立的 read、send 范围令牌。不要给发送程序所有者令牌。使用第三方微信客户端存在账号限制风险，须先核实账号授权和[适用协议](https://oper.my-qcloud.com/cgi-bin/readtemplate?lang=zh_CN&s=default&t=weixin_agreement)。
5. 由持有人在新设备的私人终端执行绑定命令。输入由终端隐藏。不要把令牌放在 Git、聊天、环境演示、脚本参数或命令历史中。

```sh
python3 -B -X utf8 worker/bootstrap.py init
python3 -B -X utf8 worker/bootstrap.py check
```

首次绑定会验证本机账号和群身份，生成新的平台机器凭据。已有配置或账本不会被覆盖。Windows 默认目录为当前用户 LocalAppData 下的 EVCS/DailySender，使用 DPAPI。Linux 默认目录为 `~/.local/state/evcs-daily-sender`，目录权限 0700，私有文件 0600，校验所有者且拒绝非预期链接。Linux JSON **没有应用层加密**，务必配合加密磁盘、私有账户和备份策略。自定义路径可通过 `EVCS_DAILY_HOME` 设置绝对地址，所有入口必须使用同一目录。

## 3. 接入现有服务器

将绑定程序输出的两个摘要经授权变更步骤交给平台管理员。原始令牌始终保留在新设备。配置切换前留存旧摘要的安全备份。表中为公开版示例变量名，需映射到各自平台的配置项。

| 服务器配置 | 作用 |
|---|---|
| EVCS_DAILY_AGENT_SHA256 | 新设备独立访问凭据的 SHA-256 |
| EVCS_DAILY_GROUP_SHA256 | 已核实的专号与群会话绑定摘要 |
| EVCS_DAILY_LIVE_TARGET | 演练期间保持未设置 |

只需要现有的 `POST /daily-sender/v1`。轮询动作 poll 只领取平台分派的任务，result 仅回传该任务的结果。服务端不允许通过此凭据变更工作台配置。更换设备时必须切换平台摘要，否则新设备会收到 401 或 403。不要把摘要当令牌输入。

## 4. 安装定时检查

### Linux

以下命令假定代码位于 `~/evcs-daily-sender` 且 /usr/bin/python3 为 3.11+。如部署路径不同，请同步修改 unit。仅在支持用户 systemd 的授权常开主机执行。

```sh
mkdir -p "$HOME/.config/systemd/user"
install -m 0644 deploy/evcs-daily-sender.{service,timer} "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now evcs-daily-sender.timer
systemctl --user list-timers evcs-daily-sender.timer
journalctl --user -u evcs-daily-sender.service -n 20
```

上例花括号展开需要 Bash。用户退出会话后仍需运行时，由主机管理员检查用户服务是否允许持续运行，例如 `loginctl show-user "$USER" -p Linger`。Agent-WeChat 自身也应按其官方指引设置自启和恢复，单独启动发送脚本无法替代它。不要在同机同时安装两套轮询。

### Windows

在仓库根目录的 PowerShell 执行。先检查输出，再安装。本脚本拒绝覆盖原任务，只接受默认目录内两项正式开关均关闭的凭据。

```powershell
.\deploy\install-windows.ps1 -WhatIf
.\deploy\install-windows.ps1
Get-ScheduledTaskInfo -TaskName EVCS-DailyReport-Sender
```

## 5. 验收与回退

1. 打开工作台的「运营日报 → 推送配置」，核对专号状态、绑定群和最后连接。保持定时任务关闭，先做手动模拟和失败演练。
2. 选择定时模拟，核实次日任务、回执和站内告警。确认离线后能恢复、重启后账本保留、时钟准确，随后恢复关闭。
3. 只有另行确认正式群、时间和数据披露范围后，再由管理员处理服务器正式目标、设备 live 授权、具体绑定 allow_daily_reports 授权及工作台正式开关。仓库不提供一键群发。输入群名不能改变真实会话。
4. 若失败，先停新机定时检查，保留账本，核对在途任务，恢复旧摘要并核实旧设备登录。旧机先模拟后恢复。不要对回执不明的消息手工补发。

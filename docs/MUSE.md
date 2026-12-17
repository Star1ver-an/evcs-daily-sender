# Meta Muse 云电脑评估与巡检接入

> 历史方案使用占位域名 `console.example.invalid` 和合成站点。新版部署请阅读 [长期运行手册](../cloud/README.md)。如需单独维护旧版，请在私有部署副本中配置 `worker/daily_worker.py`、`worker/report_reader.py` 和 `tools/muse_probe.py` 的目标域名，以及 `worker/daily_sender.py` 的站点映射。完成配置后再执行网络检查。

## 建议

优先将 Agent-WeChat 和发送端放在一个受控常开 Linux 环境，让 Muse 独立定时核验结果。这样 Muse 不需要微信账号、群 ID、真实日报和数据平台管理员凭据。如果在 Muse 的虚拟机上同时运行两者，应先做不含经营信息的连续可用性验证，并接受同一故障可能让发送与巡检一起中断的风险。

- [Muse 官网](https://muse.ai/)与[技术架构说明](https://muse.ai/blog/security-and-safety-for-ai-agents-our-approach-with-muse)确认持久化 Linux 云电脑、定时任务和网络权限审批。宿主机权限、固定网络出口、持续微信连接、分钟级执行保证及第三方服务重启自启，需要在自己的账号上验证。
- [Muse 连接器说明](https://www.meta.com/help/superintelligence/1687253048996149/)和[授权说明](https://www.meta.com/help/superintelligence/1385290430137537/)可用于评估自定义连接器。以账号实际开放功能为准，不能连接时保留只读人工巡检。
- [Agent-WeChat 环境要求](https://thisnick.github.io/agent-wechat/zh-cn/setup/requirements/)及[服务器方式](https://thisnick.github.io/agent-wechat/zh-cn/start/run/)说明 Linux 原生 Daemon 的依赖与运行方式。换机需重新确认微信登录。

## 第一步，只做环境评估

可以仅把 `tools/muse_probe.py` 交给 Muse，暂时不要给它整个仓库或正式微信配置。未配置 wx 时出现 wx_not_found 属于预期缺项。使用自己的私有持久路径保存标记，以下命令中的目录第一次创建即可。

```sh
mkdir -m 700 "$HOME/evcs-probe"
python3 -B tools/muse_probe.py --marker-dir "$HOME/evcs-probe"
python3 -B tools/muse_probe.py --network
```

在另一次会话、重启后及第二天，使用首次输出的 marker.id 代替下方的占位符。

```sh
python3 -B tools/muse_probe.py --marker-dir "$HOME/evcs-probe" --expect-marker <首次返回的ID>
```

只有 matched 说明同一标记仍在。--network 仅执行一次固定地址的匿名空请求。预期 401 表明网络入口可达，不能证明可以登录、持续在线或发送。若遇审批、出口限制、缺少运行权限或 403，停止该环境的常驻试验，交给管理员评估。不要规避云电脑出站策略。

可直接给 Muse 的第一段任务如下。

> 只做云电脑可用性检查。请检查我提供的 muse_probe.py，不安装软件，不改网络，不登录微信，不创建任何消息。先做离线检查并在自己的持久目录建立随机标记，再在获得网络访问授权后执行一次 --network。请在北京时间第二天复查同一个标记。报告系统架构、glibc、Python、是否能按时运行、HTTP 状态、持久化和遇到的审批。不要回传文件内容或凭据。

建议先观察至少 48 小时，再决定能否做试点。需要验证退出 App 后能否到点运行、主动重启后能否自动恢复、微信账号能否持续保持连接、出站网络是否稳定。对测试专号先做无发送模拟。上述流程未在任何特定用户的 Muse 账号中预先执行。

## 第二步，给 Muse 一个最小化的巡检入口

在**常开发送主机**上操作。直接运行 `python3 -B worker/watchdog.py` 可读取本机巡检状态，返回 JSON。只有 accepted 才返回退出码 0，无法检查返回 2，其他状态返回 1。不要把未成功状态当成命令故障无限重试。

确需远程核查时，使用独立受控的 HTTPS 入口代理 `worker/muse_bridge.py`。无须将本机的微信服务端口映射到公网。只读与重查各用一个独立随机值，由密码管理器生成 64 位小写十六进制文本。输入时隐藏，服务端仅保存摘要。禁止把原始值放到提示词、日志、仓库或 URL。

```sh
mkdir -p -m 700 "$HOME/.local/state/evcs-muse"
python3 -B worker/muse_bridge.py init "$HOME/.local/state/evcs-muse/bridge.json"
install -m 0644 deploy/evcs-muse-bridge.service "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now evcs-muse-bridge.service
```

默认只读，只在 127.0.0.1 的 6189 端口监听。由管理员在已批准的 HTTPS 虚拟主机加入 [只读精确路由](../deploy/muse-status.nginx.inc)，保留来源准入、限流和 TLS，禁用请求头与请求体日志。按本地环境检查配置后再加载。这个域名和代理尚未创建，不能把平台现有工作台域名直接当成已开通的巡检地址。

如批准额外重查，请分别在 init 和 serve 两个命令末尾添加 `--with-recheck`，保留独立凭据。已有配置不能覆盖，请生成新的文件并切换服务路径。用户服务应使用受控的 systemd override 替换 ExecStart。只对获准的调用方额外开放[重查精确路由](../deploy/muse-recheck.nginx.inc)。建议在 Muse 中建立两个独立连接器，并使用凭据存储功能，禁止共享读写授权。

| 外部路径 | 凭据和用途 |
|---|---|
| GET /evcs-receipts/v1/status | 独立只读 Bearer，查询昨日结果 |
| POST /evcs-receipts/v1/recheck | 独立重查 Bearer，只接受空体或严格两个字符的 {}，Content-Type 为 application/json |

响应只含 date、state、action、checked_ms、retry_count。没有收件人、正文、自由文本、设备 ID 或登录信息。拒绝自选日期、收件人和自定义消息。错误、拒绝、日期不匹配或状态过旧均不能判成发送成功。详见[重试边界](DELIVERY.md)。

## 第三步，配置 Muse 定时任务

连接器经测试后再交给 Muse 这段任务。

> 每天按 Asia/Shanghai 在 08:35、08:50、09:05 查询日报状态接口。核对日期为北京时间昨天，检查时间误差不超过两分钟。只在状态为 accepted 时记为微信服务端已接受。simulated、disabled 或 before_window 不能算正式发送成功，也不要启用任何开关。在授权了独立重查接口的前提下，前两轮遇到 no_task、stale、offline 时最多各申请一次受限重查。遇到 uncertain 或 awaiting_ack 只允许核对原回执，不得创建新消息。遇到 failed、unlinked、overdue、日期异常、审批受阻、连续不可达或 09:05 仍未验证正式成功时，在 Muse 内提醒我。若明确处于关闭或演练阶段，汇报运行状态即可。不得索取微信密钥、修改接收群或发微信。每次只汇报日期、状态、核查次数与下一步建议。

检查 Muse 的任务列表和下一次执行时间。创建成功、定时实际执行、结果回传三者都需要验证。账号没有自定义连接器能力时，使用主机侧只读检查和数据平台告警，不能把仓库上传视作 Muse 已生效。

# 微信群运营日报机器人 · 架构与独立部署手册

**长期运行版 · 2026-12-17**　｜　普通微信群　｜　Linux x86-64　｜　北京时间 UTC+8

一台常开主机、一套独立微信专号、一个核准群。每天 07:00 读取前一营业日的已核验日报，核对正文和接收群后提交。主机自行运行，操作员电脑关机不影响任务。每份日报都能追查提交记录。

> **首次部署请走文件模式。** 先做第 2 节的离线验收，再按第 3 至 5 节接入自己的专号、群和数据。默认关闭定时和手动实发。第 6 节供已有数据平台的团队对接。旧版本请先看第 8 节的升级步骤。只复制 `cloud/` 即可独立使用本目录。

## 1　机器人如何发送一份日报

```mermaid
flowchart TB
    P["数据平台<br/>订单汇总、核验、生成正文"] -->|"本机只读 HTTP 3011"| S["定时发送进程"]
    P -->|"管理员预览并确认 · Unix Socket"| M["手动确认桥"]
    F["交付版可选<br/>本地 JSON 快照"] -.-> S
    F -.-> M
    S --> V["逐字段核对 · 校验专号和群"]
    M --> V
    V --> J[("SQLite 先登记业务键")]
    J -->|"本机 HTTP 6174 · 同一幂等键"| H["Agent-WeChat Native"]
    H --> W["唯一绑定的普通微信群"]
    H -->|"查询原回执"| J
    R["独立续期服务"] -->|"按账号分权轮换令牌"| H
    H -->|"只读账号与群状态"| O["监控进程"]
    J -->|"只读投递记录"| O
    O -->|"原子更新 status.json"| P
    O --> N["独立告警记录 · 默认无网络"]
```

| 组件 | 文件 | 责任与边界 |
|---|---|---|
| 上游数据平台 | 独立工程 | 负责订单分类、完整性、异常告警、金额、补录和最终排版。按时提供新鲜且已核验的昨日快照 |
| 定时发送 | `app/run_trial.py` | 每分钟检查一次，按 UTC+8 选昨天，在授权日期的 07:00 至 07:30 前提交 |
| 正文复核 | `app/trial_source.py`、`app/daily_sender.py` | 从受控来源读取快照，以 Wh、分等原始值复算展示文本，逐字相等才提交原文。全程不调用大模型 |
| 手动确认 | `app/manual.py` | 按营业日、群绑定、正文摘要、有效期与发送次数复核，重复请求沿用原回执 |
| 微信连接 | `hub.example`、`app/agent_wechat.py` | 通过 Agent-WeChat Native 4.8.0 维持专号会话，执行身份、群成员和回执校验 |
| 发送凭证 | `app/delivery.py` | 先持久化业务键和正文摘要，再提交。断网或重启后按原键查询 |
| 监控 | `app/observer.py` | 用独立只读令牌检查在线及在群状态，读取本机账本，每 30 秒输出一次状态和告警 |
| 自动续期 | `app/renew.py` | 每小时检查两种短期令牌，提前 7 天轮换，只用本机管理接口 |
| 独立通知 | `app/notify.py` | 无微信权限，记录微信掉线、监控异常、续期预警以及恢复事件，默认不联网 |

### 关键约束

- 在 `plan.toml` 配置日期、群名、账号槽、场站、数据源和两个发送开关。长期计划每天 07:00 开始处理昨日数据，支持跨月、跨年。
- 对配置为 `omit_if_empty = true` 的场站，只有在已核实无订单且没有光伏或人工说明时才省略。未填的光伏项不显示，明确填零会保留。日报标题以日期开头。
- 上游负责处理订单异常和确认业务口径。机器人拒绝未就绪、数据不完整或金额无法核对的日报。
- 本仓库不提供生产平台、经营数据、专号登录资料、令牌或历史回执。它不监听群消息，不启用 @ 问答、钉钉或 Muse。新实例需重新登录和绑定。普通微信专号受客户端登录、网络、上游版本和账号使用规则影响，建议预留人工值守与备用通知渠道。

## 2　从零开始，先做离线验收

### 准备环境

使用独立、受维护的 Linux x86-64 主机，安装 Docker Engine、Docker Compose v2 或以上、Python 3.11+。主机采用标准 rootful Docker，需支持 host 网络、Unix 域套接字及数字 UID 映射。为容器和日志预留空间，开启系统校时。纯 Python 标准库，无需安装业务依赖包。

以下操作在独立服务器上用受信任的管理员终端执行。可克隆公开仓库，也可下载源码包并进入解压后的 `cloud` 目录。

```sh
git clone https://github.com/Star1ver-an/evcs-daily-sender.git
cd evcs-daily-sender/cloud
python3 --version
docker compose version
docker compose --profile '*' config --quiet
docker compose pull hub sender
sh ops/test.sh
```

两款镜像已在 `compose.yaml` 按摘要固定。首次下载需要能访问 Docker Hub 与 GHCR。测试容器使用 `--network none`，只挂载源码、示例计划和临时内存目录。测试不会挂载运行数据、登录真实微信或给真实群发消息。

**验收标准**　先备好脚本指定的 Python 镜像。`ops/test.sh` 只使用本机镜像，在无外网的容器中跑单元测试和固定、长期、托管三种演练。单元测试应显示 `OK`，三个演练分别显示 `PASS`。重复确认同一个编号只提交一次，显式重发另记回执，多群自检分别核对。

## 3　创建新实例并绑定自己的群

### 3.1　设置计划

```sh
cp -n plan.continuous.example plan.toml
vi plan.toml
chmod 0644 plan.toml hub.example
python3 -B ops/setup.py init
python3 -IB app/example.py
```

仅首次安装执行初始化。代码目录需允许容器用户读源码。`plan.toml` 不放密钥。请把示例日期改为新实例实际要发的首个营业日，避免产生历史漏发告警。有限计划可复制 `plan.example`。最后一行只向终端输出完整的合成 JSON，带 `example=true` 标记，发送端拒绝用它实发。

| 字段 | 配置方法 |
|---|---|
| `account` | 新实例的本地账号槽名称，如 `daily-lab`，与微信昵称分开管理 |
| `room` | 填专号已加入、名称唯一的完整群名，第一轮用自己的小范围测试群 |
| `continuous` | 长期模式填 `true` 且删除 `last_day`，有限计划填 `false` 并指定截止日。两种模式均不限制为 90 天 |
| `first_day`、`last_day` | 不加引号的 TOML 日期，表示**日报营业日**，含首尾。要在 6 月 1 日开始发送，就填当年 5 月 31 日为首日。只有有限计划才有末日 |
| `source` | `"files"` 使用本地 JSON。`"platform"` 使用同机平台 HTTP 接口。只选一个 |
| `scheduled`、`manual` | 两者均从 `false` 开始，各自授权。手动确认从首个营业日 00:00 起允许已结束日期，有限计划在末个营业日次日 07:30 停止 |
| `stations` | 按上游顺序配置唯一的 `id`、`name` 和 `omit_if_empty`。名称不含末尾“场站”。可选空站仍须有一行完整的零值数据 |

### 3.2　启动微信连接并登录

```sh
docker compose up -d hub
docker compose ps hub
python3 -B ops/setup.py login
python3 -B ops/setup.py bind
```

1. `login` 首次创建账户槽，终端显示一个临时取码命令。在可信电脑的第二个 Bash 终端按提示替换 SSH 目标，取回 PNG。用专号在 270 秒内扫码并在手机确认。删除本地二维码，服务器端临时文件由工具清理。已在线时直接复用会话。
2. `bind` 分页查找同名群，核对账号、群会话 ID、群名和在群状态。若出现重名，先更名再操作。核对目标群及 ID 尾号，按提示输入 `绑定 末六位`。若资料还在同步，稍候重新执行。
3. 系统生成独立的发送令牌和只读令牌。长期计划的两枚令牌有效期均为 30 天。发送权限由账号范围和应用内单群校验共同约束。绑定摘要为 `SHA256(UTF8(ownUsername + "\n" + threadId))`，改微信昵称不会改业务键。更换专号或目标群需要重新绑定。

### 3.3　启动只读检查

```sh
docker compose --profile continuous up -d renew sender monitor notify
docker compose --profile continuous ps
docker compose exec -T renew python -IB /app/renew.py --check
docker compose exec -T sender python -IB /app/run_trial.py status
python3 -m json.tool runtime/export/status.json
```

以上为长期模式。有限计划只启动 `docker compose up -d sender monitor notify`，跳过续期检查。等一到两个采样周期。如果 `wechat=online`、`group=verified`，且 `lastTickMs` 和 `sampledMs` 距当前不超过 150 秒，即可接入日报。`worker_ok` 只代表进程心跳或计划已结束。还要看 `phase`、告警和对应日期的回执。

## 4　给新实例接入数据

### 4.1　快照字段与核验规则

运行 `python3 -IB app/example.py` 可以看到与你的站点配置匹配的字段和排版。上游对数据真实性、结算口径和快照时效负责。机器人只做一致性核验，不能从一份有误但自洽的汇总反推出订单真值。

| 字段 | 要求 |
|---|---|
| `date` | `YYYY-MM-DD`，必须是已结束的营业日，和请求日期完全一致 |
| `ready`、`changed` | 定时或文件导入要求布尔值 `true`、`false`。缺数据时由上游标为未就绪 |
| `revision`、`updatedMs`、`asOfMs` | 保存版本为正整数，0 < 更新时间 ≤ 本次核验时间。时间为 Unix 毫秒，提交时核验时间偏差不超过 90 秒 |
| `stations[]` | 站号 `stationId`、站名 `name`、`coverage="complete"`、整数 `pendingCount=0`、布尔 `amountMismatch=false`、非负整数 `orderCount` |
| 各站电量和金额 | `energyWh`、`totalFen`、`electricityFen`、`serviceFen` 均为 1 至 25 位非负整数字符串。总金额等于电费加服务费。零订单时电量和金额也必须为零 |
| `manual[]` | 与站点数组逐项同序，包含 `stationId` 和四个字符串 `generationKwh`、`saleYuan`、`chargingNote`、`solarNote`。未填用空字符串。发电量最多三位小数，售电收入最多两位 |
| `text` | 完整、最终的纯文本，最多 4096 字符，换行用 LF，末尾无换行。标题日期、行序、标点、金额精度、备注均须与结构化值逐字一致 |

例如单站有 1000 Wh、100 分收入，其中电费 80 分、服务费 20 分，无光伏补录，最终正文应如下。

```text
5月31日运营日报
东区场站
1.充电量：1度
2.充电次数：1次
3.收入：1.00元
4.电费：0.80元
5.服务费：0.20元
```

### 4.2　文件模式

由本单位数据程序生成 UTF-8 JSON，经受控管道交给导入工具。以下 `/secure/approved.json` 是本单位数据程序的输出路径占位符，`DAY` 必须与该文件中的日期相同。导入脚本不会改写核验时间。

```sh
DAY=$(TZ=Asia/Shanghai date -d yesterday +%F)
python3 -B ops/publish.py "$DAY" < /secure/approved.json
docker compose exec -T sender python -IB /app/run_trial.py check "$DAY"
docker compose run --rm --no-deps review "$DAY"
```

- `publish.py` 校验后原子替换 `runtime/input/YYYY-MM-DD.json`，上限 32 KiB。导入和 `check` 都不直接发消息。**开启定时后，在时间窗口写入合格快照会触发后续自动发送。**
- `check` 只读校验专号、群、监控与日报。预期包含 `verified=true` 和 `trial_send=false`。`manual=false` 时 `review` 仅显示日期、群和正文。
- 要每天自动运行，上游也要定时供数。建议 06:59:30 首次发布，07:00 至 07:29 每分钟重新核验并发布仍有效的快照，直到该日受理或到期。若数据有变、异常或缺失，应停止提供旧文件并暂停发送进程，待核实后恢复。不要通过刷新时间戳伪造新鲜度。
- 交付包不包含第二个项目的数据库或订单采集器。若业务指标与本例不同，需同步修改 `app/daily_sender.py` 的 `review`、上游排版和对应测试。请保留正文核验。

## 5　由管理员分步开启发送

### 先验证单次手动发送

核对测试群成员范围后，仅在 `plan.toml` 把 `manual` 改为 `true`，保持 `scheduled=false`。选一天获得授权的历史数据，先导入最新核验快照。只在明确允许实发时输入确认词。

```sh
docker compose --profile manual up -d --force-recreate sender monitor manual
# 等监控刷新，再执行下一行
docker compose run --rm --no-deps review "$DAY"
```

输入“发送”并回车才会向该群真实提交。预览工具没有微信令牌，仅向受限的 Unix 套接字传递确认。测试结束后停止 `manual`，并把 `manual` 改回 `false`。如果已开启定时，同一营业日在次日 07:30 前保留给定时任务。

### 再开启每天 07:00

确认授权日期覆盖预定日期、群名无误、上游已定时供数。在 `plan.toml` 把 `scheduled` 改成 `true`，仅保留需要的通道。

```sh
docker compose --profile manual stop manual
docker compose up -d --force-recreate sender monitor
docker compose exec -T sender python -IB /app/run_trial.py status
```

若需同时开启两种方式，两个开关都设为 `true`，使用上面的三服务重建命令。计划只在启动时读取。切换开关、日期、挂载后重建相关容器，修改群或账号还需重新绑定。长期计划的自动换证不需要重启。若在 07:00 至 07:30 之间开启，可能立即发出昨日的日报。**长期计划持续运行，有限计划到期后停止。**

第一天验收时，核查群内只有一份昨日日报，标题日期、站点、电量、次数与金额和上游逐项一致。再看监控中该日的 `kind=scheduled` 和 `state=accepted`。若只有 `manual` 记录，仍需验证定时路径。

## 6　已有数据平台的接入协议

文件模式可直接跳过这一节。接入自己的数据平台时，请按下列契约实现服务。公开仓库提供机器人、部署工具和接口说明，平台前后端由接入方提供。

在 `source="platform"` 下由本机数据服务提供两个只读接口。基地址固定为 `http://127.0.0.1:3011/production/api/integration/`。响应均须为 HTTP 200、`Content-Type: application/json`、`Cache-Control: no-store`，禁止重定向和重复字段。

1. `GET daily-push` 返回推送配置和实时健康状态，上限 512 KiB。三个群名必须与绑定一致。下例的 `off` 表示平台内置推送关闭，避免与独立发送进程并行实发。健康状态从真实采样计算，不能写死。
2. `GET daily-report?date=YYYY-MM-DD` 提供第 4 节的已保存快照，上限 32 KiB。手动确认增加 `&preview=1`，允许变更预览或 `revision=0` 且 `updatedMs=null` 的未保存版本，仍需 `ready=true`、正文一致和时效合格。

```json
{
  "config": {"mode":"off", "time":"07:00", "groupName":"演练群"},
  "liveAllowed": false,
  "agent": {"groupName":"演练群"},
  "cloud": {"groupName":"演练群", "running":true, "fresh":true,
            "wechat":"online", "group":"verified"}
}
```

### 监控与人工确认

- 将 `runtime/export/` 以只读目录挂载到数据平台，读取其中的 `status.json`。校验预先核准的群名和绑定摘要 `targetHash`，并核对最新采样和心跳。状态文件采用原子替换，因此应挂载整个目录。
- 如需网页确认，平台以 UID/GID 1000 访问只读挂载的 `runtime/bridge/`。管理员登录后预览营业日、群名和正文，确认时只提交日期和短期票据。建议在平台服务端将票据绑定到日期、群、正文 SHA-256、运行模式和过期时间，五分钟内有效。确认前重新鉴权、核对内容和发送窗口。
- 平台验票后向 `manual.sock` 写单行 JSON，如 `{"date":"2030-05-31","hash":"<正文UTF-8的64位小写SHA256>","expires":<过期毫秒>}`。末尾一个 LF，整帧小于 512 字节。写完半关闭写端，再读一行 `{"state":"accepted"}` 等结果。桥检查对端 UID、有效期、业务键、两本账和最新正文。
- 部署前请核对场站、权限和前端预览。不要把 3011、6174 或确认套接字暴露到公网。

### 长期计划的再次发送

发送端可用 `{"action":"inspect","date":"2030-05-31"}` 查询当日记录。首次提交仍与定时任务共用防重键。再次发送需重新预览并显式确认。把递增的 `attempt` 绑定到预览，确认时传同一整数，第二次从 2 开始。每次获准的重发在原业务键后增加 `:repeat:<次数>`，独立保存回执。前序待确认、状态不明或仍在定时保留窗口时不能发起新一次提交。客户端超时先按原编号核对，禁止自行加一重试。

### 可选的托管计划

托管模式由 `EVCS_MANAGED_PLAN` 控制。`app/managed.py` 管理计划版本、每日时间、窗口、接收群、启用状态和截止日。保留原运行目录与账本，先在模拟环境验证计划保存、群绑定、历史记录和单群自检。启用时同步核对发送、确认桥与观察服务的配置。平台按计划版本提交保存操作，版本冲突需刷新重核。自检使用独立请求编号，按接收群核对结果，避免重复提交。涉及真实群的自检也会外发消息。

### 可选：工作台微信专号扫码登录

默认禁用。专号下线时，已登录的工作台管理员可在「运营日报 → 推送配置 → 微信推送」点击「扫码登录」，使用原专号扫码并在手机确认。账号稳定在线 30 秒后确认成功，再由监控核验群身份。不会替管理员保存草稿、切换接收对象、重启调度或发送自检。二维码只短时显示，请勿转发。

独立 `login` 服务使用单独的 Unix 套接字和短期凭据。它只接受 `start`、`status`、`cancel`，不能传入账号、收件人、文本或命令。临时 PNG 在容器 `/tmp` 内存盘中读取后清除，不通过日志交付。一次最多等待 240 秒，5 分钟内最多发起 3 次，相邻请求至少间隔 15 秒。关闭窗口不会登出微信或撤销已经在手机完成的确认。

上线需单独批准。对已按本目录标准布局绑定的 Linux 实例，在 `cloud` 目录用 Python 3.11+ 的管理员解释器运行 `python3 -IB ops/login_access.py issue`，核对后显式确认。它只为已绑定专号签发 30 天 `read` + `login`，不含 `admin` 或 `send`。微信 CLI 4.8.0 启动前会读取账号列表，单独 `login` 无法完成此步骤。专用授权独立于原读写授权，到期前用 `python3 -IB ops/login_access.py rotate` 并确认，原权限按期失效。分离部署的实例须先核对既有 `owner`、`monitor`、`sender` 挂载，不得复制生产凭据到源码目录，不得重新创建账号或重新绑定。

只构建并启动 `docker compose --profile login build login` 和 `docker compose --profile login up -d --no-deps login`。镜像仅从固定 Hub 制品提取 CLI，不携带生产配置。`runtime/login-bridge` 属主 `24362:1000`、权限 `2750`，工作台只读挂载此目录至 `/run/evcs-wechat-login`；只允许 UID 1000 访问 `login.sock`。不要向工作台挂载微信令牌、Hub 数据或 Docker 套接字。停用时先禁用管理入口，停止 `login`，单独核销该账号的登录授权，不能清空会话和既有发送记录。

## 7　防重、巡检和异常处理

定时和手动首发都使用 `evcs:daily:<营业日>:<绑定摘要>`。摘要由专号稳定身份和群会话 ID 计算。SQLite 使用唯一主键，正文 SHA-256 单独保存。提交前先写 `unconfirmed`，再以同一业务键作为 HTTP `Idempotency-Key` 提交至 `/v1/accounts/{account}/sends`。只有第一次成功占用该任务的进程可以提交。

HTTP 202 表示微信连接服务接收了请求。程序校验回执中的账号、群、记录 ID 和状态。丢失响应时，只通过 `/sends/by-idempotency-key?key=...` 查原记录。提交前因数据未就绪可在窗口内再次检查。已有提交记录时即使请求超时、内容改变、服务重启或收不到回执，也不换键重发。这个策略优先防止重复，极端情况下可能需要人工核实漏发。

| 看到的状态 | 如何处理 |
|---|---|
| `accepted` | 服务已受理。用指定群人工抽查日期和内容。此状态无法证明成员已读 |
| `pending`、`queued`、`submitting` | 等待原请求结果，核对记录更新时间。不要重复点击 |
| `unconfirmed`、`uncertain`、`needs_review` | 暂停补发。按原键核对账本、微信受理记录和群内消息，再决定是否人工处理 |
| `failed`、`missed` | 失败或错过窗口。检查专号、数据及时钟，记录原因。系统不会跨窗口自动补发 |
| `reserved`、`changed`、`blocked` | 定时任务占用、正文已变化或确认条件不满足。检查日程、预览版本、权限和时效 |
| `platform_not_ready`、`data_not_ready` | 检查监控新鲜度、上游状态、站点顺序、金额等式、核验时间、标题和末尾换行 |
| `check_wechat`、`probe`、`group`、`worker`、`ledger` | 分别核查专号掉线、令牌、群身份、进程心跳和 SQLite 挂载。长期模式先核查续期服务。更换接收群需重新绑定 |

```sh
docker compose --profile manual --profile continuous ps
docker compose logs --tail=30 sender monitor
docker compose exec -T sender python -IB /app/run_trial.py status
python3 -m json.tool runtime/export/status.json
```

`status.json` 保留受限的任务、告警及恢复时间，最多各 100 条。`receiptVerified=false` 表示监控以发送端账本为依据，读令牌不额外查发送接口。独立通知服务另存告警记录。第 8 节说明如何单独选择外部渠道。

### 停发、续期与迁移

**立即停发**　先停止两个发送入口，再将两个开关改为 `false`。在途请求可能已经被受理，应先核对原回执。

```sh
docker compose --profile manual stop sender manual
```

- **重新登录**　保持暂停，执行 `python3 -B ops/setup.py login`。复登原专号后，先在两个开关关闭时启动发送进程与监控，检查身份和回执，再恢复计划。
- **有限计划续期**　最后一个营业日次日 07:30 停止新提交，07:40 结束定时回执检查，09:15 两个运行令牌到期。若要延长，停发并核对旧记录。用下方命令列出授权，逐个核对本实例生成的 `wx-daily-…-reader` 和 `wx-daily-…-binding`，按对应 ID 撤销。不要撤销其他服务的令牌。将两个旧授权文件移到仓库外受保护的归档位置，更新计划，重新 `bind`。同一绑定保留原账本。
- **换服务器**　先停旧端并核清在途状态。对同一个专号和群，冷备并恢复整个 `runtime/records/`，保留属主与权限，再在新机用自己的授权重新登录和核验。不要并行运行两套指向同一群的任务。全新的专号与群使用全新的运行目录。
- **回退**　保存当前代码版本和账本备份，回到已验证的同机版本后先关开关重建容器，核对账本与监控再恢复。不要删除 SQLite、回滚至过期账本、修改业务键或将仓库根目录的旧版调度器同时启用。

```sh
docker compose exec -T hub wx --json --token-file /run/secrets/wechat-api-token tokens list
# 仅在已核对授权 ID 且确认要撤销时执行，先将 GRANT_ID 设为该 ID
docker compose exec -T hub wx --json --token-file /run/secrets/wechat-api-token tokens revoke "$GRANT_ID"
```

### 敏感文件与交接范围

| 位置 | 用途 |
|---|---|
| `runtime/private/owner` | 仅由 Hub 与独立续期进程使用的管理令牌，UID 10001，0400 |
| `runtime/private/sender/binding.json`、`runtime/private/monitor/reader.json` | 分别为读发和只读，UID 24362，0400。监控不挂载读发凭据 |
| `runtime/wx-data/`、`runtime/wx-cache/` | 此实例的微信资料，禁止复制给另一项目 |
| `runtime/records/` | `outbox.sqlite` 与 `manual-web.sqlite`，冷备后妥善保护 |
| `runtime/input/`、`runtime/bridge/`、`runtime/export/` | 本地快照、确认套接字、状态导出，权限 2750，属主 24362、属组 1000。不要给无关用户相同的访问权限 |

交给另一团队时只分享这一版本的源码包和本文。不要打包运行中的目录、二维码、真实快照、`plan.toml`、私钥或 `runtime/`。镜像从指定注册表获取，仓库不分发微信客户端或第三方镜像。

## 8　长期运行、自动续期与独立告警

### 从旧版 46930fc 升级

**首次切换仅做一次。** 新版把发送、监控凭据分开挂载，旧版的单文件挂载无法读到原子替换后的新令牌。避开 07:00 至 07:30，使用原服务器、原实例目录和原 Compose 项目名。在操作前确认所属专号和群，不要新起第二套定时进程。

1. 查看原回执，确认没有待核对的在途请求。在旧版 `cloud/` 执行 `docker compose --profile manual stop sender manual monitor`，保留 Hub 会话。将运行目录、计划和原版本冷备到仅管理员可访问的位置。不要删除账本。
2. 在同一项目更新受信任的源码。Git 用户可在仓库根目录执行 `git pull --ff-only origin main` 后回到 `cloud/`。执行 `sh ops/test.sh`，再执行 `python3 -B ops/setup.py init` 建立分权目录。已存在且权限正确的 owner 和账本将保留。
3. 在 `plan.toml` 设置 `continuous = true`，删除 `last_day`。保留原有首日、专号、接收群、站点和数据源，先关闭 `scheduled` 及 `manual`。用 `python3 -IB app/example.py` 验证配置。不要把密钥填进计划。
4. 核对旧授权。旧版两个文件 `runtime/private/binding.json`、`runtime/private/reader.json` 要移到仓库外的受保护位置，禁止同时保留两套在用配置。确认原专号在线后，执行 `python3 -B ops/setup.py bind` 重新核对群并生成两枚有期限的令牌。令牌按账号限定，群限制由应用执行。原会话有效时无需重扫。
5. 按第 3.3 节启动长期服务，核验身份、历史记录和续期状态。验证通过后按第 7 节按 ID 撤销确认为本实例旧版的授权。按第 5 节恢复有授权的发送方式，检查 `renew`、`sender`、`monitor`、`notify` 都在运行。若回退，须恢复有效的旧版授权或重新签发，不能使用已撤销的令牌。

使用平台接口的团队应先让上游识别长期状态和续期告警，再切换发送端。同一接收群只保留一个调度器。

### 授权生命周期

- **长期计划没有最后一天。** 每天判断当天是否可发，只保留最近 90 个已结束营业日用于漏发检查，监控摘要最多展示 100 条，原始投递账本不按 90 天删除。令牌、截止日和微信扫码是三件独立的事。
- `renew` 使用本机管理令牌，每小时检查一次。发送和只读令牌各有效 30 天，剩余不超过 7 天时自动签发新令牌。校验账号、权限范围、到期时间和新令牌可读性后，在各自目录里原子替换。原授权在其原到期日失效。程序按轮次重读文件，不需要定期停机或人工 `bind`。
- 续期失败保留原文件。已取得但尚未验证的授权会暂存在受限文件中，避免连续发证。若发证响应丢失，按同一标签查原授权并冷却。剩余不超过 3 天或无法确认期限会产生 `renewal` 告警。若令牌已经过期，恢复 Hub、管理员令牌及原账号在线状态后可以再次续期。不要修改到期时间字段来绕过验证。
- `renew` 能签发授权，只给这一个辅助服务挂载管理令牌和两份可写的独立凭据目录，不挂载 Docker 套接字。常规发送、手动桥和监控各自只有所需的只读凭据。停用整个实例时应同时停止 `renew`，核对管理员接口中的 `wx-monitor-*`、`wx-sender-*` 和首次绑定时的授权，按 ID 撤销本实例尚有效的授权。
- 平台状态文件的长期字段为 `continuous=true`、`scheduled`、`manual`、`tokenExpiryMs`。末项为两枚令牌较早到期的 Unix 毫秒，未知时为 `null`。长期状态不再受旧版试发日期约束。自建平台需同步识别 `renewal` 告警、动态次日时段和手动确认票据截止条件。

```sh
docker compose --profile continuous ps
docker compose logs --tail=30 renew monitor notify
docker compose exec -T renew python -IB /app/renew.py --check
docker compose exec -T notify python -IB /app/notify.py status
# 仅排障时立即检查并按阈值续期，不触发日报
docker compose exec -T renew python -IB /app/renew.py --once
```

### 掉线、恢复与通知

监控定期核实专号在线状态和群身份。确认离线时，平台显示 `wechat` 告警。读授权异常或监控过期记为 `probe` 或监控中断，不把无法判断当作微信退出。需要手机确认时，按第 7 节暂停并执行 `login`。自动续期不会代替手机扫码。

**默认外发关闭。** 独立的 `notify` 容器使用 `network_mode: none`，不挂载微信令牌和日报目录，只读 `status.json`，只在 `runtime/notifications/alerts.sqlite` 留存事件。掉线、恢复和续期变化持续约 60 秒才登记，监控异常持续约 90 秒才登记。状态不变时不重复登记，重启保留记录，既往本地记录不会在开通外发后补发。独立通知本身也依赖主机运行，整机断电应由机外监控发现。

只有明确获准接入接收方后，才在 `runtime/channel/notify.json` 写入双方约定的 HTTPS 地址 `url` 和至少 32 个字符的随机共享密钥 `secret`，属主设为 `24363:24363`、权限 `0400`。不要把文件放进 Git。授权启用的操作如下。

```sh
docker compose -f compose.yaml -f notify.external.example up -d --force-recreate notify
# 关闭外发并恢复本地记录模式
docker compose -f compose.yaml up -d --force-recreate notify
```

接收端仅收到 `id`、`code`、`phase`、`at`（Unix 秒）和固定提示 `message`，不含经营数字、群名或凭据。校验 `X-Daily-Signature`，其值为使用共享密钥对 HTTP 原始请求体计算的 HMAC-SHA256 小写十六进制摘要。使用 `Idempotency-Key` 去重，接收成功返回 2xx。失败最多尝试 5 次，状态变化后旧事件停止重试。通知重试与日报提交相互隔离。

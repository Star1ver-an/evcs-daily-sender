# 微信群运营日报机器人 · 架构与独立部署手册

**交付基线 2026-12-17**　｜　普通微信群　｜　Linux x86-64　｜　北京时间 UTC+8

一台常开主机、一套独立微信专号、一个核准群。每天 07:00 读取前一营业日的已核验日报，核对正文和接收群后提交。主机自行运行，操作员电脑关机不影响任务。每份日报都能追查提交记录。

> **首次部署请走文件模式。** 先做第 2 节的离线验收，再按第 3 至 5 节接入自己的专号、群和数据。默认关闭定时和手动实发。第 6 节仅供已有数据平台的团队对接。只复制 `cloud/` 即可独立使用本目录。

## 1　现网如何发出一份日报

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
    H -->|"只读账号与群状态"| O["监控进程"]
    J -->|"只读投递记录"| O
    O -->|"原子更新 status.json"| P
```

| 组件 | 文件 | 责任与边界 |
|---|---|---|
| 上游数据平台 | 独立工程 | 负责订单分类、完整性、异常告警、金额、补录和最终排版。现网 06:30 开始准备昨日快照，07:00 复核 |
| 定时发送 | `app/run_trial.py` | 每分钟检查一次，按 UTC+8 选昨天，限定营业日白名单及 07:00 至 07:30 前的窗口 |
| 正文复核 | `app/trial_source.py`、`app/daily_sender.py` | 从受控来源读取快照，以 Wh、分等原始值复算展示文本，逐字相等才提交原文。全程不调用大模型 |
| 手动确认 | `app/manual.py` | 只接受日期、正文摘要、过期时间。重新读数据并核对，不接受调用方指定群或任意文案 |
| 微信连接 | `hub.example`、`app/agent_wechat.py` | 通过 Agent-WeChat Native 4.8.0 维持专号会话，执行身份、群成员和回执校验 |
| 发送凭证 | `app/delivery.py` | 先持久化业务键和正文摘要，再提交。断网或重启后按原键查询 |
| 监控 | `app/observer.py` | 用独立只读令牌检查在线及在群状态，读取本机账本，每 30 秒输出一次状态和告警 |

### 关键约束

- 现网是有截止日期的试运行。交付版把日期、群名、账户槽、场站、上下游模式和两个发送开关移到了 `plan.toml`。保留了原来的 07:00 规则，支持跨月、跨年。
- 现网第三站只有在已核实无订单且没有光伏或人工说明时才省略。光伏缺项不拼接“待更新”，明确填零会保留。标题直接使用“12月16日运营日报”这样的日期标题，不附加测试前缀、环比和设备观测。
- 状态码等订单特例由上游判断。现网对状态 5 仅在零电量、零金额、零时长且无结算时保留告警并允许出报。机器人没有忽略未就绪数据的开关。
- 本包不含生产数据平台、运营数据、专号登录态、令牌、旧群和历史回执。它不监听群消息，不启用 @ 问答、钉钉或 Muse。新实例需重新登录和绑定。普通微信专号受客户端登录、网络、上游版本和账号使用规则影响，建议预留人工值守与备用通知渠道。

## 2　从零开始，先做离线验收

### 准备环境

使用独立、受维护的 Linux x86-64 主机，安装 Docker Engine、Docker Compose v2 或以上、Python 3.11+。主机采用标准 rootful Docker，需支持 host 网络、Unix 域套接字及数字 UID 映射。为容器和日志预留空间，开启系统校时。纯 Python 标准库，无需安装业务依赖包。

以下操作在专用服务器上、用受信任的管理员终端执行。使用私有仓库时需要自己的 GitHub 读取权限。使用离线源码包可直接进入解压后的 `cloud` 目录。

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

**验收标准**　单元测试打印 `OK`，随后出现 `PASS: fake loopback Hub`。集成演练用两个不同 UID 运行实际确认桥和客户端，向模拟服务连续确认两次，应只记录一次模拟提交。

## 3　创建新实例并绑定自己的群

### 3.1　设置计划

```sh
cp -n plan.example plan.toml
vi plan.toml
chmod 0644 plan.toml hub.example
python3 -B ops/setup.py init
python3 -IB app/example.py
```

仅首次安装执行初始化。代码目录需允许容器用户读源码。`plan.toml` 不放密钥。示例计划使用过去的日期，务必替换。最后一行只向终端输出完整的合成 JSON，带 `example=true` 标记，发送端拒绝用它实发。

| 字段 | 配置方法 |
|---|---|
| `account` | 新实例的本地账号槽名称，如 `daily-lab`，与微信昵称分开管理 |
| `room` | 填专号已加入、名称唯一的完整群名，第一轮用自己的小范围测试群 |
| `first_day`、`last_day` | 不加引号的 TOML 日期，表示**日报营业日**，含首尾，共 1 至 90 天。要在 6 月 1 至 3 日早晨发三次，就填当年 5 月 31 日至 6 月 2 日 |
| `source` | `"files"` 使用本地 JSON。`"platform"` 使用同机平台 HTTP 接口。只选一个 |
| `scheduled`、`manual` | 两者均从 `false` 开始，各自授权。手动授权从首个营业日 00:00 至末个营业日次日 07:30 前，期间能查询并确认已结束日期的日报 |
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
3. 系统生成独立的发送令牌和只读令牌。发送权限由账号范围和应用内单群校验共同约束。绑定摘要为 `SHA256(UTF8(ownUsername + "\n" + threadId))`，改微信昵称不会改业务键。更换专号或目标群需要重新绑定。

### 3.3　启动只读检查

```sh
docker compose up -d sender monitor
docker compose ps
docker compose exec -T sender python -IB /app/run_trial.py status
python3 -m json.tool runtime/export/status.json
```

等一到两个采样周期。如果 `wechat=online`、`group=verified`，且 `lastTickMs` 和 `sampledMs` 距当前不超过 150 秒，即可接入日报。`worker_ok` 只代表进程心跳或计划已结束。还要看 `phase`、告警和对应日期的回执。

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

确认 `first_day` 和 `last_day` 覆盖预定日期、群名无误、上游已定时供数。在 `plan.toml` 把 `scheduled` 改成 `true`，仅保留需要的通道。

```sh
docker compose --profile manual stop manual
docker compose up -d --force-recreate sender monitor
docker compose exec -T sender python -IB /app/run_trial.py status
```

若需同时开启两种方式，两个开关都设为 `true`，使用上面的三服务重建命令。配置只在启动时读取，切换开关、日期、挂载或令牌后要重建相关容器。若在 07:00 至 07:30 之间开启，可能立即发出昨日的日报。**计划到期后不会自动续发。**

第一天验收时，核查群内只有一份昨日日报，标题日期、站点、电量、次数与金额和上游逐项一致。再看监控中该日的 `kind=scheduled` 和 `state=accepted`。若只有 `manual` 记录，仍需验证定时路径。

## 6　已有数据平台的接入协议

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

- 数据平台把 `runtime/export/` 作为只读目录挂载，使用 `JIEDIAN_PRODUCTION_DAILY_CLOUD_FILE` 指向其中的 `status.json`。配置 `JIEDIAN_PRODUCTION_DAILY_GROUP_NAME` 和 `JIEDIAN_PRODUCTION_DAILY_GROUP_SHA256`，分别核对群名与经确认的绑定摘要。状态文件原子替换，需要挂载目录来看到更新。
- 平台服务使用 UID/GID 1000，把 `runtime/bridge/` 挂载到 `/run/evcs-trial/`。管理员登录后 `GET daily-trial?date=YYYY-MM-DD` 获取日期、接收群、正文和短期票据。确认时 `POST daily-trial` 只含 `date`、`ticket`。原平台用进程随机密钥对按换行连接的群名、日期、正文 SHA-256、过期毫秒做 HMAC-SHA256，票据最多 5 分钟，重启后须重读。
- 平台验票后向 `manual.sock` 写单行 JSON，如 `{"date":"2030-05-31","hash":"<正文UTF-8的64位小写SHA256>","expires":<过期毫秒>}`。末尾一个 LF，整帧小于 512 字节。写完半关闭写端，再读一行 `{"state":"accepted"}` 等结果。桥检查对端 UID、有效期、业务键、两本账和最新正文。
- 现网数据平台的 `daily-cloud.ts`、`daily-trial.ts` 仍有原试发日期、群和旧回执处理逻辑。移植前需替换为新项目配置，核对站点、权限和前端预览。此仓库提供微信侧实现、契约与独立文件入口，原平台 UI 和后端需由新项目提供。不要将 3011、6174 或套接字发布到公网。

## 7　防重、巡检和异常处理

定时和手动都使用 `evcs:daily:<营业日>:<绑定摘要>`。摘要由专号稳定身份和群会话 ID 计算。SQLite 使用唯一主键，正文 SHA-256 单独保存。提交前先写 `unconfirmed`，再以同一业务键作为 HTTP `Idempotency-Key` 提交至 `/v1/accounts/{account}/sends`。只有第一次成功占用该任务的进程可以提交。

HTTP 202 表示微信连接服务接收了请求。程序校验回执中的账号、群、记录 ID 和状态。丢失响应时，只通过 `/sends/by-idempotency-key?key=...` 查原记录。提交前因数据未就绪可在窗口内再次检查。已有提交记录时即使请求超时、内容改变、服务重启或收不到回执，也不换键重发。这个策略优先防止重复，极端情况下可能需要人工核实漏发。

| 看到的状态 | 如何处理 |
|---|---|
| `accepted` | 服务已受理。用指定群人工抽查日期和内容。此状态无法证明成员已读 |
| `pending`、`queued`、`submitting` | 等待原请求结果，核对记录更新时间。不要重复点击 |
| `unconfirmed`、`uncertain`、`needs_review` | 暂停补发。按原键核对账本、微信受理记录和群内消息，再决定是否人工处理 |
| `failed`、`missed` | 失败或错过窗口。检查专号、数据及时钟，记录原因。系统不会跨窗口自动补发 |
| `reserved`、`changed`、`blocked` | 定时任务占用、正文已变化或确认条件不满足。检查日程、预览版本、权限和时效 |
| `platform_not_ready`、`data_not_ready` | 检查监控新鲜度、上游状态、站点顺序、金额等式、核验时间、标题和末尾换行 |
| `check_wechat`、`probe`、`group`、`worker`、`ledger` | 分别核查专号掉线、令牌、群身份、进程心跳和 SQLite 挂载。令牌过期或改群须重新绑定 |

```sh
docker compose --profile manual ps
docker compose logs --tail=30 sender monitor
docker compose exec -T sender python -IB /app/run_trial.py status
python3 -m json.tool runtime/export/status.json
```

`status.json` 保留受限的任务、告警及恢复时间，最多各 100 条。`receiptVerified=false` 表示监控以发送端账本为依据，读令牌不额外查发送接口。独立文件模式提供本地状态文件，需自行接入值班系统才能主动通知人员。

### 停发、续期与迁移

**立即停发**　先停止两个发送入口，再将两个开关改为 `false`。在途请求可能已经被受理，应先核对原回执。

```sh
docker compose --profile manual stop sender manual
```

- **重新登录**　保持暂停，执行 `python3 -B ops/setup.py login`。复登原专号后，先在两个开关关闭时启动发送进程与监控，检查身份和回执，再恢复计划。
- **续期**　最后一个营业日次日 07:30 停止新提交，07:40 结束定时回执检查，09:15 两个运行令牌到期。若要延长，停发并核对旧记录。用下方命令列出授权，逐个核对本实例生成的 `wx-daily-…-reader` 和 `wx-daily-…-binding`，按对应 ID 撤销。不要撤销其他服务的令牌。将两个旧授权文件移到仓库外受保护的归档位置，更新计划，重新 `bind`。同一绑定保留原账本。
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
| `runtime/private/owner` | 仅限 Hub 管理的根令牌，UID 10001，0400 |
| `runtime/private/{binding,reader}.json` | 分别为读发和只读，UID 24362，0400。监控不挂载读发凭据 |
| `runtime/wx-data/`、`runtime/wx-cache/` | 此实例的微信资料，禁止复制给另一项目 |
| `runtime/records/` | `outbox.sqlite` 与 `manual-web.sqlite`，冷备后妥善保护 |
| `runtime/input/`、`runtime/bridge/`、`runtime/export/` | 本地快照、确认套接字、状态导出，权限 2750，属主 24362、属组 1000。不要给无关用户相同的访问权限 |

交给另一团队时只分享这一版本的源码包和本文。不要打包运行中的目录、二维码、真实快照、`plan.toml`、私钥或 `runtime/`。镜像从指定注册表获取，仓库不分发微信客户端或第三方镜像。

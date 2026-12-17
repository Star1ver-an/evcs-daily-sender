# 微信群运营日报机器人

**新部署请从 [技术架构与独立部署手册](cloud/README.md) 开始。** 公开版支持文件和同机 HTTP 接口两种数据来源。数据平台生成最终日报，独立服务核对数据、验证唯一接收群、写入发送记录并提交到微信。每天北京时间 07:00 处理昨天的日报。长期计划不设截止日，运行令牌自动轮换，专号掉线与恢复由独立服务记录。

| 目标 | 入口 |
|---|---|
| 在第二台服务器上独立部署 | [cloud/](cloud/) · [Compose 配置](cloud/compose.yaml) · [计划样例](cloud/plan.continuous.example) |
| 使用自己的 JSON 数据或对接已有平台 | [接入与验收手册](cloud/README.md) · [样例生成器](cloud/app/example.py) |
| 查阅定时、人工确认、监控和防重实现 | [应用源码](cloud/app/) · [运维工具](cloud/ops/) · [隔离测试](cloud/tests/) |
| 维护早期跨设备方案 | [旧版说明](docs/LEGACY.md) · [旧版迁移](docs/MIGRATION.md) · [可选 Muse 巡检](docs/MUSE.md) |

首次可在 Linux Docker 中离线验收。镜像首次拉取需要网络，测试进程没有外部网络且不挂载登录资料。

```sh
cd cloud
docker compose --profile '*' config --quiet
sh ops/test.sh
```

**默认关闭手动、定时实发和外部通知。** 旧版升级先阅读 [部署手册](cloud/README.md) 第 8 节。长期版需要启用 `continuous` 服务组，监控与发送凭据已拆分到独立目录。新实例需使用自己的专号、群和数据源。仅交接 `cloud/` 的已跟踪源码，运行目录不得进入 Git。不要把旧版 `worker/`、`deploy/` 定时器与同机方案同时启用。

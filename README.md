# MarketTide Observatory · 双域潮汐

[R1.5 双市场观测实验与复现说明](docs/r1.5.md) · [儿童美育](http://127.0.0.1:13000/d/mt-art) · [大学生 AI](http://127.0.0.1:13000/d/mt-campus) · [信源健康](http://127.0.0.1:13000/d/mt-health)

面向儿童美育与 AI、大学生 AI 学习与应用的市场观察基础设施。Miniflux 跟踪公开订阅，changedetection.io 保存商品页历史，MarketTide 将证据写入 PostgreSQL。Grafana 保留原四个面板，新增观测证据、报价、绑定健康、互动、发现和监测名单。

**从旧版本升级前请先看 [R1.4 操作与验收记录](docs/r1.4.md)**。已有数据必须先备份和试恢复，再按来源切换。直接启动新 worker 不会自动接管旧数据。

## 启动

需要 Python 3 和支持 Linux 容器的 Docker Compose v2。在仓库根目录执行以下命令。初始化程序生成本次部署的独立密码，并在已有 `.env` 时停止。

```sh
python scripts/init_env.py
docker compose up -d --build
# changedetection.io 的登录页就绪后，配对 API 密钥
python scripts/connect_watch.py
# 可选：登记三条真实公开订阅和一个商品观察对象
docker compose exec sync python scripts/examples.py
docker compose exec sync python scripts/sync.py once
```

样例包括 The Artful Parent 的亲子美术活动、微软生成式 AI 入门课程的更新记录、通过 RSSHub 订阅的 Hugging Face 中文博客，以及 SparkFun 的 Raspberry Pi AI Camera 商品页。它们是用于检验链路的候选信源。读者人群、购买需求和市场份额需要另行验证。商品首次检查为异步操作，快照就绪后，后台同步器会在下一个五分钟周期入库。

| 服务 | 本机入口 | 用途 |
| --- | --- | --- |
| Grafana | [市场观察](http://127.0.0.1:13000/d/markettide) | 用户 admin，密码见本机 `.env` 的 `GRAFANA_PASSWORD` |
| Miniflux | [订阅管理](http://127.0.0.1:18081) | 用户 admin，使用 `FEED_PASSWORD` |
| changedetection.io | [商品页监控](http://127.0.0.1:15000) | 使用 `CHANGE_PASSWORD` |
| RSSHub | [路由服务](http://127.0.0.1:11200) | 从 Miniflux 使用容器地址 `http://rsshub:1200/<route>` |
| PostgreSQL | Compose 内网 `db:5432` | 分库存储市场证据和订阅服务数据，Grafana 使用只读角色 |

## 添加自己的来源

1. 在 Miniflux 中创建订阅，记下 feed ID。可使用公开 RSS、RSSHub 路由或 WeRSS 输出。在 changedetection.io 中为公开商品页创建 `Re-stock & Price` 监控，记下 watch UUID，核对页面币种。
2. 通过下面的命令登记市场和主题。每个来源有一个市场归属。商品币种需与页面一致。
3. 同步服务每五分钟读取新增条目或历史快照。每个来源独立提交，导入游标与记录一同更新。重跑会复用来源绑定，并按上游条目 ID 或快照时间戳去重。

```sh
docker compose exec sync python scripts/sync.py bind feed <feed-id> campus-ai "AI 学习教程"
docker compose exec sync python scripts/sync.py bind watch <watch-uuid> child-art-ai "儿童创作工具" --currency CNY
```

公开页面观测标为 C 级。上游缺失的价格、库存保留为空值。原始快照标签、证据地址、源时间和导入时间可供复核。订阅内容按发布时间统计，商品价格按上游保存的变更时点绘制。无变更的间隔不会产生新的价格点。A 级对应授权交易，B 级对应有方法说明的估算，当前导入器仅产出 C 级。切换看板时间范围可以查看不同时段。

## 公众号与小红书

```sh
docker compose --profile wechat up -d werss
docker compose --profile xiaohongshu up -d xhs
```

WeRSS 在 [本机 18001 端口](http://127.0.0.1:18001) 提供授权和订阅管理，使用 admin 与 `WERSS_PASSWORD`。完成本人扫码后，将导出的订阅地址中的本机主机名和端口换成 `werss:8001`，在 Miniflux 登记。上游 Miniflux 支持内网订阅，入口只绑定本机。

小红书 MCP 的本机端点为 `http://127.0.0.1:18060/mcp`。使用本机 `XHS_TOKEN` 按上游鉴权说明接入，扫码授权后验证搜索、详情与公开互动字段。上游也提供发帖与互动写入功能，本项目同步器未调用这些操作。个人登录态存放在具名卷中。小红书授权实测及互动快照入库是下一阶段验收项。[小红书 MCP](https://github.com/xpzouying/xiaohongshu-mcp) · [WeRSS](https://github.com/rachelos/we-mp-rss)

## 运维与验证

- `docker compose ps -a` 可查看各服务及一次性 bootstrap 作业。bootstrap 应退出 0。同步失败会按来源写入 `source.last_error`，其他来源继续执行。
- `docker compose stop` 停止服务，`docker compose up -d` 可恢复。保留 `.env` 及具名卷。迁移前停写并备份 PostgreSQL、changedetection 和已启用的账户数据卷。密码轮换需要同时更新数据库角色或组件账户。
- CI 在临时 Linux 栈中读取受控 RSS 和两版商品页，验证价格历史、重复导入、双向逐行对账和 Grafana 查询。测试夹具只在 CI 的 Compose 覆盖文件中启用。
- 公开仓库保存代码、配置及 DMCP 回执。本机数据、账户和原始会话保存在版本控制之外。

## 立项与后续验收

DMCP 已登记项目范围、组件选型和证据分级。工作区为 `ws-9898f88c-d0bf-433f-bbaa-1dd6b06a0eef`。当前修订号 4，包含三项决策。[状态回执](docs/dmcp/status.json) · [设计决策](docs/dmcp)

首期先验证持续观测和历史证据。下一阶段用已授权公众号和小红书样本核实字段、覆盖和失效行为，再开展跨平台互动标准化、事件归组、需求识别和每日简报。AIHOT 可承担内容治理，DataXAPI 保留为补充来源。两者均可独立评估。

[Miniflux](https://miniflux.app/docs/docker.html) · [RSSHub](https://github.com/DIYgod/RSSHub) · [changedetection.io](https://github.com/dgtlmoon/changedetection.io) · [Grafana](https://github.com/grafana/grafana)

# R1.3 数据模型与采集契约升级设计

**状态：提请评审。** 基线为 `main@a58d1a4`，沿用 DMCP 修订 4 的双市场范围和 A/B/C 证据分级。本提案的通过条件是维护者对下列决策留下评审结论。代码、DDL 和部署切换属于后续实施任务。

**建议采用三种读取适配器支撑四个来源。** WeRSS 与 RSSHub 继续生成订阅，由 Miniflux 负责轮询；changedetection.io 保留页面变更历史；小红书 MCP 负责已授权的笔记详情读取。每个适配器交付同一种数据页，公共写入层处理身份、证据、幂等与进度。新增同类平台的改动范围应能通过目录差异和黑盒测试证明。

| 评审入口 | 要回答的问题 |
| --- | --- |
| [第三轮评审与验收](third-review.md) | 哪些规则由适配器注册？如何处理绑定变更、重解析、双写和授权？ |
| [第二轮评审说明](second-review.md) · [验证说明](verification.md) | 新平台指标如何登记？发现、排名与持续采样如何区分？跨店同款如何复核？ |
| 本文 | 每张表的一行代表什么？同一条笔记、同一件商品如何识别？ |
| [适配器与契约](contract.md) · [JSON Schema](page.schema.json) · [五份样例](examples.json) | 平台差异止于何处？重放、限流、鉴权失效如何处理？ |
| [迁移、回滚与验收](rollout.md) | 现有数据、Docker 镜像、CLI、Grafana 与 CI 如何平稳过渡？ |

## 仓库基线

| 现状及证据 | 对升级的约束 |
| --- | --- |
| `source` 以 `(kind, external_id)` 唯一定位来源，含单个市场、自由文本主题、整数游标。旧 `observation` 的主键为 `(source_id, external_key)`。[现有 DDL](../../db/schema.sql) | 同一编号可能出现在两个 Miniflux 实例。新标识应包含实例与绑定，迁移也要保留停用来源和空订阅。 |
| feed 把发布时间写入 `observed_at`，watch 写历史快照时刻，插入时间另存 `imported_at`。HTTP 请求、分页、文本解析、数据库写入和重试共享一个模块。[同步主流程](../../scripts/sync.py) | 将发布、观测、导入三个时钟分别建模。每页原子提交，把网络等待移出数据库事务。 |
| `examples.py` 导入 `api/bind`，烟测导入 `api/sync`。镜像入口是 `python scripts/sync.py loop`；构建上下文只放行指定层级的 Python 与 SQL 文件。[样例登记](../../scripts/examples.py) · [烟测](../../tests/smoke.py) · [构建上下文](../../.dockerignore) | 保留兼容入口，并验证容器内能导入未来的适配器包、读取迁移资源。 |
| 四个 Grafana 查询直接读取旧表；现有 CI 覆盖建栈、订阅、一款商品的两个价格、重放、四项看板查询，以及两个可选服务的启动和小红书未鉴权访问的 401。[看板](../../grafana/dashboards/markets.json) · [基线 CI](https://github.com/ZJW11398925/MarketTide-Observatory/actions/runs/48839081475) | 现有测试继续作为回归门槛。公众号与小红书的授权数据覆盖需另取样验收；看板还要核对数值、时间和空值。 |

## 成熟模型中采用的做法

| 参考实现或规范 | 本项目采纳的具体做法 |
| --- | --- |
| 4CAT 将不同社交平台的捕获工具与后续分析拆分；Mastodon 的 Status 有稳定身份、发布时间、可选编辑时间，以及回复、收藏、转发等独立计数。[4CAT](https://github.com/digitalmethodsinitiative/4cat) · [Status 字段](https://docs.joinmastodon.org/entities/Status/) | 把笔记身份与一次详情读取分开。十点与十一点看到的收藏数分别落在两次采样上；两个平台同名指标保留平台来源。 |
| Schema.org 以 Product 表示产品，以 Offer 描述销售条件；不同报价可指向同一产品。[Product](https://schema.org/Product) · [Offer](https://schema.org/Offer) | 每个卖家、规格和页面语境的报价分别留历史。可靠商品标识和规格为人工确认跨店同款提供证据。 |
| changedetection.io 提供 watch 的历史索引和逐时点快照；上游负责检测和保留原始变化。[固定版历史 API](https://github.com/dgtlmoon/changedetection.io/blob/0.71.2/changedetectionio/api/Watch.py) | 消费上游已保存的快照。价格持续三天未变时，图上仍只有此前的观测点；保留检查健康状态解释数据间隔。 |
| OpenTelemetry 区分某一时点的采样值与累计、增量聚合；PostgreSQL 原生支持分区，分区唯一约束还涉及分区键。[时间序列模型](https://opentelemetry.io/docs/specs/otel/metrics/data-model/) · [PostgreSQL 17 分区](https://www.postgresql.org/docs/17/ddl-partitioning.html) | 点赞总数和库存均按时点采样，可上升、下降或缺失。首期用普通表与复合 B-tree；出现真实查询或维护瓶颈时再基准测试分区与 TimescaleDB。 |

## 数据关系与身份

以下均为拟议的 PostgreSQL 逻辑表。每行表示一个确定粒度；时间使用 `timestamptz`，传输采用带偏移的 RFC 3339，Grafana 负责显示时区。图中展开两条主链，跨市场、主题和事件的连接见下表。

```mermaid
erDiagram
    BINDING ||--o{ OBSERVATION : delivers
    OBSERVATION ||--|{ EVIDENCE : yields
    CONTENT ||--o{ CONTENT_SEEN : appears
    EVIDENCE ||--o| CONTENT_SEEN : supports
    CONTENT ||--o{ ENGAGEMENT_SNAPSHOT : measured
    EVIDENCE ||--o| ENGAGEMENT_SNAPSHOT : supports
    PRODUCT ||--o{ OFFER : offered_as
    OFFER ||--o{ BINDING_OFFER : tracked_by
    BINDING ||--o{ BINDING_OFFER : targets_over_time
    OFFER ||--o{ PRODUCT_SNAPSHOT : sampled
    EVIDENCE ||--o| PRODUCT_SNAPSHOT : supports
    EVENT ||--|{ EVENT_EVIDENCE : cites
    EVIDENCE ||--o{ EVENT_EVIDENCE : cited_by
    MARKET ||--o{ TOPIC : contains
```

| 表与粒度 | 主键、外键、约束及查询用途 |
| --- | --- |
| `binding`，一个不可复用的绑定版本 | UUID `binding_id` 为主键；`(adapter, instance_key, upstream_binding_key, generation)` 唯一，同一前三元组的有效时间段不得重叠。记目标、平台、producer、市场、默认主题、配置版本及凭据引用。generation 标识业务目标版本；checkpoint.revision 只用于并发控制。 |
| `checkpoint`，一个绑定的读取进度 | `binding_id` 主外键，含 codec、版本、JSON 状态、revision 与领取期限。运行健康另记最近尝试、成功页、上游健康检查和错误；空页也可证明服务可达。 |
| `r13.observation`，一次上游观测 | 主键 observation_id，唯一 `(binding_id, record_key)`，按 `(binding_id, observed_at DESC)` 索引，存首次采样时间、导入时间、脱敏来源、原始标签或允许留存的字段、源摘要和配置版本。与旧 public.observation 分属不同 schema。 |
| `evidence`，一次解析得出的领域事实 | 主键 evidence_id，唯一 `(observation_id, projection_version, kind)`。记录 subject、解析器及契约版本、规范化载荷、摘要和等级。每次观测仅一个生效投影版本；历史引用继续定位原 evidence_id。 |
| `content` 与 `content_seen` | 内容唯一 `(namespace, native_key)`，一行一个内容对象。`content_seen(evidence_id PK/FK, content_id FK, title, published_at)` 保留每个有证据的版本或发现，内容详情按最近一次有效观测读取。采集渠道可以多条；统计“内容观测次数”用生效版本的 content_seen，统计“已确认的独立内容”用 content。 |
| `engagement_snapshot`，一次对一条内容的互动采样 | `evidence_id PK/FK, content_id FK, observed_at`，索引 `(content_id, observed_at DESC)`。snapshot_id 即该快照的 evidence_id。每项原始指标以 `(snapshot_id, metric_id)` 作主键，引用指标定义版本，存平台原名、精确数值、原标签与质量。空值、显式零、约数和未提供有独立表示。 |
| `product` 与 `offer` | product 用内部主键，可记录有凭据的商品标识；offer 有主键、product 外键、唯一 `(namespace, native_key)`、可空的卖家和规格。仅有 watch 时，以该 watch 的绑定代次创建独立报价和待核实产品。以后人工确认同款时复用 product，保留每条 offer 的历史。 |
| `product_snapshot`，一个报价的一次观测 | `evidence_id PK/FK, offer_id FK, observed_at, price numeric, currency, in_stock, sales_label, sales_basis, source_label`。金额与币种成对，价格非负，库存允许 NULL，销量保留原文与统计口径；评价数量和评分按页面作用域留存。索引 `(offer_id, observed_at DESC)`；同币种、同报价内比较。普通网页的历史仅存 `page.change` 证据。 |
| `market`、`topic` 与关系表 | 市场保留两个既有代码；topic 有主键、市场外键和稳定代码，唯一 `(market_id, code)`，显示名可改。用 `content_topic`、`product_topic`、`event_topic` 表示多对多；各表以两端外键为联合主键，记录赋值依据（绑定默认或人工）。实体可同时关联两个市场下的主题；按主题计数须明确去重粒度。 |
| `event`，经人工确认的一次市场事件 | 主键、名称、可空发生时间、修订时间、状态。通过 `event_evidence(event_id,evidence_id)` 引用一个或多个事实，通过 `event_content`、`event_product` 关联对象。关系表均使用复合主键和真实外键；已确认事件至少有一条证据，在同一事务中校验。首期只设计人工登记。 |
| `content_product`，有依据的内容提及商品 | 联合键 `(content_id,product_id,evidence_id)`，三个外键均必填。一条测评能引用多个商品，同一产品也能在多篇文章和事件中出现。标题相似只提示人工核对。 |

**身份判定实例。** 同一小红书笔记经两次读取，写入一个 `content` 和两个不同采样时点的快照。同一篇微信文章经两路订阅抵达，若只能确认各自的 Miniflux entry ID，则保存两个来源内身份；只有经核实的原生文章标识或人工身份映射才允许汇总。平台名、供应组件和接入适配器分列记录，例如 `wechat → werss → miniflux`；RSSHub 只是路由生产者，底层平台由该路由的已核实配置提供。

**证据使用实例。** 一条降价事件可以同时引用同一报价的前后两份快照、引用相关测评，并关联“AI 视觉课程器材”主题。事件发生时间未知时留空；编辑登记时间单独记录。价格差可从两份证据重算。公开销量标签、内容热度和用户需求各保留自己的含义。

## 待裁决的设计决策

| 编号 | 建议采纳 | 评审要判断的代价 |
| --- | --- | --- |
| D1 | 采用 Miniflux、changedetection、小红书详情三种读取适配器，WeRSS/RSSHub 共用第一种。 | 统一调度和分页，同时接受 feed 输出没有原平台互动字段。 |
| D2 | 规范化证据先落库，领域投影和 checkpoint 与证据同事务提交。 | 多一层存储，换取按来源重放、追溯与安全切换。 |
| D3 | 笔记身份、商品身份、报价身份及每次测量分别建模。 | 在身份不充分时可能暂时重复计数，人工归并需要留下依据。 |
| D4 | 小红书从授权的已知笔记列表按计划读取详情。 | 此绑定承担 Monitoring。Discovery 的查询、结果页、排名及热度身份见第二轮说明。关键词发现和覆盖率评估留待有授权样本的阶段。 |
| D5 | 保留旧读写路径，迁移分为扩展、回填、核对和逐来源切换。 | 在回退窗口内承担双写和校验成本。清理旧结构另行评审。 |
| D6 | 本期只交付可观测事实、人工关系与简单时间范围查询。 | 市场指数、AI 推断、自动事件聚类和新的时序服务均留待观测质量足以支持时立项。 |

评审可逐项记录“采纳 / 修改 / 延后”。第三轮评审结论针对设计能否进入实现；实施、上线和清理旧结构分别验收。

# R1.3 适配器与统一采集契约

[总设计与决策](README.md) · [数据页 Schema](page.schema.json) · [可验证样例](examples.json)

第三轮沿用尚未发布的数据页草案 2.0，收紧精确值和状态的校验。互动指标由固定对象改为条目数组，构成不兼容改动。1.0 仅为上一轮草案；两个版本都未部署。checkpoint codec 版本独立编号。

## 平台代码归谁

| 来源链 | 直接复用 | 薄适配器读取与映射 | 进度及能力边界 |
| --- | --- | --- | --- |
| 微信公众号 → WeRSS → Miniflux | WeRSS 的扫码、授权续期及订阅输出；Miniflux 的拉取、解析、去重和分页 | 同一个 `miniflux` 适配器读取 feed 元数据及 entries。绑定显式记 producer=werss、origin_platform=wechat。标题、文章链接、发布时间映射到 `content.seen`。 | 按单实例、单 feed 的 entry ID 升序分页。授权异常由可见的上游状态报告；能读取旧缓存不能证明公众号当前授权有效。[WeRSS](https://github.com/rachelos/we-mp-rss) · [Miniflux API](https://miniflux.app/docs/api.html) |
| 平台 → RSSHub → Miniflux | RSSHub 的路由转换、Miniflux 的订阅刷新 | 复用上一行的读取器、页格式、重试与 checkpoint。producer=rsshub，绑定保存脱敏路由标识，平台按配置声明。原生 RSS 也走同一入口。 | `GET /v1/feeds/{id}/entries?after_entry_id=…&order=id&direction=asc&limit=100`。迟发布但 ID 更新的条目能进入下一页；已读旧 ID 的静默编辑无法由此游标完整捕获。[RSSHub](https://github.com/DIYgod/RSSHub) · [固定版 Miniflux 查询参数](https://github.com/miniflux/v2/blob/2.3.6/internal/api/entry_query.go) |
| 商品页 → changedetection.io | watch 调度、页面抽取、restock 处理器及历史快照 | `changedetection` 读取 watch 目标、history 索引、指定时间戳正文；以 watch UUID 分隔身份。已知报价绑定和可识别的 restock 结果产生 `offer.sample`，字段未知可为空；普通文本及无法辨认的历史留为 `page.change`，附诊断。 | 每次从历史索引选取晚于已确认水位的时间戳，升序、有界读取。时间戳来自快照。保留原始标签以支持解释与重解析。监控目标、变体或币种改变时，暂停并重新绑定；同一 watch 切换处理器须记录生效边界。定期对账检查历史缺口与上游清理。[历史 API](https://github.com/dgtlmoon/changedetection.io/blob/0.71.2/changedetectionio/api/Watch.py) · [restock 格式](https://github.com/dgtlmoon/changedetection.io/blob/0.71.2/changedetectionio/processors/restock_diff/processor.py) |
| 小红书 → xiaohongshu-mcp | 社区组件负责授权会话与详情读取 | `xiaohongshu_detail` 针对已登记笔记，使用该服务的只读操作 `POST /api/v1/feeds/detail`，关闭全部评论加载。一次详情输出 `content.seen` 与 `engagement.sample`。读取 `noteId`、标题及该来源已登记的 `interactInfo` 显示值；严格核对请求与返回的笔记 ID。 | 一个绑定跟踪一个笔记。调度前持久化 UTC 采样时隙，重试沿用该时隙，成功后再推进；记录真实读取时刻。所需 `xsec_token` 仅由本地凭据引用解析。授权回归用人工样本，缺少样本时只能验收契约映射。[API 说明](https://github.com/xpzouying/xiaohongshu-mcp/blob/9d5ce63c38050aa8ffd0c56737563127e39b9f2f/docs/API.md) · [上游类型](https://github.com/xpzouying/xiaohongshu-mcp/blob/9d5ce63c38050aa8ffd0c56737563127e39b9f2f/xiaohongshu/types.go) |

## 适配器接口与依赖方向

拟保留 `scripts/sync.py` 作为兼容外观，继续暴露 `bind / once / loop` 及现有调用签名。注册表将 adapter 名称映射为工厂，将历史 CLI 的 `feed/watch` 映射为既有适配器。实现期在 `scripts/ingestion/` 下划分以下职责。

| 模块 | 接受 / 返回 | 独占职责 |
| --- | --- | --- |
| adapters | `inspect(binding, credentials) → target, capabilities, health`；`read_page(binding, checkpoint, context) → Page 或 AdapterError` | 校验目标与来源能力；构造平台请求、解释分页、规范化字段、清理 URL 和错误。适配器无 DB 连接，无提交游标的权限。 |
| registry | 名称与实例配置 → 适配器 | 显式注册内置适配器；未知名称报配置错误。新 producer 使用现有读取器时只添加绑定配置。 |

**注册边界。** 先以服务端绑定选择可信的注册项，再验证页面声明。每个注册项包含以下能力。它们可在同一适配器包内实现，不能访问数据库或自行提交进度。

| 注册项 | 输入及输出 |
| --- | --- |
| CapabilityDescriptor | 声明支持的页面版本、codec 及版本、采样策略、允许的事实组合、是否允许空页、页大小、可用指标定义范围。 |
| CheckpointCodec | 以封闭状态 Schema 解码前后状态，`validate_transition(previous, next, page, context)` 校验目标和推进，返回确认状态或错误。数字游标严格递增；不透明游标验证来源、连续性和循环，禁止按字典序比较。 |
| IdentityPolicy | `resolve(record, context)` 核验目标、命名空间与原生身份，给出稳定观测键及对象键。绑定版本从领取上下文取得。 |
| SemanticValidator | `validate_group(records, context)` 校验同次观测的必需事实、采样时隙、作用域和来源特有规则。 |

注册表缺项、未知版本或不匹配一律拒收。新平台可复用策略或在适配器包内注册新策略；公共逻辑禁止按平台分支或默认套用某平台规则。公共层依次验证通用 Schema、绑定及注册项、页内重复键与读数、注册策略，再由 Writer 在事务内复核租约、版本、目录外键和唯一性。A3 对公共语义校验器同样执行零平台改动检查。

| 模块 | 接受 / 返回 | 独占职责 |
| --- | --- | --- |
| runner | 领取绑定、读取一页、将整页交给 writer | 统一调度、限流重试、运行状态与公平轮转。网络请求期间不持数据库行锁。 |
| contract / writer | 校验页 → 证据、投影和 checkpoint | 先作结构与语义校验，再按领域记录类型分派写入。writer 只理解四类事实，运行时不引用平台 SDK 或原始响应字段。 |

`context` 提供绑定 ID、源格式版本、预期 revision、稳定采样时隙或页请求标识、页上限、超时与时钟。凭据单独注入。一个假适配器通过注册表发出标准数据页，应能沿用现有 CLI 和 writer 完成落库。新增**同类事实**时，允许改动适配器及其注册策略、注册声明、指标定义数据、来源配置及其测试；若引入第五类事实，由领域契约另开版本评审。禁止出现分散在 CLI、runner 或 SQL writer 的平台选择分支，验收方法见[测试矩阵](rollout.md)。

## 页、记录与时间的含义

`page.schema.json` 是拟议的结构规范，采用 JSON Schema Draft 2020-12。样例文件的每个值是一页，可独立验证。下表中的跨记录规则由契约校验器和数据库约束共同执行。

| 层级 | 约定 |
| --- | --- |
| 数据页 | `contract_version` 精确匹配已支持版本；`binding_id`、`expected_revision` 须与本次领取一致。`next_checkpoint` 由适配器编码，包含 codec、版本和状态。runner 负责调度，Writer 在事务内原子替换；各 codec 自验类型、单调性和目标。未知版本拒收并保留水位。 |
| 页边界 | 每页至多 100 个上游项目，一项最多产生两条记录；页内记录数上限 200。小红书一个时隙最多两条。空页且 `has_more=false` 可记录成功探测；出现 `has_more=true` 而无任何进度时标记协议错误并退出本轮。限制连续读取页数后把绑定放回队列。 |
| 身份 | `subject.namespace/key` 标识领域对象；feed 无可靠原生 ID 时用实例+feed 的 namespace 和 entry ID。同一绑定内 record_key 标识一次观测，页内事实去重键取 `(binding_id,payload.kind,record_key)`。相同小红书详情的两个事实可共享 record_key。feed 用 entry ID，watch 用十进制时间戳，小红书用笔记 ID 加持久化时隙。 |
| 三个时钟 | `content.seen.published_at` 为平台可验证发布时间，缺失为 NULL；`observed_at` 为实际详情/订阅读取时间或上游商品快照时间；`imported_at` 由数据库产生。时隙只标识逻辑任务，不代替测量时刻。重放沿用已确认观测，时隙过期且从未实际读取时记录缺测，严禁用此刻读数补造过去的快照。 |
| 证据 | 记录须有脱敏的 HTTP(S) 页面地址、原生对象或绑定内身份、等级 C。记录摘要覆盖标准化后的业务字段、身份及证据地址；排除本地读取/导入时钟。比较摘要时使用确定性 JSON 序列化；金额按数值等价规范化，互动条目按 metric_id 排序后求摘要。同一投影版本中同键同文复用、异文隔离。跨版本重解析见[观测与投影](third-review.md)。 |
| 授权及原始数据 | 登录只影响读取权限，公开互动仍属 C 级。准入字段采用白名单；只保留规范化证据及必要的原始指标字符串。URL 按来源规则移除签名、用户信息、片段与凭据参数，日志只含绑定、错误类别和状态码。Cookie、令牌及原始详情响应不进入证据表、CI 样例或 Git。 |
| 状态与删除 | 传输成功但上游抓取报错表示 `upstream_warning`；可交付已有的完整历史，单独记录最后健康抓取时间。明确 404/删除或不可见只更新可见性与诊断，保留历史。缺字段、无变化或空订阅都不会触发历史删除。 |

`engagement.sample.metrics[]` 的每项带有 metric_id、definition_version、raw_name 和 reading。新增同类计数只增加定义数据与适配器映射；同快照的 metric_id 必须唯一。新增名称作为数据值，既有字段白名单和四种事实类型继续生效。定义版本、比较授权和商品字段映射见[第二轮评审说明](second-review.md)。

`content.seen` 记录标题和可空发布时间。`engagement.sample` 中 `exact` 的 raw 必须为十进制整数字符串，解析结果须与非负整数 value 相等（评价数同理）。含单位、分隔符或约数的字符串先按 display 留存，“0”是有效观测；“1.2万+”标为 `display`，数值留空；应返回而不可见标为 `unavailable`，未经请求或不支持的指标省略。允许相邻采样下降。`offer.sample` 中价格采用十进制字符串与经核实的 ISO 币种，入库用 NUMERIC；未知币种时 price 留空，原显示保存在标签中。库存用 true / false / null，公开销量标签独立存储。`page.change` 保存一般页面变更证据。主题归属从绑定或人工标注取得，事件由证据使用者登记；这两项不要求每个来源生成。

**样例核对。** 两个 Miniflux 样例故意都使用 entry 21，但来自不同绑定，预期生成两份独立发现。小红书样例同页带回同一笔记的标题与互动，预期关联一个内容对象。商品样例读取 19.95 USD 的历史点，普通页面样例只有文本；后者仍应出现在证据列表。[五份完整数据页](examples.json)

## 提交、恢复与错误契约

有数据可提交时，`health=upstream_warning` 须携带至少一个受控 `issues` 代码。上游刷新失败但历史仍可读用 `upstream_fetch_failed`；已知商品的文本无法解析用 `unparsed_snapshot`；无法从缓存确认平台健康用 `source_health_unknown`。已知普通网页的正常文本变化可返回 `ok`。整页无法交付时，返回独立的 `AdapterError(code, retry_after_seconds?, http_status?)`，无数据页、无 next_checkpoint。可选字段只传非负秒数和 HTTP 状态码，拒绝透传响应体。

| checkpoint codec v1 | 初始状态 | 已提交页的状态 |
| --- | --- | --- |
| `miniflux.after_id` | `{"entry_id":0}` | 最后一条成功导入的非负整数 ID；空页保持原值。 |
| `changedetection.epoch` | `{"timestamp":0}` | 页内最后一个成功处理的快照 epoch 秒，record_key 等于该记录的上游 epoch 十进制表示。 |
| `xhs.poll_slot` | `{"completed_slot":null}` | 此笔记最后成功采样的 UTC 时隙。未完成的时隙与领取令牌分开持久化，以便租约重领；过期未采的时隙记入缺测日志。 |

空页只有在能力声明允许、has_more 为 false 且进度完全不变时才可提交健康状态。非空页按 record_key 分组，同组 subject、来源地址和采样时刻须相同。feed 每组只有 content.seen。watch 每组恰有 offer.sample 或 page.change 之一。小红书详情成功页恰有一个目标和时隙，必须同时包含 content.seen、engagement.sample，禁止续页；不可见指标按 unavailable 表达。空结果或不完整的详情返回错误，不能确认采样。checkpoint.state 只允许已注册的字段和非敏感值，禁止持久化访问凭据。

新契约版本先登记 reader/writer 支持范围和夹具，再启用生产者。此版对额外字段严格校验，即使只增加可选字段也先协商版本。修复解析器后可从已留存的观测证据 建新版本投影，保留首次交付的身份和标签，避免同一证据重复计数。

1. 以短事务领取一个已启用绑定和其 revision，建立有期限的租约及唯一领取令牌；同一小红书时隙在发起网络请求前持久化。释放数据库锁后向上游请求一页。
2. 校验整页，再开短事务锁定该绑定，核对 revision、领取令牌、启用状态及目标。过期或被其他 worker 接替的结果丢弃并重新领取。只有当前领取者可更新错误和健康状态。
3. 在同一事务写证据、领域行、主题关系和新 checkpoint，按领取条件递增 revision。记录半页失败时整页回滚；此前已提交的页保留。提交应答丢失时先重读 revision 和 checkpoint，再决定是否取下一页。
4. 区分 `auth_expired`（挂起等待重新授权）、`rate_limited`（依 Retry-After 或有上限的退避）、`transient`（超时、5xx，退避重试）、`target_changed`（暂停并核验）、`invalid_record / unsupported_version / identity_conflict`（隔离整页、保存脱敏诊断）。失败不推进该页，其他绑定继续工作。达到重试上限后保留待处理状态，允许人工修复后从上次成功页恢复。
5. 上游清理尚未导入的快照时，记录明确缺口，不能把读取失败当作空页并跳过。上游实例重置导致 ID 复用或倒退时隔离绑定；重新绑定须使用新的实例命名空间。旧证据始终可以按旧身份重放。

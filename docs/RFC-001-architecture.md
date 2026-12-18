# Copytrade 架构优化设计方案（RFC）

**版本**　RFC-001  
**评审日期**　2026 年 12 月 19 日  
**状态**　提议采纳  
**适用范围**　单用户、单机 Docker Compose，逐步支持 20–100 个带单组合、多交易所及离线量化分析

**建议优先批准 Phase 0 和 Phase 1。** 当前系统最值得投入的方向是数据可信度、存量数据库安全、采集任务可恢复性，以及分析结果的可重算能力。SQLite、FastAPI、asyncio 和 React 这套技术栈仍然适合项目规模。

本次评估采用只读方式完成。已核对设计文档、前后端代码、迁移脚本、部署配置、运行中容器的后端版本，以及现有 SQLite 主库与 WAL 的内存快照。现有 27 个测试函数在隔离内存数据库中通过，另外执行了针对关键边界的合成回放。代码、文档、配置、生产数据库及 Docker 运行状态均未修改，未读取 `.env` 或实际密钥内容。

---

# 1. 核心诊断与架构目标

## 1.1 存量系统实测基线

本地数据库的只读快照与当前 ORM 元数据匹配，Alembic `compare_metadata` 返回零项差异。

| 检查项 | 实测结果 | 架构意义 |
|---|---:|---|
| 业务表 | 22 张 | 已形成相对完整的业务数据模型 |
| 数据列 | 303 列 | 后续演进需要明确迁移链 |
| 外键 | 18 个 | 删除、换表和迁移必须处理级联关系 |
| 非主键索引及唯一约束索引 | 28 个 | 当前索引结构与模型一致 |
| `alembic_version` | 缺失 | 当前库尚未进入 Alembic 版本链 |
| SQLite 完整性检查 | 通过 | 可以作为迁移演练的起点 |
| 外键违规 | 0 | 当前关系完整 |
| 登录会话记录 | 8 条 | 8 条记录均按 30 天 TTL 创建 |
| 已关注组合 | 1 个 | 当前组合采用隐藏持仓模式 |
| 原始订单 | 614 条 | 需要保留原有来源标识与顺序信息 |
| 出入金流水 | 67 条 | 67 条均存在对应的 transfer observation |
| 活跃持仓 | 3 条 | 当前 3 条均为估算持仓 |
| 已平仓记录 | 178 条 | 158 条使用 K 线回补，20 条使用短时仓位估算 |
| 日线权益 | 20 条 | 可用于新旧算法计算结果对照 |
| VAPID 密钥记录 | 2 条 | 已存在持久化密钥对，迁移必须保留 |
| 推送目标与 Outbox | 当前均为 0 条 | 迁移测试需要额外构造含真实业务结构的合成样本 |

数字属于本次检查时的快照，实际发布前应重新采集基线。上述检查只验证结构、数量和完整性，密钥可解密性留给发布环境内部的无明文自检。

运行中的 API、Worker 与工作区后端 Python 源码一致。两个容器均使用 Python 3.13.18、SQLite 3.46.1，API 容器实际安装的 SQLAlchemy 为 2.1.10、Alembic 为 1.20.1。设计文档中的 Python 3.14、Polars、OpenAPI 自动生成及 Playwright 尚属于目标设计。

## 1.2 最值得优先解决的五个问题

### P0-1　数据库演进与密钥初始化耦合，存在不可逆数据风险

当前 API 和 Worker 启动时都会执行建表和初始化。

- `init_schema()` 使用 `Base.metadata.create_all()`，只能补建缺失的表，已有表增加字段时缺少迁移闭环。
- `0001_initial.py` 的 `upgrade()` 同样引用运行时 ORM，而 `downgrade()` 会调用 `drop_all()`。
- `decrypt_secret()` 在密钥错误时返回空字符串。
- `ensure_bootstrap()` 把无法解密的 VAPID 密钥视为缺失，随即生成新密钥并覆盖数据库中的原记录。
- 管理员密码哈希解密失败后，认证代码可能重新使用环境变量密码。

**额外回放已确认，使用错误的临时主密钥再次初始化已有内存数据库，会替换已有 VAPID 密钥对，原主密钥随后无法解密新记录。**

这应当列为整个项目最高优先级的修复项。

依据见 [db.py:77](C:/Users/g/Desktop/Workspace/copytrade/backend/app/db.py:77)、[0001_initial.py:20](C:/Users/g/Desktop/Workspace/copytrade/backend/alembic/versions/0001_initial.py:20)、[security.py:25](C:/Users/g/Desktop/Workspace/copytrade/backend/app/security.py:25)、[bootstrap.py:157](C:/Users/g/Desktop/Workspace/copytrade/backend/app/services/bootstrap.py:157)、[auth.py:28](C:/Users/g/Desktop/Workspace/copytrade/backend/app/api/auth.py:28)。

### P0-2　历史回补、实时采集和可信度判断相互干扰

采集器当前把详情、历史仓位、订单、持仓、流水、跟单者、K 线回补和权益重算串成一个流程。

由此产生三个实际问题。

1. 首次同步期间，关注起点之后发生的流水可能被标记为历史数据，随后因去重而永久失去推送机会。
2. 空持仓响应连续出现两次，会触发平仓，即使交易所没有提供明确零仓或平仓证据。
3. 隐藏持仓流程关闭了仓位与风险提醒，但资金流水流程仍可能使用估算持仓的浮亏触发风险。

这三个场景已经通过独立内存回放复现。

依据见 [collector.py:115](C:/Users/g/Desktop/Workspace/copytrade/backend/app/services/collector.py:115)、[collector.py:285](C:/Users/g/Desktop/Workspace/copytrade/backend/app/services/collector.py:285)、[ingest.py:671](C:/Users/g/Desktop/Workspace/copytrade/backend/app/services/ingest.py:671)。

### P0-3　分析结果缺乏完整输入依据和统一口径

当前日线、划转上下文、MFE/MAE 与交易所原始记录存在多处交叉写入。

尤其值得关注的是 **MFE/MAE 的百分比计算口径已经发生分叉**。

| 计算位置 | 百分比分母 |
|---|---|
| 实时持仓标准化 | 当前标记价 × 数量 ÷ 杠杆 |
| Worker 实时极值 | 当前标记价 × 数量 ÷ 杠杆 |
| 前端实时盈亏 | 当前标记价 × 数量 ÷ 杠杆 |
| K 线历史回补 | 开仓均价 × 数量 ÷ 杠杆 |

合成样本中，开仓价 100、标记价 110、数量 1、杠杆 1 倍，实时路径得到 9.09%，K 线路径得到 10%。

另一个问题是 `update_mfe_mae()` 把百分比极值及对应金额绑定。当仓位数量变化时，百分比创新高可能让已记录的最大盈利金额下降。内存回放中，历史极值为 10% / 100 USDT，新的观测为 12% / 30 USDT，更新后金额变成了 30 USDT。

这会直接影响最大浮盈、兑现率和利润回吐率的取证可信度。

依据见 [engine.py:56](C:/Users/g/Desktop/Workspace/copytrade/backend/app/domain/engine.py:56)、[engine.py:268](C:/Users/g/Desktop/Workspace/copytrade/backend/app/domain/engine.py:268)、[binance.py:888](C:/Users/g/Desktop/Workspace/copytrade/backend/app/adapters/binance.py:888)、[TraderDetailPage.tsx:421](C:/Users/g/Desktop/Workspace/copytrade/frontend/src/pages/TraderDetailPage.tsx:421)。

### P0-4　Worker 调度与行情所有权缺失

当前 Worker 存在两个相互放大的瓶颈。

第一，轮询是串行的。每个组合额外等待 300ms，一轮结束再等待 2 秒。

即使忽略所有网络请求、数据库访问和分析耗时，调度下界也已经是：

| 组合数量 | 每轮固定等待开销 |
|---:|---:|
| 1 | 2.3 秒 |
| 20 | 8 秒 |
| 50 | 17 秒 |
| 100 | 32 秒 |

一个需要翻满 10 页订单的组合，仅分页间隔就可能占用 `9 × 3.2 = 28.8` 秒。其他组合的实时采集会整体延迟。

第二，API 与 Worker 分别维护独立行情缓存。当前的 WS 地址还存在明确的上游协议变化。

币安从 **2026 年 4 月 23 日** 起调整了 USDⓈ-M WebSocket 路由，标记价流归属 `/market`。当前 `market_ws.py` 使用旧的无路由地址，应该优先迁移至 `wss://fstream.binance.com/market/ws/!markPrice@arr@1s`。本次快照也显示 Worker 已启用 WS，但心跳中的连接状态为断开。实际网络恢复仍需通过部署后的首帧和持续收帧指标验证。([developers.binance.com](https://developers.binance.com/en/docs/products/derivatives-trading-usds-futures/websocket-market-streams/Important-WebSocket-Change-Notice))

依据见 [worker.py:65](C:/Users/g/Desktop/Workspace/copytrade/backend/app/worker.py:65)、[market_ws.py:15](C:/Users/g/Desktop/Workspace/copytrade/backend/app/adapters/market_ws.py:15)、[main.py:36](C:/Users/g/Desktop/Workspace/copytrade/backend/app/main.py:36)、[feed.py:139](C:/Users/g/Desktop/Workspace/copytrade/backend/app/api/feed.py:139)。

### P0-5　读写职责交叉，业务约束缺少机器校验

当前 `presenter.py` 执行数据库查询、规则合并、统计计算与 DTO 转换，`traders.py` 同时承担关注写入、分析计算、订阅管理和展示逻辑。

使用合成组合、默认风险规则和 SQLite 内存库，直接调用现有关注列表代码，得到如下查询数量。

| 组合数 | SQL SELECT 次数 |
|---:|---:|
| 1 | 7 |
| 20 | 121 |
| 100 | 601 |

当前列表读取基本符合 `1 + 6N`，且每个组合又会加载全量历史流水。前端 15 秒刷新一次，未来会成为明显的扩展瓶颈。

另外，`feed.py` 对主题筛选先读取最近 1,000 条记录，再在 Python 中过滤，导致更早的符合条件事件可能无法分页访问。

依据见 [traders.py:86](C:/Users/g/Desktop/Workspace/copytrade/backend/app/api/traders.py:86)、[presenter.py:203](C:/Users/g/Desktop/Workspace/copytrade/backend/app/services/presenter.py:203)、[feed.py:54](C:/Users/g/Desktop/Workspace/copytrade/backend/app/api/feed.py:54)。

---

## 1.3 对原有假设的核查与修正

| 原有假设 | 核查结论 |
|---|---|
| `0001_initial.py` 缺少 `order_records` | 需要修正。该修订动态读取当前模型，本次在空内存库实际执行后建立了 22 张表，包含 `order_records`。真正的问题是历史修订随当前模型漂移。 |
| `presenter.py:227` 延迟导入是为了绕开循环依赖 | 当前导入图中没有发现 `presenter → ingest → presenter` 的反向路径。这里是读模块依赖写模块的问题。实际存在的静态循环是 `db → models → db`，通过函数内部导入延迟执行。 |
| `BinanceAdapter` 被 7 个文件直接引用 | 正确，涵盖 API、Worker、依赖注入、发现、设置、关注与采集器。 |
| `binance:` 硬编码约 15 处 | 取决于统计范围。后端运行代码的字符串常量中有 8 处，另有前端、注释、类型标注和测试。更重要的是事件 ID、币种单位、回放语义、行情标识均存在隐式 Binance 假设。 |
| `priority` 完全没有生效 | 已参与关注列表排序，尚未参与 Worker 调度。 |
| `_rebuilt_equity` 属于同步水位线 | 更适合定义为投影构建状态。`_backfilled_active` 也属于派生计算覆盖状态。 |
| `_empty_pos_streak` 持久化后可解决误平仓 | 持久化只解决重启丢失计数。平仓可信度需要独立的证据规则。 |
| `claim_one()` 返回 `None` 会丢任务 | 当前行为是提前结束本轮派发，下一轮继续。持续存在取消任务时会形成队首阻塞。 |
| SQLite 方言代码大量散落 | 当前集中于 `collector.py` 和 `ingest.py` 两个文件，共 7 处实际 `sqlite_insert()` 调用，适合一次性收口。 |

## 1.4 应当保留的优秀设计

- **模块化单体与双进程运行模型**。API 独立重启时，Worker 仍可持续采集。
- **数据库事务型 Outbox**。动态和投递任务在同一事务创建，数据库已有 `(event_id, target_id)` 唯一约束。
- **三主题订阅并集**。现有 `select_recipients()`、三态覆盖、全局静音和风险穿透免打扰具有明确业务价值。
- **纯领域逻辑**。`diff_positions()`、`evaluate_hysteresis()`、回放函数和分析函数已经具备可复用基础。
- **Decimal 与长 ID 字符串**。适合交易数据和取证数据，继续贯彻到多交易所契约。
- **PWA 与 Telegram 私聊双渠道**。保留 PWA 新设备三主题默认全开、事件深链与目标级独立重试。
- **独立的健康页与 Worker 心跳**。直接扩展现有机制即可。

---

# 2. 目标架构与目录蓝图

## 2.1 目标架构

整体采用 **模块化单体 + 持久化采集进度 + 版本化分析投影 + 事务型 Outbox**。

```mermaid
flowchart TB
    UI["React / PWA"] --> API["FastAPI"]
    API --> Command["关注、配置、订阅命令"]
    API --> Query["查询与展示模型"]
    API --> Discover["发现与预览"]

    subgraph Worker["asyncio Worker"]
        Scheduler["按到期时间调度"]
        Live["实时采集"]
        History["历史回补"]
        Market["统一行情采集"]
        Projector["版本化投影构建"]
        Decisions["实时状态与风险判断"]
        Delivery["合并窗口与投递"]
    end

    Scheduler --> Live
    Scheduler --> History
    Scheduler --> Market
    Scheduler --> Projector

    Discover --> Exchange["ExchangeAdapter"]
    Live --> Exchange
    History --> Exchange
    Market --> Exchange

    Exchange --> Binance["Binance"]
    Exchange -.-> Other["未来交易所"]

    subgraph Storage["SQLite WAL"]
        Config["组合与有效配置"]
        Facts["不可变事实"]
        Sync["同步水位与覆盖范围"]
        Quotes["最新行情与采样证据"]
        Current["在线持仓与风险状态"]
        Projections["已发布分析投影"]
        Feed["统一动态与证据"]
        Outbox["Outbox"]
    end

    Command --> Config
    Config --> Scheduler
    Live --> Facts
    Live --> Sync
    History --> Facts
    History --> Sync
    Market --> Quotes

    Facts --> Decisions
    Quotes --> Decisions
    Config --> Decisions
    Decisions --> Current
    Decisions --> Feed
    Decisions --> Outbox

    Facts --> Projector
    Quotes --> Projector
    Projector --> Projections

    Current --> Query
    Projections --> Query
    Feed --> Query
    Quotes --> Query

    Outbox --> Delivery
    Delivery --> Channels["ChannelAdapter"]
    Channels --> Telegram["Telegram 私聊"]
    Channels --> WebPush["Web Push"]
```

三个需要通过代码强制执行的原则：

1. 每个业务概念有明确的唯一写入者。
2. 网络调用、历史分析和大批量计算在数据库写事务外完成。
3. 历史重算进程只能发布分析结果，实时业务流程独占动态、风险触发和通知生成权。

## 2.2 后端目标目录

以下目录为 Phase 2 完成后的目标结构。保留 `app.main:app`、`python -m app.worker` 等现有启动契约。

```text
backend/
├── alembic/
│   ├── env.py
│   ├── script.py.mako
│   └── versions/
│       ├── 0001_initial.py
│       ├── 0002_order_records.py
│       ├── 0003_sync_state.py
│       ├── 0004_projection_runs.py
│       ├── 0005_market_quotes.py
│       └── 0006_delivery_leases.py
├── app/
│   ├── __init__.py
│   ├── main.py                   # FastAPI 生命周期与路由组装
│   ├── worker.py                 # Worker 生命周期与任务组装
│   ├── config.py                 # 配置与运行环境校验
│   ├── wiring.py                 # 运行时依赖、适配器注册与资源释放
│   ├── cli.py                    # migrate、rebuild、verify 等维护入口
│   │
│   ├── domain/
│   │   ├── types.py              # Decimal、时间、枚举、领域值对象
│   │   ├── identity.py           # 组合、合约、事实与事件标识
│   │   ├── positions.py          # 仓位标准化、差分、生命周期
│   │   ├── replay.py             # 净仓、双向仓、反手、历史回放
│   │   ├── valuation.py          # 浮盈亏、ROE、名义价值、极值
│   │   ├── transfers.py          # 划转上下文与资金标签
│   │   ├── equity.py             # 日线权益、Modified Dietz、回撤
│   │   ├── analytics.py          # 归因、分群、时段与统计
│   │   ├── risk.py               # 触发、恢复、规则有效性
│   │   ├── subscriptions.py      # 订阅继承、静音与目标并集
│   │   ├── events.py             # 事件标识与合并窗口规则
│   │   └── formatter.py          # 结构化通知排版
│   │
│   ├── ports/
│   │   ├── exchange.py           # 来源能力、标准化数据与错误契约
│   │   └── channel.py            # 现有 ChannelAdapter 契约
│   │
│   ├── adapters/
│   │   ├── exchanges/
│   │   │   └── binance/
│   │   │       ├── client.py     # HTTP 连接池、请求和业务码
│   │   │       ├── portfolio.py  # 发现、详情、持仓、订单与流水
│   │   │       ├── market.py     # 标记价、K 线与 WS
│   │   │       └── mapping.py    # 来源字段、单位与能力映射
│   │   └── channels/
│   │       ├── telegram.py
│   │       └── webpush.py
│   │
│   ├── storage/
│   │   ├── base.py               # SQLAlchemy DeclarativeBase
│   │   ├── models.py             # 数据库唯一 ORM 定义
│   │   ├── database.py           # Engine、Session、事务与连接配置
│   │   ├── dialect.py            # upsert、claim 所需方言差异
│   │   ├── migrations.py         # 版本检查、接管与迁移编排
│   │   ├── facts.py              # 事实幂等写入和查询
│   │   ├── progress.py           # 水位、覆盖区间和重试状态
│   │   ├── projections.py        # 投影构建与发布
│   │   └── deliveries.py         # 任务领取、租约与状态条件更新
│   │
│   ├── services/
│   │   ├── bootstrap.py          # 幂等初始化
│   │   ├── demo.py               # 演示数据
│   │   ├── credentials.py        # 主密钥与 VAPID 生命周期
│   │   ├── auth.py               # 登录、会话与密码
│   │   ├── policies.py           # 全局配置与组合覆盖的统一读取
│   │   ├── watchlist.py          # 关注、暂停、刷新及恢复
│   │   ├── discovery.py          # 来源发现与预览
│   │   ├── proxy.py              # 代理选择、健康与熔断
│   │   ├── health.py             # 运行指标汇总
│   │   ├── collection/
│   │   │   ├── scheduler.py      # 到期调度与资源预算
│   │   │   ├── realtime.py       # 实时任务
│   │   │   ├── backfill.py       # 可恢复的分片回补
│   │   │   ├── market.py         # 行情新鲜度与 REST 补价
│   │   │   └── transport.py      # 超时、限频及代理策略
│   │   ├── ingestion/
│   │   │   ├── positions.py      # 持仓事实与在线状态推进
│   │   │   ├── orders.py         # 成交事实与覆盖推进
│   │   │   ├── transfers.py      # 流水事实与实时判断
│   │   │   ├── copiers.py        # 跟单者快照完整性与生命周期
│   │   │   └── risks.py          # 实时风险状态与历史
│   │   ├── projections/
│   │   │   ├── runner.py         # 构建、校验、发布、回退
│   │   │   ├── equity.py
│   │   │   ├── transfer_context.py
│   │   │   ├── excursions.py
│   │   │   └── summaries.py
│   │   └── notifications/
│   │       ├── publish.py        # 动态、证据、收件人与 Outbox
│   │       ├── merge.py          # 持久化合并窗口
│   │       └── dispatch.py       # 渠道投递与失败恢复
│   │
│   ├── queries/
│   │   ├── traders.py            # 批量组合摘要与详情
│   │   ├── analytics.py          # 读取已发布分析结果
│   │   ├── feed.py               # 时间线、落地详情与回执
│   │   └── settings.py           # 配置和订阅矩阵查询
│   │
│   ├── api/
│   │   ├── deps.py
│   │   ├── auth.py
│   │   ├── discover.py
│   │   ├── traders.py            # 关注与组合配置
│   │   ├── records.py            # 持仓、订单、流水
│   │   ├── analytics.py
│   │   ├── subscriptions.py
│   │   ├── feed.py
│   │   ├── streams.py
│   │   ├── settings.py
│   │   └── health.py
│   │
│   ├── schemas/
│   │   ├── auth.py
│   │   ├── traders.py
│   │   ├── analytics.py
│   │   ├── events.py
│   │   ├── settings.py
│   │   └── streams.py
│   └── security.py               # 加密、口令哈希与令牌原语
└── tests/
    ├── domain/
    ├── contracts/
    ├── integration/
    ├── replay/
    ├── migrations/
    └── architecture/
```

这份目录树描述职责归属。实际迁移采用逐功能搬迁，只有真正承载业务行为的模块才建立文件。ORM 定义可以继续集中在单个 `models.py`，避免拆表后制造额外的注册和导入关系。

## 2.3 大文件拆分策略

| 当前文件 | 优先迁出的行为 | 删除条件 |
|---|---|---|
| `collector.py`，1,189 行 | 分页同步、代理与限频、订单解析、回补计算、实时极值 | 所有采集入口已使用新调度器及标准化适配器 |
| `ingest.py`，1,120 行 | 生效配置、仓位状态、资金、风险、事件发布及合并 | 所有调用方已按业务事务调用新模块 |
| `bootstrap.py`，1,008 行 | 第 220 行开始的演示数据约占 78%，整体迁出 | 生产初始化与演示初始化各自独立 |
| `binance.py`，944 行 | 第 469 行起的通用回放、极值计算 | 领域测试直接导入 `domain` |
| `traders.py`，759 行 | 查询聚合、分析、订阅、配置命令 | 路由只处理输入、鉴权、调用和输出 |
| `presenter.py`，415 行 | 数据库查询、风险规则解析、DTO 转换 | 查询统一由 `queries` 实现 |
| `TraderDetailPage.tsx`，1,386 行 | 数据查询、实时估值、四个 Tab、三个记录表 | 页面仅保留路由和局部交互状态 |
| `SettingsPage.tsx`，760 行 | 目标、订阅、规则、代理、健康与密码 | 每个设置模块拥有自己的表单和 mutation |

## 2.4 依赖方向与禁止关系

| 模块 | 允许依赖 | 禁止依赖 |
|---|---|---|
| `domain` | Python 标准库、领域内部模块 | FastAPI、SQLAlchemy、HTTPX、适配器、配置实例 |
| `ports` | `domain`、标准库 | 具体交易所与数据库实现 |
| `adapters` | `ports`、`domain`、外部 SDK | API、ORM、业务服务 |
| `storage` | `domain`、SQLAlchemy、配置 | API、采集编排、渠道实现 |
| `services` | `domain`、`ports`、`storage` | FastAPI 请求对象、具体交易所、HTTP DTO |
| `queries` | `storage`、`domain`、生效配置读取 | 采集、通知、重算写入流程 |
| `api` | `services`、`queries`、`schemas` | 直接构造适配器、直接控制事务 |
| `main/worker/wiring/cli` | 所有需要组装的实现 | 被业务模块反向导入 |

`services/policies.py` 是读写流程共用的配置解析入口，集中管理全局规则、组合覆盖、静音配置及目标订阅。`presenter.py:227` 的局部导入可以随之删除。

`storage/base.py` 只定义 `Base`，`storage/models.py` 引入它。迁移和应用组装模块显式加载模型，从根源消除当前 `db ↔ models` 的导入环。

## 2.5 前端目标目录

```text
frontend/src/
├── main.tsx
├── App.tsx
├── index.css
├── sw.ts
├── api/
│   ├── generated/
│   │   └── schema.d.ts           # OpenAPI 自动生成
│   ├── client.ts                 # 请求、鉴权、错误和 CSRF
│   ├── queries.ts                # 查询键与查询选项
│   └── streams.ts                # SSE 消息解析与连接生命周期
├── features/
│   ├── auth/
│   │   ├── AuthProvider.tsx
│   │   └── LoginPage.tsx
│   ├── discover/
│   │   ├── DiscoverPage.tsx
│   │   └── PortfolioPreview.tsx
│   ├── watchlist/
│   │   ├── WatchlistPage.tsx
│   │   ├── TraderCard.tsx
│   │   └── WatchlistTable.tsx
│   ├── trader/
│   │   ├── TraderDetailPage.tsx
│   │   ├── TraderHeader.tsx
│   │   ├── ForensicOverview.tsx
│   │   ├── PositionsTab.tsx
│   │   ├── PositionTable.tsx
│   │   ├── TradeRecords.tsx
│   │   ├── OrdersTable.tsx
│   │   ├── ClosedPositionsTable.tsx
│   │   ├── TransfersTable.tsx
│   │   ├── AnalyticsTab.tsx
│   │   ├── RiskHistoryTab.tsx
│   │   ├── SubscriptionsTab.tsx
│   │   ├── queries.ts
│   │   └── useLivePositions.ts
│   ├── feed/
│   │   ├── FeedPage.tsx
│   │   ├── EventDetailPage.tsx
│   │   ├── EventRow.tsx
│   │   └── EvidenceDrawer.tsx
│   └── settings/
│       ├── SettingsPage.tsx
│       ├── NotificationTargets.tsx
│       ├── DefaultSubscriptions.tsx
│       ├── RiskRules.tsx
│       ├── QuietHours.tsx
│       ├── ProxyPool.tsx
│       ├── SystemHealth.tsx
│       ├── ChangePassword.tsx
│       └── usePush.ts
├── components/
│   ├── Layout.tsx
│   ├── Badges.tsx
│   ├── KpiCard.tsx
│   ├── RuleEditor.tsx
│   ├── SubscriptionMatrix.tsx
│   └── charts/
│       ├── EChartBox.tsx
│       ├── DualEquityChart.tsx
│       ├── SymbolPnlChart.tsx
│       ├── MfeMaeChart.tsx
│       ├── CohortChart.tsx
│       ├── EntryHourChart.tsx
│       └── Sparkline.tsx
├── hooks/
│   └── useSSE.ts
└── lib/
    └── format.ts
```

前端查询、路由与展示沿用现有 React 19、TanStack Query、ECharts 与 Warm Editorial 设计。

共享规则编辑器用于全局规则与单组合覆盖。持仓实时极值由后端统一计算，浏览器只负责渲染和新鲜度展示。

---

# 3. 关键设计详案

## 3.1 Alembic 安全接管存量 SQLite

### 3.1.1 建立可复现的固定基线

当前 `0001_initial` 的动态 `create_all()` 必须冻结为明确 DDL。

建议在本次接管窗口采用一次性的历史修订规范化。

| 修订 | 内容 |
|---|---|
| `0001_initial` | 固化当前 22 表中除 `order_records` 外的 21 张表及其约束、索引 |
| `0002_order_records` | 创建 `order_records` 及对应索引，兼容已经具备该表的历史 0001 库 |
| `0003_sync_state` | 增量增加同步进度和覆盖信息 |
| `0004_projection_runs` | 增量增加投影版本、构建记录与分析结果 |
| `0005_market_quotes` | 增量增加共享行情 |
| `0006_delivery_leases` | 增量增加 Outbox 租约令牌与顺序字段 |

这里重新定义前两步的原因是原有 `0001` 会随 ORM 变化，无法稳定描述任何历史版本。已带 `0001` 标记的数据库必须先识别实际结构，执行受控兼容逻辑。

完成此次接管后，发布过的修订文件进入不可变管理，后续结构变化全部追加新修订。

### 3.1.2 按实际结构决定接管路径

定义两个冻结后的结构指纹：

- `B21` 对应完整的 21 表基线。
- `B22` 对应当前完整 22 表基线。

指纹至少覆盖表名、列顺序、类型、可空性、主键、服务端默认值、外键与级联行为、唯一约束、索引列顺序、部分索引条件，以及显式触发器和视图。

| 数据库实际状态 | 接管动作 |
|---|---|
| 全新空库 | `upgrade head` |
| 未带版本号，结构精确匹配 B21 | `stamp 0001_initial`，再 `upgrade head` |
| 未带版本号，结构精确匹配 B22 | `stamp 0002_order_records`，再 `upgrade head` |
| 已标记 0001，结构匹配 B21 | 正常升级 0002 |
| 已标记 0001，结构匹配 B22 | 0002 验证订单表及索引相同后跳过重复创建 |
| 已标记更高修订 | 检查当前修订与对应结构，再执行后续升级 |
| 缺少未知字段、约束冲突、版本超前 | 中止接管并输出结构差异，增加明确的修复修订 |

本次检查的存量数据库属于第三种情况。

`stamp` 只登记版本号，数据库结构验证必须先完成。Alembic 官方也明确区分了 `stamp` 与实际迁移执行。([alembic.sqlalchemy.org](https://alembic.sqlalchemy.org/en/latest/api/commands.html))

建议的维护入口：

```python
def adopt_database(
    connection: Connection,
    config: Config,
    baseline: BaselineCatalog,
) -> None:
    inspection = inspect_database(connection)
    config.attributes["connection"] = connection

    if inspection.is_empty:
        command.upgrade(config, "head")
        return

    if inspection.revision is None:
        revision = baseline.require_exact_match(inspection)
        command.stamp(config, revision)
    else:
        baseline.validate_versioned_database(inspection)

    command.upgrade(config, "head")
    verify_expected_schema(connection)
```

`alembic/env.py` 需要优先使用传入的连接，避免维护入口和 Alembic 实际操作两个不同的数据库。SQLite 的批量修改通常涉及建临时表、复制数据、删除旧表和重命名，相关修订必须在真实结构副本上演练。([alembic.sqlalchemy.org](https://alembic.sqlalchemy.org/en/latest/api/commands.html))

### 3.1.3 存量库发布流程

建议采用以下发布顺序。

1. **发布前演练**
   - 用 SQLite Online Backup API 获取包含已提交 WAL 内容的一致性副本。
   - 在隔离目录使用副本执行接管、升级、二次升级和恢复演练。
   - 使用相同的镜像、Python 和 SQLite 运行库验证。
   - 对照冻结的 B22 结构生成差异报告。

2. **进入维护窗口**
   - 暂停 Worker 领取新任务，等待当前写事务与发送任务完成。
   - 暂停 API 写入，关闭现有数据库连接。
   - 再次执行一致性备份，建立最终恢复点。

3. **备份密钥与配置引用**
   - 数据库中的 `app_secrets`、推送配置密文、代理密文原样保存。
   - 保留现有 `.secret_key` 文件及其权限。
   - 如果部署使用外部 `SECRET_KEY` 或 VAPID 配置，由现有密钥管理流程保留同一份凭据。
   - 记录 VAPID 公钥指纹用于内部比对。

4. **执行一次性迁移**
   - 对最终副本执行 `integrity_check` 和 `foreign_key_check`。
   - 检查剩余磁盘空间，建议至少容纳正式库、恢复副本及一次最大换表操作。
   - 根据精确结构登记基线并运行后续修订。
   - 验证所有受保护数据、业务主键、唯一键及加密记录。

5. **恢复服务**
   - 先验证 API 结构版本与凭据加载。
   - 再启动 Worker，验证同步进度和待发任务。
   - 对照旧会话、旧事件深链、关注列表和分析结果。

SQLite WAL 模式下，单独复制主数据库文件可能遗漏尚未 checkpoint 的已提交数据。官方 Online Backup API 可以创建一致性快照。([sqlite.org](https://sqlite.org/wal.html))

### 3.1.4 受保护数据验收

| 对象 | 必须满足的条件 |
|---|---|
| `admin_sessions` | `token_hash`、创建时间、过期时间、撤销状态逐条一致 |
| `traders` | ID、关注配置、代理、暂停与静音状态一致 |
| `order_records` | 原主键、来源 ID、数量、价格、时间及盈亏一致 |
| `transfer_records` | 原主键、来源 ID、时间、方向、币种、金额一致 |
| `closed_positions` | 已确认历史行及原始业务字段完整保留 |
| `active_positions` | 生命周期标识、原有极值、时间与质量信息保留 |
| `feed_events` | ID、seq、事件时间、证据和历史深链一致 |
| `notification_targets` | 目标 ID、订阅开关、目标密文一致 |
| `outbox_tasks` | 任务 ID、状态、重试次数和成功回执一致 |
| VAPID | 原公私钥配对校验成功，公钥指纹一致 |

校验由维护程序在内部完成，仅输出一致性结果、记录数和差异数量。去重键、凭据密文、会话哈希及私钥值均不进入普通日志。

### 3.1.5 发布与回滚策略

Compose 增加一次性 `migrate` 运行单元，继续复用后端镜像。

```yaml
services:
  migrate:
    image: copytrade-backend:${IMAGE_TAG}
    command: ["python", "-m", "app.cli", "migrate"]
    restart: "no"
    volumes:
      - ./data:/data

  api:
    image: copytrade-backend:${IMAGE_TAG}
    depends_on:
      migrate:
        condition: service_completed_successfully

  worker:
    image: copytrade-backend:${IMAGE_TAG}
    depends_on:
      migrate:
        condition: service_completed_successfully
```

实际 Compose 中应通过公共配置定义复用数据库路径、凭据来源和镜像版本。

API 与 Worker 启动时仅检查数据库修订是否兼容。生产环境中删除 `init_schema()` 的 `create_all()` 路径及 `.init.lock` 超时后继续执行的逻辑。Compose 支持依据一次性任务成功完成控制依赖启动顺序。([docs.docker.com](https://docs.docker.com/compose/how-tos/startup-order/))

回滚区分两个时间点。

- **开放业务写入前**，恢复最终一致性备份、配套密钥和旧镜像。
- **已经产生新业务写入后**，优先回退兼容旧结构的应用镜像，保留新增数据。若必须恢复旧库，先封存当前库，对新增事实、配置和投递状态做可审计的增量迁移，防止恢复旧快照导致新成交丢失或通知重发。

原始 `downgrade()` 中的 `drop_all()` 必须移除。生产回滚应由受控恢复过程承担。

### 3.1.6 后续加列规范

所有新字段按照以下顺序发布。

```text
增加可空字段或安全的 server_default
              ↓
发布兼容新旧结构的应用
              ↓
按主键分批填充历史数据
              ↓
验证覆盖率与唯一性
              ↓
下一修订收紧约束
              ↓
删除已完成迁移的旧字段
```

SQLite 需要换表时使用 Alembic batch migration。对被其他表引用的父表，必须在维护连接和独占窗口内处理外键策略，在事务开始前调整相关 PRAGMA，并在完成后恢复和执行外键校验。SQLite 在事务内部切换 `foreign_keys` 不会生效。([sqlite.org](https://www.sqlite.org/pragma.html))

---

## 3.2 事实、水位与投影的数据模型

这是本次架构优化的核心。

### 3.2.1 将数据划分为五种生命周期

| 数据类别 | 代表数据 | 写入者 | 更新策略 |
|---|---|---|---|
| 事实 Facts | 成交、流水、交易所仓位记录、快照、K 线、来源绩效 | 采集入库模块 | 追加、去重、更正版本 |
| 同步水位 Watermarks | 游标、时间区间、分页完整度、重试时间 | 采集调度与入库模块 | 每页事务推进 |
| 在线状态 Live State | 当前持仓、风险滞回、合并窗口 | 实时业务模块 | 顺序推进、条件更新 |
| 可重算投影 Projections | 日线、划转上下文、MFE/MAE、分群、统计摘要 | 投影构建模块 | 版本化构建、原子发布 |
| 业务记录 Decisions | 动态、风险证据、收件人、投递回执 | 事件与投递模块 | 保留历史决定，追加补充证据 |

配置和凭据独立管理，所有入库数据都能标注来源与观测时间。

### 3.2.2 逐表迁移

| 现有对象 | 目标归属 | 改造方案 |
|---|---|---|
| `order_records` | 事实 | 保持原去重键，补采集时间、来源版本和质量 |
| `transfer_records` | 事实 | 保留金额、方向、时间及原始来源，迁出推导字段 |
| `observations` | 来源观测与事实索引 | 扩展到缺少事实输入的持仓快照、绩效及详情观测 |
| `closed_positions` | 混合状态 | 交易所确认仓位与本地临时生命周期分离 |
| `active_positions` | 在线状态 | 持仓数量、均价、生命周期与状态版本 |
| `active_positions.mfe_*` | 在线投影 | 迁移到按生命周期和估值口径管理的极值记录 |
| `daily_equity_cashflow` | 分析投影 | 纳入版本化发布流程 |
| `copyist_snapshots` | 来源快照 | 增加快照批次头、覆盖性质与完整度 |
| `copyist_lifecycle` | 投影 | 根据完整快照或保留的生命周期检查点重建 |
| `traders.performance_json` | 目前唯一的部分来源输入 | 先持久化来源观测，再迁移缓存字段 |
| `risk_states` | 在线状态 | 由实时风险流程独占 |
| `risk_history` | 历史决策证据 | 保留原规则、阈值、观测值及事实引用 |
| `feed_events` | 历史业务事件 | 保留原 ID，新增稳定业务去重键 |
| `outbox_tasks` | 投递状态 | 加入租约令牌、顺序及重试保护 |

现有 67 条 `observations` 均属于流水。它还没有完整覆盖订单、仓位快照和历史行情。

建议让已有的结构化事实表继续承担各自的权威数据存储。`observations` 为已结构化的记录保存来源引用与采集元数据，为尚未结构化的来源保留必要原始输入，避免每一种事实再维护一套平行完整副本。

### 3.2.3 事实标识与更正语义

```python
@dataclass(frozen=True, slots=True)
class FactIdentity:
    trader_id: str
    stream: str
    source_id: str
    revision: int = 1


@dataclass(frozen=True, slots=True)
class FactMetadata:
    source_at_ms: int
    collected_at_ms: int
    quality: Literal["confirmed", "estimated", "partial", "unknown"]
    payload_hash: str
    source_sequence: str | None = None
```

来源标识按以下优先级生成：

1. 交易所原生不可变记录 ID。
2. 来源提供的订单 ID、成交序号、仓位索引等组合标识。
3. 缺少可靠来源 ID 时，使用规范化业务字段构造指纹，并处理同一指纹的实际出现次数。

当前订单与划转采用 `hash(signature + occurrence)`。该策略能够区分完全相同的重复成交，但跨页续传后，出现次数可能因分页边界和本轮起点变化而改变。

实测存量订单中存在一组业务字段相同的记录，多条订单共享更新时间。

因此：

- 保留现有 `source_id`，迁移时不统一重算。
- 规范化 Decimal 的字符串表达，避免 `1` 与 `1.0000` 产生不同指纹。
- 对缺少原生 ID 的记录，在重叠时间区间内按指纹进行多重集合对账。
- 同毫秒排序优先使用交易所提供的序号，缺失时记录排序可信度。
- 后续来源修订通过新增版本和 `supersedes_id` 表达。
- 无法唯一判定的记录进入待对账状态，并保留原始证据。

### 3.2.4 持久化同步水位

建议新增以下表。

```sql
CREATE TABLE sync_state (
    trader_id TEXT NOT NULL REFERENCES traders(id),
    stream TEXT NOT NULL,
    lane TEXT NOT NULL
        CHECK (lane IN ('live', 'backfill')),

    cursor_json TEXT,
    covered_from_ms INTEGER,
    covered_to_ms INTEGER,

    coverage TEXT NOT NULL DEFAULT 'unknown'
        CHECK (coverage IN (
            'unknown', 'partial', 'complete', 'capped'
        )),

    last_attempt_ms INTEGER,
    last_success_ms INTEGER,
    next_due_ms INTEGER NOT NULL DEFAULT 0,

    failure_count INTEGER NOT NULL DEFAULT 0,
    empty_streak INTEGER NOT NULL DEFAULT 0,
    last_error_code TEXT,

    revision INTEGER NOT NULL DEFAULT 0,

    PRIMARY KEY (trader_id, stream, lane)
);

CREATE INDEX ix_sync_state_due
ON sync_state(lane, next_due_ms);
```

`live` 与 `backfill` 独立管理，解决实时刷新从最新页开始、历史回补从上次断点继续的冲突。

| 当前状态 | 新定义 |
|---|---|
| `_orders_complete` | `orders/backfill.coverage` 与连续覆盖区间 |
| `_empty_pos_streak` | `positions/live.empty_streak`，用于诊断及对账调度 |
| `last_order_cursor` | `orders/backfill.cursor_json`，带边界与适配器格式版本 |
| `last_*_poll_ms` | 各数据流的尝试时间、成功时间与下次到期时间 |
| `_backfilled_active` | 极值投影的生命周期、估值基准、算法版本和覆盖时间 |
| `_rebuilt_equity` | 权益投影输入修订与已发布版本 |

当前 `_sync_orders()` 每次从 `cursor=None` 开始，写入 `last_order_cursor` 后没有读取它。隔离回放模拟重启，两次请求的游标均为 `None`。

旧游标只能作为迁移提示。首次启用新水位后应采用重叠区间重新确认覆盖范围。

每页处理使用一个短写事务：

```python
def commit_page(
    session: Session,
    job: CollectionJob,
    page: FactPage,
) -> CommitResult:
    progress = progress_store.require_revision(
        session, job.key, job.expected_revision
    )

    accepted = fact_store.append_unique(session, page.records)

    progress.advance(
        cursor=page.next_cursor,
        coverage=page.coverage,
        collected_at_ms=page.collected_at_ms,
    )

    projections.invalidate_for(session, accepted)
    return CommitResult(inserted=len(accepted))
```

事实、游标推进及必要的投影失效标记在同一个事务完成。分页异常、限频、响应结构异常分别处理。

**完整度必须有来源证明。** 单页为空、某页插入数为零、达到请求页数上限或本地累计超过 200 条，都不足以单独证明历史完整。对于可能出现中间缺口的来源，增加 `sync_gaps` 区间记录，防止最早和最晚时间掩盖中间缺失。

### 3.2.5 投影版本化与原子发布

建议采用每个组合、每类投影独立的构建记录。初期只覆盖三类高价值结果：

- `daily_equity`
- `transfer_context`
- `excursions`

随后按查询性能需求增加 `trader_summary` 和 `copier_cohorts`。

```sql
CREATE TABLE projection_runs (
    id TEXT PRIMARY KEY,
    trader_id TEXT NOT NULL REFERENCES traders(id),
    name TEXT NOT NULL,
    algorithm_version INTEGER NOT NULL,
    input_revision INTEGER NOT NULL,
    parameters_hash TEXT NOT NULL,

    status TEXT NOT NULL
        CHECK (status IN (
            'building', 'ready', 'failed', 'superseded'
        )),

    covered_from_ms INTEGER,
    covered_to_ms INTEGER,
    started_at_ms INTEGER NOT NULL,
    finished_at_ms INTEGER,
    result_count INTEGER,
    quality_json TEXT,
    error_code TEXT
);

CREATE TABLE projection_heads (
    trader_id TEXT NOT NULL REFERENCES traders(id),
    name TEXT NOT NULL,
    input_revision INTEGER NOT NULL DEFAULT 0,
    dirty_from_ms INTEGER,
    active_run_id TEXT REFERENCES projection_runs(id),

    PRIMARY KEY (trader_id, name)
);

CREATE TABLE transfer_context (
    run_id TEXT NOT NULL REFERENCES projection_runs(id),
    transfer_id INTEGER NOT NULL REFERENCES transfer_records(id),

    equity_before TEXT,
    equity_ratio_pct TEXT,
    floating_pnl_at_time TEXT,
    in_position_flag INTEGER,
    context_tags_json TEXT NOT NULL,
    quality TEXT NOT NULL,
    evidence_json TEXT NOT NULL,

    PRIMARY KEY (run_id, transfer_id)
);
```

每个投影运行记录必须关联正确的组合与投影类型，发布入口验证关联关系。`daily_equity` 和 `excursions` 同样使用 `run_id` 隔离不同计算版本。

#### 构建流程

```mermaid
flowchart LR
    Change["新事实或算法变化"] --> Dirty["增加输入修订<br/>标记影响起点"]
    Dirty --> Snapshot["冻结输入范围"]
    Snapshot --> Compute["事务外计算"]
    Compute --> Write["分批写入新 run"]
    Write --> Verify["校验完整性与质量"]
    Verify --> CAS{"输入修订仍一致？"}
    CAS -->|是| Publish["一个短事务切换 active_run_id"]
    CAS -->|否| Retry["保留当前发布版本<br/>重新安排计算"]
    Publish --> Read["API 读取新版本"]
```

发布时执行条件更新。

```sql
UPDATE projection_heads
SET active_run_id = :new_run_id,
    dirty_from_ms = NULL
WHERE trader_id = :trader_id
  AND name = :name
  AND input_revision = :expected_input_revision
  AND active_run_id IS :previous_run_id;
```

若影响行数为零，表示构建期间输入或当前发布版本发生变化，应保留当前线上结果并重新安排计算。

投影计算复用以下最小接口。

```python
class Projector(Protocol):
    name: str
    algorithm_version: int

    def build(
        self,
        inputs: ProjectionInputs,
        *,
        as_of_ms: int,
    ) -> ProjectionResult: ...
```

维护命令设计：

```bash
python -m app.cli rebuild --projection transfer_context --all --dry-run
python -m app.cli rebuild --projection daily_equity --all
python -m app.cli verify --projection excursions --all
python -m app.cli rollback-projection --run-id RUN_ID
```

以上是拟新增的命令契约。

同样的事实输入、参数版本、算法版本和 `as_of_ms` 必须产生相同结果。构建过程不调用交易所网络接口，缺少 K 线等必要输入时，由采集任务负责补齐。

#### 重算与实时通知的隔离

| 操作 | 更新投影 | 更新实时风险状态 | 创建动态或通知 |
|---|:---:|:---:|:---:|
| 历史事实回补 | ✓ |  |  |
| 算法版本升级 | ✓ |  |  |
| 管理员手动分析重算 | ✓ |  |  |
| 实时可信持仓变化 | ✓ | ✓ | ✓ |
| 实时确认资金划转 | ✓ | ✓ | ✓ |
| 已发布分析结果的实时越线判断 | ✓ | ✓ | 按规则 |
| 迟到的实时事件风险确认 | ✓ | 按需 | 只补发未接收目标 |

当前 `_rebuild_daily_equity()` 会直接在计算完成后调用 `evaluate_risk_metric()`，所以普通历史重算可能改变风险状态甚至生成推送。这个调用关系必须拆开。

### 3.2.6 历史数据的可重算边界

目前数据库没有保存完整的历史标记价、全部原始仓位快照和全部订单前的完整交易链。已有仓位与流水历史能够支撑部分重算，但无法恢复从未采集过的逐秒价格。

迁移时应为旧数据建立 `legacy_v1` 基线，保存原极值、原标签、原推算结果及原始质量说明。

建议增加统一质量字段：

```python
class DataQuality(StrEnum):
    CONFIRMED = "confirmed"
    SAMPLED = "sampled"
    RECONSTRUCTED = "reconstructed"
    ESTIMATED = "estimated"
    INCOMPLETE = "incomplete"
    UNKNOWN = "unknown"
```

每项分析结果同时返回：

- 算法版本。
- 输入覆盖起止时间。
- 估算方法。
- 缺失交易区间。
- 行情类型与采样粒度。
- 是否使用历史基线。

后续重算缺少足够输入时，保留已有可信结果并标记覆盖不足。

---

## 3.3 统一领域算法与取证口径

### 3.3.1 仓位模型

统一使用以下仓位标识：

```text
PortfolioKey + InstrumentKey + PositionSide + LifecycleId
```

仓位状态机维护两种不同的来源可信度。

| 来源 | 可展示 | 推进确认仓位 | 触发确认风险 |
|---|:---:|:---:|:---:|
| 完整可信公开持仓 | ✓ | ✓ | ✓ |
| 已验证完整成交链 | ✓ | ✓ | 按能力 |
| 缺少部分成交的隐藏仓位回放 | ✓ |  |  |
| 根据历史最大持仓量推算 | ✓ |  |  |
| 空响应、缺字段或限频 | 显示上次可信状态及年龄 |  |  |

当来源从公开持仓切换至隐藏回放，或者从估算恢复为公开持仓时，必须重新对齐基线，避免把来源切换产生的数量差异识别为真实交易动作。

对于平仓，接受以下证据：

- 明确的已平仓来源记录。
- 交易所明确返回该持仓数量为零。
- 完整、顺序可靠的成交链还原至零仓。
- 适配器明确声明具备完整快照语义，且本次快照通过完整性校验。

当前 `get_positions()` 会提前过滤零数量记录，建议保留明确零仓证据，区分零仓、空列表和异常响应。

### 3.3.2 统一回放算法

将 `replay_position_at_time()` 和 `reconstruct_hidden_positions()` 内的重复移动均价、跨零和双向仓逻辑收敛至同一个仓位累积器。

```python
@dataclass(frozen=True)
class ReplayResult:
    quantity: Decimal
    average_entry: Decimal | None
    opened_at_ms: int | None
    quality: DataQuality
    missing_from_ms: int | None


def replay_position(
    fills: Sequence[Fill],
    *,
    anchor: PositionAnchor,
    mode: PositionMode,
    until_ms: int,
) -> ReplayResult:
    ...
```

交易所特有的 `Partially Closed`、`All Closed`、`maxOpenInterest`、`closedVolume` 语义，由来源映射层转换为标准化 `PositionAnchor` 及证据。

同一领域回放内核同时服务：

- 隐藏持仓重建。
- 划转时刻仓位数量与均价。
- 历史持仓过程分析。
- 后续离线事件回放。

对于当前已覆盖的 KORUUSDT、SOXLUSDT 跨时间反手样本，直接迁移原有测试，作为领域兼容性基准。

### 3.3.3 MFE/MAE

统一定义估值输入：

```python
@dataclass(frozen=True)
class Valuation:
    mark_price: Decimal
    unrealized_pnl: Decimal
    roe_pct: Decimal
    observed_at_ms: int
    quality: DataQuality


def value_position(
    position: PositionBasis,
    quote: MarketQuote,
) -> Valuation:
    ...
```

建议明确区分四个极值：

- 最大浮盈金额与发生时间。
- 最大浮亏金额与发生时间。
- 最大有利 ROE 与发生时间。
- 最大不利 ROE 与发生时间。

金额与百分比分开单调推进。

平仓兑现率采用：

\[
\mathrm{CaptureRatio}
=
\frac{\mathrm{RealizedPnL}}{\mathrm{MaximumUnrealizedPnL}}
\]

最大浮盈金额小于或等于零时返回 `null`。

历史 K 线回补应优先依据持仓数量、均价和杠杆变化分段计算，使用统一估值函数。无法获得分段成交时，保留基于最终均价与最大持仓量的近似计算，并明确标记质量。

还需要区分：

- 实时标记价采样极值。
- 标记价 K 线估算极值。
- 普通成交价 K 线估算极值。
- 亚分钟仓位的已实现盈亏下界。

当前代码使用 `/fapi/v1/klines` 进行回补，实时阶段使用标记价。两者价格来源存在差异，直接并入同一可信度会误导取证结论。

### 3.3.4 划转上下文

统一使用事件时间模型：

```python
def evaluate_transfer(
    transfer: TransferFact,
    holdings: PortfolioAtTime,
    equity: EquityAtTime,
    policy: TransferPolicy,
) -> TransferAnalysis:
    ...
```

处理约束：

- 时间区间统一为 `[opened_at, closed_at)`。
- 同毫秒内优先使用来源序列，无法确定先后时标注不确定性。
- 保存实际用于计算的行情时间、持仓依据和权益依据。
- 当前余额可能已经包含本次入金，需明确推导划转前余额。
- 当分钟收盘价可能晚于划转时刻，应标注分钟级估算，离线回测必须遵守信息可得时间。
- 估算仓位可以参与取证展示，确认风险默认要求充分的权益与仓位证据。

同时保留两个独立指标：

```text
持仓中入金占比 = 持仓期间入金 / 总入金
浮亏中入金占比 = 已确认浮亏期间入金 / 总入金
```

`averaging_rounds` 应返回计算依据与已解析比例，区别按持仓推断的补金轮次和已确认浮亏补仓轮次。

### 3.3.5 日线与 TWR 回撤

当前 Worker 已经通过 `build_daily_equity_series()` 调用了 Modified Dietz 计算，API 查询时又从经过金额舍入的数据库记录重新执行一次。

建议把日线生成与回撤计算统一交给 `domain/equity.py`，投影一次生成完整结果。

\[
r_t =
\frac{\Delta PnL_t}
{E_{t-1}+\sum_i w_i CF_i}
\]

\[
NAV_t = NAV_{t-1}(1+r_t)
\]

\[
DD_t =
\frac{\max_{s\leq t}NAV_s-NAV_t}
{\max_{s\leq t}NAV_s}
\]

使用现有日内现金流时间权重，产品名称明确为 **Modified Dietz 日收益链式回撤估算**。

- 持久化计算所需的高精度数据，展示时再舍入。
- 使用完整可用历史计算净值和峰值，再按可见时间范围裁剪。
- 在持久化结果中保存 `daily_pnl_change`，消除 API 二次推导。
- 当来源 PnL 图表覆盖不足时，保留旧日线并记录缺失范围。
- 当前日末余额由当前余额反向推导，应返回 `balance_method`，让用户了解推算方法。
- 交易所直接返回的 30D MDD 与系统计算的现金流调整回撤分别保留。

### 3.3.6 跟单者快照

当前 `_sync_copiers()` 限制最多 1,000 人，并把达到上限作为完整快照条件。`ingest_copyist_snapshot()` 随后会把本次缺失的人全部标记为离场。

同时，来源缺失 `total` 时会被适配器转换为零。额外回放中，上一次有两人，本次只返回一人且缺失总数，另一人被判定为离场。

建议引入批次头：

```text
copier_snapshot_batches
  id
  trader_id
  captured_at_ms
  reported_total
  collected_count
  coverage_type
  pagination_complete
  population_complete
```

`pagination_complete` 表示已完整抓取交易所允许返回的分页。

`population_complete` 表示该批次确实覆盖整个现存跟单者群体。

只有两者均满足时，缺失记录才能成为确认离场依据。Top N 快照中消失的跟单者进入 `unobserved`，再次出现时继续原生命周期。

当前跟单者明细快照保留 14 天，建议增加生命周期检查点与历史汇总投影。按 100 个组合、每组合 1,000 人、20 分钟一次采集估算，每日最多产生 720 万条快照明细，因此应在规模扩大前引入变化记录或紧凑检查点，避免无界增长。

---

## 3.4 多交易所抽象

### 3.4.1 最小来源契约

现有交易所适配器层应承担来源解析、分页、单位、能力和错误语义。

```python
@dataclass(frozen=True, slots=True)
class PortfolioKey:
    exchange: str
    portfolio_id: str

    @property
    def value(self) -> str:
        return f"{self.exchange}:{self.portfolio_id}"


@dataclass(frozen=True, slots=True)
class ExchangeCapabilities:
    streams: frozenset[str]
    position_visibility: Literal[
        "public", "conditional", "hidden"
    ]
    position_modes: frozenset[str]
    pagination: Mapping[str, str]
    history_limits: Mapping[str, int | None]
    supports_source_ids: bool
    supports_mark_price_ws: bool
    supports_mark_price_klines: bool
```

运行时每个组合的持仓可见性通过组合详情提供。能力描述声明来源支持的能力范围。

```python
@dataclass(frozen=True, slots=True)
class Page[T]:
    records: tuple[T, ...]
    next_cursor: str | None
    reported_total: int | None
    exhausted: bool
    coverage: Coverage
    received_at_ms: int


@dataclass(frozen=True, slots=True)
class RateLimit:
    scope: Literal[
        "portfolio", "endpoint", "route", "exchange"
    ]
    retry_after_ms: int | None
    code: str
```

来源接口保留业务语义。

```python
class ExchangeAdapter(Protocol):
    name: str
    capabilities: ExchangeCapabilities

    def parse_portfolio(self, raw: str) -> PortfolioKey | None: ...

    async def search(
        self, request: SearchRequest
    ) -> Page[PortfolioSummary]: ...

    async def describe(
        self, key: PortfolioKey
    ) -> PortfolioDetails: ...

    async def positions(
        self, key: PortfolioKey
    ) -> PositionSnapshot: ...

    async def orders(
        self, request: HistoryRequest
    ) -> Page[Fill]: ...

    async def transfers(
        self, request: HistoryRequest
    ) -> Page[TransferFact]: ...

    async def position_history(
        self, request: HistoryRequest
    ) -> Page[PositionHistory]: ...

    async def copiers(
        self, request: HistoryRequest
    ) -> Page[Copier]: ...

    async def performance(
        self, request: PerformanceRequest
    ) -> PerformanceSnapshot: ...

    async def aclose(self) -> None: ...
```

行情单独提供一个可独立测试的接口。

```python
class MarketDataAdapter(Protocol):
    async def quotes(
        self, instruments: Sequence[InstrumentKey]
    ) -> Sequence[MarketQuote]: ...

    async def candles(
        self, request: CandleRequest
    ) -> Page[Candle]: ...

    def stream_quotes(
        self,
    ) -> AsyncIterator[MarketQuote]: ...
```

未支持的能力明确返回 `UnsupportedCapability`，调用方根据能力声明隐藏或降级功能。

错误分类建议统一：

```text
RateLimited
SourceUnavailable
AccessRestricted
InvalidPayload
UnsupportedCapability
IncompleteHistory
```

来源返回未知结构时，适配器应直接产生 `InvalidPayload`。当前部分订单、流水和跟单者接口把异常结构转换为空列表，容易误推进覆盖状态。

### 3.4.2 注册表与依赖注入

```python
@dataclass(frozen=True)
class Exchange:
    portfolio: ExchangeAdapter
    market: MarketDataAdapter


class ExchangeRegistry:
    def __init__(self, exchanges: Mapping[str, Exchange]):
        self._exchanges = dict(exchanges)

    def require(self, exchange: str) -> Exchange:
        try:
            return self._exchanges[exchange]
        except KeyError as exc:
            raise UnsupportedExchange(exchange) from exc
```

注册逻辑集中于 `wiring.py`。

```python
registry = ExchangeRegistry({
    "binance": build_binance_exchange(settings),
})
```

后续增加第二家交易所时，增加具体适配器、映射逻辑、注册项与契约测试即可。

### 3.4.3 标识规范

现有 `traders.id` 保留，例如：

```text
binance:5335182010065727745
```

统一规则：

- `exchange` 使用稳定的小写注册名。
- `portfolio_id` 是来源提供的不透明字符串。
- 来源 ID 允许的格式由对应适配器验证。
- 新增交易所前校验主键及外键字段长度。
- 对包含分隔符的来源 ID 使用规范化转义。
- 数据库继续保留 `(exchange, portfolio_id)` 唯一约束。
- 前端使用后端返回的 `trader_id`、`external_url` 和 `capabilities`。
- 演示数据增加明确的 `is_demo` 标识，删除多处 `startswith("binance:demo-")`。

合约标识至少包括交易所、市场类型、来源合约 ID 与结算资产。

```python
@dataclass(frozen=True)
class InstrumentKey:
    exchange: str
    market: str
    symbol: str
    settlement_asset: str
```

当前大部分盈亏公式假设线性 USDT 合约。第二家交易所接入时，应明确合约乘数、数量单位、计价资产、结算资产和线性或反向合约估值规则。

### 3.4.4 事件 ID

当前部分事件采用 `portfolio_id` 拼接，缺少交易所维度，部分仓位事件还包含随机 UUID。

改为根据稳定业务身份生成 `event_key`：

```text
资金事件
(trader_id, transfer_source_id)

仓位事件
(trader_id, lifecycle_id, action, source_boundary)

合并事件
(trader_id, instrument, side, action, first_fact_id)

风险事件
(trader_id, rule_id, scope_key, breach_cycle)
```

新事件使用确定性编码或哈希生成公共 ID。原有 `feed_events.id` 和历史深链完整保留。

迟到风险附加到已存在的资金或仓位事件时，新增关联证据，通过 `(event_id, target_id)` 唯一约束只补发尚未收到该动态的订阅目标。

---

## 3.5 Worker 并发调度

### 3.5.1 从组合级串行改为数据流级到期调度

```python
@dataclass(frozen=True, slots=True)
class CollectionJob:
    trader_id: str
    stream: str
    lane: Literal["live", "backfill"]
    due_at_ms: int
    priority: Literal["S", "A"]
    expected_revision: int
    config_version: int
```

建议使用进程内最小堆、`asyncio.TaskGroup`、信号量及数据库水位组合实现。

```text
持久化 sync_state
        ↓
到期任务最小堆
        ↓
优先级、公平性、来源限频预算
        ↓
有界并发执行
        ↓
获取一页数据
        ↓
单次短写事务
        ↓
安排下一次到期时间
```

每次历史任务只完成一页或一个明确的计算分片。分页冷却通过重新安排 `next_due_ms` 实现。

建议初始配置：

| 项目 | 初始值 |
|---|---:|
| 实时网络请求并发 | 4 |
| 后台回补并发 | 1 |
| 投递并发 | 2，按目标和数据流保序 |
| Worker 数据库写入并发 | 1 |
| 同组合实时采集任务 | 最多 1 个 |
| 同组合历史采集任务 | 最多 1 个 |
| 回补分片 | 1 页订单或 1 批 K 线 |
| 调度检查间隔 | 250–500ms |
| 合并窗口检查 | 500ms |
| 心跳 | 10 秒 |

同一组合的实时请求与历史请求允许在网络阶段交错运行，提交时检查水位修订、暂停状态与配置版本。后到的旧响应必须经过条件校验。

### 3.5.2 生效的优先级

保留现有 `poll_interval_seconds` 作为用户明确设置的轮询目标。

`priority` 决定资源竞争时的处理顺序：

- 同时到期时优先调度 S。
- 持续竞争时采用 S:A 约 3:1 的加权轮转。
- A 类任务等待超过一个轮询周期时提高优先级。
- 手动刷新可提前安排实时任务。
- 刷新请求通过请求版本号或时间戳条件更新确认，避免旧任务清除更新的刷新请求。

每个数据流独立记录健康状态。订单限频时，仓位和流水继续按各自能力推进。

### 3.5.3 首次关注与历史回补

```mermaid
sequenceDiagram
    participant U as 用户
    participant A as API
    participant W as Worker
    participant E as 交易所
    participant D as SQLite

    U->>A: 关注组合
    A->>D: 保存 sync_started_at 与初始任务
    A-->>U: 返回同步中

    W->>E: 读取详情与最新可信状态
    W->>D: 建立当前基线

    par 实时采集
        W->>E: 最新订单、仓位、资金
        W->>D: 逐条判断发生时间并发布实时事件
    and 分片回补
        W->>E: 读取历史记录单页
        W->>D: 保存事实与回补游标
    end

    W->>D: 对账重叠范围
    W->>D: 更新历史覆盖与分析投影
```

将当前单个 `initial_sync_done` 拆分为两种含义：

- `baseline_ready` 表示可以开始可信实时监控。
- `history_coverage` 表示各项历史数据已回补到什么程度。

对于资金事实，实时资格主要依据 `occurred_at_ms >= sync_started_at_ms` 和可信来源判断。普通历史回补、人工重算与实时补漏明确区分。

针对起点附近的重叠区间，建立稳定的业务事件去重记录。仅以 `Observation` 是否首次插入来决定是否通知，会延续当前首次同步漏报问题。

### 3.5.4 限频与代理策略

继续复用现有代理连接池和熔断逻辑，统一限频预算所有权。

| 情况 | 处理方式 |
|---|---|
| 组合级限频 | 延后该组合对应数据流 |
| 来源接口整体限频 | 延后对应来源接口的全部相关任务 |
| HTTP 429 | 优先遵守来源提供的重试时间和作用域 |
| 网络超时 | 记录线路健康，按已配置策略处理 |
| 来源业务数据异常 | 保留旧可信状态并记录错误 |
| 访问受限 | 按来源访问条件停止相关请求，健康页显示受限状态 |
| 全部可用代理处于熔断期 | 安排下一次受控探测 |

当前订单历史存在适配器内 2.2 秒冷却、采集器内 3.2 秒等待两套实现。将其收敛为来源适配器声明的限频规则与调度器执行的统一预算。

### 3.5.5 容量估算

按照当前默认公开持仓频率，仅估算每项轮询的首个请求：

\[
R \approx N
\left(
\frac{1}{15}
+\frac{1}{15}
+\frac{2}{60}
+\frac{4}{300}
+\frac{1}{1200}
\right)
\]

| 组合数量 | 基础请求速率估算 |
|---:|---:|
| 20 | 约 3.6 次/秒 |
| 50 | 约 9.0 次/秒 |
| 100 | 约 18.1 次/秒 |

这里尚未计入跟单者分页、历史补页、K 线、行情回退和重试。

假设平均请求耗时 300ms，希望网络执行资源使用率保持在 70% 以下，则 100 个组合约需 8 个有效并发槽位。

以上是容量规划假设。实际并发数应依据观测到的请求耗时、来源授权限制、限频比例与任务滞后逐步调整。

---

## 3.6 API 与 Worker 统一行情

### 3.6.1 推荐方案

**Worker 独占行情采集，SQLite 保存关注合约最新行情，API 负责读取与 SSE 分发。**

```mermaid
flowchart LR
    WS["标记价 WS"] --> Cache["Worker 行情缓存"]
    REST["受限频控制的 REST"] --> Cache
    Cache --> Fresh["逐合约新鲜度检查"]
    Fresh --> Peak["实时极值与估值"]
    Fresh --> Latest["最新行情批量写入"]
    Peak --> PDB[("极值与采样证据")]
    Latest --> QDB[("market_quotes")]
    QDB --> API["API 行情读取"]
    PDB --> API
    API --> SSE["SSE"]
    SSE --> UI["React"]
```

```sql
CREATE TABLE market_quotes (
    exchange TEXT NOT NULL,
    market TEXT NOT NULL,
    symbol TEXT NOT NULL,
    settlement_asset TEXT NOT NULL,

    mark_price TEXT NOT NULL,
    source TEXT NOT NULL,
    source_at_ms INTEGER NOT NULL,
    received_at_ms INTEGER NOT NULL,

    PRIMARY KEY (
        exchange, market, symbol, settlement_asset
    )
);
```

`market_quotes` 是最新状态缓存，可以覆盖更新。需要取证的行情采样与历史 K 线由独立事实记录保存。

### 3.6.2 新鲜度与 REST 回退

建议的初始参数：

| 状态 | 行为 |
|---|---|
| 单合约报价年龄 ≤ 2 秒 | 正常推进极值 |
| 报价年龄 > 2 秒 | 加入受控 REST 补价队列 |
| 报价年龄 > 5 秒 | API 标记该合约行情过期 |
| WS 持续 10 秒无有效帧 | 重建 WS 连接 |
| Worker 心跳过期 | 前端展示行情来源不可用 |
| 空价格、非有限数值、零价格 | 拒绝用于估值与极值推进 |

WS 连接状态与单合约报价新鲜度分开判断。每条报价保留来源和接收时间，迟到的 REST 响应通过时间条件更新防止覆盖更晚的 WS 行情。

当前 API 独立拉取 REST、Worker 未更新的情况已经通过两个 `MarkPriceCache` 实例回放确认。

**REST 补价必须由 Worker 主动执行，即使浏览器全部关闭也应持续运行。**

### 3.6.3 写入频率

- 只持久化当前被监控的合约。
- 所有关注合约共享同一份报价。
- 每秒批量 UPSERT 一次，控制在一个事务内。
- 已失去关注的合约按 TTL 清理最新缓存。
- 实时极值使用每个有效报价推进，保存发生过变化的极值证据。
- 历史分析使用分段行情记录与 K 线事实。

若一个组合平均持有多个相同合约，行情写入量由唯一合约数决定。

### 3.6.4 防止生命周期之间的极值串写

当前 `backfill_mfe_mae()` 在网络请求前读取持仓，网络返回后只通过 `ActivePosition.id` 查找记录。同方向平仓再重开有可能复用行 ID，旧计算结果可能写入新的生命周期。

建议所有延迟写入检查：

```sql
UPDATE active_positions
SET mfe_pct = :mfe_pct,
    mfe_pnl = :mfe_pnl,
    state_version = state_version + 1
WHERE id = :position_id
  AND lifecycle_id = :expected_lifecycle
  AND state_version = :expected_version;
```

数量、开仓均价或杠杆变化时，重新生成估值基准版本。冲突后重新读取状态并执行单调合并。

### 3.6.5 何时升级行情传输

以下阈值属于建议上线后的决策标准。

| 升级方向 | 建议触发条件 |
|---|---|
| 保持 SQLite 共享行情 | 单机、行情分发延迟 P95 ≤ 2 秒、行情事务占总写锁时间低于 25% |
| Worker 内部只读 RPC | 行情写锁占比持续超过 25%，或上游报价新鲜但 API 读取延迟 P95 持续超过 2 秒 |
| Redis | 已出现多主机部署，至少 3 个独立行情消费进程，且内部 RPC 扇出持续成为瓶颈 |
| 独立行情进程 | 多交易所持续行情处理占 Worker CPU 超过 50%，并影响实时采集 SLA |

本阶段采用 SQLite 共享行情即可。

---

## 3.7 数据库方言与事务边界

### 3.7.1 统一事务入口

当前 `immediate_transaction()` 会处理已经自动开始的事务、嵌套事务，并直接操作 DBAPI 连接的 `ROLLBACK` 和 `BEGIN IMMEDIATE`。

这使调用者需要理解 SQLAlchemy Session 与 SQLite 原生事务的内部状态。

建议由统一 `Database` 模块管理全新 Session 与写事务。

```python
class Database:
    def read(self, operation: Callable[[Session], T]) -> T:
        with self._read_sessions() as session:
            return operation(session)

    def write(self, operation: Callable[[Session], T]) -> T:
        with self._write_sessions.begin() as session:
            return operation(session)
```

SQLite 的写会话使用专门的 execution option，在统一的 SQLAlchemy `begin` 事件中一次性选择事务模式。

```python
@event.listens_for(engine, "begin")
def begin_transaction(connection: Connection) -> None:
    mode = connection.get_execution_options().get(
        "sqlite_write", False
    )
    statement = "BEGIN IMMEDIATE" if mode else "BEGIN"
    connection.exec_driver_sql(statement)
```

写会话工厂绑定：

```python
write_engine = engine.execution_options(sqlite_write=True)
```

约束：

- 顶层业务操作拥有事务。
- 内部写入函数接收当前 Session。
- 内部函数只能执行必要的 `flush()`。
- 网络请求阶段释放数据库连接。
- 不跨并发任务共享 Session。
- 回滚和重试以完整业务事务为单位。

SQLAlchemy 官方建议每个并发线程或任务使用独立 Session，SQLite 的 `BEGIN IMMEDIATE` 会在事务开始时获取写入资格。([docs.sqlalchemy.org](https://docs.sqlalchemy.org/en/21/orm/session_basics.html))

### 3.7.2 同步 ORM 与 asyncio

当前 Worker 在事件循环中执行同步 SQLAlchemy 操作，锁等待可能阻塞心跳、WS、投递和采集。

建议保留同步 ORM，使用一个受限执行器处理 Worker 的数据库写事务。

```python
async def commit_batch(batch: FactBatch) -> CommitResult:
    async with write_gate:
        return await asyncio.to_thread(
            database.write,
            lambda session: ingest_batch(session, batch),
        )
```

Session 的创建、查询、提交和释放全部在线程内部完成。跨线程传递不可变 DTO。

API 普通同步路由继续使用 FastAPI 的同步执行机制。对于发现、关注、代理测试、推送测试等异步路由，应先读取所需配置并关闭 Session，再执行网络调用，最后使用新的短事务更新结果。

当前 `busy_timeout=15000` 配合最多 12 次显式重试，最坏等待可能达到数分钟。建议把单次锁等待调整到可控范围，例如 250–500ms，总重试预算初始设置为 2 秒，并记录实际等待时间。

### 3.7.3 最小方言抽象

集中三个实际存在的数据库差异：

```python
class DialectOperations(Protocol):
    def insert_ignore(
        self,
        table: Table,
        rows: Sequence[Mapping[str, object]],
        *,
        conflict_keys: Sequence[str],
    ) -> Executable: ...

    def upsert(
        self,
        table: Table,
        values: Mapping[str, object],
        *,
        conflict_keys: Sequence[str],
        update_values: Mapping[str, object],
    ) -> Executable: ...

    def claim_delivery(
        self,
        session: Session,
        now_ms: int,
    ) -> DeliveryLease | None: ...
```

普通 SQLAlchemy 查询直接使用 `select`、`update` 和 `delete`。整个项目无需为每张表建立一套通用 Repository 接口。

### 3.7.4 PostgreSQL 的预留细节

当前所有毫秒时间戳使用 SQLAlchemy `Integer`。迁移 PostgreSQL 时必须统一为 `BIGINT`，因为当代 Unix 毫秒时间戳已超出 32 位整数范围。

建议提前通过代码级类型声明集中处理。

```python
TimestampMs = BigInteger().with_variant(Integer(), "sqlite")
```

随后逐项校验：

- 自增主键与恢复后的 sequence。
- Decimal 存储精度。
- JSON 与 JSONB 的查询行为。
- 文本长度，尤其是合约 ID、组合 ID 和业务事件 ID。
- `NULL` 作用域唯一约束。
- 外键和级联规则。
- Outbox 并发领取。

`risk_rules` 现有 `(trader_id, metric)` 唯一约束允许多个 `trader_id=NULL` 的全局规则。建议增加全局规则的部分唯一索引，并在建索引前检查冲突数据。

```sql
CREATE UNIQUE INDEX uq_global_rule_metric
ON risk_rules(metric)
WHERE trader_id IS NULL;
```

---

## 3.8 Outbox、事件合并与可靠投递

### 3.8.1 优先修复已复现的窗口切换问题

现有 `_flush_merge_row()` 删除旧窗口，`_emit_or_merge_delta()` 随后添加同一业务键的新窗口。

隔离测试中的以下序列：

```text
初始数量 1
加仓至 2
窗口内减仓至 1
```

触发了 `pending_merge_windows` 的唯一键冲突，导致该次变化整体回滚。

建议将窗口切换实现为一个明确操作：

1. 根据旧窗口发布事件。
2. 复用同一窗口行初始化新的动作与计时。
3. 平仓或反手时删除已结算窗口。
4. 固定窗口时间以第一笔事实时间为准。

这样可以减少删除再插入导致的 ORM flush 顺序依赖。

依据见 [ingest.py:225](C:/Users/g/Desktop/Workspace/copytrade/backend/app/services/ingest.py:225)、[ingest.py:315](C:/Users/g/Desktop/Workspace/copytrade/backend/app/services/ingest.py:315)。

### 3.8.2 区分三种领取结果

```python
class ClaimStatus(StrEnum):
    CLAIMED = "claimed"
    CANCELLED = "cancelled"
    EMPTY = "empty"


@dataclass(frozen=True)
class ClaimResult:
    status: ClaimStatus
    task: ClaimedTask | None = None
```

调度循环只在 `EMPTY` 时结束本轮。`CANCELLED` 表示已处理一项任务，应继续寻找可发送任务。

为避免大量失效目标造成长事务，可限制单次最多清理 20 条。

### 3.8.3 租约与条件完成

增加字段：

```sql
ALTER TABLE outbox_tasks ADD COLUMN lease_token TEXT;
ALTER TABLE outbox_tasks ADD COLUMN stream_key TEXT;
ALTER TABLE outbox_tasks ADD COLUMN stream_seq INTEGER;
```

领取时生成随机租约令牌，回写时同时验证任务 ID、状态和令牌：

```sql
UPDATE outbox_tasks
SET status = 'sent',
    receipt = :receipt,
    sent_at_ms = :sent_at_ms,
    lease_token = NULL,
    lease_expires_at_ms = NULL
WHERE id = :task_id
  AND status = 'leased'
  AND lease_token = :lease_token;
```

过期租约的旧发送者返回时，无法覆盖新领取者的状态。

### 3.8.4 投递策略

- SQLite 在短 `BEGIN IMMEDIATE` 中领取任务。
- PostgreSQL 使用 `FOR UPDATE SKIP LOCKED` 领取符合条件的队列行。
- 同目标、同组合、同业务流按 `stream_seq` 处理，存在更早的非终态任务时阻止越序领取。
- 不同渠道、不同目标独立并发。
- 网络发送设置硬超时，超时短于租约有效期。
- 发送前重新检查目标启用状态、有效订阅、静音、免打扰及组合状态。
- 手动重试只允许符合条件的失败任务，保留原尝试与回执历史。
- 发送成功后的数据库回写异常应独立处理，避免将存储失败归类为渠道失败。

PostgreSQL 官方文档将 `SKIP LOCKED` 明确列为适合多消费者队列表的一种用途，业务顺序仍需通过任务选择条件保证。([postgresql.org](https://www.postgresql.org/docs/current/sql-select.html))

推送可靠性目标为：

> 数据库内同一事件对同一目标最多创建一个任务，外部投递采用至少一次语义，尽可能使用事件 ID 去重。

PWA 继续复用 `ct-{event_id}` 通知标签。Telegram 发送成功后、回执落库前发生进程崩溃，仍存在外部重复送达窗口，需要保留这项可见的运行语义。

---

## 3.9 OpenAPI 与前端契约

### 3.9.1 先完善后端类型

本次在隔离环境生成的 OpenAPI 3.1 契约包含 39 个路径。

检查发现：

- `AnalyticsOut.mfe_mae` 等主要分析字段仍然是 `additionalProperties: true`。
- `TraderSummaryOut.sync_status` 是普通字符串。
- 两个 SSE 路由的 OpenAPI 成功响应均被描述为空的 `application/json`。
- 当前认证依赖未形成完整的 OpenAPI 安全方案描述。
- 前端 `types.ts` 维护 516 行手写结构，`client.ts` 又重复声明部分请求参数。

直接运行生成器将保留这些类型缺口。

先将分析字典改成嵌套 Pydantic 模型：

```python
class ExcursionSummary(BaseModel):
    sample_count: int
    median_mfe_pct: str | None
    median_mae_pct: str | None
    extreme_mae_pct: str | None
    median_capture_ratio_pct: str | None
    sampling_note: str
    algorithm_version: int
    coverage: CoverageOut


class AnalyticsOut(BaseModel):
    trader_id: str
    kpis: ForensicKpis
    cashflow_stats: CashflowStats
    symbol_pnl: list[SymbolPnl]
    copyist_cohorts: CopierCohorts
    mfe_mae: ExcursionSummary
    entry_hours: EntryHours
```

同步建立：

- `Topic`、`SyncStatus`、`PositionSide`、`DeliveryStatus` 等枚举。
- 金额、比例和长 ID 的字符串契约。
- 可区分的资金、仓位、风险证据结构。
- 时间与数据质量说明。
- Cookie 与 Bearer 两种认证声明。

### 3.9.2 自动生成 TypeScript

建议使用 `openapi-typescript` 与 `openapi-fetch`。

```typescript
import createClient from 'openapi-fetch';
import type { components, paths } from './generated/schema';

export const client = createClient<paths>({
  credentials: 'include',
});

export type TraderSummary =
  components['schemas']['TraderSummaryOut'];

export type Analytics =
  components['schemas']['AnalyticsOut'];
```

```typescript
const { data, error } = await client.GET(
  '/api/traders/{trader_id}/analytics',
  {
    params: {
      path: { trader_id: traderId },
      query: { tz: systemTimezone },
    },
  },
);
```

这两项工具支持从 OpenAPI 3.1 生成 TypeScript 类型，并对路径、请求体和响应建立类型约束。([openapi-ts.dev](https://openapi-ts.dev/openapi-fetch/))

生成流程：

```text
Pydantic schemas
      ↓
无启动副作用的 create_app().openapi()
      ↓
规范化 openapi.json
      ↓
openapi-typescript
      ↓
generated/schema.d.ts
      ↓
tsc --noEmit + 契约差异检查
```

`types.ts` 在迁移期间只保留必要的类型别名。全部调用方迁移后删除手写传输结构。

### 3.9.3 SSE 契约与查询失效

保留现有两个 SSE 路由，并显式描述 `text/event-stream`。

事件类型应当至少包括：

```text
ready
feed
projection_updated
prices
heartbeat
session_expired
```

SSE `data` 的 JSON 结构使用同一组后端 Pydantic 模型注册到 OpenAPI 组件，前端引用生成类型并对外部输入做运行时验证。

现有 `useSSE.ts` 每次收到一条事件会立即触发多组查询失效。建议：

- 按组合 ID 及变化类型收集失效项。
- 在 300–500ms 的短窗口内合并。
- `projection_updated` 只刷新相关分析查询。
- 实时行情只更新对应持仓显示。
- 失联后恢复当前查询，并按事件游标补齐缺失动态。

对 `Last-Event-ID` 与 `since_seq` 采用明确的游标优先级。连接重建时使用最新确认游标，防止固定的初始查询参数导致重复回放。

---

## 3.10 构建、部署与公网安全

### 3.10.1 后端构建

当前 Dockerfile 在安装依赖前复制全部应用代码，每次业务源码变化都会使依赖安装层失效。

建议把 `pyproject.toml` 作为依赖声明来源，生成固定版本及哈希的锁文件，生产构建使用已锁定的依赖集合。

示意：

```dockerfile
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.lock ./

RUN pip install --require-hashes -r requirements.lock

COPY pyproject.toml alembic.ini ./
COPY app ./app
COPY alembic ./alembic

RUN pip install --no-deps --no-build-isolation .
```

完整实现还需在构建层锁定 setuptools 等构建工具，保留健康检查依赖，并设置具有数据目录读写权限的非 root 用户。

考虑到当前两个容器实际使用 SQLite 3.46.1，建议把 SQLite WAL 运行库版本检查列入 Phase 0。SQLite 官方在 2026 年披露并修复了多连接 WAL reset 竞争问题，上游修复版本包括 3.51.3、3.50.7 和 3.44.6。当前 Debian 软件包版本应检查发行版回补情况，优先采用已确认包含修复的运行库镜像。([sqlite.org](https://sqlite.org/wal.html))

### 3.10.2 前端构建

工作区已有 `package-lock.json`，当前前端 Dockerfile 只复制 `package.json` 并执行 `npm install`。

建议调整为：

```dockerfile
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY tsconfig.json vite.config.ts index.html ./
COPY public ./public
COPY src ./src

RUN npm run build
```

后端、Worker 和迁移执行器使用相同不可变镜像版本。通过构建版本号或镜像摘要完成发布与回退。

### 3.10.3 公网认证与密钥保护

| 优先级 | 现状 | 目标 |
|---|---|---|
| P0 | 默认管理员口令只有日志警告 | 公网部署发现有效管理员口令仍为默认值时拒绝启动 |
| P0 | 登录缺少限流 | 按可信客户端地址与账号组合限制失败尝试 |
| P0 | `--forwarded-allow-ips=*` | 仅信任专用 Caddy 网络或明确的可信代理地址 |
| P0 | 手工读取原始 `X-Forwarded-Proto` | 使用经过可信代理处理的请求 scheme |
| P0 | 密钥解密失败返回空字符串 | 明确区分缺失密钥、无效密钥和合法空值 |
| P0 | HTTPX INFO 日志可能包含 Telegram 请求 URL | 引入统一日志脱敏与第三方库日志级别配置 |
| P1 | Cookie 认证依赖 SameSite | 对写请求增加同源校验和 CSRF 令牌 |
| P1 | Telegram 仅排除负数 chat ID | 正整数格式校验，首次绑定验证目标类型为私聊 |
| P1 | 推送、代理测试接口可直接发起外部请求 | 严格校验目标、协议、连接超时及操作频率 |
| P1 | 登录和推送配置通过整份环境文件注入 | 按运行角色最小化提供实际需要的凭据 |

#### 登录与会话

建议初始限制为同一来源每分钟 5 次失败尝试，并结合账号级渐进退避。单 API 进程可以使用带 TTL 上限的内存计数器。

保留：

- 现有 30 天会话寿命。
- `ct_session` Cookie 名称。
- 现有会话 Token 哈希格式。
- HttpOnly、SameSite=Lax。
- 已存在测试和调用方依赖的 Bearer 认证能力。

生产 HTTPS 环境固定使用 Secure Cookie。修改密码时提供明确的其他会话撤销策略，数据库结构迁移期间保留原有有效会话。

Uvicorn 的 `*` 表示信任全部代理来源。OWASP 推荐对登录实施限频，并对 Cookie 驱动的写请求进行来源或令牌校验。([uvicorn.dev](https://uvicorn.dev/settings/))

#### 凭据生命周期

```python
class CredentialError(Exception):
    pass


class InvalidEncryptionKey(CredentialError):
    pass


class MissingCredential(CredentialError):
    pass
```

首次初始化仅在确认相应凭据记录整体缺失、且数据库没有依赖旧密钥的既有数据时生成密钥。

存在密文但解密失败时，启动流程必须进入明确错误状态，并保留原密文。

现有 `resolved_secret_key()` 中先判断文件存在再执行替换，仍存在并发初始化时的竞争窗口。应将初始化统一交给一次性维护入口，使用独占创建与严格文件权限，API、Worker 只加载既有密钥。

Telegram Bot Token 位于请求 URL 中，而 HTTPX 默认 INFO 请求日志包含完整 URL。应将 `httpx`、`httpcore` 生产日志级别调整到 WARNING，并在日志和持久化错误信息入口统一清洗 URL、Cookie、Authorization、代理凭据与 Web Push endpoint。([python-httpx.org](https://www.python-httpx.org/logging/))

#### SSE 生命周期

现有 `require_admin_short()` 避免长期持有请求 Session，方向正确。后续增加：

- 每 30 秒重新检查会话撤销或过期状态。
- 每个会话设置合理的并发 SSE 连接上限。
- 行情订阅限制合约数量及允许的范围。
- 查询完成后释放 Session，再向客户端逐条发送。
- 使用 `finally` 回收订阅状态与任务。
- 前端注销时关闭 EventSource 并清理认证相关查询缓存。

当前 Caddy 的 `flush_interval -1` 需要重新评估。官方文档指出负值模式会影响客户端提前断开后的上游取消行为，且 `text/event-stream` 本身已有即时刷新处理。建议移除冗余强制配置，在真实反向代理环境验证断连清理和首帧延迟。([caddyserver.com](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy))

---

## 3.11 测试金字塔与可观测性

### 3.11.1 当前测试基线

| 测试文件 | 测试函数 |
|---|---:|
| `test_domain.py` | 6 |
| `test_analytics.py` | 10 |
| `test_ingest_outbox.py` | 6 |
| `test_auth.py` | 2 |
| `test_api.py` | 3 |
| 合计 | 27 |

上述测试函数在隔离内存数据库中执行通过。测试环境使用显式的合成配置和内存 Session，未运行会写入磁盘的完整 pytest 工作流。

建议首先将本次额外验证的实际故障固化为回归测试。

| 场景 | 当前回放结果 | 目标结果 |
|---|---|---|
| 加仓后窗口内立即减仓 | 唯一键冲突 | 一条加仓事件，新建减仓窗口 |
| 已有持仓后连续两次空快照 | 产生 CLOSE | 缺少平仓证据时保留旧状态 |
| 估算持仓浮亏时确认转入 | 产生确认风险 | 资金事件保留，估算依据单独展示 |
| 首次同步期间发生新划转 | 重叠回放后仍为 0 条动态 | 恰好 1 条实时动态 |
| 首项任务目标失效 | 返回 None，后续任务仍待发 | 当前轮继续派发 |
| 缺少跟单者总数的分页 | 未出现的跟单者被标离场 | 生命周期保持待确认 |
| 订单采集重启 | 持久化游标未使用 | 回补从上次已提交进度恢复 |
| 错误主密钥重新初始化 | 替换已有 VAPID | 启动失败，密钥记录保持完整 |
| 仓位减量后 ROE 创新高 | 原最大浮盈金额下降 | 金额和百分比各自单调 |
| API 独立 REST 补价 | Worker 极值没有推进 | Worker 主动补价并统一分发 |

### 3.11.2 测试分层

**领域单元测试**

- 单向持仓反手与双向持仓。
- 同毫秒成交排序。
- 加仓、部分平仓、平仓再开。
- 账户归零、重新注资和出入金时点。
- 不同估值来源与采样精度。
- 风险滞回、规则覆盖、静音及三主题去重。

**适配器契约测试**

- 使用脱敏固定响应样本和 HTTP Mock。
- 验证来源业务码、响应缺失、未知字段和 Decimal 精度。
- 订单与流水跨页重复。
- 分页上限和游标重复。
- WS 首帧、静默、断线、恢复及迟到的 REST 响应。

**服务集成测试**

- 使用真实临时文件 SQLite WAL。
- 两个独立连接模拟 API 与 Worker。
- 事实保存成功但水位更新失败时整体回滚。
- 暂停后旧请求返回。
- 投影构建期间新事实到达。
- Outbox 租约过期与旧发送者回写。
- 旧配置任务在发送前重新匹配订阅。

**迁移测试**

至少维护以下测试库：

```text
empty
legacy_21_unversioned
legacy_22_unversioned
revision_0001_with_orders
revision_0001_without_orders
legacy_missing_column
legacy_wrong_index
legacy_encrypted_credentials
legacy_active_sessions_and_deliveries
```

使用合成数据建立包含管理员会话、VAPID、代理、推送目标、历史事件与各状态投递任务的结构化样本。

### 3.11.3 可执行架构约束

在 CI 加入以下门禁。

| 门禁 | 执行方式 |
|---|---|
| 领域纯度 | Python AST 检查领域模块的导入 |
| 模块依赖方向 | AST 导入图与强连通分量检测，包含函数内部导入 |
| 交易所隔离 | 仅适配器和组装入口允许引用具体交易所实现 |
| SQL 方言隔离 | 仅 `storage` 允许导入 SQLAlchemy 具体数据库方言 |
| 数据库迁移 | 空库升级、旧库升级、重复升级、单一 head、`alembic check` |
| 历史修订冻结 | 已发布迁移文件哈希检查 |
| OpenAPI 漂移 | 重新生成契约后执行差异检查 |
| Python 质量 | Ruff、mypy、pytest |
| TypeScript 质量 | `tsc --noEmit`、生产构建 |
| 核心用户流程 | Playwright 登录、关注、订阅、事件跳转 |
| 重算副作用 | 重算前后 Feed、风险状态和 Outbox 记录一致 |

长期约束针对职责和行为。文件超过一定行数可触发审查提醒，强制行数限制容易制造大量浅层拆分。

### 3.11.4 轻量可观测性

将现有 `WorkerHeartbeat.details_json` 和登录后 `/api/settings/health` 扩展为主要观测入口。

| 指标 | 定义 | 建议初始告警阈值 |
|---|---|---|
| Worker 心跳年龄 | 当前时间减最后心跳 | > 45 秒 |
| 采集调度滞后 | 实际开始时间减计划到期时间 | P95 > 3 秒，持续 10 分钟 |
| 持仓数据年龄 | 当前时间减最后可信持仓时间 | 超过 2 个轮询周期 |
| 分流失败率 | 各来源数据流失败请求 / 总请求 | > 10%，持续 10 分钟 |
| 数据库写锁等待 | 开始申请至取得写事务的耗时 | P95 > 100ms |
| 数据库写失败率 | 超出锁重试预算的事务比例 | > 0.1% |
| 行情新鲜覆盖率 | 5 秒内有有效报价的活跃合约占比 | < 99% |
| WS 有效帧年龄 | 最近有效报价帧时间差 | > 10 秒 |
| Outbox 最早到期积压 | 当前时间减最早可执行任务时间 | > 30 秒 |
| 投递最终失败率 | 最终失败任务 / 已完成任务 | > 2% |
| 代理熔断情况 | 可用数量、连续失败、恢复时间 | 单组合所有线路不可用 |
| 历史覆盖率 | 已确认连续覆盖范围 / 目标范围 | 长时间没有推进 |
| 估算比例 | 按指标分别统计估算与确认数量 | 展示真实比例及趋势 |
| 投影滞后 | 输入修订与已发布修订的差异 | 关键投影持续超过 5 分钟 |

初期使用进程内滚动计数、固定桶延迟统计和每 10 秒一次聚合落库。已有健康页面可以直接渲染这些指标。

公开 `/api/health` 负责基础存活和数据库访问检查。新增 `/api/ready` 检查数据库版本、凭据初始化和 API 必要依赖，失败时返回 HTTP 503。

Worker 独立提供健康检查，避免出现 API 健康、Worker 已停止但 Compose 仍持续显示可用的情况。

---

# 4. 分阶段落地路线图

## Phase 0（立刻可做、低风险高回报）

**目标：保护现有数据，修复已确认的错误，建立可重复部署基线。**

| 步骤 | 改动位置 | 前置条件 | 存量迁移与回滚 | 验收标准 |
|---|---|---|---|---|
| 0.1 凭据安全 | `security.py`、`config.py`、`bootstrap.py`、`auth.py` | 合成旧密钥与会话样本 | 零结构变更，回退应用镜像 | 错密钥初始化零覆盖，旧会话继续生效 |
| 0.2 行情恢复 | `market_ws.py`、`worker.py`、`collector.py` | WS 模拟帧与 REST Mock | 零结构变更 | 正确路由收到有效帧，关闭全部浏览器后 REST 补价仍生效 |
| 0.3 可信度与事件修复 | `collector.py`、`ingest.py`、`outbox.py` | 本次已复现场景 | 零结构变更 | 额外回归场景全部通过 |
| 0.4 构建可复现 | 两个 Dockerfile、依赖锁、Compose | 当前镜像版本清单 | 保存旧镜像版本 | 业务代码变化复用依赖层，生产依赖确定，SQLite 运行库修复状态可验证 |
| 0.5 Alembic 接管 | `db.py`、`alembic/env.py`、修订文件、`main.py`、`worker.py`、Compose | 完成一致性备份及副本演练 | 登记精确 B22 基线，开放写入前可恢复原副本 | 22 表受保护数据一致，升级两次结果一致，ORM 差异为零 |
| 0.6 公网加固 | `auth.py`、`deps.py`、`Caddyfile`、Compose、日志配置 | 明确信任代理范围 | 配置与镜像回退 | 默认口令拦截、登录限频、注销后 SSE 在 30 秒内断开、敏感信息脱敏测试通过 |

### Phase 0 发布闸门

- 旧会话有效期逐条一致。
- 已关注组合和所有订单、流水、历史仓位完整。
- 当前 VAPID 公钥指纹一致。
- 受保护业务记录数量及业务键差异为零。
- `integrity_check` 通过，`foreign_key_check` 返回零行。
- 不存在已知可复现的误平仓、首次同步漏报或窗口唯一键冲突。
- 发布失败时，可使用已演练的恢复步骤在建议的 10 分钟目标内恢复当前规模的数据。

---

## Phase 1（结构解耦与可重算）

**目标：让每一类事实、业务规则、同步进度和分析结果都有明确所有权。**

| 步骤 | 改动位置 | 前置条件 | 数据迁移与回滚 | 验收标准 |
|---|---|---|---|---|
| 1.1 提取纯领域算法 | `domain/positions.py`、`replay.py`、`valuation.py`、`equity.py` | 建立既有行为回放样本 | 零结构变更，保留旧镜像回退 | 回放、估值和历史样本通过，领域模块无 ORM 与 HTTP 依赖 |
| 1.2 拆分来源适配器 | `ports/exchange.py`、`adapters/exchanges/binance/`、`wiring.py` | 标准化来源契约 | 保留存量 ID | 具体交易所导入收敛至实现与组装入口 |
| 1.3 统一配置与业务入口 | `services/policies.py`、`bootstrap.py`、`demo.py`、`queries/` | 领域规则提取完成 | 零结构变更 | 生效风险规则、订阅与静音各有唯一解析实现 |
| 1.4 持久化同步状态 | `0003_sync_state`、`storage/progress.py`、采集模块 | Alembic 接管完成 | 从旧字段导入保守水位，旧列短期保留 | 任意分页中断后重启可续传，重复入库为零 |
| 1.5 分离事实与投影 | `0004_projection_runs`、`storage/facts.py`、`services/projections/` | 明确事实输入与质量 | 旧计算结果登记为 `legacy_v1`，新结果影子构建 | 同输入重复构建结果一致，重算产生 0 条通知 |
| 1.6 发布新分析结果 | `queries/analytics.py`、投影发布入口 | 新旧结果完成差异评审 | 原子切换 `active_run_id`，可回退上一轮 | 计算差异均有口径或输入解释，缺失结果有质量标记 |
| 1.7 关注列表批量化 | `queries/traders.py`、摘要投影 | 数据读取路径稳定 | 查询实现回退或投影指针回退 | 100 个合成组合列表查询 ≤ 8 次 SELECT |

### Phase 1 的删除清单

完成读写路径切换后删除：

- `_backfilled_active`
- `_rebuilt_equity`
- `_orders_complete`
- 内存 `_empty_pos_streak`
- 旧 `last_order_cursor` 的业务读写
- 根据中文标签判断回补状态的逻辑
- 通过 `closed_positions.source` 表达 K 线任务状态的逻辑
- API 查询阶段重复计算 TWR 的逻辑
- `presenter.py` 对 `ingest.py` 的延迟导入
- 适配器内重复的领域回放实现

旧数据库列的物理删除安排在兼容窗口结束后的独立修订，先完成逻辑所有权迁移，再实施换表。

---

## Phase 2（并发扩展与契约自动化）

**目标：确保历史回补对实时监控的影响可控，并让前后端契约及架构规范能够自动验证。**

| 步骤 | 改动位置 | 前置条件 | 数据迁移与回滚 | 验收标准 |
|---|---|---|---|---|
| 2.1 到期调度 | `worker.py`、`services/collection/scheduler.py` | 持久化水位完成 | 复用既有水位，可把并发降至 1 | 20 组合合成负载下实时任务滞后 P95 ≤ 3 秒 |
| 2.2 统一行情 | `0005_market_quotes`、行情模块、`api/streams.py` | WS 路由和估值统一 | 新增缓存表，可重新生成 | WS 静默测试 5 分钟，REST 正常时前后端依据同一报价推进极值 |
| 2.3 事务与方言收口 | `storage/database.py`、`dialect.py`、入库模块 | 明确顶层事务入口 | 兼容原业务表 | 写事务无网络等待，数据库锁等待 P95 ≤ 100ms |
| 2.4 Outbox 租约 | `0006_delivery_leases`、`storage/deliveries.py`、`dispatch.py` | 固化重试与保序测试 | 增量加列，旧任务补齐流标识 | 过期租约回写成功数为零，同目标同流越序为零 |
| 2.5 OpenAPI 自动化 | `schemas/`、`api/`、`frontend/src/api/` | 完善分析及事件 DTO | 保留现有 HTTP 路径，分批迁移调用方 | 生成类型差异为零，TypeScript 严格模式通过 |
| 2.6 页面拆分 | `features/trader/`、`features/settings/` | 生成类型稳定 | 无数据库变更，前端镜像回退 | 四 Tab、三类记录、订阅和设置核心路径通过 |
| 2.7 CI 与健康指标 | `tests/architecture/`、`services/health.py`、CI | 新职责边界已确定 | 指标数据可重新生成 | 架构违规、迁移漂移、契约漂移均能阻止合并 |

建议在这一阶段建立两套可重复的压力场景。

**20 个组合的正常负载**

- 平均网络耗时 300ms。
- 部分来源请求达到 1 秒。
- 同时存在 2 个首次关注组合。
- 存在 WS 短暂静默与单渠道失败。
- 连续运行 30 分钟。

**100 个组合的容量验证**

- 使用模拟交易所与固定分页数据。
- 调整并发预算至 8–12。
- 模拟 5% 的来源临时失败。
- 同时执行历史 K 线回补。
- 检查采集公平性、数据库写争用、队列积压和内存增长。

这些指标是拟议验收目标，尚未进行真实交易所的 20–100 组合线上压力测试。

---

## Phase 3（按需触发，多交易所、PostgreSQL、多用户）

| 方向 | 触发条件 | 最小改动范围 | 迁移与回滚 | 验收标准 |
|---|---|---|---|---|
| 第二家交易所 | 确定需要接入 OKX 或 Bybit，且可获得满足业务要求的数据源 | 新适配器、能力声明、注册表、发现入口 | 保留原 Binance ID，新来源独立配置 | 同名组合、同名合约零冲突，通用契约通过 |
| PostgreSQL | SQLite 持续超过写锁或可靠性阈值，或需要跨主机并行写入 | 连接配置、方言实现、迁移脚本 | SQLite 一致性快照导入，完整校验后切换，保留恢复点 | 主键、事实、决策、回执逐项一致，双 Worker 领取冲突为零 |
| 多用户 | 出现第二个独立登录主体及独立订阅需求 | 用户、关注、权限、个人规则与通知目标 | 现有数据归属默认管理员，分批迁移 | 两个用户关注同一组合只采集一次，私有配置隔离 |
| 离线分析 | 出现跨组合历史统计、因子计算与批量回测 | 只读快照导出与独立分析命令 | 原库继续承担在线业务 | 同一输入快照重复计算结果一致 |
| 自动跟单执行 | 有明确的执行需求、授权体系与成交反馈来源 | 独立执行模块、风控与对账 | 独立凭据及模拟运行阶段 | 通过确定性回放、仿真成交、重复指令和故障恢复验证 |

---

# 5. 关键取舍与明确 Non-Goals

## 5.1 数据库升级阈值

SQLite 继续作为默认数据库。

满足以下任意条件时启动 PostgreSQL 迁移评估：

1. 已完成写事务缩短与 Worker 写入串行化，写锁等待 P95 仍连续两个 15 分钟窗口超过 100ms。
2. 业务写事务因数据库争用最终失败比例持续超过 0.1%。
3. 采集调度 P95 滞后超过 3 秒，性能剖析确认数据库写入占主要等待时间。
4. 需要在两台以上独立主机同时运行采集写入者。
5. 备份、校验和恢复时间持续超过部署约定的维护窗口。

组合数量本身只是容量测试维度。100 个组合是否需要 PostgreSQL，取决于实际请求频率、事实写入量、跟单者快照体量和可接受延迟。

## 5.2 中间件引入条件

| 技术 | 当前决策 | 重新评估条件 |
|---|---|---|
| Redis | 暂缓 | 多主机、多行情消费进程，SQLite 共享或 RPC 已成为实测瓶颈 |
| Kafka | 暂缓 | 出现至少 3 个独立持久化消费系统，持续事件吞吐达到每秒数千级，且需要独立偏移量与长期流式回放 |
| Celery | 暂缓 | 已出现多个独立任务执行节点，单 Worker 的持久化到期调度无法满足任务恢复与分发 |
| 微服务 | 暂缓 | 模块具有独立部署、故障隔离、权限或资源扩缩需求 |
| Kubernetes | 暂缓 | 多主机、高可用及独立部署规模已经超过 Compose 可管理范围 |
| Polars / DuckDB | 按离线分析需求接入 | 历史统计达到百万行级、Python 分析明显影响在线采集，或出现频繁跨组合扫描 |
| Prometheus / Grafana | 暂缓 | 需要长期运行趋势、多机器关联查询或自动化外部告警 |

以上全部是本 RFC 的建议触发条件，需要以真实运行数据校准。

## 5.3 多用户预留

当前保持单管理员模型。

未来的关键变化是将交易所组合与个人关注关系拆开。

```text
ExchangePortfolio
    ├── Facts
    ├── SharedProjections
    └── UserWatch
          ├── UserRiskPolicy
          ├── UserRiskState
          ├── UserSubscription
          ├── UserNotificationTarget
          └── UserDelivery
```

共享对象：

- 交易所组合。
- 公开事实。
- 标准化行情。
- 不依赖个人配置的基础投影。

个人对象：

- 关注、暂停和静音。
- 个性化风险阈值与滞回周期。
- 推送目标、免打扰和订阅。
- 个人事件可见性与历史回执。

当前先将关注操作收口到 `watchlist.py`，减少代码直接假定 `Trader` 同时承担组合与个人关注关系。

另一个立即需要处理的行为是取消关注。当前 `session.delete(trader)` 会级联删除原始订单、资金流水、持仓、动态和投递历史，前端也明确提示删除本地数据。

建议将常用的取消关注动作改为归档，并将彻底清除历史作为明确的独立操作。这项变更涉及现有产品行为，应同步修改 API 契约和前端确认文案。

## 5.4 离线量化分析与因子挖掘

现在应预留的最小能力：

- 每条事实同时保存 `source_at_ms` 和 `collected_at_ms`。
- 保留交易所原始记录标识、规范化数据、精度及来源版本。
- 记录行情数据来源、采样粒度与覆盖范围。
- 投影具备算法版本、参数哈希和输入修订。
- 领域回放函数支持传入 `as_of_ms`。
- 提供按组合、合约和时间范围读取不可变事实的接口。
- 使用一致性副本或按时间分区的导出文件运行离线分析。

其中最重要的是区分：

```text
事件发生时间
事件被系统实际获知的时间
分析结果可以被使用的时间
```

历史回测必须依据当时可获得的信息决定输入，防止使用后来补齐的成交、未来 K 线收盘价和事后确认的仓位信息。

第一阶段可以使用 Python 批处理。出现明确的研究需求后，再增加 Parquet 与 DuckDB 或 Polars 离线读取能力。

## 5.5 自动跟单执行底座

当前监控使用公开带单数据，具有采集延迟、隐藏持仓估算、分页缺口及来源可见性变化。

未来执行引擎应该建立独立的可信输入契约：

```text
ConfirmedObservation
          ↓
StrategyDecision
          ↓
OrderIntent
          ↓
PreTradeRiskCheck
          ↓
ExecutionAdapter
          ↓
ExecutionReport
          ↓
Reconciliation
```

当前阶段只需要：

- 稳定的事实 ID 与事件 ID。
- 来源可信度和完整性声明。
- 持仓生命周期及确定性回放。
- 可替换的时钟与历史信息时点。
- 可追溯的规则版本。
- 观察型交易所适配器与未来执行权限之间的独立接口。

交易凭据、下单、账户资金管理、订单重试、仓位对账、自动复制倍率和执行策略，待实际执行需求确定后单独设计 RFC。估算持仓和普通通知事件无法直接满足自动执行所需的确认条件。

---

# 6. 最终实施优先级

| 顺序 | 工作 | 直接收益 |
|---:|---|---|
| 1 | 修复密钥错误时覆盖 VAPID 与密码回退 | 保护已有凭据和管理权限 |
| 2 | 修正币安 WS 路由、Worker 主动补价 | 恢复持续行情与极值监控 |
| 3 | 修复误平仓、首次同步漏报、估算风险与窗口冲突 | 提高监控事实可信度 |
| 4 | 固化 Alembic 基线并接管存量数据库 | 建立安全的数据结构演进能力 |
| 5 | 统一回放、估值、权益和风险口径 | 保证前后端与实时历史计算一致 |
| 6 | 建立持久化水位和版本化投影 | 消除手工 SQL 清空重算的需求 |
| 7 | 分片回补、有界并发与查询批量化 | 支持 20–100 个组合的性能验证 |
| 8 | 自动生成前端契约及架构门禁 | 降低后续功能迭代的维护成本 |
| 9 | 依据实际需求接入第二家交易所或 PostgreSQL | 按业务规模扩展 |

批准后，建议以 **存量数据库接管演练、已复现业务错误回归测试、统一行情所有权** 作为第一批开发任务。它们的验收结果将为后续结构拆分提供稳定基线。

本 RFC 的技术判断来自当前实现、数据库结构核验和隔离回放。尚待实施阶段验证的部分包括真实交易所网络持续性、存量密钥的内部配对自检、实际磁盘 WAL 并发压力、含推送目标的迁移恢复演练，以及 20–100 组合负载下的性能指标。
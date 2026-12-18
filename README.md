# Copytrade 监控台

币安合约带单监控、深度取证分析与多渠道实时推送终端（Warm Editorial 设计体系）。

## 核心特性

- **三类精简推送**：`仓位变动`、`资金划转`、`风险提醒`。同一事件命中多个开关时在时间线仅展示一行并叠加徽章，同一接收目标严格只投递一次。
- **推送渠道**：
  - **PWA 设备（Web Push）**：默认同时开启**仓位、资金、风险**三类推送，支持 iOS 16.4+（Safari 添加到主屏幕后）锁屏通知与点击直达事件落地详情页。
  - **Telegram 私聊**：仅支持个人私聊（不使用 Telegram 成交群）。
- **核心引擎**：
  - 双向持仓独立生命周期与单向仓位反手识别；
  - 连续加减仓 `15s` 持久化合并窗口（跨重启保留）；
  - 活跃持仓实时 `MFE / MAE` 单调追踪与平仓兑现率归档（标注采样下界口径）；
  - 滞回风险规则（触发线 / 恢复线，持续超限不重复刷屏）；
  - 异常 / 限流快照自动标为 `数据过期` 并保留上次可信仓位，绝不误报平仓；
  - 基于 SQLite WAL 的 Transactional Outbox 事务发件箱与失败重试。
- **深度取证视图（4 Tab）**：`持仓与出入金`、`深度分析`、`风险记录`、`单组合订阅`，含锁死分母 ROI、持仓中入金占比、双联 UTC 日线权益与出入金图、品种多空归因（无币种白名单限制）、跟单者入场日分群（含 Top N 覆盖说明）与 UTC+8 24 小时开仓分布。
- **管理员登录**：独立的管理员登录页，服务端签发 `HttpOnly` 会话令牌（同时支持 `Authorization: Bearer`），默认保持登录 **30 天**，登出即撤销。
- **代理池管理**：内置 `DIRECT` 直连，支持 HTTP / HTTPS / SOCKS5 / SOCKS5H 单条与多行批量导入、测速、熔断冷却与故障转移；凭据经 Fernet 加密存储。

## 快速部署（Docker Compose）

### 1. 配置环境变量

```bash
cp .env.example .env
```

编辑 `.env`，至少修改 `ADMIN_PASSWORD`。

- **本地 / 内网测试**（默认）：保持 `SITE_ADDRESS=:80`、`HTTP_PORT=8080`，启动后访问 `http://localhost:8080`。
- **VPS 公网 HTTPS（推荐，iPhone PWA 推送必需）**：将域名 A 记录解析到服务器后设置：
  ```env
  SITE_ADDRESS=copytrade.example.com
  HTTP_PORT=80
  HTTPS_PORT=443
  ```
  Caddy 会自动签发并续期 Let's Encrypt 证书。
- **可选演示数据**：若希望首次启动时预置演示交易员与取证图表，将 `SEED_DEMO=true` 写入 `.env`。

### 2. 启动服务

```bash
docker compose up -d --build
```

三个运行单元：
- `copytrade-web`（Caddy + React 静态资源 + SSE 反向代理）
- `copytrade-api`（FastAPI REST API & SSE）
- `copytrade-worker`（后台采集调度、行情 WebSocket、风险评估与 Outbox 投递）

SQLite 数据库与自动生成的密钥保存在宿主机 `./data/` 目录（`copytrade.sqlite3`、`.secret_key`）。

### 3. 登录与配置推送

1. 打开站点进入管理员登录页，使用 `.env` 中配置的账号密码登录（会话保持 30 天）。
2. 在「设置」页：
   - **PWA**：填写设备名并点击「启用本机推送」（VAPID 密钥首次启动自动生成并持久化；默认开启仓位、资金、风险）。
   - **Telegram 私聊**：填入个人正数 Chat ID（及可选 Bot Token）。
   - **代理池**：按需添加代理节点并测速。
3. 在「发现」页搜索昵称、19 位组合 ID 或粘贴币安带单链接，预览健康度指标后点击「立即关注」。

## 常用运维命令

```bash
# 查看日志
docker compose logs -f api worker web

# 备份 SQLite（推荐在 WAL 模式下使用 sqlite3 .backup 或停服复制整个 data/）
cp -r data data-backup-$(date +%Y%m%d)

# 停止服务
docker compose down
```

## 文档

- 架构与产品设计：[DESIGN.md](DESIGN.md)
- Warm Editorial 视觉设计系统：[.stitch/DESIGN.md](.stitch/DESIGN.md)

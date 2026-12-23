# Copytrade 监控台

币安（Binance）合约带单实时监控、隐藏持仓推算、深度取证分析与多渠道推送终端。

## 界面预览

### 关注总览与实时 SSE 动态流
![关注总览与实时 SSE 动态流](docs/screenshots/watchlist.png)

### 实时持仓、资金周期与全仓预估强平
![交易员实时持仓与全仓强平估算](docs/screenshots/trader-positions.png)

### 操作与资金：本轮权益曲线与持仓头寸聚合
![本轮账户权益与钱包余额曲线](docs/screenshots/trader-operations-funds.png)

![持仓头寸权益变化与操作历史联动](docs/screenshots/trader-position-detail.png)

### 累计 PnL vs 日末真实余额与每日出入金
![累计 PnL 与每日出入金曲线](docs/screenshots/trader-equity.png)

### 深度取证分析（多空品种归因、跟单者画像、MFE / MAE 与开仓时段）
![深度取证分析图表](docs/screenshots/trader-analytics.png)

### 发现与关注（榜单筛选与持仓中入金占比预检）
![发现与关注页面](docs/screenshots/discover.png)

## 核心特性

- **实时仓位追踪与全仓风险估算**：
  - 公开持仓直接同步，隐藏持仓通过成交记录与历史仓位回放自动推算；
  - 首仓前权益加本轮累计转入为本轮本金，全平后重置。开仓名义与盈亏占比按本金计算，本轮盈亏为权益加提现减本金。中途接入的本金按历史记录估算。
  - 实际杠杆与保证金风险率按实时权益计算。组合强平按所有合约同幅涨跌、单仓强平按其他价格固定，均使用币安公开维持保证金档位估算。
  - 结合实时 WebSocket 标记价秒级更新浮盈亏、强平距离与持仓 `MFE / MAE` 极值。
- **三类精简实时推送**：
  - 覆盖 `仓位变动`、`资金划转`、`风险提醒` 三类主题；同一事件命中多个主题时时间线仅显示一行、同一接收目标只投递一次；
  - 支持 **Web Push（PWA）**（含 iOS 16.4+ Safari 添加到主屏幕后的锁屏通知）与 **Telegram 私聊**；
  - 同一仓位连续加仓或减仓从首笔起合并 5 分钟，划转、反向操作与平仓截断。首笔即时投递，后续更新同一条动态及通知。原始订单可逐笔展开；
  - 滞回风险规则（默认当前活跃持仓合计浮亏占本轮本金 ≥ 20% 触发、≤ 12% 恢复），避免重复刷屏；异常或限流时自动标为「数据过期」并保留上次可信仓位，绝不误报平仓。
- **深度取证分析（7D / 30D / 90D / 180D 联动）**：
  - 锁死分母 ROI、持仓中入金占比与扛单补仓轮次统计；
  - 累计 PnL vs 日末真实余额与每日出入金双联图（剔除出入金影响的 TWR 真实回撤区间标注）；
  - 品种多空已实现盈亏归因、现存跟单者入场分群画像、持仓过程 MFE / MAE 与 24 小时开仓时段分布。
- **代理池与故障转移**：
  - 内置 `DIRECT` 直连，支持 HTTP / HTTPS / SOCKS5 / SOCKS5H 单条及多行批量导入、连通性测速、熔断冷却与自动故障切换；
  - 代理密码与推送凭据采用 Fernet 加密落盘。
- **安全与数据管理**：
  - 独立管理员登录页，服务端签发 `HttpOnly` 会话 Cookie（默认保持 30 天），修改密码自动吊销其他设备会话；
  - 支持直接删除已关注交易员并在单事务内清空其全部关联数据库记录。

---

## 快速部署（Docker Compose）

### 环境要求

- Linux / macOS / Windows 宿主机，已安装 **Docker** 与 **Docker Compose v2**（建议至少 1 vCPU / 1 GB 内存）。
- 若服务器所在地区访问币安接口受限，可在启动后进入 Web「设置 → 代理池」添加代理节点。

### 1. 获取代码并创建配置文件

```bash
git clone https://github.com/Ryan-gsq/copytrade.git
cd copytrade
cp .env.example .env
```

### 2. 编辑 `.env` 环境变量

至少修改 `ADMIN_PASSWORD` 为强密码。根据访问方式选择对应配置：

#### 方式 A：本地或内网 HTTP 部署（默认）

保持 `.env` 默认端口即可：

```env
ADMIN_USERNAME=admin
ADMIN_PASSWORD=请替换为强密码
SITE_ADDRESS=:80
HTTP_PORT=8080
HTTPS_PORT=8443
```

启动后访问 `http://<服务器IP>:8080`（本机为 `http://localhost:8080`）。

#### 方式 B：VPS 公网域名自动 HTTPS（推荐，iPhone PWA 推送必需）

提前将域名 A 记录解析到服务器公网 IP，并放行防火墙 `80`、`443` 端口，在 `.env` 中设置：

```env
ADMIN_USERNAME=admin
ADMIN_PASSWORD=请替换为强密码
SITE_ADDRESS=copytrade.example.com
HTTP_PORT=80
HTTPS_PORT=443
```

Caddy 会自动申请并续期 Let's Encrypt HTTPS 证书，启动后直接访问 `https://copytrade.example.com`。

#### 常用环境变量说明

| 变量 | 默认值 | 说明 |
|---|---|---|
| `ADMIN_USERNAME` | `admin` | 管理员登录用户名 |
| `ADMIN_PASSWORD` | — | **必填**，管理员登录密码（首次启动或修改密码前生效） |
| `SESSION_TTL_DAYS` | `30` | 登录会话有效期（天） |
| `SITE_ADDRESS` | `:80` | 站点域名（填域名自动开启 HTTPS，填 `:80` 仅 HTTP） |
| `HTTP_PORT` / `HTTPS_PORT` | `8080` / `8443` | 宿主机映射端口，公网域名建议改为 `80` / `443` |
| `SECRET_KEY` | 留空自动生成 | 凭据加密与会话密钥，留空时持久化到 `./data/.secret_key` |
| `TELEGRAM_BOT_TOKEN` | 留空 | 可选全局 Telegram Bot Token（也可在 Web 设置页按目标单独填写） |
| `VAPID_PUBLIC_KEY` / `VAPID_PRIVATE_KEY` | 留空自动生成 | Web Push VAPID 密钥，留空时首次启动自动生成并加密落库 |
| `SEED_DEMO` | `false` | 设为 `true` 可在空库首次启动时写入演示交易员数据（生产保持 `false`） |
| `TZ` | `Asia/Shanghai` | 默认时区 |

### 3. 构建并启动服务

```bash
docker compose up -d --build
```

`docker-compose.yml` 包含 4 个服务单元：

| 容器名 | 职责 |
|---|---|
| `copytrade-migrate` | 启动前执行一次 Alembic 数据库迁移，完成后自动退出 |
| `copytrade-api` | FastAPI 后端 API 与 SSE 实时事件/行情流 |
| `copytrade-worker` | 独立实时持仓轮询、历史回补、行情 WebSocket、风险评估与 Outbox 推送 |
| `copytrade-web` | Caddy 静态托管 React 前端、反向代理 `/api/*` 与 SSE 并处理 HTTPS |

所有持久化数据默认保存在宿主机 `./data/` 目录（`copytrade.sqlite3`、`.secret_key`）。

### 4. 检查启动状态

```bash
# 查看容器运行状态（migrate 为 Exited (0)，其余 3 个为 Up / healthy）
docker compose ps

# 验证后端健康检查
docker compose exec api curl -fsS http://127.0.0.1:8000/api/health
```

### 5. 首次使用配置

1. 打开站点登录管理员账号。
2. 进入「设置」页：
   - **代理池**（可选）：添加 HTTP / SOCKS5 代理并点击测速。
   - **Web Push（PWA）**：填写设备名称并点击「启用本机推送」（iPhone 请先在 Safari 点击「分享 → 添加到主屏幕」，再从主屏幕图标打开并启用）。
   - **Telegram 私聊**：填入个人正数 Chat ID 与 Bot Token，点击「测试」验证收信。
   - **风险规则**：按需调整持仓浮亏占本金、实际杠杆、浮亏补金等规则。接近预估强平线提醒默认关闭，开启后默认保证金风险率达到 80% 触发，降至 60% 恢复。
3. 进入「发现」页，搜索交易员昵称、输入 19 位组合 ID 或直接粘贴币安带单链接，预览健康度指标后点击「立即关注」。

---

## 日常运维与升级

```bash
# 1. 升级前备份 SQLite 数据（建议）
cp -r data "data-backup-$(date +%Y%m%d-%H%M%S)"

# 2. 拉取最新代码并重建启动（会自动执行新的数据库迁移）
git pull --ff-only origin main
docker compose up -d --build --force-recreate

# 查看实时日志
docker compose logs -f --tail=100 api worker web

# 停止服务
docker compose down
```

## 本地源码开发（可选）

```bash
# 后端（Python 3.12+）
cd backend && python -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/uvicorn app.main:app --reload --port 8000
# 另开终端运行采集 Worker：
.venv/bin/python -m app.worker

# 前端（Node 20+）
cd frontend && npm ci && npm run dev
```

## 相关文档

- 架构与产品设计：[DESIGN.md](DESIGN.md)
- Warm Editorial 视觉设计系统：[.stitch/DESIGN.md](.stitch/DESIGN.md)

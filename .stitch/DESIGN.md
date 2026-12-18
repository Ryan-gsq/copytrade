# Design System: Copytrade 监控台 (Warm Editorial Edition)

**Project ID:** 4675338059847970667  
**Design Language Source:** Adapted from `gmitm.rama/.stitch/DESIGN.md` (Warm Cream Canvas + Warm Obsidian Sidebar + Terracotta Coral Accent + Editorial Serif/Humanist Sans/Monospace Pairing)  
**Platform:** Desktop Web (1440px) + Mobile iOS PWA (390px) — Unified Single Interface  
**Language:** Simplified Chinese UI Copy + English Perpetual Contract / Asset Tickers (`BTCUSDT`, `ETHUSDT`, `SOLUSDT`, `SUIUSDT`, `SOXL`, `KORU`)

---

## 1. Visual Theme & Atmosphere

Copytrade adopts a **Warm Editorial Financial Console** aesthetic — replacing generic dark-mode crypto dashboards with the calm, publication-grade precision of warm tinted cream surfaces (`#FAF9F5`) anchored by a deep warm-charcoal navigation sidebar (`#181715`) and restrained terracotta coral accents (`#CC785C`).

- **Mood:** Warm, clinical, literary, and analytical — like an institutional research terminal printed on fine archival paper, paired with obsidian-dark chrome for live streams and navigation.
- **Pacing Rhythm (Warm Cream ↔ Obsidian Dark):**
  1. **Warm Obsidian Sidebar (`#181715`)** — Anchors global navigation, live SSE connection heartbeat, and proxy pool status on the left.
  2. **Tinted Cream Canvas (`#FAF9F5`)** — Primary workspace floor where KPI cards, synchronized PnL/transfer charts, forensic breakdowns, and tables breathe with crisp 1px warm hairlines (`#E6DFD8`).
  3. **Selective Obsidian Product Cards (`#181715` / `#252320`)** — Used sparingly for live event streams, structured notification evidence drawers, and terminal-style receipts to create high-contrast visual rhythm.
- **Elevation Philosophy:** **Color-block and 1px hairline first, drop shadows virtually absent.** Flat crisp cards (`#FFFFFF` / `#F5F0E8` / `#EFE9DE`) separated by warm hairlines (`#E6DFD8`), zero glassmorphism, zero neon gradients, zero emojis.

---

## 2. Color Palette & Roles

### Brand & Interactive Accent
- **Terracotta Coral / Primary** (`#CC785C`) — Signature warm accent for primary CTA buttons (`立即关注`, `查看完整分析`, `保存规则`), active navigation icon/left indicator bar, active tab underline, and input focus rings.
- **Coral Active** (`#A9583E`) — Pressed/hover state for primary buttons.
- **Coral Soft Tint** (`#F7EAE5`) — Subtle warm highlight for coral-tinted callout pills or active accents on cream.

### Surfaces & Structural Hairlines
- **Cream Canvas** (`#FAF9F5`) — Default page floor across Desktop main workspace and Mobile iOS PWA views.
- **Pure Warm Card** (`#FFFFFF`) — Primary data cards, KPI blocks, chart panels, and data tables on top of Cream Canvas (always framed with `1px solid #E6DFD8`).
- **Surface Soft** (`#F5F0E8`) — Soft band backgrounds, table header strips, chart plot sub-areas, and subtle grouped panels.
- **Surface Card Cream** (`#EFE9DE`) — Secondary highlight cards, inactive filter tracks, and subtle callout blocks.
- **Surface Cream Strong** (`#E8E0D2`) — Selected segmented tabs and emphasized warm bands.
- **Obsidian Dark Surface** (`#181715`) — Fixed left sidebar (`220px`), live evidence/receipt drawers, and dark event-stream cards.
- **Obsidian Elevated** (`#252320`) — Active sidebar item background and inner cards inside dark drawers.
- **Warm Hairline** (`#E6DFD8`) — Primary 1px structural borders on cream surfaces.
- **Hairline Soft** (`#EBE6DF`) — Subtle inner table row dividers and chart gridlines.

### Text Hierarchy
- **Warm Ink** (`#141413`) — Page headlines, primary KPI figures, trader names, and contract symbols.
- **Body Strong** (`#252523`) — Emphasized labels, table primary cell text.
- **Body** (`#3D3D3A`) — Default running copy and forensic analytical footnotes.
- **Warm Muted** (`#6C6A64`) — Secondary metadata, table column headers, breadcrumbs, proxy routes.
- **Muted Soft** (`#8E8B82`) — Timestamps, fine-print captions, paused rows.
- **On Primary** (`#FFFFFF`) — Text on Terracotta Coral primary buttons.
- **On Dark** (`#FAF9F5`) — Cream-tinted primary text inside the `#181715` sidebar and dark evidence drawers.
- **On Dark Soft** (`#A09D96`) — Secondary labels inside dark surfaces.

### Financial, Chart & Domain Semantic Colors (Calibrated for Warm Cream)
- **Editorial Teal-Green / Profit & Deposit** (`#228B67`, pill fill `#E4F5EE`, border `#B8E3D3`; bright chart teal `#3BA88A` / `#5DB8A6`) — Long positions (`多`), positive PnL, deposits (`入金` / `转入`), healthy sync status (`正常`), and explicit ON overrides.
- **Terracotta Brick Red / Loss & Withdrawal** (`#C64545`, pill fill `#FAEAEA`, border `#EFC6C6`) — Short positions (`空`), negative PnL, withdrawals (`提现` / `转出`), drawdown shaded bands (`rgba(198, 69, 69, 0.08)`), and failed delivery indicators.
- **Warm Ochre Amber / Risk & Stale** (`#B87414` / `#D48A1E`, pill fill `#FBF1DF`, border `#EAD0A2`) — Risk alerts (`风险提醒`), stale data warnings (`数据过期`), rule threshold breaches, estimated positions (`估算仓位`), and holding-underwater deposit warnings (`持仓中入金占比`).
- **Editorial Slate Blue / Series & Funds** (`#3B66B0`, pill fill `#EAF0FA`, border `#C5D5F0`) — Secondary chart series (`累计 PnL` line, `做空` comparative bar, `FOMC/美股` highlight bars), funds transfer badges (`资金划转`), and active syncing dot (`同步中`).
- **Warm Neutral Slate** (`#6C6A64`, pill fill `#EFE9DE`, border `#DDD6CC`) — Position change badges (`仓位变动`), window merge chips (`合并 10 笔 · 15s`), and neutral behavioral tags.

---

## 3. Typography Rules

An editorial three-face pairing matching `gmitm.rama`:

- **Display & Page Headlines (Editorial Serif, Weight 400–500):** `Tiempos Headline`, `Cormorant Garamond`, `Noto Serif SC`, `Songti SC`, serif with tight negative tracking (`-0.02em`). Used for page titles (`26px–30px`, regular 400–500) and large hero KPI numerals (`28px–34px`, regular 400, tabular alignment) — never heavy 700 bold.
- **UI, Navigation & Tables (Humanist Sans):** `StyreneB`, `Inter`, `Noto Sans SC`, `PingFang SC`, sans-serif. Section headers (`15px–16px`, Medium 500), body & table labels (`13px–14px`, Regular 400 / Medium 500), compact badges & captions (`11px–12px`, Medium 500).
- **Financial & Technical Data (Mandatory Monospace):** `JetBrains Mono`, monospace with `font-variant-numeric: tabular-nums` enforced on **all** amounts (`+$1.28M`, `+2,000 USDT`), prices, PnL (`-720 USDT`), ROI (`+1,393%`), percentages (`84.1%`), leverage (`5.1x`), durations (`14h 22m`), latencies (`48ms`), and timestamps (`14:32:08`).

---

## 4. Domain-Specific Visual Semantics

### A. Four Data Collection & Health States
1. **正常 (Healthy):** Solid Teal-Green dot (`#228B67`) + soft mint pill `正常 · 12s 前`.
2. **同步中 (Syncing):** Subtle pulsing Slate-Blue dot (`#3B66B0`) + soft blue pill `同步中` + warm-cream shimmer skeleton bars (`#EFE9DE`).
3. **数据过期 (Stale):** Warm Ochre Amber dot (`#D48A1E`) + honey-amber pill `数据过期 · 12 分钟前` + `3px` amber left bar on row. **Must explicitly preserve last trusted positions** at slightly reduced contrast with an inline `上次可信状态` tag.
4. **已暂停 (Paused):** Muted warm gray dot (`#8E8B82`) + `已暂停` pill, dimmed row opacity (`60%`), and hairline `恢复监控` button.

### B. Three Subscription Event Badges & Deduplication
- **仓位变动 (Position):** Warm Neutral Cream pill (`#EFE9DE`, ink `#3D3D3A`).
- **资金划转 (Funds):** Soft Editorial Blue pill (`#EAF0FA`, ink `#2B5091`).
- **风险提醒 (Risk):** Warm Honey Amber pill (`#FBF1DF`, ink `#9E5E0A`, border `#EAD0A2`).
- **Single-Row Multi-Match Rule:** Events matching multiple switches (e.g., `资金划转` + `风险提醒`) render as **one single row** with side-by-side badges, a `3px` amber left accent bar, and inline rule evidence (`浮亏时转入 ≥ 10% · 规则 v2`).
- **Merge Chip:** `合并 10 笔 · 15s` in monospace `#F5F0E8` pill with `1px solid #E6DFD8`.

### C. Three-State Subscription Matrix Cell (Settings)
1. **继承 (Inherit):** Dashed `1px` warm hairline border (`#CFC7BC`) on `#FAF9F5` fill, displaying `继承 → 开` (teal-green dot) or `继承 → 关` (muted gray dot) + `来自全局`.
2. **自定义 · 开 (Explicit On):** Solid `1px` Teal-Green border (`#7CC8AD`), soft mint fill (`#E4F5EE`), displaying check icon + `自定义 · 开` + `覆盖` tag.
3. **自定义 · 关 (Explicit Off):** Solid `1px` Warm Ink border (`#C5BEB4`), warm stone fill (`#EFE9DE`), displaying slash icon + `自定义 · 关` + `覆盖` tag.

### D. Forensic Trader Analytics & Full Deposit/Withdrawal Visualization (Trader Detail)
- **4 Forensic KPI Cards:** `累计 PnL` (with 7D & MDD), `展示 ROI (锁死分母)` (exposing denominator & peak equity), `持仓中入金占比` (highlighted in Brick Red/Amber when >50% to expose underwater margin-adding behavior), and `全部跟单者 PnL` (splitting `现存` vs `离场`).
- **Synchronized Dual-Pane Equity + Cashflow Chart:**
  - Upper plot: `累计 PnL` solid line (`#3B66B0`) vs `日末真实余额` dashed amber line (`#D48A1E`) with translucent coral-red shaded drawdown callout zone and inline milestone labels.
  - Lower plot (shared X-axis): Daily `入金` (upward Teal-Green bars) and `提现` (downward Brick-Red bars) with exact amount callouts, accompanied by an editorial forensic summary note and a complete tabular **完整转入转出记录** ledger underneath.
- **Forensic Breakdown Modules:**
  1. `品种已实现盈亏 (多/空)` — Horizontal grouped bars (`做多` teal-green vs `做空` slate-blue) per instrument with net PnL annotations.
  2. `现存跟单者 (按入场日)` — Cohort vertical bar chart highlighting surviving vs exited copiers, median return, and win/loss counts per entry window.
  3. `持仓过程波动与扛单深度 (MFE / MAE 分析)` — Diverging horizontal range chart extending left for MAE (`最大不利偏移 / 最大浮亏`, brick red) and right for MFE (`最大有利偏移 / 最大浮盈`, teal green) around a `0%` centerline, paired with live per-position `MFE / MAE` tabular readouts in the Active Positions table to expose deep-drawdown margin-adding traders vs disciplined stop-loss traders.
  4. `开仓时段分布 (UTC+8)` — 24-hour entry histogram with shaded market-session bands (`FOMC/美股尾盘`, `KRX开盘`, `午间静默`, `美股开盘 22:30`).

---

## 5. Component Stylings & Layout

- **Corner Radius:** `6px` for micro-tags/inline controls, `8px` for buttons/inputs/tabs, `12px` for cards/charts/tables, `9999px` for status pills.
- **Buttons:** Flat, height `34px–38px`. Primary CTA = `#CC785C` fill + `#FFFFFF` text; Secondary = `#FFFFFF` / `#FAF9F5` fill + `1px solid #E6DFD8` + `#141413` text; Secondary on Dark = `#252320` fill + `#FAF9F5` text.
- **Desktop Shell (1440px):** Fixed `220px` Obsidian Dark left sidebar (`#181715`) + Warm Cream top breadcrumb/action bar (`56px`, `#FAF9F5`, bottom `1px solid #E6DFD8`) + generously spaced warm-cream workspace (`24px` outer padding, `16px` grid gaps).
- **Mobile iOS PWA Shell (390×844):** Warm Cream canvas (`#FAF9F5`), clean `48px` sticky cream top header (`1px solid #E6DFD8`), white bordered single-column cards (`12px` radius), `44px+` touch targets, and crisp sticky bottom 4-tab bar (`#FAF9F5` or `#181715` footer with Terracotta Coral active icon).
- **Icons:** 1.5px Lucide linear stroke icons exclusively. Zero emojis.

---

## 6. Anti-Patterns (Strictly Banned)

- **NO** pure cool gray-white `#F8FAFC` or sterile blue-tech SaaS palettes — keep the canvas distinctly warm cream (`#FAF9F5`).
- **NO** AI purple/indigo neon gradients, glowing halos, or frosted glassmorphism.
- **NO** bold 700 serif headlines (keep serif display at graceful 400–500 weight).
- **NO** emojis anywhere in headers, tables, badges, or buttons.
- **NO** omitting transfer/cashflow context from PnL/equity curves — PnL and real balance must always be read alongside full deposits and withdrawals.
- **NO** splitting multi-matched events into duplicate rows on the Feed timeline.

import { useMemo, useState } from 'react';
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  ArrowLeft,
  BellOff,
  ExternalLink,
  Info,
  Pause,
  Play,
  RefreshCw,
  Trash2,
  Volume2,
} from 'lucide-react';
import { api } from '../api/client';
import type { AnalyticsData, ClosedPosition, EquityCashflow, OrdersPage, OverrideState, Topic, TransfersPage } from '../api/types';
import { ContextTag, DirectionBadge, StatusPill } from '../components/Badges';
import { KpiCard } from '../components/KpiCard';
import { SubscriptionMatrix } from '../components/SubscriptionMatrix';
import { CohortChart } from '../components/charts/CohortChart';
import { DualEquityChart } from '../components/charts/DualEquityChart';
import { EntryHourChart } from '../components/charts/EntryHourChart';
import { MfeMaeChart } from '../components/charts/MfeMaeChart';
import { SymbolPnlChart } from '../components/charts/SymbolPnlChart';
import { useLivePrices } from '../hooks/useLivePrices';
import {
  fmtDaysRunning,
  fmtDurationFrom,
  fmtPct,
  fmtPrice,
  fmtQty,
  fmtUsd,
  fmtUtc8,
  getSystemTimeZone,
  getTzLabel,
  pnlColor,
  toNum,
} from '../lib/format';

type TabKey = 'positions' | 'analytics' | 'risk' | 'subscriptions';

const TABS: Array<{ key: TabKey; label: string }> = [
  { key: 'positions', label: '持仓与出入金' },
  { key: 'analytics', label: '深度分析' },
  { key: 'risk', label: '风险记录' },
  { key: 'subscriptions', label: '单组合订阅' },
];

export function TraderDetailPage() {
  const { id = '' } = useParams();
  const traderId = decodeURIComponent(id);
  const [searchParams, setSearchParams] = useSearchParams();
  const eventParam = searchParams.get('event');
  const navigate = useNavigate();
  const qc = useQueryClient();

  const [tab, setTab] = useState<TabKey>('positions');
  const [range, setRange] = useState<'7D' | '30D' | '90D' | '180D'>('30D');
  const [tradeSubTab, setTradeSubTab] = useState<'orders' | 'closed' | 'transfers'>('orders');
  const [ordSymbol, setOrdSymbol] = useState('');
  const [ordSide, setOrdSide] = useState('');
  const [ordFold, setOrdFold] = useState(false);
  const [ordPage, setOrdPage] = useState(1);
  const [trDir, setTrDir] = useState<string>('');
  const [trPage, setTrPage] = useState(1);
  const sysTz = useMemo(() => getSystemTimeZone(), []);
  const tzLabel = useMemo(() => getTzLabel(), []);

  const { data: trader, isLoading } = useQuery({
    queryKey: ['trader', traderId],
    queryFn: () => api.getTrader(traderId),
    refetchInterval: 15_000,
    enabled: Boolean(traderId),
  });

  const activeSymbols = useMemo(
    () => (trader?.positions ?? []).map((p) => p.symbol),
    [trader?.positions]
  );
  const livePrices = useLivePrices(
    activeSymbols,
    Boolean(trader && !trader.paused && !trader.id.startsWith('binance:demo-') && activeSymbols.length > 0 && tab === 'positions')
  );

  const { data: equity } = useQuery({
    queryKey: ['trader-equity', traderId, range, sysTz],
    queryFn: () => api.getEquityCashflow(traderId, range, sysTz),
    refetchInterval: 60_000,
    enabled: Boolean(traderId) && (tab === 'positions' || tab === 'analytics'),
  });

  const { data: analytics } = useQuery({
    queryKey: ['trader-analytics', traderId, sysTz],
    queryFn: () => api.getAnalytics(traderId, sysTz),
    refetchInterval: 30_000,
    enabled: Boolean(traderId) && (tab === 'positions' || tab === 'analytics'),
  });

  const { data: transfers } = useQuery({
    queryKey: ['trader-transfers', traderId, trDir, trPage],
    queryFn: () => api.getTransfers(traderId, { direction: trDir || undefined, page: trPage, page_size: 30 }),
    refetchInterval: 30_000,
    enabled: Boolean(traderId) && tab === 'positions',
  });

  const { data: orders } = useQuery({
    queryKey: ['trader-orders', traderId, ordSymbol, ordSide, ordPage],
    queryFn: () =>
      api.getOrders(traderId, {
        symbol: ordSymbol || undefined,
        side: ordSide || undefined,
        page: ordPage,
        page_size: 40,
      }),
    refetchInterval: 30_000,
    enabled: Boolean(traderId) && tab === 'positions' && tradeSubTab === 'orders',
  });

  const { data: closedPositions = [] } = useQuery({
    queryKey: ['trader-closed-positions', traderId],
    queryFn: () => api.getClosedPositions(traderId, 500),
    refetchInterval: 60_000,
    enabled: Boolean(traderId) && tab === 'positions' && tradeSubTab === 'closed',
  });

  const { data: riskHistory = [] } = useQuery({
    queryKey: ['trader-risk-history', traderId],
    queryFn: () => api.getRiskHistory(traderId),
    refetchInterval: 30_000,
    enabled: Boolean(traderId) && tab === 'risk',
  });

  const { data: matrix = [] } = useQuery({
    queryKey: ['trader-matrix', traderId],
    queryFn: () => api.getTraderSubscriptions(traderId),
    enabled: Boolean(traderId) && tab === 'subscriptions',
  });

  const { data: traderRules = [] } = useQuery({
    queryKey: ['trader-rules', traderId],
    queryFn: () => api.getTraderRules(traderId),
    enabled: Boolean(traderId) && tab === 'subscriptions',
  });

  const { data: proxies = [] } = useQuery({
    queryKey: ['proxies'],
    queryFn: api.listProxies,
    enabled: tab === 'subscriptions',
  });

  const { data: landingEvent } = useQuery({
    queryKey: ['event-landing', eventParam],
    queryFn: () => api.getEventLanding(eventParam!),
    enabled: Boolean(eventParam),
  });

  const updateTrader = useMutation({
    mutationFn: (patch: Parameters<typeof api.updateTrader>[1]) => api.updateTrader(traderId, patch),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['trader', traderId] });
      void qc.invalidateQueries({ queryKey: ['traders'] });
    },
  });

  const refreshTrader = useMutation({
    mutationFn: () => api.refreshTrader(traderId),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['trader', traderId] });
      void qc.invalidateQueries({ queryKey: ['trader-analytics', traderId] });
      void qc.invalidateQueries({ queryKey: ['trader-equity', traderId] });
      void qc.invalidateQueries({ queryKey: ['trader-transfers', traderId] });
      void qc.invalidateQueries({ queryKey: ['trader-orders', traderId] });
      void qc.invalidateQueries({ queryKey: ['trader-closed-positions', traderId] });
      void qc.invalidateQueries({ queryKey: ['trader-risk-history', traderId] });
    },
  });

  const unfollow = useMutation({
    mutationFn: () => api.unfollowTrader(traderId),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['traders'] });
      navigate('/');
    },
  });

  const updateSub = useMutation({
    mutationFn: ({ targetId, topic, state }: { targetId: string; topic: Topic; state: OverrideState }) =>
      api.updateTraderSubscription(traderId, targetId, topic, state),
    onSuccess: (next) => qc.setQueryData(['trader-matrix', traderId], next),
  });

  const overrideRule = useMutation({
    mutationFn: ({ metric, body }: { metric: string; body: { trigger_value?: string; recover_value?: string; enabled?: boolean } }) =>
      api.overrideTraderRule(traderId, metric, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['trader-rules', traderId] }),
  });

  const resetRule = useMutation({
    mutationFn: (metric: string) => api.resetTraderRule(traderId, metric),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['trader-rules', traderId] }),
  });

  if (isLoading || !trader) {
    return (
      <div className="space-y-4">
        <div className="h-20 rounded-[12px] bg-[#EFE9DE] animate-pulse" />
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
          {[1, 2, 3, 4].map((i) => (
            <div key={i} className="h-24 rounded-[12px] bg-[#EFE9DE] animate-pulse" />
          ))}
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-5">
      {/* Top Breadcrumb & Trader Identity */}
      <div>
        <Link to="/" className="inline-flex items-center gap-1 text-[12.5px] text-[#6C6A64] hover:text-[#141413]">
          <ArrowLeft className="h-3.5 w-3.5" strokeWidth={1.5} />
          返回关注总览
        </Link>

        <div className="mt-2 flex flex-col lg:flex-row lg:items-end justify-between gap-3">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h1 className="text-[28px] md:text-[32px] leading-tight">{trader.nickname}</h1>
              <span className="num text-[11px] rounded-[6px] bg-[#EFE9DE] border border-[#DDD6CC] px-2 py-0.5 text-[#3D3D3A]">
                {trader.portfolio_type}
              </span>
              {trader.sign_tradfi ? (
                <span className="text-[11px] rounded-[6px] bg-[#EAF0FA] border border-[#C5D5F0] px-2 py-0.5 text-[#2B5091]">
                  TradFi
                </span>
              ) : null}
              {!trader.position_show ? (
                <span className="text-[11px] rounded-[6px] bg-[#FBF1DF] border border-[#EAD0A2] px-2 py-0.5 text-[#9E5E0A]">
                  隐藏持仓（订单/历史推算）
                </span>
              ) : null}
              <StatusPill status={trader.sync_status} lastTrustedAt={trader.last_trusted_at} progress={trader.backfill_progress} />
            </div>
            <div className="mt-1.5 flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-[#6C6A64]">
              <span className="num">ID {trader.portfolio_id}</span>
              <span>已运行 <span className="num text-[#141413]">{fmtDaysRunning(trader.start_time)}</span></span>
              <span>跟单 <span className="num text-[#141413]">{trader.current_copy_count}/{trader.max_copy_count}</span></span>
              <span>分润 <span className="num text-[#141413]">{trader.profit_sharing_rate}%</span></span>
              <span>历史关闭 <span className="num text-[#141413]">{trader.close_lead_count}</span></span>
              <span>线路 <span className="text-[#141413]">{trader.active_proxy_name}</span></span>
              <a
                href={`https://www.binance.com/copy-trading/lead-details/${trader.portfolio_id}?timeRange=30D`}
                target="_blank"
                rel="noreferrer"
                className="inline-flex items-center gap-1 text-[#CC785C] hover:underline"
              >
                币安原页
                <ExternalLink className="h-3 w-3" strokeWidth={1.5} />
              </a>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button type="button" onClick={() => refreshTrader.mutate()} className="btn-secondary">
              <RefreshCw className="h-3.5 w-3.5" strokeWidth={1.5} />
              立即刷新
            </button>
            <button
              type="button"
              onClick={() => updateTrader.mutate({ muted: !trader.muted })}
              className={`btn-secondary ${trader.muted ? 'border-[#D48A1E] bg-[#FBF1DF] text-[#9E5E0A]' : ''}`}
            >
              {trader.muted ? <BellOff className="h-3.5 w-3.5" strokeWidth={1.5} /> : <Volume2 className="h-3.5 w-3.5" strokeWidth={1.5} />}
              {trader.muted ? '已静音' : '静音'}
            </button>
            <button
              type="button"
              onClick={() => updateTrader.mutate({ paused: !trader.paused })}
              className="btn-secondary"
            >
              {trader.paused ? <Play className="h-3.5 w-3.5" strokeWidth={1.5} /> : <Pause className="h-3.5 w-3.5" strokeWidth={1.5} />}
              {trader.paused ? '恢复监控' : '暂停'}
            </button>
          </div>
        </div>
      </div>

      {/* Optional Event Landing Comparison Strip */}
      {landingEvent ? (
        <div className="surface-obsidian px-4 py-3 flex flex-col sm:flex-row sm:items-center justify-between gap-2 border-l-[3px] border-l-[#D48A1E]">
          <div className="text-[12.5px]">
            <span className="text-[#F3C270] font-medium">来自通知定位</span>
            <span className="text-[#8E8B82] mx-1.5">·</span>
            <span className="text-[#FAF9F5] font-medium">{landingEvent.event.title}</span>
            <span className="num text-[#A09D96] ml-2">{fmtUtc8(landingEvent.event.occurred_at)}</span>
            {landingEvent.event.risk_reason ? (
              <span className="text-[#F3C270] ml-2">({landingEvent.event.risk_reason})</span>
            ) : null}
          </div>
          <button
            type="button"
            onClick={() => {
              searchParams.delete('event');
              setSearchParams(searchParams, { replace: true });
            }}
            className="text-[11.5px] text-[#A09D96] hover:text-[#FAF9F5] self-start sm:self-auto cursor-pointer"
          >
            关闭定位条
          </button>
        </div>
      ) : null}

      {/* 4 Tabs */}
      <div className="border-b border-[#E6DFD8] flex items-center gap-6 overflow-x-auto">
        {TABS.map((t) => {
          const active = tab === t.key;
          return (
            <button
              key={t.key}
              type="button"
              onClick={() => setTab(t.key)}
              className={`relative pb-3 text-[14px] font-medium whitespace-nowrap cursor-pointer transition-colors ${
                active ? 'text-[#141413]' : 'text-[#6C6A64] hover:text-[#141413]'
              }`}
            >
              {t.label}
              {active ? <span className="absolute inset-x-0 bottom-0 h-[2px] bg-[#CC785C]" /> : null}
            </button>
          );
        })}
      </div>

      {/* Shared 4 Forensic KPIs + Dual Chart for Tabs 1 & 2 */}
      {(tab === 'positions' || tab === 'analytics') && analytics ? (
        <ForensicTopSection
          analytics={analytics}
          equity={equity}
          range={range}
          onRangeChange={setRange}
        />
      ) : null}

      {/* TAB 1: 持仓与出入金 */}
      {tab === 'positions' ? (
        <div className="space-y-5">
          {/* Active Positions Table (Bidirectional + 1s Live PnL + Max MFE/MAE) */}
          <section className="surface-card overflow-hidden">
            <div className="px-4 py-3 bg-[#F5F0E8] border-b border-[#E6DFD8] flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2.5 flex-wrap">
                <div className="text-[14px] font-medium text-[#141413]">
                  当前持仓（支持双向） <span className="num text-[#6C6A64] font-normal ml-1">{trader.positions.length}</span>
                </div>
                {livePrices.connected ? (
                  <span
                    className="inline-flex items-center gap-1.5 rounded-full bg-[#E4F5EE] border border-[#B8E3D3] px-2 py-0.5 text-[10.5px] font-medium text-[#1D7455]"
                    title={`报价源：${livePrices.source === 'ws' ? 'Binance WebSocket' : 'Binance REST 1s 聚合轮询'}`}
                  >
                    <span className="h-1.5 w-1.5 rounded-full bg-[#228B67] animate-pulse-dot" />
                    1s 实时
                    {livePrices.updatedAt ? (
                      <span className="num opacity-80">{fmtUtc8(new Date(livePrices.updatedAt).toISOString(), false)}</span>
                    ) : null}
                  </span>
                ) : null}
                {trader.positions.length > 0 ? (() => {
                  const acctBal = toNum(trader.margin_balance);
                  const totalLive = trader.positions.reduce((sum, p) => {
                    const mp = livePrices.prices[p.symbol];
                    const entry = toNum(p.entry_price);
                    const qty = toNum(p.quantity);
                    if (mp && entry > 0 && qty > 0) {
                      return sum + (p.position_side === 'LONG' ? (mp - entry) * qty : (entry - mp) * qty);
                    }
                    return sum + toNum(p.unrealized_pnl);
                  }, 0);
                  const totalAcctPct = acctBal > 0 ? (totalLive / acctBal) * 100 : null;
                  return (
                    <span className={`num text-[12px] font-medium ${pnlColor(totalLive)}`}>
                      合计 {fmtUsd(totalLive, { signed: true })}
                      {totalAcctPct !== null ? <span className="text-[#6C6A64] font-normal ml-1">({fmtPct(totalAcctPct, { signed: true })} 账户)</span> : null}
                    </span>
                  );
                })() : null}
              </div>
              <div className="text-[11.5px] text-[#6C6A64] inline-flex items-center gap-1">
                <Info className="h-3.5 w-3.5" strokeWidth={1.5} />
                最大浮盈 / 浮亏已结合 K 线高低点回补，持仓期间按 1s 标记价刷新极值
              </div>
            </div>
            {trader.positions.length === 0 ? (
              <div className="p-8 text-center text-[13px] text-[#8E8B82]">当前无活跃持仓</div>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-left border-collapse min-w-[840px]">
                  <thead>
                    <tr className="border-b border-[#E6DFD8] bg-[#FAF9F5] text-[11.5px] font-medium text-[#6C6A64]">
                      <th className="py-2.5 px-4">合约 / 方向</th>
                      <th className="py-2.5 px-3 text-right">数量 / 名义</th>
                      <th className="py-2.5 px-3 text-right">均价 / 标记价</th>
                      <th className="py-2.5 px-3 text-right">未实现盈亏</th>
                      <th className="py-2.5 px-3 text-right">最大浮盈 / 浮亏 (MFE / MAE)</th>
                      <th className="py-2.5 px-3 text-right">已持时长</th>
                      <th className="py-2.5 px-4">行为标签</th>
                    </tr>
                  </thead>
                  <tbody>
                    {trader.positions.map((p) => {
                      const entry = toNum(p.entry_price);
                      const qty = toNum(p.quantity);
                      const lev = Math.max(1, toNum(p.leverage));
                      const liveMark = livePrices.prices[p.symbol];
                      const mark = liveMark ?? toNum(p.mark_price);
                      const notional = liveMark && qty > 0 ? qty * liveMark : toNum(p.notional_value);
                      const upnl =
                        liveMark && entry > 0 && qty > 0
                          ? p.position_side === 'LONG'
                            ? (liveMark - entry) * qty
                            : (entry - liveMark) * qty
                          : toNum(p.unrealized_pnl);
                      // Match Binance Futures Cross ROE denominator: qty * markPrice / leverage
                      const marginBasis = mark > 0 && qty > 0 ? (mark * qty) / lev : 0;
                      const roePct = liveMark && marginBasis > 0 ? (upnl / marginBasis) * 100 : toNum(p.unrealized_pnl_pct);
                      const acctBal = toNum(trader.margin_balance);
                      const acctPct = acctBal > 0 ? (upnl / acctBal) * 100 : null;
                      // Keep (pct, pnl) as coherent pairs matching backend update_mfe_mae
                      const prevMfePct = toNum(p.mfe_pct);
                      const prevMfePnl = toNum(p.mfe_pnl);
                      const useLiveMfe = roePct > prevMfePct || (roePct === prevMfePct && upnl > prevMfePnl);
                      const maxMfePct = useLiveMfe ? Math.max(roePct, 0) : Math.max(prevMfePct, 0);
                      const maxMfePnl = useLiveMfe ? Math.max(upnl, 0) : Math.max(prevMfePnl, 0);
                      const prevMaePct = toNum(p.mae_pct);
                      const prevMaePnl = toNum(p.mae_pnl);
                      const useLiveMae = roePct < prevMaePct || (roePct === prevMaePct && upnl < prevMaePnl);
                      const maxMaePct = useLiveMae ? Math.min(roePct, 0) : Math.min(prevMaePct, 0);
                      const maxMaePnl = useLiveMae ? Math.min(upnl, 0) : Math.min(prevMaePnl, 0);
                      return (
                        <tr key={p.lifecycle_id} className="border-b border-[#EBE6DF] last:border-b-0">
                          <td className="py-3 px-4">
                            <div className="flex items-center gap-2">
                              <DirectionBadge side={p.position_side} />
                              <span className="num text-[13.5px] font-medium text-[#141413]">{p.symbol}</span>
                              <span className="num text-[11px] text-[#6C6A64]">{p.leverage}x · {p.isolated ? '逐仓' : '全仓'}</span>
                            </div>
                          </td>
                          <td className="py-3 px-3 text-right">
                            <div className="num text-[13px] text-[#141413]">{fmtQty(qty)}</div>
                            <div className="num text-[11px] text-[#8E8B82]">{fmtUsd(notional, { compact: true })}</div>
                          </td>
                          <td className="py-3 px-3 text-right">
                            <div className="num text-[12.5px] text-[#141413]">{fmtPrice(entry)}</div>
                            <div className="num text-[11px] text-[#6C6A64]">{fmtPrice(mark)}</div>
                          </td>
                          <td className="py-3 px-3 text-right">
                            <div className={`num text-[13.5px] font-medium ${pnlColor(upnl)}`}>
                              {fmtUsd(upnl, { signed: true })}
                            </div>
                            <div className={`num text-[11px] ${pnlColor(roePct)}`}>
                              保证金 {fmtPct(roePct, { signed: true })}
                              {p.is_estimated && lev === 1 ? <span className="text-[#8E8B82] ml-1">(1x)</span> : null}
                            </div>
                            {acctPct !== null ? (
                              <div
                                className="num text-[10.5px] text-[#6C6A64]"
                                title={`占当前保证金余额 ${fmtUsd(acctBal, { compact: true })}`}
                              >
                                账户 {fmtPct(acctPct, { signed: true })}
                              </div>
                            ) : null}
                          </td>
                          <td className="py-3 px-3 text-right">
                            <div
                              className="num text-[12px] text-[#228B67]"
                              title={`最大浮盈 (MFE) · 峰值时间 ${fmtUtc8(p.mfe_at)} ${tzLabel}`}
                            >
                              最高 +{Math.abs(maxMfePct).toFixed(1)}% ({fmtUsd(maxMfePnl, { signed: true, compact: true })})
                            </div>
                            <div
                              className="num text-[11.5px] text-[#C64545]"
                              title={`最大浮亏 (MAE) · 谷底时间 ${fmtUtc8(p.mae_at)} ${tzLabel}`}
                            >
                              最深 -{Math.abs(maxMaePct).toFixed(1)}% ({fmtUsd(maxMaePnl, { signed: true, compact: true })})
                            </div>
                          </td>
                          <td className="py-3 px-3 text-right num text-[12.5px] text-[#3D3D3A]" title={`开仓于 ${fmtUtc8(p.opened_at)} ${tzLabel}`}>
                            {fmtDurationFrom(p.opened_at)}
                          </td>
                          <td className="py-3 px-4">
                            <div className="flex flex-wrap gap-1">
                              {p.is_estimated ? <ContextTag label="估算仓位" /> : null}
                              {p.behavior_tags.filter((x) => x !== '估算仓位').map((tag) => (
                                <ContextTag key={tag} label={tag} />
                              ))}
                              {!p.is_estimated && p.behavior_tags.length === 0 ? (
                                <span className="text-[11.5px] text-[#8E8B82]">—</span>
                              ) : null}
                            </div>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </section>

          {/* Buy/Sell Orders, Closed Positions & Full Transfer Ledger (Merged Tabs) */}
          <TradeRecordsSection
            subTab={tradeSubTab}
            onSubTabChange={setTradeSubTab}
            orders={orders}
            closedPositions={closedPositions}
            transfers={transfers}
            symbol={ordSymbol}
            onSymbolChange={(s) => {
              setOrdSymbol(s);
              setOrdPage(1);
            }}
            side={ordSide}
            onSideChange={(s) => {
              setOrdSide(s);
              setOrdPage(1);
            }}
            fold={ordFold}
            onFoldChange={setOrdFold}
            page={ordPage}
            onPageChange={setOrdPage}
            trDir={trDir}
            onTrDirChange={(d) => {
              setTrDir(d);
              setTrPage(1);
            }}
            trPage={trPage}
            onTrPageChange={setTrPage}
            tzLabel={tzLabel}
          />
        </div>
      ) : null}

      {/* TAB 2: 深度分析 */}
      {tab === 'analytics' && analytics ? (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          {/* 1. Symbol Long/Short PnL */}
          <section className="surface-card p-4">
            <div className="text-[15px] font-medium text-[#141413]">品种已实现盈亏（多 / 空）</div>
            <p className="text-[12px] text-[#6C6A64] mt-0.5">
              按历史已平仓位汇总，兼容全部永续合约与多品类标的（无币种白名单限制）。
            </p>
            <div className="mt-3">
              <SymbolPnlChart rows={analytics.symbol_pnl} />
            </div>
          </section>

          {/* 2. Surviving Copier Cohorts */}
          <section className="surface-card p-4">
            <div className="flex items-start justify-between gap-2">
              <div>
                <div className="text-[15px] font-medium text-[#141413]">现存跟单者画像（按入场日）</div>
                <div className="num text-[12px] text-[#6C6A64] mt-0.5">
                  累计 {analytics.copyist_cohorts.total_copiers} · 现存 {analytics.copyist_cohorts.active_copiers} · 已观测离场 {analytics.copyist_cohorts.exited_copiers}
                </div>
              </div>
            </div>
            <div className="mt-3">
              <CohortChart cohorts={analytics.copyist_cohorts.cohorts} />
            </div>
            <div className="mt-2.5 rounded-[8px] bg-[#F5F0E8] border border-[#E6DFD8] px-3 py-2 text-[11.5px] text-[#6C6A64] leading-relaxed">
              {analytics.copyist_cohorts.coverage_note}
              {analytics.copyist_cohorts.observation_start_at ? (
                <span className="num ml-1 text-[#3D3D3A]">
                  （观测起始：{fmtUtc8(analytics.copyist_cohorts.observation_start_at)} {tzLabel}）
                </span>
              ) : null}
            </div>
          </section>

          {/* 3. MFE / MAE Analysis */}
          <section className="surface-card p-4">
            <div className="text-[15px] font-medium text-[#141413]">持仓过程波动与扛单深度（MFE / MAE）</div>
            <div className="mt-2 grid grid-cols-4 gap-2 text-[11.5px]">
              <div className="rounded-[8px] bg-[#FAF9F5] border border-[#EBE6DF] p-2">
                <div className="text-[#8E8B82]">中位 MFE</div>
                <div className="num text-[14px] font-medium text-[#228B67] mt-0.5">
                  {analytics.mfe_mae.median_mfe_pct ? `+${analytics.mfe_mae.median_mfe_pct}%` : '—'}
                </div>
              </div>
              <div className="rounded-[8px] bg-[#FAF9F5] border border-[#EBE6DF] p-2">
                <div className="text-[#8E8B82]">中位 MAE</div>
                <div className="num text-[14px] font-medium text-[#C64545] mt-0.5">
                  {analytics.mfe_mae.median_mae_pct ? `${analytics.mfe_mae.median_mae_pct}%` : '—'}
                </div>
              </div>
              <div className="rounded-[8px] bg-[#FAF9F5] border border-[#EBE6DF] p-2">
                <div className="text-[#8E8B82]">极端 MAE</div>
                <div className="num text-[14px] font-medium text-[#C64545] mt-0.5">
                  {analytics.mfe_mae.extreme_mae_pct ? `${analytics.mfe_mae.extreme_mae_pct}%` : '—'}
                </div>
              </div>
              <div className="rounded-[8px] bg-[#FAF9F5] border border-[#EBE6DF] p-2">
                <div className="text-[#8E8B82]">止盈兑现率</div>
                <div className="num text-[14px] font-medium text-[#141413] mt-0.5">
                  {analytics.mfe_mae.median_capture_ratio_pct ? `${analytics.mfe_mae.median_capture_ratio_pct}%` : '—'}
                </div>
              </div>
            </div>
            <div className="mt-3">
              <MfeMaeChart groups={analytics.mfe_mae.groups} />
            </div>
            <ul className="mt-2 space-y-1 text-[12px] text-[#3D3D3A]">
              {analytics.mfe_mae.diagnostics.map((line, i) => (
                <li key={i} className="rounded-[6px] bg-[#F5F0E8] px-2.5 py-1.5">{line}</li>
              ))}
            </ul>
            <div className="mt-2 text-[11px] text-[#8E8B82]">{analytics.mfe_mae.sampling_note}</div>
          </section>

          {/* 4. UTC+8 24h Entry Histogram */}
          <section className="surface-card p-4">
            <div className="flex items-start justify-between gap-2">
              <div>
                <div className="text-[15px] font-medium text-[#141413]">开仓时段分布（{analytics.entry_hours.timezone || tzLabel}）</div>
                <div className="num text-[12px] text-[#6C6A64] mt-0.5">
                  工作日 {analytics.entry_hours.weekday_pct}% · 周末 {analytics.entry_hours.weekend_pct}% · 共 {analytics.entry_hours.total_entries} 笔
                </div>
              </div>
            </div>
            <div className="mt-3">
              <EntryHourChart data={analytics.entry_hours} />
            </div>
          </section>
        </div>
      ) : null}

      {/* TAB 3: 风险记录 */}
      {tab === 'risk' ? (
        <section className="surface-card overflow-hidden">
          <div className="px-4 py-3 bg-[#F5F0E8] border-b border-[#E6DFD8] text-[14px] font-medium text-[#141413]">
            历史风险触发与恢复记录
          </div>
          {riskHistory.length === 0 ? (
            <div className="p-8 text-center text-[13px] text-[#8E8B82]">暂无风险触发记录</div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left border-collapse min-w-[680px]">
                <thead>
                  <tr className="border-b border-[#E6DFD8] bg-[#FAF9F5] text-[11.5px] font-medium text-[#6C6A64]">
                    <th className="py-2.5 px-4">时间 ({tzLabel})</th>
                    <th className="py-2.5 px-3">规则 / 对象</th>
                    <th className="py-2.5 px-3">状态变更</th>
                    <th className="py-2.5 px-3 text-right">观测值</th>
                    <th className="py-2.5 px-3 text-right">当时阈值</th>
                    <th className="py-2.5 px-4 text-right">规则版本</th>
                  </tr>
                </thead>
                <tbody>
                  {riskHistory.map((rh) => (
                    <tr key={rh.id} className="border-b border-[#EBE6DF] last:border-b-0">
                      <td className="py-2.5 px-4 num text-[12px] text-[#3D3D3A]">{fmtUtc8(rh.occurred_at)}</td>
                      <td className="py-2.5 px-3 text-[13px] font-medium text-[#141413]">
                        {rh.rule_name}
                        {rh.scope_key.startsWith('pos:') ? (
                          <span className="num text-[11px] font-normal text-[#6C6A64] ml-1.5">
                            {rh.scope_key.slice(4).replace(':', ' ')}
                          </span>
                        ) : null}
                      </td>
                      <td className="py-2.5 px-3">
                        <span
                          className={`inline-flex rounded-full px-2 py-0.5 text-[11px] font-medium border ${
                            rh.transition === 'TRIGGERED'
                              ? 'bg-[#FBF1DF] border-[#EAD0A2] text-[#9E5E0A]'
                              : 'bg-[#E4F5EE] border-[#B8E3D3] text-[#1D7455]'
                          }`}
                        >
                          {rh.transition === 'TRIGGERED' ? '触发告警' : '已恢复'}
                        </span>
                      </td>
                      <td className="py-2.5 px-3 text-right num text-[13px] font-medium text-[#141413]">
                        {rh.observed_value}{rh.unit}
                      </td>
                      <td className="py-2.5 px-3 text-right num text-[12px] text-[#6C6A64]">
                        {rh.threshold_value}{rh.unit}
                      </td>
                      <td className="py-2.5 px-4 text-right num text-[12px] text-[#8E8B82]">v{rh.rule_version}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      ) : null}

      {/* TAB 4: 单组合订阅 */}
      {tab === 'subscriptions' ? (
        <div className="space-y-5">
          <div>
            <h2 className="text-[16px] font-medium text-[#141413] mb-2">三态订阅矩阵（覆盖全局默认）</h2>
            <SubscriptionMatrix
              rows={matrix}
              disabled={updateSub.isPending}
              onChange={(targetId, topic, state) => updateSub.mutate({ targetId, topic, state })}
            />
          </div>

          {/* Per-trader Proxy & Polling Config */}
          <section className="surface-card p-5 space-y-4">
            <h2 className="text-[15px] font-medium text-[#141413]">采集频率与代理线路</h2>
            <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
              <div>
                <label className="block text-[12px] text-[#6C6A64] mb-1">监控优先级</label>
                <select
                  value={trader.priority}
                  onChange={(e) => updateTrader.mutate({ priority: e.target.value as 'S' | 'A' })}
                  className="input-warm w-full"
                >
                  <option value="S">S 级（重点交易员）</option>
                  <option value="A">A 级（常规监控）</option>
                </select>
              </div>
              <div>
                <label className="block text-[12px] text-[#6C6A64] mb-1">持仓轮询间隔（秒）</label>
                <select
                  value={trader.poll_interval_seconds}
                  onChange={(e) => updateTrader.mutate({ poll_interval_seconds: Number(e.target.value) })}
                  className="input-warm w-full num"
                >
                  {[5, 10, 15, 30, 60].map((s) => (
                    <option key={s} value={s}>{s} 秒</option>
                  ))}
                </select>
              </div>
              <div>
                <label className="block text-[12px] text-[#6C6A64] mb-1">主采集代理</label>
                <select
                  value={trader.primary_proxy_id}
                  onChange={(e) => updateTrader.mutate({ primary_proxy_id: e.target.value })}
                  className="input-warm w-full"
                >
                  {proxies.map((p) => (
                    <option key={p.id} value={p.id}>
                      {p.name} ({p.protocol}{p.region ? ` · ${p.region}` : ''})
                    </option>
                  ))}
                </select>
              </div>
            </div>
          </section>

          {/* Per-trader Risk Rule Overrides */}
          <section className="surface-card overflow-hidden">
            <div className="px-4 py-3 bg-[#F5F0E8] border-b border-[#E6DFD8] text-[14px] font-medium text-[#141413]">
              单组合风险规则例外
            </div>
            <div className="divide-y divide-[#EBE6DF]">
              {traderRules.map((r) => (
                <div key={r.metric} className="px-4 py-3 flex flex-wrap items-center justify-between gap-3">
                  <div>
                    <div className="flex items-center gap-2">
                      <span className="text-[13.5px] font-medium text-[#141413]">{r.name}</span>
                      <span className={`text-[10.5px] rounded-[4px] px-1.5 py-0.5 ${r.trader_id ? 'bg-[#F7EAE5] text-[#A9583E]' : 'bg-[#EFE9DE] text-[#6C6A64]'}`}>
                        {r.trader_id ? '独立覆盖' : '继承全局'}
                      </span>
                      <span className="num text-[11px] text-[#8E8B82]">v{r.version}</span>
                    </div>
                    <div className="num text-[12px] text-[#6C6A64] mt-0.5">
                      触发线 {r.trigger_value}{r.unit}
                      {r.metric === 'underwater_deposit_pct'
                        ? ' · 按单笔判定'
                        : r.metric === 'underwater_hold_hours'
                        ? ' · 翻红/平仓复位'
                        : ` · 恢复线 ${r.recover_value}${r.unit}`}
                    </div>
                  </div>
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={() => overrideRule.mutate({ metric: r.metric, body: { enabled: !r.enabled } })}
                      className={`h-[30px] px-3 rounded-[6px] text-[12px] border cursor-pointer ${
                        r.enabled
                          ? 'bg-[#E4F5EE] border-[#B8E3D3] text-[#1D7455]'
                          : 'bg-[#EFE9DE] border-[#DDD6CC] text-[#6C6A64]'
                      }`}
                    >
                      {r.enabled ? '已启用' : '已关闭'}
                    </button>
                    {r.trader_id ? (
                      <button
                        type="button"
                        onClick={() => resetRule.mutate(r.metric)}
                        className="btn-secondary h-[30px] text-[12px]"
                      >
                        恢复继承
                      </button>
                    ) : null}
                  </div>
                </div>
              ))}
            </div>
          </section>

          <div className="flex justify-end">
            <button
              type="button"
              onClick={() => {
                if (window.confirm(`确认取消关注「${trader.nickname}」并删除其本地历史数据吗？`)) {
                  unfollow.mutate();
                }
              }}
              className="btn-secondary text-[#C64545] border-[#EFC6C6] hover:bg-[#FAEAEA]"
            >
              <Trash2 className="h-4 w-4" strokeWidth={1.5} />
              取消关注该组合
            </button>
          </div>
        </div>
      ) : null}
    </div>
  );
}

function ForensicTopSection({
  analytics,
  equity,
  range,
  onRangeChange,
}: {
  analytics: AnalyticsData;
  equity?: EquityCashflow;
  range: '7D' | '30D' | '90D' | '180D';
  onRangeChange: (r: '7D' | '30D' | '90D' | '180D') => void;
}) {
  const { kpis } = analytics;
  const ratio = toNum(kpis.in_position_deposit_ratio_pct);
  return (
    <div className="space-y-4">
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <KpiCard
          label="累计 PnL (30D)"
          value={fmtUsd(kpis.cumulative_pnl_30d, { signed: true, compact: true })}
          tone={toNum(kpis.cumulative_pnl_30d) >= 0 ? 'profit' : 'loss'}
          sub={
            <span className="num">
              7D {fmtUsd(kpis.pnl_7d, { signed: true, compact: true })} · MDD -{Math.abs(toNum(kpis.mdd_30d)).toFixed(1)}%
            </span>
          }
        />
        <KpiCard
          label="展示 ROI (锁死分母)"
          value={fmtPct(kpis.displayed_roi_30d, { signed: true })}
          sub={
            <span className="num">
              隐含分母 {fmtUsd(kpis.implied_denominator, { compact: true })} · 峰值 {fmtUsd(kpis.peak_equity, { compact: true })}
            </span>
          }
        />
        <KpiCard
          label="持仓中入金占比"
          value={fmtPct(kpis.in_position_deposit_ratio_pct)}
          tone={ratio >= 50 ? 'loss' : ratio >= 25 ? 'risk' : 'default'}
          highlight={ratio >= 50}
          sub={
            <span className="num">
              扛单补仓 <span className="text-[#141413]">{kpis.averaging_rounds}</span> 轮
              {kpis.underwater_deposit_count !== undefined && kpis.underwater_deposit_count > 0
                ? ` · 浮亏 ${kpis.underwater_deposit_count} 笔`
                : kpis.in_position_deposit_count
                ? ` · 持仓 ${kpis.in_position_deposit_count} 笔`
                : ''}
            </span>
          }
        />
        <KpiCard
          label="全部跟单者 PnL"
          value={fmtUsd(kpis.total_copiers_pnl, { signed: true, compact: true })}
          tone={toNum(kpis.total_copiers_pnl) >= 0 ? 'profit' : 'loss'}
          sub={
            <span className="num">
              现存 {fmtUsd(kpis.active_copiers_pnl, { signed: true, compact: true })} ·{' '}
              <span title="按「交易所跟单者总 PnL − 现存 Top N 累计 PnL」推算的残差，不等同于已观测离场人数之和">
                推算离场 {fmtUsd(kpis.exited_copiers_pnl, { signed: true, compact: true })}
              </span>
            </span>
          }
        />
      </div>

      <section className="surface-card p-4">
        <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
          <div>
            <div className="text-[15px] font-medium text-[#141413]">
              累计 PnL vs 日末真实余额与每日出入金（日线 · {equity?.timezone || getTzLabel()}）
            </div>
          </div>
          <div className="inline-flex rounded-[8px] border border-[#E6DFD8] bg-[#FAF9F5] p-0.5">
            {(['7D', '30D', '90D', '180D'] as const).map((r) => (
              <button
                key={r}
                type="button"
                onClick={() => onRangeChange(r)}
                className={`num h-[26px] px-2.5 rounded-[6px] text-[11.5px] cursor-pointer ${
                  range === r ? 'bg-[#E8E0D2] text-[#141413] font-medium' : 'text-[#6C6A64]'
                }`}
              >
                {r}
              </button>
            ))}
          </div>
        </div>
        {equity ? <DualEquityChart data={equity} /> : <div className="h-[340px] bg-[#FAF9F5] rounded-[8px] animate-pulse" />}
        {equity?.summary_note ? (
          <div className="mt-2.5 text-[12px] text-[#6C6A64] bg-[#F5F0E8] border border-[#E6DFD8] rounded-[8px] px-3 py-2">
            {equity.summary_note}
          </div>
        ) : null}
      </section>
    </div>
  );
}

interface DisplayOrderRow {
  key: string;
  time: string;
  symbol: string;
  side: string;
  position_side: string;
  order_type: string;
  avg_price: number;
  qty: number;
  quote_value: number;
  realized_pnl: number;
  count: number;
}

function fmtHoldDuration(openedIso: string, closedIso: string): string {
  const diffMin = Math.max(0, Math.floor((new Date(closedIso).getTime() - new Date(openedIso).getTime()) / 60_000));
  if (diffMin < 60) return `${diffMin}m`;
  const h = Math.floor(diffMin / 60);
  const m = diffMin % 60;
  if (h >= 48) return `${Math.floor(h / 24)}d ${h % 24}h`;
  return `${h}h ${m}m`;
}

function TradeRecordsSection({
  subTab,
  onSubTabChange,
  orders,
  closedPositions,
  transfers,
  symbol,
  onSymbolChange,
  side,
  onSideChange,
  fold,
  onFoldChange,
  page,
  onPageChange,
  trDir,
  onTrDirChange,
  trPage,
  onTrPageChange,
  tzLabel,
}: {
  subTab: 'orders' | 'closed' | 'transfers';
  onSubTabChange: (t: 'orders' | 'closed' | 'transfers') => void;
  orders?: OrdersPage;
  closedPositions: ClosedPosition[];
  transfers?: TransfersPage;
  symbol: string;
  onSymbolChange: (s: string) => void;
  side: string;
  onSideChange: (s: string) => void;
  fold: boolean;
  onFoldChange: (v: boolean) => void;
  page: number;
  onPageChange: (p: number) => void;
  trDir: string;
  onTrDirChange: (d: string) => void;
  trPage: number;
  onTrPageChange: (p: number) => void;
  tzLabel: string;
}) {
  const displayOrders = useMemo<DisplayOrderRow[]>(() => {
    const raw = orders?.items ?? [];
    if (!fold) {
      return raw.map((o) => ({
        key: o.id,
        time: o.order_update_time,
        symbol: o.symbol,
        side: o.side,
        position_side: o.position_side,
        order_type: o.order_type,
        avg_price: toNum(o.avg_price),
        qty: toNum(o.executed_qty),
        quote_value: toNum(o.quote_value),
        realized_pnl: toNum(o.realized_pnl),
        count: 1,
      }));
    }
    const grouped: DisplayOrderRow[] = [];
    for (const o of raw) {
      const prev = grouped[grouped.length - 1];
      const oMs = new Date(o.order_update_time).getTime();
      const prevMs = prev ? new Date(prev.time).getTime() : 0;
      const qty = toNum(o.executed_qty);
      const price = toNum(o.avg_price);
      const exactNotional = price * qty;
      const val = exactNotional > 0 ? exactNotional : toNum(o.quote_value);
      const pnl = toNum(o.realized_pnl);
      if (
        prev &&
        prev.symbol === o.symbol &&
        prev.side === o.side &&
        prev.position_side === o.position_side &&
        prev.order_type === o.order_type &&
        Math.abs(prevMs - oMs) <= 15_000
      ) {
        const nextQty = prev.qty + qty;
        const nextVal = prev.avg_price * prev.qty + val;
        prev.qty = nextQty;
        prev.quote_value = nextVal;
        prev.avg_price = nextQty > 0 ? nextVal / nextQty : prev.avg_price;
        prev.realized_pnl += pnl;
        prev.count += 1;
      } else {
        grouped.push({
          key: o.id,
          time: o.order_update_time,
          symbol: o.symbol,
          side: o.side,
          position_side: o.position_side,
          order_type: o.order_type,
          avg_price: toNum(o.avg_price),
          qty,
          quote_value: val,
          realized_pnl: pnl,
          count: 1,
        });
      }
    }
    return grouped;
  }, [orders?.items, fold]);

  return (
    <section className="surface-card overflow-hidden">
      <div className="px-4 py-3 bg-[#F5F0E8] border-b border-[#E6DFD8] flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => onSubTabChange('orders')}
            className={`h-[30px] px-3 rounded-[7px] text-[13px] font-medium border cursor-pointer ${
              subTab === 'orders'
                ? 'bg-[#181715] text-[#FAF9F5] border-[#181715]'
                : 'bg-white text-[#3D3D3A] border-[#E6DFD8]'
            }`}
          >
            买入 / 卖出成交 <span className="num opacity-80 ml-1">{orders?.total ?? 0}</span>
          </button>
          <button
            type="button"
            onClick={() => onSubTabChange('closed')}
            className={`h-[30px] px-3 rounded-[7px] text-[13px] font-medium border cursor-pointer ${
              subTab === 'closed'
                ? 'bg-[#181715] text-[#FAF9F5] border-[#181715]'
                : 'bg-white text-[#3D3D3A] border-[#E6DFD8]'
            }`}
          >
            历史已平仓位 <span className="num opacity-80 ml-1">{closedPositions.length || ''}</span>
          </button>
          <button
            type="button"
            onClick={() => onSubTabChange('transfers')}
            className={`h-[30px] px-3 rounded-[7px] text-[13px] font-medium border cursor-pointer ${
              subTab === 'transfers'
                ? 'bg-[#181715] text-[#FAF9F5] border-[#181715]'
                : 'bg-white text-[#3D3D3A] border-[#E6DFD8]'
            }`}
          >
            转入 / 转出明细 <span className="num opacity-80 ml-1">{transfers?.total ?? 0}</span>
          </button>
        </div>

        {subTab === 'orders' ? (
          <div className="flex flex-wrap items-center gap-1.5">
            {(orders?.symbols?.length ?? 0) > 0 ? (
              <select
                value={symbol}
                onChange={(e) => onSymbolChange(e.target.value)}
                className="input-warm h-[28px] text-[12px]"
              >
                <option value="">全部合约</option>
                {(orders?.symbols ?? []).map((s) => (
                  <option key={s} value={s}>{s}</option>
                ))}
              </select>
            ) : null}
            {[
              { k: '', label: '全部' },
              { k: 'BUY', label: '买入' },
              { k: 'SELL', label: '卖出' },
            ].map((opt) => (
              <button
                key={opt.k}
                type="button"
                onClick={() => onSideChange(opt.k)}
                className={`h-[28px] px-2.5 rounded-[6px] text-[12px] border cursor-pointer ${
                  side === opt.k
                    ? 'bg-[#181715] text-[#FAF9F5] border-[#181715]'
                    : 'bg-white text-[#3D3D3A] border-[#E6DFD8]'
                }`}
              >
                {opt.label}
              </button>
            ))}
            <label className="inline-flex items-center gap-1 text-[11.5px] text-[#3D3D3A] ml-1 cursor-pointer">
              <input
                type="checkbox"
                checked={fold}
                onChange={(e) => onFoldChange(e.target.checked)}
                className="accent-[#CC785C]"
              />
              合并 15s 碎单
            </label>
          </div>
        ) : subTab === 'transfers' ? (
          <div className="flex items-center gap-1.5">
            {[
              { k: '', label: '全部' },
              { k: 'DEPOSIT', label: '仅转入' },
              { k: 'WITHDRAW', label: '仅转出' },
            ].map((opt) => (
              <button
                key={opt.k}
                type="button"
                onClick={() => onTrDirChange(opt.k)}
                className={`h-[28px] px-2.5 rounded-[6px] text-[12px] border cursor-pointer ${
                  trDir === opt.k
                    ? 'bg-[#181715] text-[#FAF9F5] border-[#181715]'
                    : 'bg-white text-[#3D3D3A] border-[#E6DFD8]'
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>
        ) : null}
      </div>

      {subTab === 'orders' ? (
        displayOrders.length === 0 ? (
          <div className="p-8 text-center text-[13px] text-[#8E8B82]">
            暂无买卖成交记录（后台正在按币安限频自动回补，请稍候刷新）。
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse min-w-[780px]">
              <thead>
                <tr className="border-b border-[#E6DFD8] bg-[#FAF9F5] text-[11.5px] font-medium text-[#6C6A64]">
                  <th className="py-2.5 px-4">时间 ({tzLabel})</th>
                  <th className="py-2.5 px-3">合约</th>
                  <th className="py-2.5 px-3">方向</th>
                  <th className="py-2.5 px-3">类型</th>
                  <th className="py-2.5 px-3 text-right">成交均价</th>
                  <th className="py-2.5 px-3 text-right">数量 / 成交额</th>
                  <th className="py-2.5 px-4 text-right">已实现盈亏</th>
                </tr>
              </thead>
              <tbody>
                {displayOrders.map((o) => {
                  const isBuy = o.side === 'BUY';
                  const hasPnl = Math.abs(o.realized_pnl) > 0.0001;
                  return (
                    <tr key={o.key} className="border-b border-[#EBE6DF] last:border-b-0">
                      <td className="py-2.5 px-4 num text-[12px] text-[#3D3D3A]">{fmtUtc8(o.time)}</td>
                      <td className="py-2.5 px-3 num text-[12.5px] font-medium text-[#141413]">
                        {o.symbol}
                        {o.count > 1 ? (
                          <span className="ml-1.5 rounded-[5px] bg-[#EFE9DE] border border-[#DDD6CC] px-1.5 py-0.5 text-[10.5px] font-normal text-[#6C6A64]">
                            {o.count} 笔
                          </span>
                        ) : null}
                      </td>
                      <td className="py-2.5 px-3">
                        <span
                          className={`inline-flex rounded-[6px] px-2 py-0.5 text-[11px] font-medium border ${
                            isBuy
                              ? 'bg-[#E4F5EE] border-[#B8E3D3] text-[#1D7455]'
                              : 'bg-[#FAEAEA] border-[#EFC6C6] text-[#C64545]'
                          }`}
                        >
                          {isBuy ? '买入' : '卖出'}
                          {o.position_side === 'LONG' ? ' · 多' : o.position_side === 'SHORT' ? ' · 空' : ''}
                        </span>
                      </td>
                      <td className="py-2.5 px-3 num text-[11.5px] text-[#6C6A64]">{o.order_type}</td>
                      <td className="py-2.5 px-3 text-right num text-[12.5px] text-[#141413]">{fmtPrice(o.avg_price)}</td>
                      <td className="py-2.5 px-3 text-right">
                        <div className="num text-[12.5px] text-[#141413]">{fmtQty(o.qty)}</div>
                        <div className="num text-[11px] text-[#8E8B82]">{fmtUsd(o.quote_value, { compact: true })}</div>
                      </td>
                      <td className={`py-2.5 px-4 text-right num text-[12.5px] ${hasPnl ? pnlColor(o.realized_pnl) : 'text-[#8E8B82]'}`}>
                        {hasPnl ? fmtUsd(o.realized_pnl, { signed: true }) : '—'}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )
      ) : subTab === 'closed' ? (
        closedPositions.length === 0 ? (
        <div className="p-8 text-center text-[13px] text-[#8E8B82]">暂无历史已平仓位</div>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-left border-collapse min-w-[820px]">
            <thead>
              <tr className="border-b border-[#E6DFD8] bg-[#FAF9F5] text-[11.5px] font-medium text-[#6C6A64]">
                <th className="py-2.5 px-4">平仓时间 ({tzLabel})</th>
                <th className="py-2.5 px-3">合约 / 方向</th>
                <th className="py-2.5 px-3 text-right">开仓 → 平仓价</th>
                <th className="py-2.5 px-3 text-right">最大持仓 / 成交量</th>
                <th className="py-2.5 px-3 text-right">已实现盈亏</th>
                <th className="py-2.5 px-3 text-right">最大浮盈 / 浮亏</th>
                <th className="py-2.5 px-4 text-right">持仓时长</th>
              </tr>
            </thead>
            <tbody>
              {closedPositions.map((c) => {
                const maxOi = toNum(c.max_open_interest);
                const closedVol = toNum(c.closed_volume);
                const churn = maxOi > 0 ? closedVol / maxOi : 0;
                return (
                  <tr key={c.lifecycle_id} className="border-b border-[#EBE6DF] last:border-b-0">
                    <td className="py-2.5 px-4 num text-[12px] text-[#3D3D3A]">{fmtUtc8(c.closed_at)}</td>
                    <td className="py-2.5 px-3">
                      <div className="flex items-center gap-1.5">
                        <DirectionBadge side={c.position_side} />
                        <span className="num text-[12.5px] font-medium text-[#141413]">{c.symbol}</span>
                        <span className="num text-[11px] text-[#6C6A64]">{c.leverage}x</span>
                      </div>
                    </td>
                    <td className="py-2.5 px-3 text-right num text-[12px] text-[#3D3D3A]">
                      {fmtPrice(c.avg_cost)} → {fmtPrice(c.avg_close_price)}
                    </td>
                    <td className="py-2.5 px-3 text-right num text-[12px] text-[#3D3D3A]">
                      <div>
                        {fmtQty(maxOi)}
                        {churn > 1.25 ? (
                          <span className="text-[10.5px] text-[#8E8B82] ml-1" title="累计成交量 / 最大持仓">
                            ({churn.toFixed(1)}×)
                          </span>
                        ) : null}
                      </div>
                      {churn > 1.01 ? (
                        <div className="text-[10.5px] text-[#8E8B82]">成交 {fmtQty(closedVol)}</div>
                      ) : null}
                    </td>
                    <td className="py-2.5 px-3 text-right">
                      <div className={`num text-[12.5px] font-medium ${pnlColor(c.realized_pnl)}`}>
                        {fmtUsd(c.realized_pnl, { signed: true })}
                      </div>
                      <div className={`num text-[11px] ${pnlColor(c.roi_pct)}`}>{fmtPct(c.roi_pct, { signed: true })}</div>
                    </td>
                    <td className="py-2.5 px-3 text-right num text-[11.5px]">
                      {c.mfe_pct !== null && c.mae_pct !== null ? (
                        <div>
                          <span className="text-[#228B67]">+{Math.abs(toNum(c.mfe_pct)).toFixed(1)}%</span>
                          <span className="text-[#8E8B82] mx-1">/</span>
                          <span className="text-[#C64545]">-{Math.abs(toNum(c.mae_pct)).toFixed(1)}%</span>
                        </div>
                      ) : c.source === 'binance_no_kline' || c.source === 'binance_short' ? (
                        <span className="text-[#8E8B82]">—</span>
                      ) : (
                        <span className="text-[#8E8B82]">回补中</span>
                      )}
                    </td>
                    <td className="py-2.5 px-4 text-right num text-[12px] text-[#6C6A64]">
                      {fmtHoldDuration(c.opened_at, c.closed_at)}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
        )
      ) : (transfers?.items ?? []).length === 0 ? (
        <div className="p-8 text-center text-[13px] text-[#8E8B82]">暂无出入金台账记录</div>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-left border-collapse min-w-[780px]">
            <thead>
              <tr className="border-b border-[#E6DFD8] bg-[#FAF9F5] text-[11.5px] font-medium text-[#6C6A64]">
                <th className="py-2.5 px-4">时间 ({tzLabel})</th>
                <th className="py-2.5 px-3">方向</th>
                <th className="py-2.5 px-3 text-right">金额</th>
                <th className="py-2.5 px-3 text-right">划转前权益 / 占比</th>
                <th className="py-2.5 px-3 text-right">当时持仓浮盈亏</th>
                <th className="py-2.5 px-4">上下文标记</th>
              </tr>
            </thead>
            <tbody>
              {(transfers?.items ?? []).map((tr) => (
                <tr key={tr.id} className="border-b border-[#EBE6DF] last:border-b-0">
                  <td className="py-2.5 px-4 num text-[12px] text-[#3D3D3A]">{fmtUtc8(tr.occurred_at)}</td>
                  <td className="py-2.5 px-3">
                    <span
                      className={`inline-flex rounded-[6px] px-2 py-0.5 text-[11px] font-medium border ${
                        tr.direction === 'DEPOSIT'
                          ? 'bg-[#E4F5EE] border-[#B8E3D3] text-[#1D7455]'
                          : 'bg-[#FAEAEA] border-[#EFC6C6] text-[#C64545]'
                      }`}
                    >
                      {tr.direction === 'DEPOSIT' ? '转入' : '转出'}
                    </span>
                  </td>
                  <td className={`py-2.5 px-3 text-right num text-[13px] font-medium ${tr.direction === 'DEPOSIT' ? 'text-[#228B67]' : 'text-[#C64545]'}`}>
                    {tr.direction === 'DEPOSIT' ? '+' : '-'}
                    {toNum(tr.amount).toLocaleString('en-US', { maximumFractionDigits: 2 })} {tr.coin}
                  </td>
                  <td className="py-2.5 px-3 text-right num text-[12px] text-[#3D3D3A]">
                    {tr.equity_before ? fmtUsd(tr.equity_before) : '—'}
                    {tr.equity_ratio_pct ? <span className="text-[#8E8B82] ml-1">({fmtPct(tr.equity_ratio_pct)})</span> : null}
                  </td>
                  <td className={`py-2.5 px-3 text-right num text-[12px] ${pnlColor(tr.in_position_flag ? tr.floating_pnl_at_time : null)}`}>
                    {tr.in_position_flag && tr.floating_pnl_at_time !== null ? fmtUsd(tr.floating_pnl_at_time, { signed: true }) : '—'}
                  </td>
                  <td className="py-2.5 px-4">
                    <div className="flex flex-wrap gap-1">
                      {tr.context_tags.map((tag) => (
                        <ContextTag key={tag} label={tag} />
                      ))}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {subTab === 'orders' && orders && orders.total > orders.page_size ? (
        <div className="px-4 py-2.5 bg-[#FAF9F5] border-t border-[#EBE6DF] flex items-center justify-between text-[12px]">
          <span className="num text-[#6C6A64]">
            第 {page} 页 / 共 {Math.ceil(orders.total / orders.page_size)} 页（共 {orders.total} 笔）
          </span>
          <div className="flex gap-2">
            <button type="button" disabled={page <= 1} onClick={() => onPageChange(page - 1)} className="btn-secondary h-[28px] text-[12px]">
              上一页
            </button>
            <button
              type="button"
              disabled={page * orders.page_size >= orders.total}
              onClick={() => onPageChange(page + 1)}
              className="btn-secondary h-[28px] text-[12px]"
            >
              下一页
            </button>
          </div>
        </div>
      ) : null}

      {subTab === 'transfers' && transfers && transfers.total > transfers.page_size ? (
        <div className="px-4 py-2.5 bg-[#FAF9F5] border-t border-[#EBE6DF] flex items-center justify-between text-[12px]">
          <span className="num text-[#6C6A64]">
            第 {trPage} 页 / 共 {Math.ceil(transfers.total / transfers.page_size)} 页（共 {transfers.total} 笔）
          </span>
          <div className="flex gap-2">
            <button type="button" disabled={trPage <= 1} onClick={() => onTrPageChange(trPage - 1)} className="btn-secondary h-[28px] text-[12px]">
              上一页
            </button>
            <button
              type="button"
              disabled={trPage * transfers.page_size >= transfers.total}
              onClick={() => onTrPageChange(trPage + 1)}
              className="btn-secondary h-[28px] text-[12px]"
            >
              下一页
            </button>
          </div>
        </div>
      ) : null}
    </section>
  );
}

import { useMemo, useState } from 'react';
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  ArrowLeft,
  BellOff,
  ExternalLink,
  Pause,
  Play,
  RefreshCw,
  Trash2,
  Volume2,
} from 'lucide-react';
import { api } from '../api/client';
import { performanceRanges, type PerformanceRange } from '../api/types';
import type { AnalyticsData, EquityCashflow, OverrideState, Topic } from '../api/types';
import { StatusPill } from '../components/Badges';
import { KpiCard } from '../components/KpiCard';
import { SubscriptionMatrix } from '../components/SubscriptionMatrix';
import { CohortChart } from '../components/charts/CohortChart';
import { DualEquityChart } from '../components/charts/DualEquityChart';
import { EntryHourChart } from '../components/charts/EntryHourChart';
import { MfeMaeChart } from '../components/charts/MfeMaeChart';
import { SymbolPnlChart } from '../components/charts/SymbolPnlChart';
import { PositionsPanel } from '../components/trader/PositionsPanel';
import { TradeRecordsSection } from '../components/trader/TradeRecordsSection';
import { useLivePrices } from '../hooks/useLivePrices';
import {
  fmtDaysRunning,
  fmtDecimal,
  fmtPct,
  fmtUsd,
  fmtUtc8,
  getSystemTimeZone,
  getTzLabel,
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
  const [range, setRange] = useState<PerformanceRange>('30D');
  const [tradeSubTab, setTradeSubTab] = useState<'orders' | 'closed' | 'transfers'>('orders');
  const [ordSymbol, setOrdSymbol] = useState('');
  const [ordSide, setOrdSide] = useState('');
  const [ordFold, setOrdFold] = useState(false);
  const [ordPage, setOrdPage] = useState(1);
  const [trDir, setTrDir] = useState<string>('');
  const [trPage, setTrPage] = useState(1);
  const [deleteError, setDeleteError] = useState<string | null>(null);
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
    traderId,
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
    queryKey: ['trader-analytics', traderId, range, sysTz],
    queryFn: () => api.getAnalytics(traderId, range, sysTz),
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
      setDeleteError(null);
      for (const prefix of [
        'trader',
        'trader-equity',
        'trader-analytics',
        'trader-transfers',
        'trader-orders',
        'trader-closed-positions',
        'trader-risk-history',
        'trader-matrix',
        'trader-rules',
      ]) {
        qc.removeQueries({ queryKey: [prefix, traderId] });
      }
      void qc.invalidateQueries({ queryKey: ['traders'] });
      void qc.invalidateQueries({ queryKey: ['feed'] });
      void qc.invalidateQueries({ queryKey: ['discover'] });
      void qc.invalidateQueries({ queryKey: ['discover-preview'] });
      navigate('/');
    },
    onError: (err) => setDeleteError(err instanceof Error ? err.message : '删除失败'),
  });

  const handleUnfollow = () => {
    if (!trader) return;
    if (window.confirm(`确认删除「${trader.nickname}」并清空其全部关联数据（持仓、成交、出入金、动态与告警）吗？`)) {
      unfollow.mutate();
    }
  };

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
                href={`https://www.binance.com/copy-trading/lead-details/${trader.portfolio_id}?timeRange=${range}`}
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
            <button
              type="button"
              disabled={unfollow.isPending}
              onClick={handleUnfollow}
              className="btn-secondary text-[#C64545] border-[#EFC6C6] hover:bg-[#FAEAEA] disabled:opacity-50"
            >
              <Trash2 className="h-3.5 w-3.5" strokeWidth={1.5} />
              {unfollow.isPending ? '删除中...' : '删除'}
            </button>
          </div>
        </div>
        {deleteError ? (
          <div className="mt-3 rounded-[10px] bg-[#FAEAEA] border border-[#EFC6C6] px-4 py-2.5 text-[13px] text-[#C64545] flex items-center justify-between gap-2">
            <span>删除失败：{deleteError}</span>
            <button type="button" onClick={() => setDeleteError(null)} className="text-[12px] underline cursor-pointer">
              关闭
            </button>
          </div>
        ) : null}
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

      {tab === 'positions' && (
        <PositionsPanel
          positions={livePrices?.positions ?? trader.positions}
          equity={toNum(livePrices?.equity ?? trader.estimated_balance)}
          live={livePrices}
          tzLabel={tzLabel}
        />
      )}

      {/* Shared 4 Forensic KPIs + Dual Chart for Tabs 1 & 2 */}
      {tab === 'positions' || tab === 'analytics' ? (
        <ForensicTopSection
          analytics={analytics}
          equity={equity}
          range={range}
          onRangeChange={setRange}
        />
      ) : null}

      {tab === 'positions' ? (
        <div className="space-y-5">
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
              按 {range} 内已确认平仓的合约汇总。
            </p>
            <div className="mt-3">
              <SymbolPnlChart rows={analytics.symbol_pnl} />
            </div>
          </section>

          {/* 2. Surviving Copier Cohorts */}
          <section className="surface-card p-4">
            <div className="flex items-start justify-between gap-2">
              <div>
                <div className="text-[15px] font-medium text-[#141413]">现存跟单者画像（{range} 内入场）</div>
                <div className="num text-[12px] text-[#6C6A64] mt-0.5">
                  已观测 {analytics.copyist_cohorts.total_copiers} · 现存 {analytics.copyist_cohorts.active_copiers} · 已观测离场 {analytics.copyist_cohorts.exited_copiers}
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
            <div className="mt-0.5 mb-2 text-[12px] text-[#6C6A64]">{range} 内平仓 · {analytics.mfe_mae.sample_count} 笔有效样本</div>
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
                  {range} 内开仓且已平仓 {analytics.entry_hours.total_entries} 笔 · 工作日 {analytics.entry_hours.weekday_pct}% · 周末 {analytics.entry_hours.weekend_pct}%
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
                        {fmtDecimal(rh.observed_value)}{rh.unit}
                      </td>
                      <td className="py-2.5 px-3 text-right num text-[12px] text-[#6C6A64]">
                        {fmtDecimal(rh.threshold_value)}{rh.unit}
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
                      触发线 {fmtDecimal(r.trigger_value)}{r.unit}
                      {r.metric === 'underwater_deposit_pct'
                        ? ' · 按单笔判定'
                        : r.metric === 'underwater_hold_hours'
                        ? ' · 翻红/平仓复位'
                        : ` · 恢复线 ${fmtDecimal(r.recover_value)}${r.unit}`}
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
              disabled={unfollow.isPending}
              onClick={handleUnfollow}
              className="btn-secondary text-[#C64545] border-[#EFC6C6] hover:bg-[#FAEAEA] disabled:opacity-50"
            >
              <Trash2 className="h-4 w-4" strokeWidth={1.5} />
              {unfollow.isPending ? '删除中...' : '删除关注并清空数据'}
            </button>
          </div>
        </div>
      ) : null}
    </div>
  );
}

function performanceTone(value: string | null) {
  if (value == null) return 'default';
  return toNum(value) >= 0 ? 'profit' : 'loss';
}

function ForensicTopSection({
  analytics,
  equity,
  range,
  onRangeChange,
}: {
  analytics?: AnalyticsData;
  equity?: EquityCashflow;
  range: PerformanceRange;
  onRangeChange: (r: PerformanceRange) => void;
}) {
  const kpis = analytics?.kpis;
  const ratio = toNum(kpis?.in_position_deposit_ratio_pct);
  return (
    <div className="space-y-4">
      {kpis ? <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <KpiCard
          label={`累计 PnL（${range}）`}
          value={fmtUsd(kpis.cumulative_pnl, { signed: true, compact: true })}
          tone={performanceTone(kpis.cumulative_pnl)}
          sub={<span className="num">最大回撤 {fmtPct(kpis.mdd == null ? null : -Math.abs(toNum(kpis.mdd)))}</span>}
        />
        <KpiCard
          label={`币安 ROI（${range}）`}
          value={fmtPct(kpis.displayed_roi, { signed: true, decimals: 2 })}
          tone={performanceTone(kpis.displayed_roi)}
          sub={
            <span className="num">
              隐含分母 {fmtUsd(kpis.implied_denominator, { compact: true })} · 峰值 {fmtUsd(kpis.peak_equity, { compact: true })}
            </span>
          }
        />
        <KpiCard
          label={`持仓中入金占比（${range}）`}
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
          label={`跟单者 PnL（${range}）`}
          value={fmtUsd(kpis.total_copiers_pnl, { signed: true, compact: true })}
          tone={performanceTone(kpis.total_copiers_pnl)}
          sub={kpis.total_copiers_pnl == null ? '等待周期数据同步' : '币安全部跟单者汇总'}
        />
      </div> : <div className="h-28 rounded-[12px] bg-[#EFE9DE] animate-pulse" />}

      <section className="surface-card p-4">
        <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
          <div>
            <div className="text-[15px] font-medium text-[#141413]">
              累计 PnL vs 日末真实余额与每日出入金（日线 · {equity?.timezone || getTzLabel()}）
            </div>
          </div>
          <div className="inline-flex rounded-[8px] border border-[#E6DFD8] bg-[#FAF9F5] p-0.5">
            {performanceRanges.map((r) => (
              <button
                key={r}
                type="button"
                aria-pressed={range === r}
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

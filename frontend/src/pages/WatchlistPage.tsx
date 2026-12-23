import { useState } from 'react';
import { Link } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  BellOff,
  Compass,
  LayoutGrid,
  List,
  Pause,
  Play,
  RefreshCw,
  Trash2,
  Volume2,
} from 'lucide-react';
import { api } from '../api/client';
import type { TraderSummary } from '../api/types';
import { StatusPill, TopicBadge } from '../components/Badges';
import { EventRow } from '../components/EventRow';
import { KpiCard } from '../components/KpiCard';
import { fmtLeverage, fmtPct, fmtRelative, fmtUsd, pnlColor, toNum } from '../lib/format';

export function WatchlistPage() {
  const qc = useQueryClient();
  const [sort, setSort] = useState<'risk' | 'pnl' | 'leverage' | 'recent' | 'pnl30'>('risk');
  const [view, setView] = useState<'table' | 'card'>('table');
  const [deleteError, setDeleteError] = useState<string | null>(null);

  const { data: traders = [], isLoading } = useQuery({
    queryKey: ['traders', sort],
    queryFn: () => api.listTraders(sort),
    refetchInterval: 15_000,
  });

  const { data: feed } = useQuery({
    queryKey: ['feed', { page_size: 12 }],
    queryFn: () => api.listFeed({ page_size: 12 }),
    refetchInterval: 15_000,
  });

  const updateTrader = useMutation({
    mutationFn: ({ id, patch }: { id: string; patch: { paused?: boolean; muted?: boolean } }) =>
      api.updateTrader(id, patch),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['traders'] }),
  });

  const refreshTrader = useMutation({
    mutationFn: (id: string) => api.refreshTrader(id),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['traders'] }),
  });

  const unfollowTrader = useMutation({
    mutationFn: (id: string) => api.unfollowTrader(id),
    onSuccess: (_res, id) => {
      setDeleteError(null);
      for (const prefix of [
        'trader',
        'trader-equity',
        'trader-analytics',
        'trader-transfers',
        'ledger',
        'trader-orders',
        'trader-closed-positions',
        'trader-risk-history',
        'trader-matrix',
        'trader-rules',
      ]) {
        qc.removeQueries({ queryKey: [prefix, id] });
      }
      void qc.invalidateQueries({ queryKey: ['traders'] });
      void qc.invalidateQueries({ queryKey: ['feed'] });
      void qc.invalidateQueries({ queryKey: ['discover'] });
      void qc.invalidateQueries({ queryKey: ['discover-preview'] });
    },
    onError: (err) => setDeleteError(err instanceof Error ? err.message : '删除失败'),
  });

  const handleDelete = (t: TraderSummary) => {
    if (window.confirm(`确认删除「${t.nickname}」并清空其全部关联数据（持仓、成交、出入金、动态与告警）吗？`)) {
      unfollowTrader.mutate(t.id);
    }
  };

  const activeCount = traders.filter((t) => !t.paused).length;
  const staleCount = traders.filter((t) => t.sync_status === 'stale').length;
  const riskCount = traders.filter((t) => t.has_active_risk).length;
  const totalPositions = traders.reduce((acc, t) => acc + t.active_position_count, 0);

  return (
    <div className="space-y-5">
      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-end justify-between gap-3">
        <div>
          <h1 className="text-[28px] md:text-[30px] leading-tight">关注总览</h1>
          <p className="text-[13px] text-[#6C6A64] mt-0.5">
            每个带单组合独立采集一次；异常或限流时保留上次可信仓位，绝不误报平仓。
          </p>
        </div>
        <div className="flex items-center gap-2">
          <select
            value={sort}
            onChange={(e) => setSort(e.target.value as typeof sort)}
            className="input-warm h-[36px] pr-8 text-[12.5px]"
          >
            <option value="risk">按风险与状态排序</option>
            <option value="recent">按最近变动排序</option>
            <option value="pnl">按浮盈亏 / 占本金排序</option>
            <option value="leverage">按实际杠杆排序</option>
            <option value="pnl30">按 30D PnL 排序</option>
          </select>
          <div className="hidden sm:inline-flex rounded-[8px] border border-[#E6DFD8] bg-white p-0.5">
            <button
              type="button"
              onClick={() => setView('table')}
              className={`p-1.5 rounded-[6px] cursor-pointer ${view === 'table' ? 'bg-[#E8E0D2] text-[#141413]' : 'text-[#6C6A64]'}`}
              title="表格视图"
            >
              <List className="h-4 w-4" strokeWidth={1.5} />
            </button>
            <button
              type="button"
              onClick={() => setView('card')}
              className={`p-1.5 rounded-[6px] cursor-pointer ${view === 'card' ? 'bg-[#E8E0D2] text-[#141413]' : 'text-[#6C6A64]'}`}
              title="卡片视图"
            >
              <LayoutGrid className="h-4 w-4" strokeWidth={1.5} />
            </button>
          </div>
          <Link to="/discover" className="btn-primary whitespace-nowrap">
            <Compass className="h-4 w-4" strokeWidth={1.5} />
            添加关注
          </Link>
        </div>
      </div>

      {/* 4 KPI Strip */}
      {deleteError ? (
        <div className="rounded-[10px] bg-[#FAEAEA] border border-[#EFC6C6] px-4 py-2.5 text-[13px] text-[#C64545] flex items-center justify-between gap-2">
          <span>删除失败：{deleteError}</span>
          <button type="button" onClick={() => setDeleteError(null)} className="text-[12px] underline cursor-pointer">
            关闭
          </button>
        </div>
      ) : null}
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <KpiCard
          label="监控中组合"
          value={String(activeCount)}
          sub={<span>共关注 <span className="num text-[#141413]">{traders.length}</span> 位交易员</span>}
        />
        <KpiCard
          label="活跃持仓总数"
          value={String(totalPositions)}
          sub="多空双向分别独立追踪"
        />
        <KpiCard
          label="触发风险组合"
          value={String(riskCount)}
          tone={riskCount > 0 ? 'risk' : 'default'}
          highlight={riskCount > 0}
          sub={riskCount > 0 ? '规则滞回区间内持续关注' : '当前均在安全阈值内'}
        />
        <KpiCard
          label="数据过期组合"
          value={String(staleCount)}
          tone={staleCount > 0 ? 'risk' : 'profit'}
          sub={staleCount > 0 ? '已自动保留上次可信状态' : '全部线路采集正常'}
        />
      </div>

      {/* Main Grid: Watchlist + Desktop Right Dark SSE Stream */}
      <div className="grid grid-cols-1 xl:grid-cols-12 gap-4 items-start">
        <div className="xl:col-span-8 min-w-0">
          {isLoading ? (
            <div className="surface-card p-6 space-y-3">
              {[1, 2, 3].map((i) => (
                <div key={i} className="h-14 rounded-[8px] bg-[#EFE9DE] animate-pulse" />
              ))}
            </div>
          ) : traders.length === 0 ? (
            <div className="surface-card p-10 text-center">
              <div className="font-serif text-[22px] text-[#141413]">尚未关注任何带单组合</div>
              <p className="text-[13px] text-[#6C6A64] mt-1.5 max-w-md mx-auto">
                前往「发现」页输入交易员昵称、19 位组合 ID 或粘贴币安带单链接，预览健康度指标后一键开始监控。
              </p>
              <Link to="/discover" className="btn-primary mt-5">
                <Compass className="h-4 w-4" strokeWidth={1.5} />
                前往发现与关注
              </Link>
            </div>
          ) : view === 'card' ? (
            <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
              {traders.map((t) => (
                <TraderCard
                  key={t.id}
                  trader={t}
                  deleting={unfollowTrader.isPending}
                  onTogglePause={() => updateTrader.mutate({ id: t.id, patch: { paused: !t.paused } })}
                  onToggleMute={() => updateTrader.mutate({ id: t.id, patch: { muted: !t.muted } })}
                  onRefresh={() => refreshTrader.mutate(t.id)}
                  onDelete={() => handleDelete(t)}
                />
              ))}
            </div>
          ) : (
            <>
              {/* Desktop Dense Table */}
              <div className="hidden md:block surface-card overflow-hidden">
                <div className="overflow-x-auto">
                  <table className="w-full text-left border-collapse min-w-[760px]">
                    <thead>
                      <tr className="bg-[#F5F0E8] border-b border-[#E6DFD8] text-[11.5px] font-medium text-[#6C6A64]">
                        <th className="py-2.5 px-4">交易员 / 状态</th>
                        <th className="py-2.5 px-3 text-right">估算权益</th>
                        <th className="py-2.5 px-3 text-right">浮盈亏 / 占本金</th>
                        <th className="py-2.5 px-3 text-right">实际杠杆 / 持仓补金</th>
                        <th className="py-2.5 px-3">最近变动</th>
                        <th className="py-2.5 px-3">线路</th>
                        <th className="py-2.5 px-3 text-right">操作</th>
                      </tr>
                    </thead>
                    <tbody>
                      {traders.map((t) => {
                        const isStale = t.sync_status === 'stale';
                        const isPaused = t.sync_status === 'paused';
                        const ratioHigh = toNum(t.in_position_deposit_ratio_pct) >= 50;
                        return (
                          <tr
                            key={t.id}
                            className={`border-b border-[#EBE6DF] last:border-b-0 hover:bg-[#FAF9F5] transition-colors ${
                              isStale ? 'border-l-[3px] border-l-[#D48A1E]' : ''
                            } ${isPaused ? 'opacity-60' : ''}`}
                          >
                            <td className="py-3 px-4">
                              <Link to={`/traders/${encodeURIComponent(t.id)}`} className="block group">
                                <div className="flex items-center gap-1.5 flex-wrap">
                                  <span className="text-[14px] font-medium text-[#141413] group-hover:text-[#CC785C]">
                                    {t.nickname}
                                  </span>
                                  <span className="num text-[10px] rounded-[4px] bg-[#EFE9DE] px-1.5 py-0.5 text-[#6C6A64]">
                                    {t.portfolio_type}
                                  </span>
                                  {t.priority === 'S' ? (
                                    <span className="num text-[10px] rounded-[4px] bg-[#F7EAE5] text-[#A9583E] px-1 py-0.5 font-medium">
                                      S
                                    </span>
                                  ) : null}
                                  {!t.position_show ? (
                                    <span className="text-[10px] rounded-[4px] bg-[#FBF1DF] text-[#9E5E0A] px-1 py-0.5">
                                      隐藏持仓
                                    </span>
                                  ) : null}
                                </div>
                                <div className="mt-1 flex items-center gap-1.5 flex-wrap">
                                  <StatusPill status={t.sync_status} lastTrustedAt={t.last_trusted_at} progress={t.backfill_progress} />
                                  {isStale ? (
                                    <span className="text-[10.5px] text-[#9E5E0A]">上次可信状态</span>
                                  ) : null}
                                </div>
                              </Link>
                            </td>
                            <td className="py-3 px-3 text-right">
                              <div className="num text-[13px] font-medium text-[#141413]">
                                {fmtUsd(t.estimated_balance, { compact: true })}
                                {t.equity_status === 'suspect' ? (
                                  <span
                                    className="ml-1 inline-block rounded-[4px] bg-[#FAEAEA] px-1 py-0.5 text-[9.5px] font-medium text-[#C64545]"
                                    title={t.equity_discrepancy ? `权益异常 · 差额 ${fmtUsd(t.equity_discrepancy, { signed: true })}` : '权益异常'}
                                  >
                                    异常
                                  </span>
                                ) : t.equity_status === 'provisional' ? (
                                  <span className="ml-1 inline-block rounded-[4px] bg-[#FBF1DF] px-1 py-0.5 text-[9.5px] font-medium text-[#9E5E0A]">
                                    待校准
                                  </span>
                                ) : null}
                              </div>
                              <div className="num text-[11px] text-[#8E8B82]">
                                {t.active_position_count > 0
                                  ? `${t.principal_estimated ? '估算' : ''}本金 ${fmtUsd(t.round_principal, { compact: true })}`
                                  : `30D ${fmtUsd(t.pnl_30d, { signed: true, compact: true })}`}
                              </div>
                            </td>
                            <td className={`py-3 px-3 text-right ${isStale ? 'opacity-75' : ''}`}>
                              <div className={`num text-[13px] font-medium ${pnlColor(t.floating_pnl)}`}>
                                {fmtUsd(t.floating_pnl, { signed: true, compact: true })}
                              </div>
                              <div className="num text-[11px] text-[#8E8B82]">
                                {fmtPct(t.floating_pnl_pct, { signed: true, decimals: 2 })} · {t.active_position_count} 仓{!t.position_show && t.active_position_count > 0 ? ' (推算)' : ''}
                              </div>
                            </td>
                            <td className="py-3 px-3 text-right">
                              <div className={`num text-[13px] font-medium ${toNum(t.nominal_leverage) >= 5 ? 'text-[#B87414]' : 'text-[#141413]'}`}>
                                {fmtLeverage(t.nominal_leverage)}
                              </div>
                              <div className={`num text-[11px] ${ratioHigh ? 'text-[#C64545] font-medium' : 'text-[#8E8B82]'}`}>
                                补金 {fmtPct(t.in_position_deposit_ratio_pct)}
                              </div>
                            </td>
                            <td className="py-3 px-3 max-w-[200px]">
                              {t.recent_event_title ? (
                                <Link to={`/traders/${encodeURIComponent(t.id)}`} className="block">
                                  <div className="text-[12.5px] text-[#252523] truncate">{t.recent_event_title}</div>
                                  <div className="mt-0.5 flex items-center gap-1 flex-wrap">
                                    {t.recent_event_topics.slice(0, 2).map((tp) => (
                                      <TopicBadge key={tp} topic={tp} />
                                    ))}
                                    <span className="num text-[10.5px] text-[#8E8B82]">{fmtRelative(t.recent_event_at)}</span>
                                  </div>
                                </Link>
                              ) : (
                                <span className="text-[12px] text-[#8E8B82]">暂无实时动态</span>
                              )}
                            </td>
                            <td className="py-3 px-3 whitespace-nowrap">
                              <div className="text-[12px] text-[#3D3D3A]">{t.active_proxy_name}</div>
                              <div className="num text-[10.5px] text-[#8E8B82]">
                                {t.active_proxy_latency_ms !== null ? `${t.active_proxy_latency_ms}ms` : '—'} · {t.poll_interval_seconds}s
                              </div>
                            </td>
                            <td className="py-3 px-3 text-right whitespace-nowrap">
                              <div className="inline-flex items-center gap-1">
                                <button
                                  type="button"
                                  onClick={() => refreshTrader.mutate(t.id)}
                                  title="立即刷新"
                                  className="p-1.5 rounded-[6px] text-[#6C6A64] hover:bg-[#EFE9DE] hover:text-[#141413] cursor-pointer"
                                >
                                  <RefreshCw className="h-3.5 w-3.5" strokeWidth={1.5} />
                                </button>
                                <button
                                  type="button"
                                  onClick={() => updateTrader.mutate({ id: t.id, patch: { muted: !t.muted } })}
                                  title={t.muted ? '取消静音' : '静音'}
                                  className={`p-1.5 rounded-[6px] cursor-pointer ${
                                    t.muted ? 'bg-[#FBF1DF] text-[#9E5E0A]' : 'text-[#6C6A64] hover:bg-[#EFE9DE]'
                                  }`}
                                >
                                  {t.muted ? <BellOff className="h-3.5 w-3.5" strokeWidth={1.5} /> : <Volume2 className="h-3.5 w-3.5" strokeWidth={1.5} />}
                                </button>
                                <button
                                  type="button"
                                  onClick={() => updateTrader.mutate({ id: t.id, patch: { paused: !t.paused } })}
                                  title={t.paused ? '恢复监控' : '暂停监控'}
                                  className="p-1.5 rounded-[6px] text-[#6C6A64] hover:bg-[#EFE9DE] hover:text-[#141413] cursor-pointer"
                                >
                                  {t.paused ? <Play className="h-3.5 w-3.5" strokeWidth={1.5} /> : <Pause className="h-3.5 w-3.5" strokeWidth={1.5} />}
                                </button>
                                <button
                                  type="button"
                                  disabled={unfollowTrader.isPending}
                                  onClick={() => handleDelete(t)}
                                  title="删除关注及关联数据"
                                  aria-label={`删除 ${t.nickname}`}
                                  className="p-1.5 rounded-[6px] text-[#8E8B82] hover:bg-[#FAEAEA] hover:text-[#C64545] disabled:opacity-50 cursor-pointer"
                                >
                                  <Trash2 className="h-3.5 w-3.5" strokeWidth={1.5} />
                                </button>
                              </div>
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              </div>

              {/* Mobile Single-Column Cards */}
              <div className="md:hidden space-y-3">
                {traders.map((t) => (
                  <TraderCard
                    key={t.id}
                    trader={t}
                    deleting={unfollowTrader.isPending}
                    onTogglePause={() => updateTrader.mutate({ id: t.id, patch: { paused: !t.paused } })}
                    onToggleMute={() => updateTrader.mutate({ id: t.id, patch: { muted: !t.muted } })}
                    onRefresh={() => refreshTrader.mutate(t.id)}
                    onDelete={() => handleDelete(t)}
                  />
                ))}
              </div>
            </>
          )}
        </div>

        {/* Desktop Right Selective Obsidian Dark Live SSE Alert Stream */}
        <aside className="xl:col-span-4 surface-obsidian overflow-hidden">
          <div className="px-4 py-3 border-b border-[#252320] flex items-center justify-between">
            <div className="flex items-center gap-2">
              <span className="h-2 w-2 rounded-full bg-[#CC785C] animate-pulse-dot" />
              <span className="text-[13.5px] font-medium text-[#FAF9F5]">实时 SSE 动态流</span>
            </div>
            <Link to="/feed" className="text-[11.5px] text-[#CC785C] hover:underline">
              全部动态
            </Link>
          </div>
          <div className="max-h-[580px] overflow-y-auto">
            {(feed?.items ?? []).length === 0 ? (
              <div className="p-6 text-center text-[12.5px] text-[#8E8B82]">
                暂无动态事件，关注组合后的新变化将实时推送至此。
              </div>
            ) : (
              (feed?.items ?? []).map((ev) => (
                <EventRow key={ev.id} event={ev} dark compact linkToLanding />
              ))
            )}
          </div>
        </aside>
      </div>
    </div>
  );
}

function TraderCard({
  trader: t,
  deleting,
  onTogglePause,
  onToggleMute,
  onRefresh,
  onDelete,
}: {
  trader: TraderSummary;
  deleting: boolean;
  onTogglePause: () => void;
  onToggleMute: () => void;
  onRefresh: () => void;
  onDelete: () => void;
}) {
  const isStale = t.sync_status === 'stale';
  const isPaused = t.sync_status === 'paused';
  return (
    <div
      className={`surface-card p-4 ${isStale ? 'border-l-[3px] border-l-[#D48A1E]' : ''} ${
        isPaused ? 'opacity-65' : ''
      }`}
    >
      <div className="flex items-start justify-between gap-2">
        <Link to={`/traders/${encodeURIComponent(t.id)}`} className="min-w-0">
          <div className="flex items-center gap-1.5 flex-wrap">
            <span className="text-[15px] font-medium text-[#141413] truncate">{t.nickname}</span>
            <span className="num text-[10px] rounded-[4px] bg-[#EFE9DE] px-1.5 py-0.5 text-[#6C6A64]">
              {t.portfolio_type}
            </span>
          </div>
          <div className="mt-1">
            <StatusPill status={t.sync_status} lastTrustedAt={t.last_trusted_at} progress={t.backfill_progress} />
          </div>
        </Link>
        <div className="flex items-center gap-1">
          <button type="button" onClick={onRefresh} className="p-2 rounded-[8px] border border-[#E6DFD8] text-[#6C6A64] cursor-pointer">
            <RefreshCw className="h-3.5 w-3.5" strokeWidth={1.5} />
          </button>
          <button type="button" onClick={onToggleMute} className="p-2 rounded-[8px] border border-[#E6DFD8] text-[#6C6A64] cursor-pointer">
            {t.muted ? <BellOff className="h-3.5 w-3.5 text-[#9E5E0A]" strokeWidth={1.5} /> : <Volume2 className="h-3.5 w-3.5" strokeWidth={1.5} />}
          </button>
          <button type="button" onClick={onTogglePause} className="p-2 rounded-[8px] border border-[#E6DFD8] text-[#6C6A64] cursor-pointer">
            {t.paused ? <Play className="h-3.5 w-3.5" strokeWidth={1.5} /> : <Pause className="h-3.5 w-3.5" strokeWidth={1.5} />}
          </button>
          <button
            type="button"
            disabled={deleting}
            onClick={onDelete}
            title="删除关注及关联数据"
            aria-label={`删除 ${t.nickname}`}
            className="p-2 rounded-[8px] border border-[#EFC6C6] text-[#C64545] hover:bg-[#FAEAEA] disabled:opacity-50 cursor-pointer"
          >
            <Trash2 className="h-3.5 w-3.5" strokeWidth={1.5} />
          </button>
        </div>
      </div>

      <Link to={`/traders/${encodeURIComponent(t.id)}`} className="grid grid-cols-3 gap-2 mt-3.5 pt-3 border-t border-[#EBE6DF]">
        <div>
          <div className="text-[11px] text-[#8E8B82]">估算权益</div>
          <div className="num text-[13.5px] font-medium text-[#141413] mt-0.5">{fmtUsd(t.estimated_balance, { compact: true })}</div>
          {t.active_position_count > 0 && <div className="num text-[11px] text-[#6C6A64]">{t.principal_estimated ? '估算' : ''}本金 {fmtUsd(t.round_principal, { compact: true })}</div>}
        </div>
        <div>
          <div className="text-[11px] text-[#8E8B82]">浮盈亏 / 占本金</div>
          <div className={`num text-[13.5px] font-medium mt-0.5 ${pnlColor(t.floating_pnl)}`}>{fmtUsd(t.floating_pnl, { signed: true, compact: true })}</div>
          <div className="num text-[11px] text-[#6C6A64]">{fmtPct(t.floating_pnl_pct, { signed: true, decimals: 2 })}</div>
        </div>
        <div>
          <div className="text-[11px] text-[#8E8B82]">实际杠杆 / 补金</div>
          <div className="num text-[13px] text-[#141413] mt-0.5">
            {fmtLeverage(t.nominal_leverage)} · {fmtPct(t.in_position_deposit_ratio_pct, { decimals: 0 })}
          </div>
        </div>
      </Link>
    </div>
  );
}

import { useState, type FormEvent } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Check, ChevronDown, ChevronUp, Plus, Search, Trash2 } from 'lucide-react';
import { api } from '../api/client';
import { Sparkline } from '../components/charts/Sparkline';
import { fmtPct, fmtUsd, fmtUtc8, pnlColor, toNum } from '../lib/format';

export function DiscoverPage() {
  const navigate = useNavigate();
  const qc = useQueryClient();
  const [input, setInput] = useState('');
  const [query, setQuery] = useState('');
  const [timeRange, setTimeRange] = useState('30D');
  const [sort, setSort] = useState('ROI');
  const [portfolioType, setPortfolioType] = useState('ALL');
  const [hideFull, setHideFull] = useState(false);
  const [searchProxyId, setSearchProxyId] = useState('');
  const [selectedPid, setSelectedPid] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  // Advanced follow settings
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [priority, setPriority] = useState<'S' | 'A'>('A');
  const [pollInterval, setPollInterval] = useState(15);
  const [transferInterval, setTransferInterval] = useState(30);
  const [historyInterval, setHistoryInterval] = useState(60);
  const [equityInterval, setEquityInterval] = useState(300);
  const [primaryProxyId, setPrimaryProxyId] = useState('DIRECT');

  const { data: proxies = [] } = useQuery({
    queryKey: ['proxies'],
    queryFn: api.listProxies,
  });

  const { data: search, isLoading, error } = useQuery({
    queryKey: ['discover', { query, timeRange, sort, portfolioType, hideFull, searchProxyId }],
    queryFn: () =>
      api.searchDiscover({
        q: query,
        time_range: timeRange,
        sort,
        portfolio_type: portfolioType,
        hide_full: hideFull,
        proxy_id: searchProxyId || undefined,
      }),
    retry: false,
  });

  const activePid = selectedPid ?? search?.items?.[0]?.portfolio_id ?? null;

  const { data: preview, isLoading: previewLoading } = useQuery({
    queryKey: ['discover-preview', activePid, searchProxyId],
    queryFn: () => api.previewDiscover(activePid!, searchProxyId || undefined),
    enabled: Boolean(activePid),
    retry: false,
  });

  const follow = useMutation({
    mutationFn: (pid: string) =>
      api.followTrader({
        portfolio_id: pid,
        priority,
        poll_interval_seconds: pollInterval,
        transfer_interval_seconds: transferInterval,
        history_interval_seconds: historyInterval,
        equity_interval_seconds: equityInterval,
        primary_proxy_id: primaryProxyId,
      }),
    onSuccess: (created) => {
      setActionError(null);
      void qc.invalidateQueries({ queryKey: ['traders'] });
      void qc.invalidateQueries({ queryKey: ['discover'] });
      void qc.invalidateQueries({ queryKey: ['discover-preview', created.portfolio_id] });
      navigate(`/traders/${encodeURIComponent(created.id)}`);
    },
    onError: (err) => setActionError(err instanceof Error ? err.message : '关注失败'),
  });

  const unfollow = useMutation({
    mutationFn: (pid: string) => api.unfollowTrader(`binance:${pid}`),
    onSuccess: (_res, pid) => {
      setActionError(null);
      const id = `binance:${pid}`;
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
        qc.removeQueries({ queryKey: [prefix, id] });
      }
      void qc.invalidateQueries({ queryKey: ['traders'] });
      void qc.invalidateQueries({ queryKey: ['feed'] });
      void qc.invalidateQueries({ queryKey: ['discover'] });
      void qc.invalidateQueries({ queryKey: ['discover-preview', pid] });
    },
    onError: (err) => setActionError(err instanceof Error ? err.message : '删除失败'),
  });

  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    setSelectedPid(null);
    setQuery(input.trim());
  };

  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-[28px] md:text-[30px] leading-tight">发现与关注</h1>
        <p className="text-[13px] text-[#6C6A64] mt-0.5">
          输入交易员昵称、19 位组合 ID 或直接粘贴币安带单链接；预览持仓中入金占比等健康度指标后再决定关注。
        </p>
      </div>

      {/* 3-in-1 Search & Filter Bar */}
      <form onSubmit={onSubmit} className="surface-card p-3.5 flex flex-wrap items-center gap-2">
        <div className="relative flex-1 min-w-[240px]">
          <Search className="h-4 w-4 text-[#8E8B82] absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" strokeWidth={1.5} />
          <input
            type="text"
            value={input}
            onChange={(e) => setInput(e.target.value)}
            placeholder="搜索昵称 / 19 位组合 ID / https://www.binance.com/copy-trading/lead-details/..."
            className="input-warm w-full pl-9"
          />
        </div>
        <select value={timeRange} onChange={(e) => setTimeRange(e.target.value)} className="input-warm text-[12.5px]">
          <option value="7D">近 7D</option>
          <option value="30D">近 30D</option>
          <option value="90D">近 90D</option>
        </select>
        <select value={sort} onChange={(e) => setSort(e.target.value)} className="input-warm text-[12.5px]">
          <option value="ROI">按 ROI</option>
          <option value="PNL">按 PnL</option>
          <option value="AUM">按 AUM</option>
          <option value="MDD">按回撤</option>
        </select>
        <select value={portfolioType} onChange={(e) => setPortfolioType(e.target.value)} className="input-warm text-[12.5px]">
          <option value="ALL">全部类型</option>
          <option value="PUBLIC">公开带单</option>
          <option value="SIGNAL">SIGNAL 信号</option>
        </select>
        {proxies.length > 1 ? (
          <select
            value={searchProxyId}
            onChange={(e) => setSearchProxyId(e.target.value)}
            className="input-warm text-[12.5px]"
            title="查询代理线路"
          >
            <option value="">自动线路</option>
            {proxies.map((p) => (
              <option key={p.id} value={p.id}>{p.name}</option>
            ))}
          </select>
        ) : null}
        <label className="inline-flex items-center gap-1.5 text-[12.5px] text-[#3D3D3A] px-2 cursor-pointer">
          <input type="checkbox" checked={hideFull} onChange={(e) => setHideFull(e.target.checked)} className="accent-[#CC785C]" />
          隐藏满员
        </label>
        <button type="submit" className="btn-primary">
          搜索
        </button>
      </form>

      {error ? (
        <div className="rounded-[10px] bg-[#FAEAEA] border border-[#EFC6C6] px-4 py-3 text-[13px] text-[#C64545]">
          {error instanceof Error ? error.message : '搜索币安失败'}
        </div>
      ) : null}

      {/* Main Split: Candidate Table + Preview Panel */}
      <div className="grid grid-cols-1 xl:grid-cols-12 gap-4 items-start">
        <div className="xl:col-span-7 surface-card overflow-hidden">
          {isLoading ? (
            <div className="p-5 space-y-2.5">
              {[1, 2, 3, 4, 5].map((i) => (
                <div key={i} className="h-12 rounded-[8px] bg-[#EFE9DE] animate-pulse" />
              ))}
            </div>
          ) : (search?.items ?? []).length === 0 ? (
            <div className="p-10 text-center text-[13px] text-[#8E8B82]">
              未找到匹配的带单组合，请尝试粘贴 19 位组合 ID 或调整筛选条件。
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left border-collapse min-w-[540px]">
                <thead>
                  <tr className="bg-[#F5F0E8] border-b border-[#E6DFD8] text-[11.5px] font-medium text-[#6C6A64]">
                    <th className="py-2.5 px-4 whitespace-nowrap">交易员</th>
                    <th className="py-2.5 px-3 text-right whitespace-nowrap">ROI / PnL</th>
                    <th className="py-2.5 px-3 text-right whitespace-nowrap">MDD / 胜率</th>
                    <th className="py-2.5 px-3 text-right whitespace-nowrap">跟单人数</th>
                    <th className="py-2.5 px-3 text-right whitespace-nowrap">曲线</th>
                  </tr>
                </thead>
                <tbody>
                  {(search?.items ?? []).map((item) => {
                    const selected = item.portfolio_id === activePid;
                    return (
                      <tr
                        key={item.portfolio_id}
                        onClick={() => setSelectedPid(item.portfolio_id)}
                        className={`border-b border-[#EBE6DF] last:border-b-0 cursor-pointer transition-colors ${
                          selected ? 'bg-[#F5F0E8]' : 'hover:bg-[#FAF9F5]'
                        }`}
                      >
                        <td className="py-2.5 px-4">
                          <div className="flex items-center gap-1.5">
                            <span className="text-[13.5px] font-medium text-[#141413] truncate max-w-[160px]">
                              {item.nickname}
                            </span>
                            <span className="num text-[10px] rounded-[4px] bg-[#EFE9DE] px-1.5 py-0.5 text-[#6C6A64]">
                              {item.portfolio_type}
                            </span>
                            {item.already_followed ? (
                              <span className="text-[10px] rounded-[4px] bg-[#E4F5EE] text-[#1D7455] px-1.5 py-0.5">
                                已关注
                              </span>
                            ) : null}
                          </div>
                          <div className="num text-[10.5px] text-[#8E8B82] mt-0.5">
                            AUM {fmtUsd(item.copy_aum, { compact: true })}
                          </div>
                        </td>
                        <td className="py-2.5 px-3 text-right">
                          <div className={`num text-[13px] font-medium ${pnlColor(item.roi)}`}>
                            {fmtPct(item.roi, { signed: true })}
                          </div>
                          <div className={`num text-[11px] ${pnlColor(item.pnl)}`}>
                            {fmtUsd(item.pnl, { signed: true, compact: true })}
                          </div>
                        </td>
                        <td className="py-2.5 px-3 text-right">
                          <div className="num text-[12px] text-[#C64545]">-{toNum(item.mdd).toFixed(1)}%</div>
                          <div className="num text-[11px] text-[#6C6A64]">{toNum(item.win_rate).toFixed(1)}%</div>
                        </td>
                        <td className="py-2.5 px-3 text-right num text-[12px] text-[#3D3D3A]">
                          {item.current_copy_count}/{item.max_copy_count}
                        </td>
                        <td className="py-2.5 px-3 text-right">
                          <div className="inline-block">
                            <Sparkline items={item.chart_items} />
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>

        {/* Right Quick-Forensic Preview Panel */}
        <aside className="xl:col-span-5 surface-card p-5 space-y-4">
          {!activePid ? (
            <div className="py-12 text-center text-[13px] text-[#8E8B82]">选择左侧候选组合预览取证健康度</div>
          ) : previewLoading || !preview ? (
            <div className="space-y-3">
              <div className="h-8 w-40 rounded bg-[#EFE9DE] animate-pulse" />
              <div className="h-24 rounded-[10px] bg-[#EFE9DE] animate-pulse" />
              <div className="h-32 rounded-[10px] bg-[#EFE9DE] animate-pulse" />
            </div>
          ) : (
            <>
              <div>
                <div className="flex items-center justify-between gap-2">
                  <h2 className="font-serif text-[24px] font-medium text-[#141413] leading-tight">
                    {preview.candidate.nickname}
                  </h2>
                  <span className="num text-[11px] rounded-[6px] bg-[#EFE9DE] px-2 py-0.5 text-[#3D3D3A]">
                    {preview.candidate.portfolio_type}
                  </span>
                </div>
                <div className="num text-[11.5px] text-[#8E8B82] mt-1">
                  ID {preview.candidate.portfolio_id} · {preview.position_show ? '公开持仓' : '隐藏持仓'} · 历史关闭 {preview.close_lead_count}
                </div>
              </div>

              {/* Health Metrics including 持仓中入金占比 */}
              <div className="grid grid-cols-2 gap-2.5">
                <div className="rounded-[10px] bg-[#FAF9F5] border border-[#E6DFD8] p-3">
                  <div className="text-[11px] text-[#6C6A64]">30D PnL / ROI</div>
                  <div className={`num text-[16px] font-medium mt-0.5 ${pnlColor(preview.candidate.pnl)}`}>
                    {fmtUsd(preview.candidate.pnl, { signed: true, compact: true })}
                  </div>
                  <div className="num text-[11.5px] text-[#6C6A64]">{fmtPct(preview.candidate.roi, { signed: true })}</div>
                </div>
                <div
                  className={`rounded-[10px] border p-3 ${
                    toNum(preview.in_position_deposit_ratio_pct) >= 50
                      ? 'bg-[#FBF1DF]/70 border-[#EAD0A2]'
                      : 'bg-[#FAF9F5] border-[#E6DFD8]'
                  }`}
                >
                  <div className="text-[11px] text-[#6C6A64]">持仓中入金占比</div>
                  <div
                    className={`num text-[16px] font-medium mt-0.5 ${
                      toNum(preview.in_position_deposit_ratio_pct) >= 50 ? 'text-[#C64545]' : 'text-[#141413]'
                    }`}
                  >
                    {fmtPct(preview.in_position_deposit_ratio_pct)}
                  </div>
                  <div className="num text-[11px] text-[#6C6A64]">
                    入 {fmtUsd(preview.total_deposit, { compact: true })} / 出 {fmtUsd(preview.total_withdrawal, { compact: true })}
                  </div>
                </div>
                <div className="rounded-[10px] bg-[#FAF9F5] border border-[#E6DFD8] p-3">
                  <div className="text-[11px] text-[#6C6A64]">自有保证金 / AUM</div>
                  <div className="num text-[14px] font-medium text-[#141413] mt-0.5">
                    {fmtUsd(preview.candidate.margin_balance, { compact: true })}
                  </div>
                  <div className="num text-[11px] text-[#6C6A64]">
                    放大倍数 {preview.aum_multiplier ? `${preview.aum_multiplier}x` : '—'}
                  </div>
                </div>
                <div className="rounded-[10px] bg-[#FAF9F5] border border-[#E6DFD8] p-3">
                  <div className="text-[11px] text-[#6C6A64]">跟单者总盈亏</div>
                  <div className={`num text-[14px] font-medium mt-0.5 ${pnlColor(preview.candidate.copier_pnl)}`}>
                    {fmtUsd(preview.candidate.copier_pnl, { signed: true, compact: true })}
                  </div>
                  <div className="num text-[11px] text-[#6C6A64]">分润 {preview.profit_sharing_rate}%</div>
                </div>
              </div>

              {/* Recent Transfers Preview */}
              {preview.recent_transfers.length > 0 ? (
                <div>
                  <div className="text-[12px] font-medium text-[#6C6A64] mb-1.5">近期出入金样本</div>
                  <div className="rounded-[8px] border border-[#EBE6DF] divide-y divide-[#EBE6DF] max-h-[150px] overflow-y-auto">
                    {preview.recent_transfers.slice(0, 6).map((t, idx) => (
                      <div key={idx} className="px-3 py-1.5 flex items-center justify-between text-[12px]">
                        <span className="num text-[#6C6A64]">{fmtUtc8(t.occurred_at)}</span>
                        <span className={`num font-medium ${t.direction === 'DEPOSIT' ? 'text-[#228B67]' : 'text-[#C64545]'}`}>
                          {t.direction === 'DEPOSIT' ? '+' : '-'}
                          {toNum(t.amount).toLocaleString('en-US', { maximumFractionDigits: 0 })} {t.coin}
                        </span>
                      </div>
                    ))}
                  </div>
                </div>
              ) : null}

              {/* Expandable Advanced Settings */}
              <div className="rounded-[10px] bg-[#F5F0E8] border border-[#E6DFD8]">
                <button
                  type="button"
                  onClick={() => setShowAdvanced((v) => !v)}
                  className="w-full px-3.5 py-2.5 flex items-center justify-between text-[12.5px] font-medium text-[#252523] cursor-pointer"
                >
                  <span>高级设置（代理线路与监控频率）</span>
                  {showAdvanced ? <ChevronUp className="h-4 w-4" strokeWidth={1.5} /> : <ChevronDown className="h-4 w-4" strokeWidth={1.5} />}
                </button>
                {showAdvanced ? (
                  <div className="px-3.5 pb-3.5 pt-1 grid grid-cols-2 sm:grid-cols-3 gap-2">
                    <div>
                      <label className="block text-[11px] text-[#6C6A64] mb-1">优先级</label>
                      <select value={priority} onChange={(e) => setPriority(e.target.value as 'S' | 'A')} className="input-warm w-full h-[32px] text-[12px]">
                        <option value="S">S 重点</option>
                        <option value="A">A 常规</option>
                      </select>
                    </div>
                    <div>
                      <label className="block text-[11px] text-[#6C6A64] mb-1">持仓/成交(秒)</label>
                      <select value={pollInterval} onChange={(e) => setPollInterval(Number(e.target.value))} className="input-warm w-full h-[32px] text-[12px] num">
                        {[5, 10, 15, 30, 60].map((s) => (
                          <option key={s} value={s}>{s}s</option>
                        ))}
                      </select>
                    </div>
                    <div>
                      <label className="block text-[11px] text-[#6C6A64] mb-1">出入金(秒)</label>
                      <select value={transferInterval} onChange={(e) => setTransferInterval(Number(e.target.value))} className="input-warm w-full h-[32px] text-[12px] num">
                        {[10, 15, 30, 60].map((s) => (
                          <option key={s} value={s}>{s}s</option>
                        ))}
                      </select>
                    </div>
                    <div>
                      <label className="block text-[11px] text-[#6C6A64] mb-1">仓位历史(秒)</label>
                      <select value={historyInterval} onChange={(e) => setHistoryInterval(Number(e.target.value))} className="input-warm w-full h-[32px] text-[12px] num">
                        {[30, 60, 120, 300].map((s) => (
                          <option key={s} value={s}>{s}s</option>
                        ))}
                      </select>
                    </div>
                    <div>
                      <label className="block text-[11px] text-[#6C6A64] mb-1">权益校准(秒)</label>
                      <select value={equityInterval} onChange={(e) => setEquityInterval(Number(e.target.value))} className="input-warm w-full h-[32px] text-[12px] num">
                        {[60, 300, 600, 1800, 3600].map((s) => (
                          <option key={s} value={s}>{s >= 60 ? `${s / 60}m` : `${s}s`}</option>
                        ))}
                      </select>
                    </div>
                    <div>
                      <label className="block text-[11px] text-[#6C6A64] mb-1">主代理</label>
                      <select value={primaryProxyId} onChange={(e) => setPrimaryProxyId(e.target.value)} className="input-warm w-full h-[32px] text-[12px]">
                        {proxies.map((p) => (
                          <option key={p.id} value={p.id}>{p.name}</option>
                        ))}
                      </select>
                    </div>
                  </div>
                ) : null}
              </div>

              {actionError ? (
                <div className="rounded-[8px] bg-[#FAEAEA] border border-[#EFC6C6] px-3 py-2 text-[12px] text-[#C64545]">
                  {actionError}
                </div>
              ) : null}

              {preview.candidate.already_followed ? (
                <div className="flex items-center gap-2">
                  <Link
                    to={`/traders/${encodeURIComponent(`binance:${preview.candidate.portfolio_id}`)}`}
                    className="btn-secondary flex-1 h-[40px]"
                  >
                    <Check className="h-4 w-4 text-[#228B67]" strokeWidth={1.8} />
                    已关注，查看详情
                  </Link>
                  <button
                    type="button"
                    disabled={unfollow.isPending}
                    onClick={() => {
                      if (window.confirm(`确认删除「${preview.candidate.nickname}」并清空其全部关联数据吗？`)) {
                        unfollow.mutate(preview.candidate.portfolio_id);
                      }
                    }}
                    className="btn-secondary h-[40px] px-3.5 text-[#C64545] border-[#EFC6C6] hover:bg-[#FAEAEA] disabled:opacity-50"
                  >
                    <Trash2 className="h-4 w-4" strokeWidth={1.6} />
                    {unfollow.isPending ? '删除中...' : '删除'}
                  </button>
                </div>
              ) : (
                <button
                  type="button"
                  disabled={follow.isPending}
                  onClick={() => follow.mutate(preview.candidate.portfolio_id)}
                  className="btn-primary w-full h-[40px]"
                >
                  <Plus className="h-4 w-4" strokeWidth={1.8} />
                  {follow.isPending ? '正在加入监控...' : '立即关注'}
                </button>
              )}
              <div className="text-[11px] text-[#8E8B82] text-center">
                默认继承全局订阅（PWA 与 Telegram 私聊默认接收仓位、资金、风险）。
              </div>
            </>
          )}
        </aside>
      </div>
    </div>
  );
}

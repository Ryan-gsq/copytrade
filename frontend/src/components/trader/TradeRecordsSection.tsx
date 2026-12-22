import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { ChevronDown, ChevronRight } from 'lucide-react';
import { api } from '../../api/client';
import type { ActivePosition, ClosedPosition, LedgerEntry, OrderRecord, Round, TransferRecord } from '../../api/types';
import { fmtLeverage, fmtPct, fmtPrice, fmtQty, fmtUsd, fmtUtc8, pnlColor, toNum } from '../../lib/format';
import { ContextTag, DirectionBadge } from '../Badges';
import { EChartBox } from '../charts/EChartBox';

const sections = {
  timeline: '操作与资金',
  trades: '买入 / 卖出成交',
  closed: '历史仓位',
  transfers: '转入 / 转出',
  snapshots: '权益快照',
};
type Section = keyof typeof sections;
const size = 30;
const refresh = 30_000;
const small = 'text-[11.5px] text-[#6C6A64]';
const empty = 'py-7 text-center text-[13px] text-[#6C6A64]';
const control = 'input-warm h-8 text-[12px]';
const details = 'px-4 py-3 text-[12px] bg-[#FAF9F5] border-b border-[#E6DFD8]';
const row = 'flex flex-wrap items-center gap-x-5 gap-y-1 px-4 py-3 border-b border-[#EBE6DF] text-[12.5px] num';

function money(value: string | null | undefined) {
  return <span className={pnlColor(value)}>{fmtUsd(value, { signed: true, decimals: 2 })}</span>;
}

function duration(ms: number) {
  if (ms < 60_000) return Math.floor(ms / 1000) + ' 秒';
  return Math.floor(ms / 3_600_000) + 'h ' + Math.floor(ms / 60_000) % 60 + 'm';
}

function Pages({ page, total, change }: { page: number; total: number; change: (p: number) => void }) {
  if (total <= size && page === 1) return null;
  return (
    <div className="flex items-center justify-between gap-2 bg-[#FAF9F5] px-4 py-2.5 text-[12px]">
      <span className="num">{page} / {Math.max(1, Math.ceil(total / size))} 页 · 共 {total} 条</span>
      <div className="flex gap-2">
        <button className="btn-secondary" disabled={page <= 1} onClick={() => change(page - 1)}>上一页</button>
        <button className="btn-secondary" disabled={page * size >= total} onClick={() => change(page + 1)}>下一页</button>
      </div>
    </div>
  );
}

function EventLink({ id }: { id?: string | null }) {
  return id ? <Link className="text-[#97533E] hover:underline" to={`/events/${encodeURIComponent(id)}`}>查看动态 ↗</Link> : null;
}

function CapitalChange({ metrics }: { metrics?: LedgerEntry['metrics'] }) {
  if (!metrics) return null;
  const m = metrics;
  return (
    <div className="flex flex-wrap gap-x-4 gap-y-1 text-[11.5px] text-[#6C6A64]">
      {m.round_principal && <span>{m.principal_estimated ? '估算本金' : '本金'} {fmtUsd(m.round_principal)}</span>}
      {m.estimated_balance && <span>权益 {fmtUsd(m.estimated_balance)}</span>}
      {m.floating_pnl_pct && <span>浮盈亏占本金 {fmtPct(m.floating_pnl_pct, { signed: true, decimals: 2 })}</span>}
      {m.nominal_leverage && <span>杠杆 {m.before_leverage && fmtLeverage(m.before_leverage) + ' → '}{fmtLeverage(m.nominal_leverage)}</span>}
      {m.liquidation_down_pct && <span>组合强平 ↓ {m.before_down_pct && fmtPct(m.before_down_pct, { decimals: 2 }) + ' → '}{fmtPct(m.liquidation_down_pct, { decimals: 2 })}</span>}
      {m.liquidation_up_pct && <span>组合强平 ↑ {m.before_up_pct && fmtPct(m.before_up_pct, { decimals: 2 }) + ' → '}{fmtPct(m.liquidation_up_pct, { decimals: 2 })}</span>}
    </div>
  );
}

function CashRow({ cash, metrics }: { cash: TransferRecord; metrics?: LedgerEntry['metrics'] }) {
  const deposit = cash.direction === 'DEPOSIT';
  return (
    <div className={`${row} bg-[#F9F5ED]`}>
      <span className={small}>{fmtUtc8(cash.occurred_at)}</span>
      <strong className={deposit ? 'text-[#1D7455]' : 'text-[#97533E]'}>{deposit ? '转入 +' : '转出 −'}{fmtQty(cash.amount)} {cash.coin}</strong>
      {cash.principal_before && <span>划转前本金 {fmtUsd(cash.principal_before)} · 占 {fmtPct(cash.principal_ratio_pct, { decimals: 2 })}</span>}
      {cash.in_position_flag && <span>当时浮盈亏 {money(cash.floating_pnl_at_time)}</span>}
      {cash.context_tags.map(tag => <ContextTag key={tag} label={tag} />)}
      <EventLink id={cash.feed_event_id} />
      <CapitalChange metrics={metrics} />
    </div>
  );
}

function RawOrders({ orders }: { orders: (OrderRecord & { allocated_qty?: string; allocated_pnl?: string | null })[] }) {
  return (
    <div className="overflow-x-auto">
      <table className="num w-full min-w-[695px] border-collapse text-right text-[12px] [&_td]:px-3 [&_td]:py-2.5 [&_th]:p-3 [&_th]:font-normal">
        <thead className="bg-[#FAF9F5] text-[#6C6A64]">
          <tr><th className="text-left">成交时间</th><th>合约</th><th>方向 / 类型</th><th>成交均价</th><th>数量</th><th>成交额</th><th>成交盈亏</th></tr>
        </thead>
        <tbody>
          {orders.map(o => (
            <tr key={o.id} className="border-t border-[#EBE6DF]">
              <td className="text-left" title={`下单于 ${fmtUtc8(o.order_time)} · ${o.source_id}`}>{fmtUtc8(o.order_update_time)}</td>
              <td>{o.symbol}{!o.matched && <div className="text-[11px] text-[#995F12]">待匹配仓位</div>}</td>
              <td><span className={o.side === 'BUY' ? 'text-[#228B67]' : 'text-[#C64545]'}>{o.side === 'BUY' ? '买入' : '卖出'}</span> / {o.order_type}</td>
              <td>{fmtPrice(o.avg_price)}</td>
              <td>{fmtQty(o.executed_qty)}
                {o.allocated_qty && toNum(o.allocated_qty) !== toNum(o.executed_qty) && (
                  <div className={small}>反手分配 {fmtQty(o.allocated_qty)} · {money(o.allocated_pnl)}</div>
                )}
              </td>
              <td>{fmtUsd(o.quote_value, { decimals: 2 })}</td>
              <td>{money(o.realized_pnl)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function LedgerRows({ items, expanded = false }: { items: LedgerEntry[]; expanded?: boolean }) {
  return items.map(item => {
    if (item.kind === 'cash') return <CashRow key={item.cash.source_id} cash={item.cash} metrics={item.metrics} />;
    const op = item.trade;
    const estimated = op.source === 'snapshot';
    return (
      <details key={op.operation_id} open={expanded} className="group bg-white">
        <summary className={`${row} cursor-pointer list-none hover:bg-[#FCFAF7]`}>
          <div className="flex items-center gap-2 min-w-[138px]">
            <ChevronRight size={14} className="group-open:rotate-90" />
            <div className={small}>{fmtUtc8(op.started_at)}
              {op.merge_count > 1 && <div>至 {fmtUtc8(op.ended_at, false)} · {op.merge_count} 笔</div>}
            </div>
          </div>
          <div className="min-w-[112px]">
            <strong className="font-medium">{op.symbol}</strong>
            <div className={op.side === 'BUY' ? 'text-[#1D7455]' : 'text-[#C64545]'}>{op.label} {op.behavior_tag && '· ' + op.behavior_tag}</div>
          </div>
          <div className="min-w-[120px]">
            {fmtQty(op.qty_before)} → {fmtQty(op.qty_after)}
            <div className={small}>{op.side === 'BUY' ? '买' : '卖'} {fmtQty(op.executed_qty)} {op.quantity_pct && '· ' + fmtPct(op.quantity_pct, { decimals: 2 })}</div>
          </div>
          <div className="min-w-[110px]">{estimated ? '参考' : '均价'} {fmtPrice(op.avg_price)}
            <div className={small}>{fmtUsd(op.quote_value, { decimals: 2 })}</div>
          </div>
          <div className="sm:ml-auto sm:text-right">{money(op.realized_pnl)}
            <div className={small}>{estimated ? '快照估算' : '成交盈亏'}</div>
          </div>
        </summary>
        <div className={details}>
          <div className="mb-2 flex flex-wrap justify-between gap-2">
            <span>持仓均价 {fmtPrice(op.entry_before)} → {fmtPrice(op.entry_after)}</span>
            {op.entry_notional_pct != null && (
              <span>开仓名义占本金 {fmtPct(op.before_entry_notional_pct, { decimals: 2 })} → {fmtPct(op.entry_notional_pct, { decimals: 2 })}</span>
            )}
            {op.change_notional_pct != null && <span>本次成交占本金 {fmtPct(op.change_notional_pct, { decimals: 2 })}</span>}
            {!expanded && <EventLink id={op.event_id} />}
          </div>
          <CapitalChange metrics={item.metrics} />
          {item.fills.length > 0 ? <RawOrders orders={item.fills} /> : <div className={small}>等待原始成交核对</div>}
        </div>
      </details>
    );
  });
}

export function LifecycleHistory({ traderId, position }: { traderId: string; position: ActivePosition | ClosedPosition }) {
  const [page, setPage] = useState(1);
  const p = position;
  const { data, isLoading, isError } = useQuery({
    queryKey: ['ledger', traderId, 'position', p.lifecycle_id, page],
    queryFn: () => api.getLedger(traderId, { lifecycle: p.lifecycle_id, page: String(page) }),
    refetchInterval: refresh,
  });
  return (
    <div className={details}>
      <div className="grid grid-cols-2 gap-x-4 gap-y-2 sm:grid-cols-3 xl:grid-cols-5">
        <span>首仓 {fmtQty(p.first_qty)} @ {fmtPrice(p.first_price)}</span>
        <span>首仓名义 {fmtUsd(p.first_notional)}</span>
        <span>峰值名义 {toNum(p.peak_notional) ? fmtUsd(p.peak_notional) : '—'}</span>
        <span>加仓 {p.add_count} 次 · 其中逆势 {p.adverse_count} 次</span>
        <span>累计成交盈亏 {money(p.fill_pnl)}</span>
        <span>整仓盈亏 {money(p.lifetime_pnl)}</span>
        <span>最大浮盈 {money(p.mfe_pnl)}</span>
        <span>最大浮亏 {money(p.mae_pnl)}</span>
        <span>账户最高杠杆 {fmtLeverage(p.max_leverage)}</span>
        <span>最长浮亏 {p.max_underwater_ms ? duration(p.max_underwater_ms) : '—'}</span>
        <span>最近操作 {fmtUtc8(p.last_trade)}</span>
        <span>最小强平距离 {fmtPct(p.closest_pct, { decimals: 2 })} {p.closest_at && fmtUtc8(p.closest_at)}</span>
        {p.status !== 'OPEN' && <>
          <span>交易所平仓 {money(p.report_pnl)}</span>
          <span>待解释差额 {money(p.difference)}</span>
          <span>峰值回吐 {fmtUsd(p.giveback)}</span>
          <span>谷底回升 {fmtUsd(p.rebound)}</span>
        </>}
      </div>
      {p.extreme_source && <p className={small}>最大浮盈与最大浮亏{p.extreme_source}</p>}
      {p.fill_pnl == null && <p className="mt-2 text-[#995F12]">原始成交覆盖不完整，累计成交盈亏待核对。</p>}
      {p.status === 'DISCREPANCY' && (
        <p className="mt-2 text-[#995F12]">整仓盈亏采用交易所平仓值。差额为交易所平仓盈亏减去累计成交盈亏，具体构成待核对。</p>
      )}
      {p.fill_pnl != null && data && data.quantities.length > 2 && (
        <div className="mt-3">
          <p className={small}>每次操作后的持仓数量</p>
          <EChartBox height={130} option={{
            animation: false,
            grid: { left: 6, right: 20, top: 12, bottom: 6, containLabel: true },
            tooltip: { trigger: 'axis', confine: true },
            xAxis: { type: 'time', axisLabel: { fontSize: 10, hideOverlap: true } },
            yAxis: { type: 'value', min: 0, splitNumber: 3, axisLabel: { fontSize: 10 } },
            series: [{
              name: '持仓数量', type: 'line', step: 'end', symbolSize: 5,
              data: data.quantities.map(([at, qty]) => [at, toNum(qty)]),
              color: '#97533E', areaStyle: { opacity: 0.08 },
            }],
          }} />
        </div>
      )}
      <div className="mt-3 mb-2 flex flex-wrap justify-between gap-2 text-[#6C6A64]">
        <span>持仓期间操作与账户划转 · {data?.total ?? '—'} 条</span>
        <span>按时间倒序 · 资金划转归属整个账户</span>
      </div>
      {isLoading ? '正在读取…' : isError ? '读取失败' : data?.items.length ? <LedgerRows items={data.items} /> : '暂无可核对的操作记录'}
      <Pages page={page} total={data?.total ?? 0} change={setPage} />
    </div>
  );
}

function ClosedRows({ traderId, rows }: { traderId: string; rows: ClosedPosition[] }) {
  const [opened, setOpened] = useState('');
  return rows.map(p => {
    const expanded = opened === p.lifecycle_id;
    const state = { CLOSED: '待核对', CONFIRMED: '已确认', DISCREPANCY: '盈亏有差额', OPEN: '持仓中' }[p.status];
    return (
      <div key={p.lifecycle_id}>
        <button className={`${row} w-full text-left cursor-pointer hover:bg-[#FCFAF7]`} aria-expanded={expanded}
          onClick={() => setOpened(expanded ? '' : p.lifecycle_id)}>
          <span className="flex min-w-[148px] items-center gap-2">
            {expanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
            <DirectionBadge side={p.position_side} /><strong>{p.symbol}</strong>
          </span>
          <span>{fmtUtc8(p.opened_at)} → {fmtUtc8(p.closed_at)}
            <span className={`block ${small}`}>持仓 {duration(Date.parse(p.closed_at) - Date.parse(p.opened_at))} · 加 {p.add_count} 次 / 减 {p.reduce_count} 次</span>
          </span>
          <span>{fmtPrice(p.avg_cost)} → {fmtPrice(p.avg_close_price)}
            <span className={`block ${small}`}>最大 {fmtQty(p.max_open_interest)} · 平仓 {fmtQty(p.closed_volume)}</span>
          </span>
          <span className="sm:ml-auto sm:text-right">{money(p.lifetime_pnl)}
            <span className={`block text-[11px] ${p.status === 'CONFIRMED' ? 'text-[#1D7455]' : 'text-[#995F12]'}`}>
              {state} {p.status === 'DISCREPANCY' && fmtUsd(p.difference, { signed: true, decimals: 2 })}
            </span>
          </span>
        </button>
        {expanded && <LifecycleHistory traderId={traderId} position={p} />}
      </div>
    );
  });
}

const reasons: Record<string, string> = {
  balance: '交易所权益', poll: '定时估值', extreme: '风险极值', OPEN: '开仓', ADD: '加仓',
  REDUCE: '减仓', CLOSE: '平仓', DEPOSIT: '转入', WITHDRAW: '转出', TRIGGERED: '风险触发', RECOVERED: '风险恢复',
};

function SnapshotRows({ traderId, cycle }: { traderId: string; cycle: number }) {
  const [page, setPage] = useState(1);
  const { data, isError } = useQuery({
    queryKey: ['ledger', traderId, 'snapshots', cycle, page],
    queryFn: () => api.getSnapshots(traderId, cycle, page), refetchInterval: refresh,
  });
  if (!data) return <p className={empty}>{isError ? '快照读取失败' : '读取中…'}</p>;
  if (!data.total) return <p className={empty}>这一轮没有保存权益快照</p>;
  const impact = data.impact;
  return (
    <>
      {impact && (
        <div className={details}>
          <div className="mb-1 text-[13px] font-medium">采样期杠杆变化　{fmtLeverage(impact.first)} → {fmtLeverage(impact.latest)}</div>
          <div className="num flex flex-wrap gap-x-5 gap-y-1">
            {([['开仓与加仓', impact.increase], ['减仓与平仓', impact.decrease], ['资金划转', impact.cash], ['行情及其他', impact.market_and_other]]).map(([label, value]) => (
              <span key={label}>{label} {toNum(value) > 0 ? '+' : ''}{fmtLeverage(value ?? '0')}</span>
            ))}
          </div>
          <p className={`mt-1 ${small}`}>按首末两次可用估值计算，行情及其他包含费用和权益校准差异。</p>
        </div>
      )}
      {data.items.map((s, i) => (
        <details key={s.time + s.reason + i}>
          <summary className={`${row} cursor-pointer`}>
            <span>{fmtUtc8(s.time)}</span><span>{s.data.symbol && s.data.label ? `${s.data.symbol} ${s.data.label}` : reasons[s.reason] ?? s.reason} {s.estimated && '· 估算'}</span>
            <span>权益 {fmtUsd(s.data.estimated_balance ?? s.data.account_equity, { decimals: 2 })}</span>
            <span>浮盈亏 {money(s.data.floating_pnl)}</span>
            <span>杠杆 {fmtLeverage(s.data.nominal_leverage ?? null)}</span>
            <span>风险率 {fmtPct(s.data.margin_ratio_pct, { decimals: 2 })}</span>
          </summary>
          <div className={details}>
            {s.data.qty_after != null && <p>持仓数量 {fmtQty(s.data.qty_before)} → {fmtQty(s.data.qty_after)}</p>}
            {s.data.positions?.map(p => (
              <div key={p.lifecycle_id} className="mb-1 flex flex-wrap gap-x-3">
                <span>{p.symbol} {p.side === 'LONG' ? '多' : '空'} {fmtQty(p.quantity)}</span>
                <span>均价 {fmtPrice(p.entry)} · 标记价 {fmtPrice(p.mark)}</span>
                <span>浮盈亏 {money(p.floating)}</span>
              </div>
            ))}
            <p>采集 {fmtUtc8(s.collected_at)} · 参考权益采集 {fmtUtc8(s.balance_at)}</p>
            <p>钱包 {fmtUsd(s.data.wallet_balance)} · 本金 {fmtUsd(s.data.round_principal)} · 强平缓冲 {fmtUsd(s.data.liquidation_buffer)}</p>
            <p>组合距强平 ↓ {fmtPct(s.data.liquidation_down_pct, { decimals: 2 })}　↑ {fmtPct(s.data.liquidation_up_pct, { decimals: 2 })}</p>
          </div>
        </details>
      ))}
      <Pages page={page} total={data.total} change={setPage} />
    </>
  );
}

function RoundSummary({ cycle }: { cycle: Round }) {
  return (
    <div className={`${details} num flex flex-wrap gap-x-5 gap-y-1`}>
      <span>{cycle.end ? '已结束' : '持仓中'} · {cycle.positions} 个仓位</span>
      <span>初始 {fmtUsd(cycle.round_initial)}</span>
      <span>追加 {fmtUsd(cycle.round_deposits)} · {cycle.deposit_count} 笔</span>
      <span>提现 {fmtUsd(cycle.round_withdrawals)}</span>
      <span>{cycle.principal_estimated && '估算'}本金 {fmtUsd(cycle.round_principal)}</span>
      <span>本轮盈亏 {money(cycle.pnl)} {cycle.pnl_pct != null && fmtPct(cycle.pnl_pct, { signed: true, decimals: 2 })}</span>
    </div>
  );
}

export function TradeRecordsSection({ traderId, tzLabel }: { traderId: string; tzLabel: string }) {
  const [section, setSection] = useState<Section>('timeline');
  const [page, setPage] = useState(1);
  const [symbol, setSymbol] = useState('');
  const [side, setSide] = useState('');
  const [raw, setRaw] = useState(false);
  const [unmatched, setUnmatched] = useState(false);
  const [cycleId, setCycleId] = useState('');
  const [direction, setDirection] = useState('');
  const { data: cycles = [] } = useQuery({
    queryKey: ['ledger', traderId, 'rounds'], queryFn: () => api.getRounds(traderId), refetchInterval: refresh,
  });
  const cycle = cycles.find(c => String(c.start_ms) === cycleId) ?? (section === 'closed' ? undefined : cycles[0]);
  const showCycle = section === 'timeline' || section === 'closed' || section === 'snapshots';
  const timeline = section === 'timeline';
  const trades = section === 'trades';
  const params: Record<string, string> = { page: String(page), timeline: String(timeline) };
  if (trades && symbol) params.symbol = symbol;
  if (trades && side) params.side = side;
  if (timeline && cycle) params.cycle = String(cycle.start_ms);
  const ledger = useQuery({
    queryKey: ['ledger', traderId, params], queryFn: () => api.getLedger(traderId, params),
    enabled: timeline || (trades && !raw), refetchInterval: refresh,
  });
  const orders = useQuery({
    queryKey: ['trader-orders', traderId, symbol, side, page, unmatched],
    queryFn: () => api.getOrders(traderId, { symbol, side, page, page_size: size, unmatched }),
    enabled: trades && raw, refetchInterval: refresh,
  });
  const closed = useQuery({
    queryKey: ['trader-closed-positions', traderId, cycleId, page],
    queryFn: () => api.getClosedPositions(traderId, size, page, cycleId), enabled: section === 'closed', refetchInterval: refresh,
  });
  const cash = useQuery({
    queryKey: ['trader-transfers', traderId, direction, page],
    queryFn: () => api.getTransfers(traderId, { direction, page, page_size: size }),
    enabled: section === 'transfers', refetchInterval: refresh,
  });
  const active = section === 'closed' ? closed : section === 'transfers' ? cash : trades && raw ? orders : ledger;
  const total = active.data?.total ?? 0;
  const symbols = raw ? orders.data?.symbols : ledger.data?.symbols;
  return (
    <section className="surface-card overflow-hidden">
      <div className="flex flex-wrap gap-1 border-b border-[#E6DFD8] bg-[#F5F0E8] px-3 py-2.5">
        {(Object.keys(sections) as Section[]).map(key => (
          <button key={key} aria-pressed={section === key} onClick={() => { setSection(key); setPage(1); }}
            className={`rounded-[7px] px-3 py-1.5 cursor-pointer text-[13px] ${section === key ? 'bg-[#181715] text-[#FAF9F5]' : 'hover:bg-white'}`}>
            {sections[key]}
          </button>
        ))}
      </div>
      <div className="flex flex-wrap items-center gap-2 border-b border-[#EBE6DF] px-4 py-2">
        {showCycle && cycles.length > 0 && (
          <select className={control + ' max-w-full'} aria-label="资金周期" value={cycle?.start_ms ?? ''} onChange={e => { setCycleId(e.target.value); setPage(1); }}>
            {section === 'closed' && <option value="">全部资金周期</option>}
            {cycles.map(c => <option key={c.start_ms} value={c.start_ms}>{fmtUtc8(c.start)} — {c.end ? fmtUtc8(c.end) : '至今'}</option>)}
          </select>
        )}
        {trades && <>
          <select className={control} aria-label="合约" value={symbol} onChange={e => { setSymbol(e.target.value); setPage(1); }}>
            <option value="">全部合约</option>
            {symbols?.map(s => <option key={s}>{s}</option>)}
          </select>
          <select className={control} aria-label="成交方向" value={side} onChange={e => { setSide(e.target.value); setPage(1); }}>
            <option value="">全部方向</option><option value="BUY">买入</option><option value="SELL">卖出</option>
          </select>
          <label className="flex items-center gap-2 text-[12px]">
            <input type="checkbox" checked={!raw} onChange={e => { setRaw(!e.target.checked); setUnmatched(false); setPage(1); }} className="accent-[#CC785C]" />
            合并{ledger.data && ` ${ledger.data.window_seconds / 60} 分钟`}碎单
          </label>
          {!raw && !!ledger.data?.unmatched && (
            <button className="cursor-pointer text-[12px] text-[#97533E] underline underline-offset-2"
              onClick={() => { setRaw(true); setUnmatched(true); setPage(1); }}>
              查看 {ledger.data.unmatched} 笔待匹配成交
            </button>
          )}
          {raw && (
            <label className="flex items-center gap-2 text-[12px]">
              <input type="checkbox" checked={unmatched} onChange={e => { setUnmatched(e.target.checked); setPage(1); }} className="accent-[#CC785C]" />
              仅待匹配
            </label>
          )}
          {raw && unmatched && <span className={small}>成交缺少完整开平记录或仓位数量尚未核对。</span>}
        </>}
        {section === 'transfers' && (
          <select className={control} aria-label="划转方向" value={direction} onChange={e => { setDirection(e.target.value); setPage(1); }}>
            <option value="">全部划转</option><option value="DEPOSIT">仅转入</option><option value="WITHDRAW">仅转出</option>
          </select>
        )}
        <span className={`ml-auto ${small}`}>{section !== 'snapshots' && active.data && `${total} 条 · `}{tzLabel}</span>
      </div>
      {showCycle && cycle && <RoundSummary cycle={cycle} />}
      {section === 'snapshots' ? (
        cycle ? <SnapshotRows key={cycle.start_ms} traderId={traderId} cycle={cycle.start_ms} /> : <p className={empty}>暂无资金周期</p>
      ) : active.isError ? <p className={empty}>记录读取失败，<button onClick={() => void active.refetch()} className="underline">重新读取</button></p>
        : active.isLoading ? <p className={empty}>正在读取…</p>
        : !active.data?.items.length ? <p className={empty}>暂无匹配记录</p>
        : section === 'closed' ? <ClosedRows traderId={traderId} rows={closed.data?.items ?? []} />
        : section === 'transfers' ? cash.data?.items.map(t => <CashRow key={t.id} cash={t} />)
        : trades && raw ? <RawOrders orders={orders.data?.items ?? []} />
        : <LedgerRows items={ledger.data?.items ?? []} />}
      {section !== 'snapshots' && <Pages page={page} total={total} change={setPage} />}
    </section>
  );
}

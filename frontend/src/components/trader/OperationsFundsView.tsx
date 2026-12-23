import { type ReactNode, useEffect, useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { api } from '../../api/client';
import type {
  AccountSeriesPoint,
  OperationsFundsData,
  OperationWithContext,
  PositionLifecycleGroup,
  PositionSeriesPoint,
} from '../../api/types';
import { fmtLeverage, fmtPct, fmtPrice, fmtQty, fmtUsd, fmtUtc8, getSystemTimeZone, pnlColor, toNum } from '../../lib/format';
import { RawOrders, SnapshotRows } from './TradeRecordsSection';

type RangeKey = 'round' | '3d' | '24h';
type PosFilter = 'all' | 'open' | 'closed';

const RANGE_MS: Record<Exclude<RangeKey, 'round'>, number> = {
  '3d': 3 * 86_400_000,
  '24h': 86_400_000,
};

const ACTION_META: Record<string, { label: string; color: string }> = {
  OPEN: { label: '开仓', color: '#97533E' },
  ADD: { label: '加仓', color: '#228B67' },
  REDUCE: { label: '减仓', color: '#995F12' },
  CLOSE: { label: '平仓', color: '#6C6A64' },
};

const EQUITY_BADGE: Record<string, { label: string; cls: string }> = {
  provisional: { label: '估算中', cls: 'bg-[#F5F0E8] text-[#995F12] border-[#E6DFD8]' },
  suspect: { label: '待核对', cls: 'bg-[#FDF1F1] text-[#C64545] border-[#F2CCCC]' },
  unavailable: { label: '数据滞后', cls: 'bg-[#F5F0E8] text-[#6C6A64] border-[#E6DFD8]' },
};

const numFmt = new Intl.NumberFormat('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const signedFmt = (n: number) => `${n > 0 ? '+' : n < 0 ? '−' : ''}${numFmt.format(Math.abs(n))}`;
const moneyPlain = (n: number) => `${n < 0 ? '−' : ''}${numFmt.format(Math.abs(n))}`;

function fmtShortTime(ms: number, showDate = true): string {
  const d = new Date(ms);
  if (Number.isNaN(d.getTime())) return '—';
  const parts = new Intl.DateTimeFormat('zh-CN', {
    timeZone: getSystemTimeZone(),
    hour12: false,
    ...(showDate ? { month: '2-digit', day: '2-digit' } : {}),
    hour: '2-digit',
    minute: '2-digit',
  }).formatToParts(d);
  const get = (t: string) => parts.find(p => p.type === t)?.value ?? '00';
  return showDate ? `${get('month')}/${get('day')} ${get('hour')}:${get('minute')}` : `${get('hour')}:${get('minute')}`;
}

function niceStep(span: number): number {
  if (!Number.isFinite(span) || span <= 0) return 100;
  const rough = span / 5;
  const mag = 10 ** Math.floor(Math.log10(rough));
  const norm = rough / mag;
  if (norm <= 1) return mag;
  if (norm <= 2) return 2 * mag;
  if (norm <= 2.5) return 2.5 * mag;
  if (norm <= 5) return 5 * mag;
  return 10 * mag;
}

// Keeps full digits below 10k so tight equity ranges don't collapse adjacent ticks to the same "k" label.
function formatAxisVal(v: number): string {
  const abs = Math.abs(v);
  if (abs >= 1_000_000) return `${(v / 1_000_000).toFixed(abs >= 10_000_000 ? 0 : 1)}M`;
  if (abs >= 10_000) return `${(v / 1_000).toFixed(1)}k`;
  return v.toLocaleString('en-US', { maximumFractionDigits: 0 });
}

function useElementWidth<T extends HTMLElement>(fallback = 640): [(node: T | null) => void, T | null, number] {
  const [el, setEl] = useState<T | null>(null);
  const [width, setWidth] = useState(fallback);
  useEffect(() => {
    if (!el) return;
    const update = () => {
      if (el.clientWidth > 0) setWidth(el.clientWidth);
    };
    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, [el]);
  return [setEl, el, width];
}

function computeDomain(values: number[]): { min: number; max: number; step: number; ticks: number[] } {
  const finite = values.filter(Number.isFinite);
  if (!finite.length) return { min: 0, max: 100, step: 25, ticks: [0, 25, 50, 75, 100] };
  let low = Math.min(...finite);
  let high = Math.max(...finite);
  if (low === high) {
    const pad = Math.max(Math.abs(low) * 0.05, 50);
    low -= pad;
    high += pad;
  }
  const step = niceStep(high - low);
  const min = Math.floor(low / step) * step;
  const max = Math.ceil(high / step) * step;
  const safeMax = max <= min ? min + step : max;
  const ticks: number[] = [];
  for (let v = min; v <= safeMax + step * 0.001 && ticks.length < 8; v += step) {
    ticks.push(Math.abs(v) < 1e-9 ? 0 : v);
  }
  return { min, max: safeMax, step, ticks };
}

interface PlotMarker {
  time_ms: number;
  label: string;
  color: string;
  value: number;
  boxW?: number;
}

interface PlotScale {
  x: (t: number) => number;
  y: (v: number) => number;
}

interface InteractiveTimePlotProps<T extends { time_ms: number; value: number }> {
  points: T[];
  markers?: PlotMarker[];
  height: number;
  widthFallback: number;
  left: number;
  topWithMarkers?: number;
  gradId: string;
  lineColor: string;
  maxXTicks: number;
  xTickSpacing: number;
  tooltipWidth?: number;
  ariaLabel: string;
  emptyText: string;
  domainValues?: number[];
  buildLinePath?: (scale: PlotScale) => string;
  renderExtra?: (scale: PlotScale) => ReactNode;
  snapMarkers?: boolean;
  activeTimeMs: number | null;
  onSelectTime: (ms: number | null) => void;
  renderTooltip: (point: T) => ReactNode;
}

function InteractiveTimePlot<T extends { time_ms: number; value: number }>(p: InteractiveTimePlotProps<T>) {
  const { points, markers = [], height, left, gradId, lineColor, tooltipWidth = 196, activeTimeMs, onSelectTime } = p;
  const [setHostEl, hostEl, width] = useElementWidth<HTMLDivElement>(p.widthFallback);

  if (!points.length) {
    return (
      <div className="flex h-[180px] items-center justify-center rounded-lg border border-dashed border-[#E6DFD8] bg-[#FAF9F5] text-[12.5px] text-[#6C6A64]">
        {p.emptyText}
      </div>
    );
  }

  const right = Math.max(left + 50, width - 10);
  const top = markers.length ? (p.topWithMarkers ?? 32) : 12;
  const bottom = height - 26;
  const start = points[0].time_ms;
  const end = points[points.length - 1].time_ms;
  const span = Math.max(0, end - start);

  const x = (t: number) => (span === 0 ? (left + right) / 2 : left + ((right - left) * (t - start)) / span);
  const { min, max, ticks } = computeDomain(p.domainValues ?? points.map(pt => pt.value));
  const y = (v: number) => bottom - ((v - min) / (max - min)) * (bottom - top);

  const linePath = p.buildLinePath
    ? p.buildLinePath({ x, y })
    : points.map((pt, i) => `${i === 0 ? 'M' : 'L'}${x(pt.time_ms).toFixed(2)},${y(pt.value).toFixed(2)}`).join(' ');
  const areaPath =
    points.length > 1 && linePath
      ? `${linePath} L${x(end).toFixed(2)},${bottom.toFixed(2)} L${x(start).toFixed(2)},${bottom.toFixed(2)} Z`
      : '';

  const xTicksCount = Math.min(p.maxXTicks, Math.max(2, Math.floor((right - left) / p.xTickSpacing)));
  const xTicks = span === 0 ? [start] : Array.from({ length: xTicksCount }, (_, i) => start + (span * i) / (xTicksCount - 1));
  const showDate = span >= 36 * 3_600_000 || new Date(start).toDateString() !== new Date(end).toDateString();

  const last = points[points.length - 1];
  const activePt =
    activeTimeMs != null
      ? points.reduce((best, cur) => (Math.abs(cur.time_ms - activeTimeMs) < Math.abs(best.time_ms - activeTimeMs) ? cur : best))
      : null;
  const activePx = activePt ? x(activePt.time_ms) : 0;

  const locate = (clientX: number) => {
    if (!hostEl || span === 0) return onSelectTime(points[0].time_ms);
    const px = clientX - hostEl.getBoundingClientRect().left;
    if (p.snapMarkers) {
      const near = markers.find(m => Math.abs(x(m.time_ms) - px) < 8);
      if (near) return onSelectTime(near.time_ms);
    }
    const t = start + ((px - left) / Math.max(1, right - left)) * span;
    let best = points[0];
    let bestDist = Math.abs(best.time_ms - t);
    for (let i = 1; i < points.length; i++) {
      const d = Math.abs(points[i].time_ms - t);
      if (d < bestDist) { best = points[i]; bestDist = d; }
    }
    onSelectTime(best.time_ms);
  };

  return (
    <div
      ref={setHostEl}
      tabIndex={0}
      aria-label={p.ariaLabel}
      className="relative mt-2 select-none cursor-crosshair focus:outline-none focus-visible:ring-2 focus-visible:ring-[#CC785C]/50 rounded-md"
      style={{ height, touchAction: 'pan-y' }}
      onPointerMove={e => locate(e.clientX)}
      onPointerDown={e => locate(e.clientX)}
      onPointerLeave={e => { if (e.pointerType !== 'touch') onSelectTime(null); }}
      onBlur={() => onSelectTime(null)}
      onKeyDown={e => {
        if (e.key === 'Escape') onSelectTime(null);
        if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
          e.preventDefault();
          const idx = activePt ? points.indexOf(activePt) : points.length - 1;
          onSelectTime(points[Math.max(0, Math.min(points.length - 1, idx + (e.key === 'ArrowRight' ? 1 : -1)))].time_ms);
        }
      }}
    >
      <svg width={width} height={height} className="block w-full h-full overflow-visible" aria-hidden="true">
        <defs>
          <linearGradient id={gradId} x1="0" x2="0" y1="0" y2="1">
            <stop offset="0%" stopColor={lineColor} stopOpacity="0.18" />
            <stop offset="100%" stopColor={lineColor} stopOpacity="0.01" />
          </linearGradient>
        </defs>
        {ticks.map(t => (
          <g key={t}>
            <line x1={left} x2={right} y1={y(t)} y2={y(t)} stroke={t === 0 ? '#6C6A64' : '#E6DFD8'} strokeOpacity={t === 0 ? 0.55 : 0.85} strokeDasharray={t === 0 ? '4 3' : '3 4'} />
            <text x={left - 8} y={y(t) + 4} textAnchor="end" fill="#6C6A64" fontSize="11">{formatAxisVal(t)}</text>
          </g>
        ))}
        {xTicks.map((t, i) => (
          <text key={`${t}-${i}`} x={x(t)} y={height - 5} textAnchor={i === 0 ? 'start' : i === xTicks.length - 1 ? 'end' : 'middle'} fill="#6C6A64" fontSize="11">
            {fmtShortTime(t, showDate)}
          </text>
        ))}
        {areaPath && <path d={areaPath} fill={`url(#${gradId})`} />}
        {p.renderExtra?.({ x, y })}
        {linePath && <path d={linePath} fill="none" stroke={lineColor} strokeWidth="2" strokeLinejoin="round" />}
        {markers.map((m, i) => {
          const px = x(m.time_ms);
          const py = y(m.value);
          const boxW = m.boxW ?? 34;
          const cx = Math.max(left + boxW / 2, Math.min(right - boxW / 2, px));
          const isActive = Boolean(p.snapMarkers && activePt != null && activePt.time_ms === m.time_ms);
          return (
            <g key={`${m.time_ms}-${i}`}>
              <line x1={px} y1={22} x2={px} y2={py} stroke={m.color} strokeOpacity={isActive ? 0.9 : 0.55} strokeDasharray="3 3" />
              <rect x={cx - boxW / 2} y={1} width={boxW} height={20} rx={5} fill={m.color} fillOpacity={isActive ? 0.22 : 0.12} />
              <text x={cx} y={15} textAnchor="middle" fill={m.color} fontSize="11" fontWeight="500">{m.label}</text>
              <circle cx={px} cy={py} r={isActive ? 5 : 3.6} fill="#FFFFFF" stroke={m.color} strokeWidth="2" />
            </g>
          );
        })}
        <circle cx={x(last.time_ms)} cy={y(last.value)} r={6} fill={lineColor} fillOpacity="0.16" />
        <circle cx={x(last.time_ms)} cy={y(last.value)} r={3} fill={lineColor} />
        {activePt && (
          <g>
            <line x1={activePx} x2={activePx} y1={top} y2={bottom} stroke="#6C6A64" strokeDasharray="3 3" strokeOpacity="0.7" />
            <circle cx={activePx} cy={y(activePt.value)} r={4.5} fill={lineColor} stroke="#FFFFFF" strokeWidth="2" />
          </g>
        )}
      </svg>
      {activePt && (
        <div
          className="pointer-events-none absolute top-2 z-10 whitespace-nowrap rounded-lg border border-[#E6DFD8] bg-white px-3 py-2 text-[12px] shadow-md num"
          style={{ left: Math.max(4, Math.min(Math.max(4, width - tooltipWidth), activePx > width / 2 ? activePx - (tooltipWidth - 4) : activePx + 12)) }}
        >
          {p.renderTooltip(activePt)}
        </div>
      )}
    </div>
  );
}

function AccountChart({ points, transfers, height = 225 }: { points: AccountSeriesPoint[]; transfers: OperationsFundsData['transfers']; height?: number }) {
  const [activeTimeMs, setActiveTimeMs] = useState<number | null>(null);
  const valid = useMemo(
    () =>
      points
        .map(p => ({ ...p, value: p.equity != null ? toNum(p.equity) : NaN, eq: p.equity != null ? toNum(p.equity) : NaN, wl: p.wallet != null ? toNum(p.wallet) : null, fl: p.floating != null ? toNum(p.floating) : null, chg: p.change != null ? toNum(p.change) : 0 }))
        .filter(p => Number.isFinite(p.eq)),
    [points],
  );
  const markers: PlotMarker[] = useMemo(() => {
    if (!valid.length) return [];
    const start = valid[0].time_ms;
    const end = valid[valid.length - 1].time_ms;
    const out: PlotMarker[] = [];
    const push = (time_ms: number, amt: number, isDep: boolean, value: number) => {
      const label = `${isDep ? '转入 +' : '转出 −'}${Math.round(Math.abs(amt)).toLocaleString('en-US')}`;
      const color = isDep ? '#228B67' : '#995F12';
      out.push({ time_ms, label, color, value, boxW: Math.min(110, Math.max(76, label.length * 7.2 + 16)) });
    };
    for (const pt of valid) {
      if ((pt.reason === 'DEPOSIT' || pt.reason === 'WITHDRAW') && pt.chg !== 0) push(pt.time_ms, pt.chg, pt.chg > 0, pt.eq);
    }
    for (const tr of transfers) {
      if (tr.occurred_at_ms < start || tr.occurred_at_ms > end) continue;
      const isDep = tr.direction === 'DEPOSIT';
      const color = isDep ? '#228B67' : '#995F12';
      if (out.some(m => m.color === color && Math.abs(m.time_ms - tr.occurred_at_ms) <= 5_000)) continue;
      const best = valid.reduce((a, b) => (Math.abs(b.time_ms - tr.occurred_at_ms) < Math.abs(a.time_ms - tr.occurred_at_ms) ? b : a));
      const label = `${isDep ? '转入 +' : '转出 −'}${Math.round(Math.abs(toNum(tr.amount))).toLocaleString('en-US')}`;
      if (!out.some(m => m.time_ms === best.time_ms && m.label === label)) push(best.time_ms, toNum(tr.amount), isDep, best.eq);
    }
    return out;
  }, [valid, transfers]);
  const domainValues = useMemo(() => valid.flatMap(p => [p.eq, ...(p.wl != null ? [p.wl] : []), ...(p.chg !== 0 ? [p.eq - p.chg] : [])]), [valid]);

  return (
    <InteractiveTimePlot
      points={valid} markers={markers} height={height} widthFallback={640} left={54}
      gradId="of-acct-grad" lineColor="#97533E" maxXTicks={6} xTickSpacing={96} tooltipWidth={196}
      ariaLabel="账户权益与钱包余额，左右方向键查看快照" emptyText="当前时间范围暂无账户权益快照"
      domainValues={domainValues} activeTimeMs={activeTimeMs} onSelectTime={setActiveTimeMs}
      buildLinePath={({ x, y }) => {
        const segs: string[] = [];
        for (const p of valid) {
          const px = x(p.time_ms).toFixed(2);
          if (p.chg !== 0 && Number.isFinite(p.eq - p.chg)) segs.push(`${px},${y(p.eq - p.chg).toFixed(2)}`);
          segs.push(`${px},${y(p.eq).toFixed(2)}`);
        }
        return segs.length ? `M${segs.join(' L')}` : '';
      }}
      renderExtra={({ x, y }) => {
        const d = valid.filter(p => p.wl != null).map((p, i) => `${i === 0 ? 'M' : 'H'}${x(p.time_ms).toFixed(2)}${i === 0 ? ',' : ' V'}${y(p.wl as number).toFixed(2)}`).join(' ');
        return d ? <path d={d} fill="none" stroke="#6C6A64" strokeWidth="1.5" strokeDasharray="5 4" strokeOpacity="0.8" /> : null;
      }}
      renderTooltip={a => (
        <>
          <div className="mb-1 text-[11px] text-[#6C6A64]">
            {fmtShortTime(a.time_ms, true)}
            {a.chg !== 0 && <span className={a.chg > 0 ? 'ml-1.5 text-[#228B67]' : 'ml-1.5 text-[#995F12]'}>{a.chg > 0 ? `转入 +${moneyPlain(a.chg)}` : `转出 −${moneyPlain(Math.abs(a.chg))}`}</span>}
          </div>
          <div className="flex justify-between gap-4"><span className="text-[#6C6A64]">账户权益</span><strong className="text-[#181715]">{moneyPlain(a.eq)}</strong></div>
          {a.wl != null && <div className="flex justify-between gap-4"><span className="text-[#6C6A64]">钱包余额</span><strong className="text-[#181715]">{moneyPlain(a.wl)}</strong></div>}
          {(a.fl != null || a.wl != null) && (
            <div className="flex justify-between gap-4"><span className="text-[#6C6A64]">浮盈亏</span><strong className={pnlColor(a.fl ?? a.eq - (a.wl ?? a.eq))}>{signedFmt(a.fl ?? a.eq - (a.wl ?? a.eq))}</strong></div>
          )}
        </>
      )}
    />
  );
}

function Sparkline({ values, totalPnl }: { values: number[]; totalPnl: number }) {
  if (!values.length) return <span className="text-[11px] text-[#6C6A64]">—</span>;
  const w = 96;
  const h = 26;
  const low = Math.min(...values);
  const high = Math.max(...values);
  const range = high - low;
  const coords =
    values.length === 1
      ? [`0,${h / 2}`, `${w},${h / 2}`]
      : values.map((v, i) => {
          const px = (w * i) / (values.length - 1);
          const py = range === 0 ? h / 2 : h - 3 - ((v - low) / range) * (h - 6);
          return `${px.toFixed(1)},${py.toFixed(1)}`;
        });
  const pts = coords.join(' ');
  const color = totalPnl > 0 ? '#228B67' : totalPnl < 0 ? '#C64545' : '#6C6A64';
  return (
    <svg viewBox={`0 0 ${w} ${h}`} className="mx-auto block h-[26px] w-full max-w-[96px]" aria-hidden="true">
      <polygon points={`0,${h} ${pts} ${w},${h}`} fill={color} fillOpacity="0.09" />
      <polyline points={pts} fill="none" stroke={color} strokeWidth="1.6" strokeLinejoin="round" />
    </svg>
  );
}

function PositionEquityChart({ series, operations, totalPnl, activeTimeMs, onSelectTime }: {
  series: PositionSeriesPoint[];
  operations: OperationWithContext[];
  totalPnl: number;
  activeTimeMs: number | null;
  onSelectTime: (ms: number | null) => void;
}) {
  const valid = useMemo(
    () => series.map(s => ({ ...s, value: toNum(s.total_pnl), val: toNum(s.total_pnl), rel: toNum(s.realized), fl: toNum(s.floating) })).filter(s => Number.isFinite(s.val)),
    [series],
  );
  const opMarkers = useMemo<PlotMarker[]>(() => {
    const map = new Map<number, PlotMarker>();
    for (const op of operations) {
      const ms = op.trade.ended_at_ms;
      const meta = ACTION_META[op.trade.action] ?? { label: op.trade.label, color: '#6C6A64' };
      const pt = valid.find(s => s.time_ms === ms);
      map.set(ms, { time_ms: ms, label: meta.label, color: meta.color, value: pt ? pt.val : toNum(op.trade.position_pnl_at_op) });
    }
    return [...map.values()];
  }, [operations, valid]);
  const lineColor = totalPnl > 0 ? '#228B67' : totalPnl < 0 ? '#C64545' : '#6C6A64';
  const gradId = `of-pos-grad-${operations[0]?.trade.lifecycle_id.replace(/[^a-zA-Z0-9]/g, '') || 'x'}`;

  return (
    <InteractiveTimePlot
      points={valid} markers={opMarkers} height={280} widthFallback={380} left={48} topWithMarkers={30}
      gradId={gradId} lineColor={lineColor} maxXTicks={4} xTickSpacing={86} tooltipWidth={178}
      ariaLabel="头寸权益变化，左右方向键查看操作" emptyText="暂无头寸权益点" snapMarkers
      activeTimeMs={activeTimeMs} onSelectTime={onSelectTime}
      renderTooltip={pt => (
        <>
          <div className="mb-1 text-[11px] text-[#6C6A64]">{fmtShortTime(pt.time_ms, true)}</div>
          <div className="flex justify-between gap-4"><span className="text-[#6C6A64]">权益变化</span><strong className={pnlColor(pt.val)}>{signedFmt(pt.val)}</strong></div>
          <div className="flex justify-between gap-4"><span className="text-[#6C6A64]">累计已实现</span><strong className={pnlColor(pt.rel)}>{signedFmt(pt.rel)}</strong></div>
          <div className="flex justify-between gap-4"><span className="text-[#6C6A64]">浮盈亏</span><strong className={pnlColor(pt.fl)}>{signedFmt(pt.fl)}</strong></div>
        </>
      )}
    />
  );
}

function OperationItem({
  item,
  baseCoin,
  expanded,
  highlighted,
  onToggle,
  onHoverTime,
}: {
  item: OperationWithContext;
  baseCoin: string;
  expanded: boolean;
  highlighted: boolean;
  onToggle: () => void;
  onHoverTime: (ms: number | null) => void;
}) {
  const { trade: op, metrics, fills } = item;
  const meta = ACTION_META[op.action] ?? { label: op.label, color: '#6C6A64' };
  const isClosing = op.action === 'REDUCE' || op.action === 'CLOSE';
  const m = metrics;

  return (
    <div className="border-t border-[#EBE6DF] first:border-t-0">
      <button
        type="button"
        aria-expanded={expanded}
        onClick={onToggle}
        onPointerEnter={() => onHoverTime(op.ended_at_ms)}
        onFocus={() => onHoverTime(op.ended_at_ms)}
        onPointerLeave={e => {
          if (e.pointerType !== 'touch') onHoverTime(null);
        }}
        onBlur={() => onHoverTime(null)}
        className={`grid w-full cursor-pointer grid-cols-[1fr_1fr_1fr_10px] items-center gap-x-2 gap-y-1 px-2.5 py-2.5 text-right text-[12px] transition-colors md:grid-cols-[1.08fr_0.86fr_1.05fr_1.55fr_1.12fr_0.92fr_10px] md:gap-x-1.5 md:px-1.5 num ${
          expanded || highlighted ? 'bg-[#CC785C]/[0.08]' : 'hover:bg-[#FAF9F5]'
        }`}
      >
        <span className="col-span-2 flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-left md:col-span-1">
          <span
            className="rounded px-1.5 py-0.5 text-[11px] font-medium"
            style={{ color: meta.color, backgroundColor: `${meta.color}18` }}
          >
            {meta.label}
          </span>
          <time className="text-[11px] text-[#6C6A64]">
            {fmtShortTime(op.ended_at_ms, true)}
            {op.merge_count > 1 && <span className="ml-1">· {op.merge_count} 笔</span>}
          </time>
        </span>

        <span className="col-start-1 row-start-2 text-left md:col-auto md:row-auto md:text-right">
          <span className="block text-[10.5px] text-[#6C6A64] md:hidden">成交均价</span>
          {fmtPrice(op.avg_price)}
        </span>

        <span className="col-start-2 row-start-2 text-center md:col-auto md:row-auto md:text-right">
          <span className="block text-[10.5px] text-[#6C6A64] md:hidden">仓位变化 ({baseCoin})</span>
          <span className="whitespace-nowrap">
            {fmtQty(op.qty_before)}
            <span className="mx-1 text-[#A49E95]">→</span>
            {fmtQty(op.qty_after)}
          </span>
          {op.qty_change_pct != null && (
            <small className="block text-[11px] text-[#6C6A64]">
              {fmtPct(op.qty_change_pct, { signed: true, decimals: 2 })}
            </small>
          )}
        </span>

        <span className="col-span-3 row-start-3 text-left md:col-auto md:row-auto md:text-right">
          <span className="mr-1.5 text-[10.5px] text-[#6C6A64] md:hidden">持仓均价</span>
          <span className="whitespace-nowrap">
            {toNum(op.qty_before) > 0 ? fmtPrice(op.entry_before) : '—'}
            <span className="mx-1 text-[#A49E95]">→</span>
            {toNum(op.qty_after) > 0 ? fmtPrice(op.entry_after) : '—'}
          </span>
        </span>

        <span className={`col-start-3 row-start-2 md:col-auto md:row-auto ${isClosing ? pnlColor(op.realized_pnl) : 'text-[#6C6A64]'}`}>
          <span className="block text-[10.5px] text-[#6C6A64] md:hidden">成交盈亏 / 占本金</span>
          {isClosing && op.realized_pnl != null ? (
            <>
              <span className="whitespace-nowrap">{signedFmt(toNum(op.realized_pnl))}</span>
              {op.realized_pnl_pct != null && (
                <small className="block text-[11px]">
                  {fmtPct(op.realized_pnl_pct, { signed: true, decimals: 2 })}
                </small>
              )}
            </>
          ) : (
            '—'
          )}
        </span>

        <span className={`col-start-3 row-start-1 justify-self-end whitespace-nowrap md:col-auto md:row-auto md:justify-self-end ${pnlColor(op.position_pnl_at_op)}`}>
          <span className="mr-1 text-[10.5px] text-[#6C6A64] md:hidden">整仓</span>
          {signedFmt(toNum(op.position_pnl_at_op))}
        </span>

        <span
          aria-hidden="true"
          className={`col-start-4 row-start-1 h-[7px] w-[7px] justify-self-end border-b-[1.5px] border-r-[1.5px] border-[#6C6A64] transition-transform md:col-auto md:row-auto ${
            expanded ? '-rotate-135 translate-y-[1px]' : 'rotate-45 -translate-y-[1px]'
          }`}
        />
      </button>

      {expanded && (
        <div className="bg-[#FAF9F5] px-3 pb-3.5 pt-3 text-[12px] border-t border-[#EBE6DF]">
          <dl className="grid grid-cols-2 gap-x-4 gap-y-2.5 sm:grid-cols-3 num">
            <div>
              <dt className="mb-0.5 text-[11px] text-[#6C6A64]">开仓名义占本金</dt>
              <dd className="font-medium text-[#181715]">
                {fmtPct(op.before_entry_notional_pct, { decimals: 2 })}
                <span className="mx-1 text-[#A49E95]">→</span>
                {fmtPct(op.entry_notional_pct, { decimals: 2 })}
              </dd>
            </div>
            <div>
              <dt className="mb-0.5 text-[11px] text-[#6C6A64]">本次成交额</dt>
              <dd className="font-medium text-[#181715]">{fmtUsd(op.quote_value, { decimals: 2 })}</dd>
            </div>
            <div>
              <dt className="mb-0.5 text-[11px] text-[#6C6A64]">本次成交占本金</dt>
              <dd className="font-medium text-[#181715]">{fmtPct(op.change_notional_pct, { decimals: 2 })}</dd>
            </div>
            <div>
              <dt className="mb-0.5 text-[11px] text-[#6C6A64]">{m?.principal_estimated ? '估算本金' : '本金'}</dt>
              <dd className="font-medium text-[#181715]">{m?.round_principal ? fmtUsd(m.round_principal, { decimals: 2 }) : '—'}</dd>
            </div>
            <div>
              <dt className="mb-0.5 text-[11px] text-[#6C6A64]">账户权益</dt>
              <dd className="font-medium text-[#181715]">{m?.estimated_balance ? fmtUsd(m.estimated_balance, { decimals: 2 }) : '—'}</dd>
            </div>
            <div>
              <dt className="mb-0.5 text-[11px] text-[#6C6A64]">浮盈亏占本金</dt>
              <dd className={`font-medium ${pnlColor(m?.floating_pnl_pct)}`}>
                {m?.floating_pnl_pct != null ? fmtPct(m.floating_pnl_pct, { signed: true, decimals: 2 }) : '—'}
              </dd>
            </div>
            <div>
              <dt className="mb-0.5 text-[11px] text-[#6C6A64]">杠杆</dt>
              <dd className="font-medium text-[#181715]">
                {m?.nominal_leverage ? (
                  <>
                    {m.before_leverage && (
                      <>
                        {fmtLeverage(m.before_leverage)}
                        <span className="mx-1 text-[#A49E95]">→</span>
                      </>
                    )}
                    {fmtLeverage(m.nominal_leverage)}
                  </>
                ) : (
                  '—'
                )}
              </dd>
            </div>
            {(m?.before_down_pct || m?.liquidation_down_pct) && (
              <div>
                <dt className="mb-0.5 text-[11px] text-[#6C6A64]">组合强平 ↓</dt>
                <dd className="font-medium text-[#181715]">
                  {m.before_down_pct ? fmtPct(m.before_down_pct, { decimals: 2 }) : '—'}
                  <span className="mx-1 text-[#A49E95]">→</span>
                  {m.liquidation_down_pct ? fmtPct(m.liquidation_down_pct, { decimals: 2 }) : '—'}
                </dd>
              </div>
            )}
            {(m?.before_up_pct || m?.liquidation_up_pct) && (
              <div>
                <dt className="mb-0.5 text-[11px] text-[#6C6A64]">组合强平 ↑</dt>
                <dd className="font-medium text-[#181715]">
                  {m.before_up_pct ? fmtPct(m.before_up_pct, { decimals: 2 }) : '—'}
                  <span className="mx-1 text-[#A49E95]">→</span>
                  {m.liquidation_up_pct ? fmtPct(m.liquidation_up_pct, { decimals: 2 }) : '—'}
                </dd>
              </div>
            )}
            {op.event_id && (
              <div className="sm:col-start-3 sm:text-right sm:self-end">
                <dt className="mb-0.5 text-[11px] text-[#6C6A64]">关联动态</dt>
                <dd>
                  <Link className="font-medium text-[#97533E] hover:underline" to={`/events/${encodeURIComponent(op.event_id)}`}>
                    查看动态 ↗
                  </Link>
                </dd>
              </div>
            )}
          </dl>
          {fills.length > 0 && (
            <div className="mt-3 overflow-hidden rounded-lg border border-[#E6DFD8] bg-white">
              <RawOrders orders={fills} />
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function PositionDetailPanel({ position }: { position: PositionLifecycleGroup }) {
  const [oldestFirst, setOldestFirst] = useState(true);
  const [activeTimeMs, setActiveTimeMs] = useState<number | null>(null);
  const [expandedOpId, setExpandedOpId] = useState<string | null>(() => {
    const withEvt = position.operations.find(o => o.trade.event_id);
    return withEvt?.trade.operation_id ?? position.operations.at(-1)?.trade.operation_id ?? null;
  });

  useEffect(() => {
    const withEvt = position.operations.find(o => o.trade.event_id);
    setExpandedOpId(withEvt?.trade.operation_id ?? position.operations.at(-1)?.trade.operation_id ?? null);
    setActiveTimeMs(null);
  }, [position.lifecycle_id]); // eslint-disable-line react-hooks/exhaustive-deps

  const baseCoin = position.symbol.replace(/(USDT|USDC|BUSD|FDUSD)$/i, '') || position.symbol;
  const orderedOps = oldestFirst ? position.operations : [...position.operations].reverse();
  const realized = toNum(position.realized_pnl);
  const floating = toNum(position.floating_pnl);
  const total = toNum(position.total_pnl);

  return (
    <div className="border-t border-[#E6DFD8] bg-white p-4 lg:grid lg:grid-cols-[38%_1fr] lg:gap-5">
      <div className="min-w-0">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-[13.5px] font-semibold text-[#181715]" title="自开仓起的累计已实现盈亏与浮动盈亏之和">
            头寸权益变化
          </h3>
          <div className="flex flex-wrap gap-x-3 gap-y-1 text-[12px] text-[#6C6A64] num">
            <span>
              已实现 <b className={`ml-0.5 font-semibold ${pnlColor(realized)}`}>{signedFmt(realized)}</b>
            </span>
            <span>
              浮盈亏 <b className={`ml-0.5 font-semibold ${pnlColor(floating)}`}>{signedFmt(floating)}</b>
            </span>
            {position.status === 'DISCREPANCY' && position.difference != null && (
              <span
                className="rounded border border-[#E6DFD8] bg-[#F5F0E8] px-1.5 py-0.5 text-[11px] text-[#995F12]"
                title="交易所平仓盈亏减去累计成交盈亏"
              >
                差额 {signedFmt(toNum(position.difference))}
              </span>
            )}
          </div>
        </div>
        <PositionEquityChart
          series={position.series}
          operations={position.operations}
          totalPnl={total}
          activeTimeMs={activeTimeMs}
          onSelectTime={setActiveTimeMs}
        />
      </div>

      <div className="mt-4 min-w-0 lg:mt-0 lg:border-l lg:border-[#E6DFD8] lg:pl-5">
        <div className="mb-2 flex items-center justify-between gap-2">
          <h3 className="text-[13.5px] font-semibold text-[#181715]">
            操作历史 <small className="ml-1 font-normal text-[#6C6A64]">{position.operations.length} 次</small>
          </h3>
          <button
            type="button"
            onClick={() => setOldestFirst(v => !v)}
            className="cursor-pointer text-[12px] text-[#6C6A64] hover:text-[#97533E]"
          >
            {oldestFirst ? '时间正序 ↑' : '时间倒序 ↓'}
          </button>
        </div>

        <div className="hidden grid-cols-[1.08fr_0.86fr_1.05fr_1.55fr_1.12fr_0.92fr_10px] gap-x-1.5 rounded-md bg-[#F5F0E8] px-1.5 py-2 text-right text-[11.5px] text-[#6C6A64] md:grid">
          <span className="text-left">操作 / 时间</span>
          <span>成交均价</span>
          <span>仓位变化 ({baseCoin})</span>
          <span>持仓均价变化</span>
          <span>成交盈亏 / 占本金</span>
          <span>整仓盈亏</span>
          <span />
        </div>

        <div className="mt-0.5">
          {orderedOps.length === 0 ? (
            <p className="py-5 text-center text-[12.5px] text-[#6C6A64]">暂无可核对的操作记录</p>
          ) : (
            orderedOps.map(item => (
              <OperationItem
                key={item.trade.operation_id}
                item={item}
                baseCoin={baseCoin}
                expanded={expandedOpId === item.trade.operation_id}
                highlighted={activeTimeMs != null && item.trade.ended_at_ms === activeTimeMs}
                onToggle={() =>
                  setExpandedOpId(prev =>
                    prev === item.trade.operation_id ? null : item.trade.operation_id,
                  )
                }
                onHoverTime={setActiveTimeMs}
              />
            ))
          )}
        </div>
      </div>
    </div>
  );
}

export function OperationsFundsView({
  traderId,
  cycle,
  tzLabel,
}: {
  traderId: string;
  cycle?: number;
  tzLabel: string;
}) {
  const [range, setRange] = useState<RangeKey>('round');
  const [filter, setFilter] = useState<PosFilter>('all');
  const [expandedId, setExpandedId] = useState<string | null | undefined>(undefined);
  const [snapshotsOpen, setSnapshotsOpen] = useState(false);

  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ['ledger', traderId, 'operations-funds', cycle ?? 'latest'],
    queryFn: () => api.getOperationsFunds(traderId, cycle),
    refetchInterval: 30_000,
  });

  const positions = useMemo(() => data?.positions ?? [], [data?.positions]);
  const counts = useMemo(
    () => ({
      all: positions.length,
      open: positions.filter(p => p.is_open).length,
      closed: positions.filter(p => !p.is_open).length,
    }),
    [positions],
  );
  const visible = useMemo(
    () =>
      positions.filter(p => (filter === 'all' ? true : filter === 'open' ? p.is_open : !p.is_open)),
    [positions, filter],
  );

  useEffect(() => {
    setExpandedId(undefined);
  }, [traderId, cycle]);

  useEffect(() => {
    if (!visible.length) {
      setExpandedId(prev => (prev === null ? null : undefined));
      return;
    }
    setExpandedId(prev =>
      prev === null
        ? null
        : prev && visible.some(p => p.lifecycle_id === prev)
          ? prev
          : visible[0].lifecycle_id,
    );
  }, [visible]);

  const filteredSeries = useMemo(() => {
    const all = data?.account_series ?? [];
    if (range === 'round' || !all.length) return all;
    const cutoff = all[all.length - 1].time_ms - RANGE_MS[range];
    return all.filter(p => p.time_ms >= cutoff);
  }, [data?.account_series, range]);

  if (isLoading) {
    return <p className="py-10 text-center text-[13px] text-[#6C6A64]">正在加载操作与资金…</p>;
  }
  if (isError) {
    return (
      <p className="py-10 text-center text-[13px] text-[#6C6A64]">
        操作与资金读取失败，
        <button type="button" onClick={() => void refetch()} className="cursor-pointer text-[#97533E] underline">
          重新读取
        </button>
      </p>
    );
  }
  if (!data || !data.round) {
    return <p className="py-10 text-center text-[13px] text-[#6C6A64]">暂无资金周期记录</p>;
  }

  const r = data.round;
  const badge = !r.end ? EQUITY_BADGE[r.equity_status] : undefined;
  const pnlNum = r.pnl != null ? toNum(r.pnl) : null;
  const eqNum = r.estimated_balance != null ? toNum(r.estimated_balance) : null;
  const depNum = toNum(r.round_deposits);
  const wdrNum = toNum(r.round_withdrawals);

  return (
    <div className="space-y-4 bg-[#FAF9F5] p-3 sm:p-4">
      {/* Top Account Funds panel */}
      <div className="rounded-xl border border-[#E6DFD8] bg-white p-4 sm:p-5">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div className="text-[12px] text-[#6C6A64] num">
            本轮 {fmtUtc8(r.start)} – {r.end ? fmtUtc8(r.end) : '至今'} · {tzLabel}
          </div>
          {r.principal_estimated && (
            <span className="rounded border border-[#E6DFD8] bg-[#F5F0E8] px-2 py-0.5 text-[11px] text-[#6C6A64]">
              估算本金 {fmtUsd(r.round_principal, { decimals: 2 })}
            </span>
          )}
        </div>

        <div className="mb-4 grid grid-cols-2 items-center gap-y-3 md:grid-cols-[1.35fr_1.4fr_1fr_0.93fr]">
          <div className="pr-3">
            <p className="mb-1 flex items-center gap-2 text-[12px] text-[#6C6A64]">
              <span>账户权益 (USDT)</span>
              {badge && (
                <span className={`rounded border px-1.5 py-0.5 text-[10.5px] font-medium ${badge.cls}`}>
                  {badge.label}
                </span>
              )}
            </p>
            <strong className="num text-[22px] font-semibold tracking-tight text-[#181715] sm:text-[28px]">
              {eqNum != null ? moneyPlain(eqNum) : '—'}
            </strong>
          </div>

          <div className="border-l border-[#E6DFD8] pl-4 md:pl-7">
            <p className="mb-1 text-[12px] text-[#6C6A64]">本轮盈亏</p>
            <div className="flex flex-wrap items-baseline gap-2 num">
              <strong className={`text-[17px] font-semibold sm:text-[21px] ${pnlColor(pnlNum)}`}>
                {pnlNum != null ? signedFmt(pnlNum) : '—'}
              </strong>
              {r.pnl_pct != null && (
                <span className={`text-[12px] ${pnlColor(r.pnl_pct)}`}>
                  {fmtPct(r.pnl_pct, { signed: true, decimals: 2 })}
                </span>
              )}
            </div>
          </div>

          <div className="md:border-l md:border-[#E6DFD8] md:pl-7">
            <p className="mb-1 text-[12px] text-[#6C6A64]">累计转入</p>
            <strong className="num text-[17px] font-semibold text-[#181715] sm:text-[20px]">
              {moneyPlain(depNum)}
            </strong>
          </div>

          <div className="border-l border-[#E6DFD8] pl-4 md:pl-7">
            <p className="mb-1 text-[12px] text-[#6C6A64]">累计转出</p>
            <strong className="num text-[17px] font-semibold text-[#181715] sm:text-[20px]">
              {moneyPlain(wdrNum)}
            </strong>
          </div>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-4 text-[12px] text-[#6C6A64]">
            <span className="inline-flex items-center gap-1.5">
              <span className="inline-block w-4 border-t-2 border-[#97533E]" />
              账户权益
            </span>
            <span className="inline-flex items-center gap-1.5">
              <span className="inline-block w-4 border-t-2 border-dashed border-[#6C6A64]" />
              钱包余额
            </span>
          </div>
          <div className="flex gap-0.5 rounded-lg bg-[#F5F0E8] p-1" role="group" aria-label="资金图时间范围">
            {(
              [
                ['round', '本轮'],
                ['3d', '近 3 天'],
                ['24h', '近 24 小时'],
              ] as [RangeKey, string][]
            ).map(([k, label]) => (
              <button
                key={k}
                type="button"
                aria-pressed={range === k}
                onClick={() => setRange(k)}
                className={`cursor-pointer whitespace-nowrap rounded-md px-2.5 py-1 text-[12px] transition-colors ${
                  range === k
                    ? 'bg-[#181715] font-medium text-[#FAF9F5]'
                    : 'text-[#6C6A64] hover:text-[#181715]'
                }`}
              >
                {label}
              </button>
            ))}
          </div>
        </div>

        <AccountChart points={filteredSeries} transfers={data.transfers} />
      </div>

      {/* Positions Lifecycle Aggregation */}
      <div className="overflow-hidden rounded-xl border border-[#E6DFD8] bg-white">
        <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-3">
          <h2 className="text-[15px] font-semibold text-[#181715]">持仓头寸</h2>
          <div className="flex gap-0.5 rounded-lg bg-[#F5F0E8] p-1" role="group" aria-label="按持仓状态筛选">
            {(
              [
                ['all', '全部', counts.all],
                ['open', '持仓中', counts.open],
                ['closed', '已平仓', counts.closed],
              ] as [PosFilter, string, number][]
            ).map(([k, label, cnt]) => (
              <button
                key={k}
                type="button"
                aria-pressed={filter === k}
                onClick={() => setFilter(k)}
                className={`cursor-pointer whitespace-nowrap rounded-md px-2.5 py-1 text-[12px] transition-colors num ${
                  filter === k
                    ? 'bg-[#181715] font-medium text-[#FAF9F5]'
                    : 'text-[#6C6A64] hover:text-[#181715]'
                }`}
              >
                {label}
                <span className="ml-1 opacity-75">{cnt}</span>
              </button>
            ))}
          </div>
        </div>

        <div
          aria-hidden="true"
          className="hidden grid-cols-[1.5fr_0.8fr_1.15fr_0.65fr_1fr_1.1fr_12px] items-center gap-2.5 border-t border-[#E6DFD8] bg-[#F5F0E8] px-4 py-2 text-[12px] text-[#6C6A64] sm:grid"
        >
          <span>合约 / 方向</span>
          <span>状态</span>
          <span>开仓时间</span>
          <span className="text-center">操作</span>
          <span className="text-center">权益走势</span>
          <span className="text-right">整仓盈亏</span>
          <span />
        </div>

        {visible.length === 0 ? (
          <p className="border-t border-[#E6DFD8] py-8 text-center text-[13px] text-[#6C6A64]">
            当前筛选条件下暂无持仓头寸
          </p>
        ) : (
          visible.map(p => {
            const isExpanded = expandedId === p.lifecycle_id;
            const isLong = p.position_side === 'LONG';
            const totalNum = toNum(p.total_pnl);
            return (
              <div key={p.lifecycle_id}>
                <button
                  type="button"
                  aria-expanded={isExpanded}
                  onClick={() => setExpandedId(isExpanded ? null : p.lifecycle_id)}
                  className={`grid w-full cursor-pointer grid-cols-[auto_1fr_auto_12px] items-center gap-x-2.5 gap-y-1 border-t border-[#E6DFD8] px-4 py-3.5 text-left transition-colors sm:grid-cols-[1.5fr_0.8fr_1.15fr_0.65fr_1fr_1.1fr_12px] num ${
                    isExpanded
                      ? 'bg-[#CC785C]/[0.07] shadow-[inset_3px_0_#97533E]'
                      : 'hover:bg-[#FAF9F5]'
                  }`}
                >
                  <span className="flex items-center gap-1.5 whitespace-nowrap">
                    <strong className="text-[13.5px] font-semibold text-[#181715]">{p.symbol}</strong>
                    <span
                      className={`rounded px-1.5 py-0.5 text-[11px] font-medium ${
                        isLong ? 'bg-[#228B67]/10 text-[#228B67]' : 'bg-[#C64545]/10 text-[#C64545]'
                      }`}
                    >
                      {isLong ? '多' : '空'}
                    </span>
                  </span>

                  <span className={`whitespace-nowrap text-[12px] ${p.is_open ? 'text-[#181715]' : 'text-[#6C6A64]'}`}>
                    <span
                      className={`mr-1.5 inline-block h-1.5 w-1.5 rounded-full align-middle ${
                        p.is_open ? 'bg-[#228B67]' : 'bg-[#A49E95]'
                      }`}
                    />
                    {p.is_open ? '持仓中' : '已平仓'}
                  </span>

                  <time className="col-start-1 row-start-2 text-[11.5px] text-[#6C6A64] sm:col-auto sm:row-auto sm:text-[12px]">
                    {fmtShortTime(p.opened_at_ms, true)}
                  </time>

                  <span className="col-start-2 row-start-2 text-[11.5px] text-[#6C6A64] sm:col-auto sm:row-auto sm:text-center sm:text-[12.5px] sm:text-[#181715]">
                    {p.operation_count} 次
                  </span>

                  <span className="hidden sm:block">
                    <Sparkline values={p.sparkline} totalPnl={totalNum} />
                  </span>

                  <strong
                    className={`col-start-3 row-span-2 row-start-1 whitespace-nowrap text-right text-[14px] font-semibold sm:col-auto sm:row-auto ${pnlColor(
                      totalNum,
                    )}`}
                  >
                    {signedFmt(totalNum)}
                  </strong>

                  <span
                    aria-hidden="true"
                    className={`col-start-4 row-span-2 row-start-1 h-[7px] w-[7px] justify-self-end border-b-[1.5px] border-r-[1.5px] border-[#6C6A64] transition-transform sm:col-auto sm:row-auto ${
                      isExpanded ? '-rotate-135 translate-y-[1px]' : 'rotate-45 -translate-y-[1px]'
                    }`}
                  />
                </button>
                {isExpanded && <PositionDetailPanel position={p} />}
              </div>
            );
          })
        )}
      </div>

      {/* Collapsible raw snapshot inspector */}
      <details
        className="overflow-hidden rounded-xl border border-[#E6DFD8] bg-white"
        onToggle={e => setSnapshotsOpen((e.currentTarget as HTMLDetailsElement).open)}
      >
        <summary className="cursor-pointer select-none px-4 py-2.5 text-[12.5px] text-[#6C6A64] hover:bg-[#FAF9F5] hover:text-[#181715]">
          查看原始权益快照明细
        </summary>
        {snapshotsOpen && (
          <div className="border-t border-[#E6DFD8]">
            <SnapshotRows key={r.start_ms} traderId={traderId} cycle={r.start_ms} />
          </div>
        )}
      </details>
    </div>
  );
}

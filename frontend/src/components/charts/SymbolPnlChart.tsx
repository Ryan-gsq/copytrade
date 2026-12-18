import { useMemo } from 'react';
import type { EChartsOption } from 'echarts';
import type { AnalyticsData } from '../../api/types';
import { toNum } from '../../lib/format';
import { EChartBox } from './EChartBox';

export function SymbolPnlChart({ rows }: { rows: AnalyticsData['symbol_pnl'] }) {
  const top = rows.slice(0, 12);
  const bySymbol = useMemo(() => new Map(top.map((r) => [r.symbol, r])), [top]);
  const option = useMemo<EChartsOption>(() => {
    const labels = top.map((r) => r.symbol).reverse();
    const longs = top.map((r) => toNum(r.long_pnl)).reverse();
    const shorts = top.map((r) => toNum(r.short_pnl)).reverse();
    return {
      animationDuration: 300,
      tooltip: {
        trigger: 'axis',
        axisPointer: { type: 'shadow' },
        backgroundColor: '#181715',
        borderColor: '#302D29',
        textStyle: { color: '#FAF9F5', fontSize: 12, fontFamily: 'JetBrains Mono, monospace' },
        formatter: (params: unknown) => {
          const list = Array.isArray(params) ? params : [];
          if (!list.length) return '';
          const sym = String((list[0] as { axisValue?: string }).axisValue ?? '');
          const row = bySymbol.get(sym);
          if (!row) return sym;
          const fmt = (v: string) => {
            const n = toNum(v);
            return `${n >= 0 ? '+' : '-'}$${Math.abs(n).toLocaleString('en-US', { maximumFractionDigits: 2 })}`;
          };
          return `<div style="line-height:1.6"><strong>${sym}</strong><br/>做多 (${row.long_count}): ${fmt(row.long_pnl)}<br/>做空 (${row.short_count}): ${fmt(row.short_pnl)}<br/>净 PnL: <strong>${fmt(row.net_pnl)}</strong></div>`;
        },
      },
      legend: { top: 0, right: 0, textStyle: { color: '#6C6A64', fontSize: 11.5 }, data: ['做多 PnL', '做空 PnL'] },
      grid: { left: 96, right: 20, top: 30, bottom: 24 },
      xAxis: {
        type: 'value',
        splitLine: { lineStyle: { color: '#EBE6DF' } },
        axisLabel: {
          color: '#8E8B82',
          fontSize: 10.5,
          fontFamily: 'JetBrains Mono, monospace',
          formatter: (v: number) => (Math.abs(v) >= 1000 ? `${(v / 1000).toFixed(0)}k` : `${v}`),
        },
      },
      yAxis: {
        type: 'category',
        data: labels,
        axisLine: { lineStyle: { color: '#E6DFD8' } },
        axisLabel: { color: '#141413', fontSize: 11.5, fontFamily: 'JetBrains Mono, monospace' },
      },
      series: [
        { name: '做多 PnL', type: 'bar', data: longs, itemStyle: { color: '#228B67', borderRadius: 2 }, barMaxWidth: 12 },
        { name: '做空 PnL', type: 'bar', data: shorts, itemStyle: { color: '#3B66B0', borderRadius: 2 }, barMaxWidth: 12 },
      ],
    };
  }, [top, bySymbol]);

  if (top.length === 0) {
    return <div className="h-[220px] flex items-center justify-center text-[13px] text-[#8E8B82]">暂无已平仓品种归因数据</div>;
  }
  return (
    <div>
      <EChartBox option={option} height={Math.max(220, top.length * 36 + 50)} />
      {rows.length > 12 ? (
        <div className="mt-1 text-right text-[11px] text-[#8E8B82] num">
          按净 PnL 绝对值展示前 12 / 共 {rows.length} 个合约
        </div>
      ) : null}
    </div>
  );
}

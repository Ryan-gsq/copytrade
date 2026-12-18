import { useMemo } from 'react';
import type { EChartsOption } from 'echarts';
import type { EquityCashflow } from '../../api/types';
import { fmtUtcDayWindowLocal, toNum } from '../../lib/format';
import { EChartBox } from './EChartBox';

function fmtAxis(v: number): string {
  const abs = Math.abs(v);
  if (abs >= 1_000_000) return `${(v / 1_000_000).toFixed(abs >= 10_000_000 ? 0 : 1)}M`;
  if (abs >= 1_000) return `${(v / 1_000).toFixed(0)}k`;
  return `${v}`;
}

export function DualEquityChart({ data }: { data: EquityCashflow }) {
  const option = useMemo<EChartsOption>(() => {
    const dates = data.points.map((p) => p.date_utc.slice(5));
    const dateIndex = new Map<string, number>();
    data.points.forEach((p, idx) => dateIndex.set(p.date_utc, idx));

    const cumPnl = data.points.map((p) => toNum(p.cumulative_pnl));
    const eodBal = data.points.map((p) => toNum(p.eod_real_balance));
    const deposits = data.points.map((p) => toNum(p.daily_deposit));
    const withdrawals = data.points.map((p) => -Math.abs(toNum(p.daily_withdrawal)));

    // Keep text labels on up to the 4 deepest zones so labels never collide; ALL zones keep the red shaded box
    const topZoneSet = new Set(
      [...data.drawdown_zones]
        .sort((a, b) => Math.abs(toNum(b.max_drawdown_pct)) - Math.abs(toNum(a.max_drawdown_pct)))
        .slice(0, 4)
        .map((z) => `${z.start_date}:${z.end_date}`)
    );

    const markAreas = data.drawdown_zones
      .map((z) => {
        const sIdx = dateIndex.get(z.start_date);
        const eIdx = dateIndex.get(z.end_date);
        if (sIdx === undefined || eIdx === undefined) return null;
        // ECharts category axes round fractional indices to integers; expand single-day bands to an adjacent integer bar
        let x0 = sIdx;
        let x1 = eIdx;
        if (x0 === x1 && dates.length > 1) {
          if (x0 > 0) x0 = x0 - 1;
          else x1 = x1 + 1;
        }
        const showLabel = topZoneSet.has(`${z.start_date}:${z.end_date}`);
        return [
          { xAxis: x0, name: showLabel ? z.label : '' },
          { xAxis: x1 },
        ];
      })
      .filter((x): x is NonNullable<typeof x> => x !== null);

    return {
      animationDuration: 300,
      textStyle: { fontFamily: 'Inter, Noto Sans SC, sans-serif', color: '#6C6A64' },
      tooltip: {
        trigger: 'axis',
        axisPointer: { type: 'line', lineStyle: { color: '#CC785C', type: 'dashed', width: 1 } },
        backgroundColor: '#181715',
        borderColor: '#302D29',
        borderWidth: 1,
        textStyle: { color: '#FAF9F5', fontSize: 12, fontFamily: 'JetBrains Mono, monospace' },
        formatter: (params: unknown) => {
          const list = Array.isArray(params) ? params : [];
          if (!list.length) return '';
          const idx = (list[0] as { dataIndex?: number }).dataIndex ?? 0;
          const pt = data.points[idx];
          if (!pt) return '';
          const fmt = (n: number, signed = false) =>
            `${signed && n > 0 ? '+' : n < 0 ? '-' : ''}$${Math.abs(n).toLocaleString('en-US', { maximumFractionDigits: 0 })}`;
          const chg = toNum(pt.daily_pnl_change);
          const dd = Math.abs(toNum(pt.drawdown_from_peak_pct));
          const lines = [
            `<div style="font-weight:600;margin-bottom:2px;color:#FAF9F5">${pt.date_utc}${pt.annotation ? ` · ${pt.annotation}` : ''}</div>`,
            `<div style="font-size:10.5px;color:#A09D96;margin-bottom:5px">${fmtUtcDayWindowLocal(pt.date_utc)}</div>`,
            `<div><span style="color:#6B97E0">●</span> 累计 PnL: ${fmt(toNum(pt.cumulative_pnl), true)}</div>`,
            `<div><span style="color:${chg >= 0 ? '#3BA88A' : '#E06C6C'}">●</span> 当日交易 PnL: ${fmt(chg, true)}</div>`,
            `<div><span style="color:#E8A543">●</span> 日末真实余额: ${fmt(toNum(pt.eod_real_balance))}</div>`,
            `<div><span style="color:#3BA88A">■</span> 当日入金: ${fmt(toNum(pt.daily_deposit), true)}</div>`,
            `<div><span style="color:#E06C6C">■</span> 当日提现: ${fmt(-Math.abs(toNum(pt.daily_withdrawal)), true)}</div>`,
            `<div style="color:${dd >= 15 ? '#F29C9C' : '#A09D96'};margin-top:3px">净值回撤 (TWR): ${dd === 0 ? '0.0%' : `-${dd.toFixed(1)}%`}</div>`,
          ];
          return lines.join('');
        },
      },
      axisPointer: { link: [{ xAxisIndex: 'all' }] },
      legend: {
        top: 0,
        left: 0,
        itemWidth: 14,
        itemHeight: 8,
        textStyle: { color: '#6C6A64', fontSize: 11.5 },
        data: ['累计 PnL', '日末真实余额', '入金', '提现'],
      },
      grid: [
        { left: 60, right: 16, top: 38, height: '50%' },
        { left: 60, right: 16, top: '71%', height: '20%' },
      ],
      xAxis: [
        {
          type: 'category',
          gridIndex: 0,
          data: dates,
          axisLine: { lineStyle: { color: '#E6DFD8' } },
          axisLabel: { show: false },
          axisTick: { show: false },
        },
        {
          type: 'category',
          gridIndex: 1,
          data: dates,
          axisLine: { lineStyle: { color: '#E6DFD8' } },
          axisLabel: { color: '#8E8B82', fontSize: 10.5, fontFamily: 'JetBrains Mono, monospace' },
          axisTick: { show: false },
        },
      ],
      yAxis: [
        {
          type: 'value',
          gridIndex: 0,
          splitNumber: 4,
          splitLine: { lineStyle: { color: '#EBE6DF' } },
          axisLabel: {
            color: '#8E8B82',
            fontSize: 10.5,
            fontFamily: 'JetBrains Mono, monospace',
            formatter: fmtAxis,
          },
        },
        {
          type: 'value',
          gridIndex: 1,
          splitNumber: 2,
          splitLine: { lineStyle: { color: '#EBE6DF' } },
          axisLabel: {
            color: '#8E8B82',
            fontSize: 10,
            fontFamily: 'JetBrains Mono, monospace',
            formatter: fmtAxis,
          },
        },
      ],
      series: [
        {
          name: '累计 PnL',
          type: 'line',
          xAxisIndex: 0,
          yAxisIndex: 0,
          data: cumPnl,
          smooth: false,
          symbol: 'none',
          lineStyle: { color: '#3B66B0', width: 2 },
          itemStyle: { color: '#3B66B0' },
          markArea: markAreas.length
            ? {
                silent: true,
                itemStyle: {
                  color: 'rgba(198, 69, 69, 0.11)',
                  borderColor: 'rgba(198, 69, 69, 0.28)',
                  borderWidth: 1,
                },
                label: {
                  color: '#B53838',
                  fontSize: 10,
                  fontFamily: 'JetBrains Mono, monospace',
                  position: 'top',
                  distance: 4,
                },
                data: markAreas as never,
              }
            : undefined,
        },
        {
          name: '日末真实余额',
          type: 'line',
          xAxisIndex: 0,
          yAxisIndex: 0,
          data: eodBal,
          smooth: false,
          symbol: 'none',
          lineStyle: { color: '#D48A1E', width: 1.8, type: 'dashed' },
          itemStyle: { color: '#D48A1E' },
        },
        {
          name: '入金',
          type: 'bar',
          xAxisIndex: 1,
          yAxisIndex: 1,
          stack: 'flow',
          data: deposits,
          itemStyle: { color: '#228B67', borderRadius: [2, 2, 0, 0] },
          barMaxWidth: 16,
        },
        {
          name: '提现',
          type: 'bar',
          xAxisIndex: 1,
          yAxisIndex: 1,
          stack: 'flow',
          data: withdrawals,
          itemStyle: { color: '#C64545', borderRadius: [0, 0, 2, 2] },
          barMaxWidth: 16,
        },
      ],
    };
  }, [data]);

  if (data.points.length === 0) {
    return (
      <div className="h-[260px] flex items-center justify-center text-[13px] text-[#8E8B82] bg-[#FAF9F5] rounded-[8px] border border-[#EBE6DF]">
        暂无日线权益与出入金数据
      </div>
    );
  }

  return <EChartBox option={option} height={350} />;
}

import { useMemo } from 'react';
import type { EChartsOption } from 'echarts';
import type { AnalyticsData } from '../../api/types';
import { toNum } from '../../lib/format';
import { EChartBox } from './EChartBox';

export function CohortChart({ cohorts }: { cohorts: AnalyticsData['copyist_cohorts']['cohorts'] }) {
  const option = useMemo<EChartsOption>(() => {
    const labels = cohorts.map((c) => c.label);
    const pnls = cohorts.map((c) => toNum(c.total_pnl));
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
          const idx = (list[0] as { dataIndex?: number })?.dataIndex ?? 0;
          const c = cohorts[idx];
          if (!c) return '';
          return [
            `<div style="font-weight:600;margin-bottom:4px">入场 ${c.label}</div>`,
            `<div>人数: ${c.count}（胜 ${c.win_count} / 负 ${c.loss_count}）</div>`,
            `<div>总 PnL: $${toNum(c.total_pnl).toLocaleString('en-US', { maximumFractionDigits: 0 })}</div>`,
            `<div>中位收益率: ${c.median_roi_pct}%</div>`,
          ].join('');
        },
      },
      grid: { left: 56, right: 16, top: 20, bottom: 28 },
      xAxis: {
        type: 'category',
        data: labels,
        axisLine: { lineStyle: { color: '#E6DFD8' } },
        axisLabel: { color: '#3D3D3A', fontSize: 11.5 },
      },
      yAxis: {
        type: 'value',
        splitLine: { lineStyle: { color: '#EBE6DF' } },
        axisLabel: {
          color: '#8E8B82',
          fontSize: 10.5,
          fontFamily: 'JetBrains Mono, monospace',
          formatter: (v: number) => (Math.abs(v) >= 1000 ? `${(v / 1000).toFixed(0)}k` : `${v}`),
        },
      },
      series: [
        {
          name: '分组总 PnL',
          type: 'bar',
          barMaxWidth: 38,
          data: pnls.map((v) => ({
            value: v,
            itemStyle: { color: v >= 0 ? '#228B67' : '#C64545', borderRadius: v >= 0 ? [4, 4, 0, 0] : [0, 0, 4, 4] },
          })),
        },
      ],
    };
  }, [cohorts]);

  return <EChartBox option={option} height={240} />;
}

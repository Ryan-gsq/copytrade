import { useMemo } from 'react';
import type { EChartsOption } from 'echarts';
import type { AnalyticsData } from '../../api/types';
import { fmtDecimal, toNum } from '../../lib/format';
import { EChartBox } from './EChartBox';

export function MfeMaeChart({ groups }: { groups: AnalyticsData['mfe_mae']['groups'] }) {
  const option = useMemo<EChartsOption>(() => {
    const rev = [...groups].reverse();
    const labels = rev.map((g) => `${g.label} (${g.count})`);
    const mae = rev.map((g) => -Math.abs(toNum(g.avg_mae_pct)));
    const mfe = rev.map((g) => Math.abs(toNum(g.avg_mfe_pct)));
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
          const g = rev[idx];
          if (!g) return '';
          return `<div><b>${g.label}</b> (${g.count} 笔)</div><div style="color:#3BA88A">平均 MFE: +${Math.abs(toNum(g.avg_mfe_pct)).toFixed(1)}%</div><div style="color:#E06C6C">平均 MAE: -${Math.abs(toNum(g.avg_mae_pct)).toFixed(1)}%</div>`;
        },
      },
      legend: { top: 0, right: 0, textStyle: { color: '#6C6A64', fontSize: 11.5 }, data: ['MAE 最大浮亏', 'MFE 最大浮盈'] },
      grid: { left: 132, right: 20, top: 30, bottom: 24 },
      xAxis: {
        type: 'value',
        splitLine: { lineStyle: { color: '#EBE6DF' } },
        axisLabel: { color: '#8E8B82', fontSize: 10.5, fontFamily: 'JetBrains Mono, monospace', formatter: (v: number) => `${fmtDecimal(v)}%` },
      },
      yAxis: {
        type: 'category',
        data: labels,
        axisLine: { lineStyle: { color: '#141413', width: 1 } },
        axisLabel: { color: '#252523', fontSize: 11.5 },
      },
      series: [
        {
          name: 'MAE 最大浮亏',
          type: 'bar',
          stack: 'ex',
          data: mae,
          barMaxWidth: 18,
          itemStyle: { color: '#C64545', borderRadius: [3, 0, 0, 3] },
        },
        {
          name: 'MFE 最大浮盈',
          type: 'bar',
          stack: 'ex',
          data: mfe,
          barMaxWidth: 18,
          itemStyle: { color: '#228B67', borderRadius: [0, 3, 3, 0] },
        },
      ],
    };
  }, [groups]);

  if (groups.length === 0) {
    return <div className="h-[220px] flex items-center justify-center text-[13px] text-[#8E8B82]">暂无 MFE / MAE 分组数据</div>;
  }
  return <EChartBox option={option} height={Math.max(220, groups.length * 40 + 50)} />;
}

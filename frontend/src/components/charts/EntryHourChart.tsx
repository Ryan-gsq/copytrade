import { useMemo } from 'react';
import type { EChartsOption } from 'echarts';
import type { AnalyticsData } from '../../api/types';
import { EChartBox } from './EChartBox';

export function EntryHourChart({ data }: { data: AnalyticsData['entry_hours'] }) {
  const option = useMemo<EChartsOption>(() => {
    const labels = data.hours.map((h) => String(h.hour).padStart(2, '0'));
    const counts = data.hours.map((h) => h.count);
    const maxCount = Math.max(1, ...counts);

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
          return `${String(idx).padStart(2, '0')}:00–${String(idx).padStart(2, '0')}:59 (${data.timezone || 'UTC+8'})<br/>开仓频次: ${counts[idx]} 次`;
        },
      },
      grid: { left: 36, right: 12, top: 18, bottom: 26 },
      xAxis: {
        type: 'category',
        data: labels,
        axisLine: { lineStyle: { color: '#E6DFD8' } },
        axisLabel: { color: '#6C6A64', fontSize: 10, fontFamily: 'JetBrains Mono, monospace' },
      },
      yAxis: {
        type: 'value',
        minInterval: 1,
        splitLine: { lineStyle: { color: '#EBE6DF' } },
        axisLabel: { color: '#8E8B82', fontSize: 10, fontFamily: 'JetBrains Mono, monospace' },
      },
      series: [
        {
          type: 'bar',
          data: counts.map((v) => ({
            value: v,
            itemStyle: {
              color: v >= maxCount * 0.75 ? '#A9583E' : '#CC785C',
              borderRadius: [3, 3, 0, 0],
            },
          })),
          barMaxWidth: 16,
        },
      ],
    };
  }, [data]);

  return <EChartBox option={option} height={240} />;
}

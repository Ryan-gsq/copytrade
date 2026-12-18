import { toNum } from '../../lib/format';

export function Sparkline({ items, width = 84, height = 26 }: { items: Array<{ v: string }>; width?: number; height?: number }) {
  if (!items || items.length < 2) {
    return <span className="num text-[11px] text-[#8E8B82]">—</span>;
  }
  const vals = items.map((i) => toNum(i.v));
  const min = Math.min(...vals);
  const max = Math.max(...vals);
  const span = max - min || 1;
  const pts = vals
    .map((v, idx) => {
      const x = (idx / (vals.length - 1)) * (width - 2) + 1;
      const y = height - 2 - ((v - min) / span) * (height - 4);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(' ');
  const positive = vals[vals.length - 1] >= vals[0];
  return (
    <svg width={width} height={height} viewBox={`0 0 ${width} ${height}`} className="overflow-visible">
      <polyline
        fill="none"
        stroke={positive ? '#228B67' : '#C64545'}
        strokeWidth="1.5"
        strokeLinecap="round"
        strokeLinejoin="round"
        points={pts}
      />
    </svg>
  );
}

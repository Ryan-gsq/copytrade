import type { ReactNode } from 'react';

interface KpiCardProps {
  label: string;
  value: string;
  sub?: ReactNode;
  tone?: 'default' | 'profit' | 'loss' | 'risk';
  highlight?: boolean;
}

export function KpiCard({ label, value, sub, tone = 'default', highlight = false }: KpiCardProps) {
  const valueClass =
    tone === 'profit'
      ? 'text-[#228B67]'
      : tone === 'loss'
      ? 'text-[#C64545]'
      : tone === 'risk'
      ? 'text-[#B87414]'
      : 'text-[#141413]';

  return (
    <div
      className={`rounded-[12px] border px-4 py-3.5 ${
        highlight ? 'bg-[#FBF1DF]/55 border-[#EAD0A2]' : 'bg-white border-[#E6DFD8]'
      }`}
    >
      <div className="text-[12px] font-medium text-[#6C6A64]">{label}</div>
      <div className={`num mt-1.5 text-[24px] leading-tight font-medium tracking-tight ${valueClass}`}>
        {value}
      </div>
      {sub ? <div className="mt-1.5 text-[12px] text-[#6C6A64] leading-snug">{sub}</div> : null}
    </div>
  );
}

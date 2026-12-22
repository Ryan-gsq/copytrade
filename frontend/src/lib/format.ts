const MAX_DECIMALS = 4;
const MIN_DISPLAY_UNIT = 10 ** -MAX_DECIMALS;

export function toNum(v: string | number | null | undefined): number {
  if (v === null || v === undefined || v === '') return 0;
  const n = typeof v === 'number' ? v : Number(v);
  return Number.isFinite(n) ? n : 0;
}

export function fmtUsd(v: string | number | null | undefined, opts: { signed?: boolean; compact?: boolean; decimals?: number } = {}): string {
  if (v === null || v === undefined || v === '') return '—';
  const n = toNum(v);
  const abs = Math.abs(n);
  const sign = n < 0 ? '-' : opts.signed && n > 0 ? '+' : '';
  if (opts.compact) {
    if (abs >= 1_000_000) return `${sign}$${(abs / 1_000_000).toFixed(2)}M`;
    if (abs >= 10_000) return `${sign}$${(abs / 1_000).toFixed(1)}k`;
  }
  const decimals = Math.min(MAX_DECIMALS, opts.decimals ?? (abs >= 1000 ? 0 : 2));
  return `${sign}$${abs.toLocaleString('en-US', { minimumFractionDigits: decimals, maximumFractionDigits: decimals })}`;
}

export function fmtUsdt(v: string | number | null | undefined, opts: { signed?: boolean; decimals?: number } = {}): string {
  if (v === null || v === undefined || v === '') return '—';
  const n = toNum(v);
  const abs = Math.abs(n);
  const sign = n < 0 ? '-' : opts.signed && n > 0 ? '+' : '';
  const decimals = Math.min(MAX_DECIMALS, opts.decimals ?? 2);
  return `${sign}${abs.toLocaleString('en-US', { minimumFractionDigits: decimals, maximumFractionDigits: decimals })} USDT`;
}

export function fmtPct(v: string | number | null | undefined, opts: { signed?: boolean; decimals?: number } = {}): string {
  if (v === null || v === undefined || v === '') return '—';
  const n = toNum(v);
  const sign = n < 0 ? '-' : opts.signed && n > 0 ? '+' : '';
  const d = Math.min(MAX_DECIMALS, opts.decimals ?? 1);
  return `${sign}${Math.abs(n).toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d })}%`;
}

export function fmtLeverage(value: string | null): string {
  return value == null ? '—' : `${toNum(value).toFixed(2)}x`;
}

export function fmtDecimal(v: unknown, minimumFractionDigits = 0, useGrouping = false): string {
  if ((typeof v !== 'number' && typeof v !== 'string') || v === '') return '—';
  const n = Number(v);
  if (!Number.isFinite(n)) return '—';
  if (n !== 0 && Math.abs(n) < MIN_DISPLAY_UNIT) {
    return n < 0 ? `>-${MIN_DISPLAY_UNIT}` : `<${MIN_DISPLAY_UNIT}`;
  }
  return n.toLocaleString('en-US', { useGrouping, minimumFractionDigits, maximumFractionDigits: MAX_DECIMALS });
}

export function fmtQty(v: string | number | null | undefined): string {
  return fmtDecimal(v, 0, true);
}

export function fmtPrice(v: string | number | null | undefined): string {
  return fmtDecimal(v, 2, true);
}

export function fmtChartAxis(v: number): string {
  const abs = Math.abs(v);
  if (abs >= 1_000_000) return `${(v / 1_000_000).toFixed(abs >= 10_000_000 ? 0 : 1)}M`;
  if (abs >= 1_000) return `${(v / 1_000).toFixed(0)}k`;
  return fmtDecimal(v);
}

export function fmtRelative(iso: string | null | undefined): string {
  if (!iso) return '—';
  const diffSec = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 1000));
  if (diffSec < 60) return `${diffSec}s 前`;
  const min = Math.floor(diffSec / 60);
  if (min < 60) return `${min} 分钟前`;
  const hr = Math.floor(min / 60);
  if (hr < 48) return `${hr} 小时前`;
  return `${Math.floor(hr / 24)} 天前`;
}

const FALLBACK_TZ = 'Asia/Shanghai';

export function getSystemTimeZone(): string {
  try {
    const resolved = Intl.DateTimeFormat().resolvedOptions().timeZone;
    return resolved || FALLBACK_TZ;
  } catch {
    return FALLBACK_TZ;
  }
}

export function getTzLabel(date: Date = new Date()): string {
  const tz = getSystemTimeZone();
  try {
    const parts = new Intl.DateTimeFormat('en-US', {
      timeZone: tz,
      timeZoneName: 'shortOffset',
    }).formatToParts(date);
    const raw = parts.find((p) => p.type === 'timeZoneName')?.value ?? '';
    if (raw === 'GMT' || raw === 'UTC') return 'UTC';
    if (raw.startsWith('GMT')) return `UTC${raw.slice(3)}`;
    if (raw.startsWith('UTC')) return raw;
  } catch {
    // ignore
  }
  const offsetMin = -date.getTimezoneOffset();
  if (offsetMin === 0) return 'UTC';
  const sign = offsetMin > 0 ? '+' : '-';
  const abs = Math.abs(offsetMin);
  const h = Math.floor(abs / 60);
  const m = abs % 60;
  return m === 0 ? `UTC${sign}${h}` : `UTC${sign}${h}:${String(m).padStart(2, '0')}`;
}

export function fmtLocal(iso: string | null | undefined, withDate = true): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '—';
  const tz = getSystemTimeZone();
  const fmt = new Intl.DateTimeFormat('zh-CN', {
    timeZone: tz,
    hour12: false,
    ...(withDate ? { month: '2-digit', day: '2-digit' } : {}),
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
  return fmt.format(d).replace(/\//g, '-');
}

/** Alias kept for existing callers; always formats in system timezone (default UTC+8). */
export const fmtUtc8 = fmtLocal;

export function fmtUtcDayWindowLocal(dateUtc: string): string {
  // Binance daily snapshot `dateUtc` covers [dateUtc 00:00Z, dateUtc+1 00:00Z)
  const start = new Date(`${dateUtc}T00:00:00Z`);
  if (Number.isNaN(start.getTime())) return dateUtc;
  const end = new Date(start.getTime() + 86_400_000);
  const tz = getSystemTimeZone();
  const f = new Intl.DateTimeFormat('zh-CN', {
    timeZone: tz,
    hour12: false,
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  });
  return `${f.format(start).replace(/\//g, '-')} – ${f.format(end).replace(/\//g, '-')} ${getTzLabel(end)}`;
}

export function fmtDurationFrom(iso: string | null | undefined): string {
  if (!iso) return '—';
  const mins = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 60000));
  if (mins < 60) return `${mins}m`;
  const h = Math.floor(mins / 60);
  const m = mins % 60;
  if (h >= 48) return `${Math.floor(h / 24)}d ${h % 24}h`;
  return `${h}h ${m}m`;
}

export function fmtDaysRunning(iso: string | null | undefined): string {
  if (!iso) return '—';
  const days = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 86_400_000));
  return `${days} 天`;
}

export function pnlColor(v: string | number | null | undefined): string {
  const n = toNum(v);
  if (n > 0) return 'text-[#228B67]';
  if (n < 0) return 'text-[#C64545]';
  return 'text-[#6C6A64]';
}

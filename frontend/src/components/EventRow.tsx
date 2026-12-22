import { ChevronRight } from 'lucide-react';
import { Link } from 'react-router-dom';
import type { FeedEvent } from '../api/types';
import { fmtUtc8 } from '../lib/format';
import { MergeChip, TopicBadge } from './Badges';

interface EventRowProps {
  event: FeedEvent;
  selected?: boolean;
  onSelect?: (event: FeedEvent) => void;
  compact?: boolean;
  dark?: boolean;
  linkToLanding?: boolean;
}

export function EventRow({ event, selected = false, onSelect, compact = false, dark = false, linkToLanding = false }: EventRowProps) {
  const recovered = event.action === 'RISK_RECOVERED';

  const inner = (
    <div
      className={`relative text-left w-full transition-colors ${
        dark
          ? `px-3.5 py-3 border-b border-[#252320] ${selected ? 'bg-[#252320]' : 'hover:bg-[#201E1B]'}`
          : `px-4 py-3.5 border-b border-[#EBE6DF] ${
              selected ? 'bg-[#F5F0E8]' : 'bg-white hover:bg-[#FAF9F5]'
            }`
      } ${recovered ? 'border-l-[3px] border-l-[#228B67]' : event.has_risk ? 'border-l-[3px] border-l-[#D48A1E]' : ''}`}
    >
      <div className="flex items-start justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5 min-w-0">
          {event.matched_topics.map((t) => (
            <TopicBadge key={t} topic={t} recovered={recovered} dark={dark} />
          ))}
          <MergeChip count={event.merge_count} windowSeconds={event.merge_window_seconds} />
        </div>
        <span className={`num text-[11px] whitespace-nowrap shrink-0 ${dark ? 'text-[#8E8B82]' : 'text-[#8E8B82]'}`}>
          {fmtUtc8(event.occurred_at, !compact)}
        </span>
      </div>

      <div className="mt-1.5 flex items-baseline justify-between gap-2">
        <div className={`text-[13.5px] font-medium truncate ${dark ? 'text-[#FAF9F5]' : 'text-[#141413]'}`}>
          <span>{event.trader_name}</span>
          <span className={dark ? 'text-[#6C6A64] mx-1.5' : 'text-[#8E8B82] mx-1.5'}>·</span>
          <span>{event.title}</span>
        </div>
        {!compact ? (
          <ChevronRight className={`h-4 w-4 shrink-0 ${dark ? 'text-[#6C6A64]' : 'text-[#A09D96]'}`} strokeWidth={1.5} />
        ) : null}
      </div>

      <p className={`mt-0.5 text-[12.5px] leading-snug ${dark ? 'text-[#A09D96]' : 'text-[#3D3D3A]'}`}>
        {event.summary}
      </p>

      {event.risk_reason && event.primary_topic !== 'risk' ? (
        <div
          className={`mt-1.5 text-[11.5px] font-medium ${
            dark ? 'text-[#F3C270]' : 'text-[#9E5E0A]'
          }`}
        >
          风险依据：{event.risk_reason}
        </div>
      ) : null}

      {!compact && event.deliveries.length > 0 ? (
        <div className="mt-2 flex flex-wrap items-center gap-2 text-[11px] text-[#6C6A64]">
          {event.deliveries.map((d) => (
            <span
              key={d.id}
              className={`inline-flex items-center gap-1 rounded-[6px] px-1.5 py-0.5 border ${
                d.status === 'sent'
                  ? 'bg-[#E4F5EE]/70 border-[#B8E3D3] text-[#1D7455]'
                  : d.status === 'failed'
                  ? 'bg-[#FAEAEA] border-[#EFC6C6] text-[#C64545]'
                  : 'bg-[#F5F0E8] border-[#E6DFD8] text-[#6C6A64]'
              }`}
            >
              {d.target_label} · {d.status === 'sent' ? '已送达' : d.status === 'failed' ? '失败' : d.status === 'cancelled' ? '已取消' : '待发'}
            </span>
          ))}
        </div>
      ) : null}
    </div>
  );

  if (linkToLanding) {
    return (
      <Link to={`/events/${encodeURIComponent(event.id)}`} className="block">
        {inner}
      </Link>
    );
  }
  return (
    <button type="button" onClick={() => onSelect?.(event)} className="block w-full cursor-pointer">
      {inner}
    </button>
  );
}

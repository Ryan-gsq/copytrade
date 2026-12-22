import { ExternalLink, Send, Smartphone, X } from 'lucide-react';
import { Link } from 'react-router-dom';
import type { FeedEvent } from '../api/types';
import { fmtDecimal, fmtUtc8, getTzLabel } from '../lib/format';
import { DeliveryStatusPill, MergeChip, TopicBadge } from './Badges';

interface EvidenceDrawerProps {
  event: FeedEvent | null;
  onClose?: () => void;
}

function displayPayloadValue(_key: string, value: unknown) {
  if (typeof value === 'string' && /^-?\d+\.\d{5,}$/.test(value)) return fmtDecimal(value);
  if (typeof value === 'number' && !Number.isInteger(value)) {
    const shown = fmtDecimal(value);
    return Number.isFinite(Number(shown)) ? Number(shown) : shown;
  }
  return value;
}

export function EvidenceDrawer({ event, onClose }: EvidenceDrawerProps) {
  if (!event) {
    return (
      <div className="surface-obsidian p-6 text-center text-[#A09D96] text-[13px]">
        选择左侧任意一条动态，查看结构化证据与渠道投递回执。
      </div>
    );
  }

  return (
    <div className="surface-obsidian overflow-hidden">
      <div className="px-4 py-3.5 border-b border-[#252320] flex items-center justify-between gap-2">
        <div>
          <div className="text-[11px] uppercase tracking-wider text-[#A09D96]">事件证据与回执</div>
          <div className="text-[15px] font-medium text-[#FAF9F5] mt-0.5">{event.trader_name} · {event.title}</div>
        </div>
        {onClose ? (
          <button
            type="button"
            onClick={onClose}
            className="p-1.5 rounded-[6px] text-[#A09D96] hover:text-[#FAF9F5] hover:bg-[#252320] cursor-pointer"
          >
            <X className="h-4 w-4" strokeWidth={1.5} />
          </button>
        ) : null}
      </div>

      <div className="p-4 space-y-4">
        <div className="flex flex-wrap items-center gap-1.5">
          {event.matched_topics.map((t) => (
            <TopicBadge key={t} topic={t} recovered={event.action === 'RISK_RECOVERED'} dark />
          ))}
          <MergeChip count={event.merge_count} windowSeconds={event.merge_window_seconds} />
          {event.rule_version ? (
            <span className="num rounded-[6px] bg-[#252320] border border-[#35322D] px-2 py-0.5 text-[11px] text-[#D6D2CA]">
              规则 v{event.rule_version}
            </span>
          ) : null}
        </div>

        <p className="text-[13px] text-[#FAF9F5] leading-relaxed">{event.summary}</p>

        {event.risk_reason ? (
          <div className="rounded-[8px] bg-[#3A2B14]/70 border border-[#6E4D1B] px-3 py-2.5 text-[12px] text-[#F3C270]">
            {event.risk_reason}
          </div>
        ) : null}

        <div className="rounded-[8px] bg-[#252320] border border-[#302D29] p-3 space-y-2 text-[12px]">
          <div className="flex justify-between">
            <span className="text-[#A09D96]">事件 ID</span>
            <span className="num text-[#FAF9F5] truncate max-w-[200px]">{event.id}</span>
          </div>
          <div className="flex justify-between">
            <span className="text-[#A09D96]">发生时间 ({getTzLabel()})</span>
            <span className="num text-[#FAF9F5]">{fmtUtc8(event.occurred_at)}</span>
          </div>
          <div className="flex justify-between">
            <span className="text-[#A09D96]">入库时间 ({getTzLabel()})</span>
            <span className="num text-[#FAF9F5]">{fmtUtc8(event.created_at)}</span>
          </div>
          <div className="flex justify-between">
            <span className="text-[#A09D96]">去重规则</span>
            <span className="text-[#FAF9F5]">同一事件合并更新</span>
          </div>
        </div>

        {/* Structured Payload */}
        <div>
          <div className="text-[11px] uppercase tracking-wider text-[#A09D96] mb-1.5">结构化业务数据</div>
          <pre className="num text-[11px] leading-relaxed bg-[#121110] border border-[#252320] rounded-[8px] p-3 overflow-x-auto text-[#D6D2CA]">
            {JSON.stringify(event.payload, displayPayloadValue, 2)}
          </pre>
        </div>

        {/* Delivery Receipts */}
        <div>
          <div className="text-[11px] uppercase tracking-wider text-[#A09D96] mb-2">渠道投递回执</div>
          {event.deliveries.length === 0 ? (
            <div className="text-[12px] text-[#8E8B82] bg-[#252320] rounded-[8px] px-3 py-2.5">
              无外部推送任务（可能因订阅未勾选、静音或免打扰规则，已保留于时间线）。
            </div>
          ) : (
            <div className="space-y-2">
              {event.deliveries.map((d) => (
                <div
                  key={d.id}
                  className="rounded-[8px] bg-[#252320] border border-[#302D29] px-3 py-2.5 flex items-center justify-between gap-2"
                >
                  <div className="flex items-center gap-2 min-w-0">
                    {d.channel === 'telegram' ? (
                      <Send className="h-3.5 w-3.5 text-[#9AC0F5] shrink-0" strokeWidth={1.5} />
                    ) : (
                      <Smartphone className="h-3.5 w-3.5 text-[#CC785C] shrink-0" strokeWidth={1.5} />
                    )}
                    <div className="min-w-0">
                      <div className="text-[12.5px] text-[#FAF9F5] truncate">{d.target_label}</div>
                      <div className="num text-[10.5px] text-[#8E8B82] truncate">
                        {d.sent_at ? fmtUtc8(d.sent_at, false) : `尝试 ${d.attempts}/${d.max_attempts}`}
                        {d.receipt ? ` · ${d.receipt}` : ''}
                        {d.last_error ? ` · ${d.last_error}` : ''}
                      </div>
                    </div>
                  </div>
                  <DeliveryStatusPill status={d.status} />
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="pt-1 flex gap-2">
          <Link
            to={`/events/${encodeURIComponent(event.id)}`}
            className="btn-dark flex-1"
          >
            落地对照页
            <ExternalLink className="h-3.5 w-3.5" strokeWidth={1.5} />
          </Link>
          <Link
            to={`/traders/${encodeURIComponent(event.trader_id)}?event=${encodeURIComponent(event.id)}`}
            className="btn-primary flex-1 h-[34px] text-[12px]"
          >
            打开交易员详情
          </Link>
        </div>
      </div>
    </div>
  );
}

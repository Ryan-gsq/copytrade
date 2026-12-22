import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { api } from '../api/client';
import type { FeedEvent, Topic } from '../api/types';
import { EventRow } from '../components/EventRow';
import { EvidenceDrawer } from '../components/EvidenceDrawer';

const TOPIC_OPTIONS: Array<{ key: Topic; label: string }> = [
  { key: 'position', label: '仓位变动' },
  { key: 'funds', label: '资金划转' },
  { key: 'risk', label: '风险提醒' },
];

export function FeedPage() {
  const navigate = useNavigate();
  const [selectedTopics, setSelectedTopics] = useState<Topic[]>([]);
  const [traderId, setTraderId] = useState<string>('');
  const [page, setPage] = useState(1);
  const [activeEvent, setActiveEvent] = useState<FeedEvent | null>(null);

  const { data: traders = [] } = useQuery({
    queryKey: ['traders', 'recent'],
    queryFn: () => api.listTraders('recent'),
  });

  const { data: feed, isLoading } = useQuery({
    queryKey: ['feed', { traderId, selectedTopics, page }],
    queryFn: () =>
      api.listFeed({
        trader_id: traderId || undefined,
        topics: selectedTopics.length > 0 ? selectedTopics : undefined,
        page,
        page_size: 40,
      }),
    refetchInterval: 15_000,
  });

  const toggleTopic = (t: Topic) => {
    setPage(1);
    setSelectedTopics((prev) => (prev.includes(t) ? prev.filter((x) => x !== t) : [...prev, t]));
  };

  const items = feed?.items ?? [];
  const currentSelected = items.find(item => item.id === activeEvent?.id) ?? items[0] ?? null;

  const handleSelect = (ev: FeedEvent) => {
    if (window.innerWidth < 1024) {
      navigate(`/events/${encodeURIComponent(ev.id)}`);
      return;
    }
    setActiveEvent(ev);
  };

  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-[28px] md:text-[30px] leading-tight">统一动态时间线</h1>
        <p className="text-[13px] text-[#6C6A64] mt-0.5">
          首笔操作即时显示，同一仓位连续加仓或减仓时更新原动态。
        </p>
      </div>

      {/* Filter Bar */}
      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          onClick={() => {
            setSelectedTopics([]);
            setPage(1);
          }}
          className={`h-[34px] px-3 rounded-full text-[12.5px] font-medium border cursor-pointer ${
            selectedTopics.length === 0
              ? 'bg-[#181715] text-[#FAF9F5] border-[#181715]'
              : 'bg-white text-[#3D3D3A] border-[#E6DFD8] hover:bg-[#F5F0E8]'
          }`}
        >
          全部类型
        </button>
        {TOPIC_OPTIONS.map((opt) => {
          const on = selectedTopics.includes(opt.key);
          return (
            <button
              key={opt.key}
              type="button"
              onClick={() => toggleTopic(opt.key)}
              className={`h-[34px] px-3 rounded-full text-[12.5px] font-medium border cursor-pointer ${
                on
                  ? opt.key === 'risk'
                    ? 'bg-[#FBF1DF] border-[#D48A1E] text-[#9E5E0A]'
                    : opt.key === 'funds'
                    ? 'bg-[#EAF0FA] border-[#3B66B0] text-[#2B5091]'
                    : 'bg-[#E8E0D2] border-[#6C6A64] text-[#141413]'
                  : 'bg-white text-[#3D3D3A] border-[#E6DFD8] hover:bg-[#F5F0E8]'
              }`}
            >
              {opt.label}
            </button>
          );
        })}

        <div className="ml-auto">
          <select
            value={traderId}
            onChange={(e) => {
              setTraderId(e.target.value);
              setPage(1);
            }}
            className="input-warm h-[34px] text-[12.5px]"
          >
            <option value="">全部交易员</option>
            {traders.map((t) => (
              <option key={t.id} value={t.id}>
                {t.nickname}
              </option>
            ))}
          </select>
        </div>
      </div>

      {/* Timeline + Desktop Right Evidence Drawer */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-4 items-start">
        <div className="lg:col-span-7 xl:col-span-8 surface-card overflow-hidden">
          {isLoading ? (
            <div className="p-5 space-y-3">
              {[1, 2, 3, 4].map((i) => (
                <div key={i} className="h-16 rounded-[8px] bg-[#EFE9DE] animate-pulse" />
              ))}
            </div>
          ) : items.length === 0 ? (
            <div className="p-10 text-center text-[13px] text-[#8E8B82]">
              当前筛选条件下暂无动态记录。
            </div>
          ) : (
            <div>
              {items.map((ev) => (
                <EventRow
                  key={ev.id}
                  event={ev}
                  selected={currentSelected?.id === ev.id}
                  onSelect={handleSelect}
                />
              ))}
            </div>
          )}

          {feed && feed.total > feed.page_size ? (
            <div className="px-4 py-3 bg-[#FAF9F5] border-t border-[#EBE6DF] flex items-center justify-between text-[12px]">
              <span className="num text-[#6C6A64]">
                共 {feed.total} 条 · 第 {page} 页
              </span>
              <div className="flex gap-2">
                <button
                  type="button"
                  disabled={page <= 1}
                  onClick={() => setPage((p) => p - 1)}
                  className="btn-secondary h-[30px] text-[12px]"
                >
                  上一页
                </button>
                <button
                  type="button"
                  disabled={page * feed.page_size >= feed.total}
                  onClick={() => setPage((p) => p + 1)}
                  className="btn-secondary h-[30px] text-[12px]"
                >
                  下一页
                </button>
              </div>
            </div>
          ) : null}
        </div>

        <div className="hidden lg:block lg:col-span-5 xl:col-span-4 sticky top-5">
          <EvidenceDrawer event={currentSelected} />
        </div>
      </div>
    </div>
  );
}

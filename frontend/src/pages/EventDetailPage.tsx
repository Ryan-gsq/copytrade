import { Link, useParams } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { ArrowLeft, ArrowRight, Send, Smartphone } from 'lucide-react';
import { LedgerRows } from '../components/trader/TradeRecordsSection';
import { api } from '../api/client';
import { DeliveryStatusPill, DirectionBadge, MergeChip, TopicBadge } from '../components/Badges';
import { fmtDecimal, fmtLeverage, fmtPct, fmtPrice, fmtQty, fmtUsd, fmtUtc8, getTzLabel, pnlColor, toNum } from '../lib/format';

export function EventDetailPage() {
  const { id = '' } = useParams();
  const decodedId = decodeURIComponent(id);

  const { data, isLoading, error } = useQuery({
    queryKey: ['event-landing', decodedId],
    queryFn: () => api.getEventLanding(decodedId),
    enabled: Boolean(decodedId),
  });

  const operation = data?.event.payload.operation_id;
  const { data: history } = useQuery({
    queryKey: ['ledger', data?.event.trader_id, 'event', operation],
    queryFn: () => api.getLedger(data!.event.trader_id, { operation: String(operation), timeline: 'false' }),
    enabled: Boolean(data?.trader && operation),
  });

  if (isLoading) {
    return (
      <div className="max-w-2xl mx-auto space-y-3">
        <div className="h-36 rounded-[12px] bg-[#EFE9DE] animate-pulse" />
        <div className="h-28 rounded-[12px] bg-[#EFE9DE] animate-pulse" />
      </div>
    );
  }

  if (error || !data) {
    return (
      <div className="max-w-2xl mx-auto surface-card p-8 text-center">
        <div className="text-[15px] font-medium text-[#141413]">未找到该事件记录</div>
        <Link to="/feed" className="btn-secondary mt-4">
          返回动态时间线
        </Link>
      </div>
    );
  }

  const { event, trader, current_positions, cashflow_profile } = data;
  const payload = event.payload || {};
  const ratio = toNum(cashflow_profile.in_position_deposit_ratio_pct);

  return (
    <div className="max-w-2xl mx-auto space-y-4">
      <div className="flex items-center justify-between">
        <Link to="/feed" className="inline-flex items-center gap-1.5 text-[13px] text-[#6C6A64] hover:text-[#141413]">
          <ArrowLeft className="h-4 w-4" strokeWidth={1.5} />
          返回动态
        </Link>
        <span className="num text-[11.5px] text-[#8E8B82]">{fmtUtc8(event.occurred_at)} {getTzLabel()}</span>
      </div>

      {/* Hero Event Card */}
      <div className={`surface-card p-5 ${event.has_risk ? 'border-l-[3px] border-l-[#D48A1E]' : ''}`}>
        <div className="flex flex-wrap items-center gap-1.5">
          {event.matched_topics.map((t) => (
            <TopicBadge key={t} topic={t} recovered={event.action === 'RISK_RECOVERED'} />
          ))}
          <MergeChip count={event.merge_count} windowSeconds={event.merge_window_seconds} />
          {event.rule_version ? (
            <span className="num rounded-[6px] bg-[#F5F0E8] border border-[#E6DFD8] px-2 py-0.5 text-[11px] text-[#6C6A64]">
              规则 v{event.rule_version}
            </span>
          ) : null}
        </div>
        <div className="text-[13px] text-[#6C6A64] mt-3">{event.trader_name}</div>
        <h1 className="text-[26px] leading-tight mt-0.5">{event.title}</h1>
        <p className="text-[13.5px] text-[#3D3D3A] mt-1.5">{event.summary}</p>
        {event.risk_reason ? (
          <div className="mt-3 rounded-[8px] bg-[#FBF1DF] border border-[#EAD0A2] px-3 py-2 text-[12.5px] text-[#9E5E0A] font-medium">
            {event.risk_reason}
          </div>
        ) : null}
      </div>

      {/* Then vs Now Comparison */}
      <div className="grid grid-cols-2 gap-3">
        <div className="surface-soft-card p-4">
          <div className="text-[11px] uppercase tracking-wider text-[#8E8B82]">事件发生当时</div>
          {payload.amount ? (
            <div className="mt-2 space-y-1">
              <div className="num text-[18px] font-medium text-[#141413]">
                {String(payload.direction) === 'DEPOSIT' ? '+' : '-'}
                {fmtQty(String(payload.amount))} {String(payload.coin || 'USDT')}
              </div>
              {payload.principal_before ? (
                <div className="num text-[12px] text-[#6C6A64]">
                  划转前本金 {fmtUsd(String(payload.principal_before))}
                </div>
              ) : null}
              {payload.floating_pnl != null ? (
                <div className={`num text-[12px] ${pnlColor(String(payload.floating_pnl))}`}>
                  当时浮盈亏 {fmtUsd(String(payload.floating_pnl), { signed: true })}
                </div>
              ) : null}
            </div>
          ) : payload.symbol && payload.qty_after != null ? (
            <div className="mt-2 space-y-1">
              <div className="num text-[18px] font-medium text-[#141413]">{String(payload.symbol)}</div>
              <div className="num text-[12px] text-[#6C6A64]">
                数量 {fmtQty(String(payload.qty_before ?? '0'))} → {fmtQty(String(payload.qty_after ?? '0'))}
              </div>
              <div className="num text-[12px] text-[#6C6A64]">
                {payload.reference_price ? '参考价' : payload.source === 'snapshot' ? '推算均价' : '成交均价'} {fmtPrice(String(payload.avg_price ?? ''))}
              </div>
              {payload.estimated_balance != null && (
                <div className="num text-[12px] text-[#6C6A64]">参考权益 {fmtUsd(String(payload.estimated_balance))}</div>
              )}
            </div>
          ) : (
            <div className="mt-2 space-y-1">
              <div className="num text-[18px] font-medium text-[#B87414]">
                {fmtDecimal(payload.value)}
                {String(payload.unit ?? '')}
              </div>
              <div className="num text-[12px] text-[#6C6A64]">
                触发线 {fmtDecimal(payload.trigger)}{String(payload.unit ?? '')}
              </div>
            </div>
          )}
          {payload.round_principal != null && (
            <div className="num mt-1 text-[12px] text-[#6C6A64]">
              本轮本金{payload.principal_estimated ? '（估算）' : ''} {fmtUsd(String(payload.round_principal))}
            </div>
          )}
        </div>

        <div className="surface-card p-4">
          <div className="text-[11px] uppercase tracking-wider text-[#8E8B82]">当前最新状态</div>
          {trader ? (
            <div className="mt-2 space-y-1">
              <div className="num text-[18px] font-medium text-[#141413]">
                权益 {fmtUsd(trader.estimated_balance, { compact: true })}
              </div>
              <div className="num text-[12px] text-[#6C6A64]">
                本轮本金{trader.principal_estimated ? '（估算）' : ''} {fmtUsd(trader.round_principal)}
              </div>
              <div className={`num text-[12px] ${pnlColor(trader.floating_pnl)}`}>
                当前浮盈亏 {fmtUsd(trader.floating_pnl, { signed: true })} · 占本金 {fmtPct(trader.floating_pnl_pct, { signed: true, decimals: 2 })}
              </div>
              <div className="num text-[12px] text-[#6C6A64]">
                实际杠杆 {fmtLeverage(trader.nominal_leverage)} · {trader.active_position_count} 仓
              </div>
            </div>
          ) : (
            <div className="mt-2 text-[12.5px] text-[#8E8B82]">组合已取消关注</div>
          )}
        </div>
      </div>

      {history && history.items.length > 0 && (
        <section className="surface-card overflow-hidden">
          <h2 className="px-4 py-3 bg-[#F5F0E8] text-[14px]">本次操作与原始成交</h2>
          <LedgerRows items={history.items} expanded />
        </section>
      )}

      {/* Recent Cashflow Profile Strip (per DESIGN.md) */}
      <div className="surface-card p-4">
        <div className="flex items-center justify-between gap-2">
          <div className="text-[13px] font-medium text-[#141413]">近期出入金画像</div>
          <Link
            to={`/traders/${encodeURIComponent(event.trader_id)}`}
            className="text-[12px] text-[#CC785C] inline-flex items-center gap-1 hover:underline"
          >
            完整出入金曲线
            <ArrowRight className="h-3 w-3" strokeWidth={1.6} />
          </Link>
        </div>
        <div className="mt-3 grid grid-cols-3 gap-3 text-[12px]">
          <div>
            <div className="text-[#8E8B82]">持仓中入金占比</div>
            <div className={`num text-[15px] font-medium mt-0.5 ${ratio >= 50 ? 'text-[#C64545]' : 'text-[#141413]'}`}>
              {fmtPct(ratio)}
            </div>
          </div>
          <div>
            <div className="text-[#8E8B82]">累计入金</div>
            <div className="num text-[15px] font-medium text-[#228B67] mt-0.5">
              {fmtUsd(cashflow_profile.total_deposit, { compact: true })}
            </div>
          </div>
          <div>
            <div className="text-[#8E8B82]">累计提现</div>
            <div className="num text-[15px] font-medium text-[#C64545] mt-0.5">
              {fmtUsd(cashflow_profile.total_withdrawal, { compact: true })}
            </div>
          </div>
        </div>
        <div className="mt-2.5 h-2 rounded-full bg-[#EFE9DE] overflow-hidden">
          <div
            className={`h-full rounded-full ${ratio >= 50 ? 'bg-[#C64545]' : 'bg-[#D48A1E]'}`}
            style={{ width: `${Math.min(100, Math.max(2, ratio))}%` }}
          />
        </div>
      </div>

      {/* Related Current Positions */}
      <div className="surface-card overflow-hidden">
        <div className="px-4 py-3 bg-[#F5F0E8] border-b border-[#E6DFD8] text-[13px] font-medium text-[#141413]">
          当前关联持仓 ({current_positions.length})
        </div>
        {current_positions.length === 0 ? (
          <div className="p-4 text-[12.5px] text-[#8E8B82] text-center">当前无活跃持仓</div>
        ) : (
          <div className="divide-y divide-[#EBE6DF]">
            {current_positions.map((p) => (
              <div key={p.lifecycle_id} className="px-4 py-3 flex flex-wrap items-center justify-between gap-2 text-[12.5px]">
                <div className="flex items-center gap-2">
                  <DirectionBadge side={p.position_side} />
                  <div>
                    <div className="num font-medium text-[#141413]">{p.symbol}</div>
                    <div className="num text-[11px] text-[#8E8B82]">
                      {fmtQty(p.quantity)} · 开仓占本金 {fmtPct(p.entry_notional_pct, { decimals: 2 })}
                    </div>
                  </div>
                </div>
                <div className="num text-[12px] text-[#6C6A64]">
                  全仓预估强平 {fmtPrice(p.liquidation_price)}
                  <div>{p.liquidation_reason ?? `距强平 ${fmtPct(p.liquidation_distance_pct, { decimals: 2 })}`}</div>
                </div>
                <div className="text-right">
                  <div className={`num font-medium ${pnlColor(p.unrealized_pnl)}`}>
                    {fmtUsd(p.unrealized_pnl, { signed: true })}
                  </div>
                  <div className="num text-[10.5px] text-[#8E8B82]">
                    占本金 {fmtPct(p.account_pnl_pct, { signed: true, decimals: 2 })}
                  </div>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Delivery Receipts (Dark Obsidian Strip) */}
      <div className="surface-obsidian p-4 space-y-2.5">
        <div className="text-[12px] font-medium text-[#A09D96]">渠道投递回执</div>
        {event.deliveries.length === 0 ? (
          <div className="text-[12px] text-[#8E8B82]">无外部推送任务</div>
        ) : (
          event.deliveries.map((d) => (
            <div key={d.id} className="flex items-center justify-between text-[12.5px] py-1">
              <div className="flex items-center gap-2">
                {d.channel === 'telegram' ? (
                  <Send className="h-3.5 w-3.5 text-[#9AC0F5]" strokeWidth={1.5} />
                ) : (
                  <Smartphone className="h-3.5 w-3.5 text-[#CC785C]" strokeWidth={1.5} />
                )}
                <span className="text-[#FAF9F5]">{d.target_label}</span>
              </div>
              <DeliveryStatusPill status={d.status} />
            </div>
          ))
        )}
      </div>

      <Link
        to={`/traders/${encodeURIComponent(event.trader_id)}?event=${encodeURIComponent(event.id)}`}
        className="btn-primary w-full h-[44px] text-[14px]"
      >
        查看完整分析
        <ArrowRight className="h-4 w-4" strokeWidth={1.6} />
      </Link>
    </div>
  );
}

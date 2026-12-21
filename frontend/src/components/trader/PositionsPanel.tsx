import { Info } from 'lucide-react';
import type { ActivePosition } from '../../api/types';
import type { useLivePrices } from '../../hooks/useLivePrices';
import {
  fmtDurationFrom,
  fmtPct,
  fmtPrice,
  fmtQty,
  fmtUsd,
  fmtUtc8,
  pnlColor,
  toNum,
} from '../../lib/format';
import { ContextTag, DirectionBadge } from '../Badges';

export function PositionsPanel({
  positions,
  equity,
  live,
  tzLabel,
}: {
  positions: ActivePosition[];
  equity: number;
  live: ReturnType<typeof useLivePrices>;
  tzLabel: string;
}) {
  const floating = positions.reduce((sum, p) => sum + toNum(p.unrealized_pnl), 0);
  const notional = positions.reduce((sum, p) => sum + toNum(p.notional_value), 0);
  const pctOfAccount = (n: number) => (equity > 0 ? (n / equity) * 100 : null);
  const columns = ['合约 / 数量', '开仓名义 / 占比', '均价 / 标记价', '预估强平 / 距离', '浮盈亏 / 占账户', '最大浮盈 / 浮亏', '持仓时长'];
  return (
    <section className="surface-card overflow-hidden">
      <div className="flex flex-wrap items-center gap-x-5 gap-y-2 px-4 py-3 bg-[#F5F0E8] border-b border-[#E6DFD8]">
        <h2 className="text-[14px] font-medium">
          当前持仓 <span className="num text-[#6C6A64]">{positions.length}</span>
        </h2>
        {live && (
          <span className="num text-[11px] text-[#1D7455]" title={live.source === 'ws' ? 'Binance WebSocket' : 'Binance REST'}>
            {live.complete ? '1s 实时' : '部分实时'} · {fmtUtc8(new Date(live.updatedAt).toISOString(), false)}
          </span>
        )}
        <div className="flex flex-wrap gap-x-5 gap-y-1 text-[12px] text-[#6C6A64] lg:ml-auto">
          <span>
            账户权益 <strong className="num font-medium text-[#141413]">{fmtUsd(equity, { decimals: 2 })}</strong>
          </span>
          {positions.length > 0 && (
            <>
              <span>
                当前名义占比 <strong className="num font-medium text-[#141413]">{fmtPct(pctOfAccount(notional), { decimals: 2 })}</strong>
              </span>
              <span>
                总浮盈亏{' '}
                <strong className={`num font-medium ${pnlColor(floating)}`}>
                  {fmtUsd(floating, { signed: true })}（{fmtPct(pctOfAccount(floating), { signed: true, decimals: 2 })}）
                </strong>
              </span>
            </>
          )}
        </div>
      </div>
      {positions.length === 0 ? (
        <div className="p-8 text-center text-[13px] text-[#8E8B82]">当前无活跃持仓</div>
      ) : (
        <>
          <table className="block w-full lg:table text-right border-collapse">
            <thead className="hidden lg:table-header-group">
              <tr className="bg-[#FAF9F5] border-b border-[#E6DFD8] text-[11.5px] text-[#6C6A64]">
                {columns.map((label) => (
                  <th key={label} className="px-3 py-2.5 font-medium first:text-left">
                    {label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="block lg:table-row-group">
              {positions.map((p) => {
                const pnl = toNum(p.unrealized_pnl);
                const peak = Math.max(pnl, toNum(p.mfe_pnl));
                const trough = Math.min(pnl, toNum(p.mae_pnl));
                return (
                  <tr
                    key={p.lifecycle_id}
                    className="grid grid-cols-2 gap-y-3 p-4 text-left sm:grid-cols-3 lg:table-row lg:text-right border-b border-[#EBE6DF] num text-[13px] [&>td]:min-w-0 lg:[&>td]:px-3 lg:[&>td]:py-3"
                  >
                    <td className="col-span-full text-left">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <DirectionBadge side={p.position_side} />
                        <strong className="font-medium">{p.symbol}</strong>
                        <span className="text-[11px] text-[#6C6A64]">{p.isolated ? '逐仓' : p.is_estimated ? '按全仓估算' : '全仓'}</span>
                      </div>
                      <div className="mt-1 text-[11.5px] text-[#6C6A64]" title={`当前名义金额 ${fmtUsd(p.notional_value)}`}>
                        数量 {fmtQty(p.quantity)}
                      </div>
                    </td>
                    <td>
                      <div className="lg:hidden text-[11px] text-[#6C6A64]">{columns[1]}</div>
                      <div>{fmtUsd(p.entry_notional, { decimals: 2 })}</div>
                      <div className="font-medium text-[#97533E]">
                        {p.entry_pct_estimated && p.entry_notional_pct != null && <span className="text-[10.5px] mr-1">按当前权益</span>}
                        {fmtPct(p.entry_notional_pct, { decimals: 2 })}
                      </div>
                    </td>
                    <td>
                      <div className="lg:hidden text-[11px] text-[#6C6A64]">{columns[2]}</div>
                      <div>{fmtPrice(p.entry_price)}</div>
                      <div className="text-[12px] text-[#6C6A64]">{fmtPrice(p.mark_price)}</div>
                    </td>
                    <td>
                      <div className="lg:hidden text-[11px] text-[#6C6A64]">{columns[3]}</div>
                      <div className="font-medium">{fmtPrice(p.liquidation_price)}</div>
                      <div className="text-[12px] text-[#995F12]">
                        {p.liquidation_reason ?? `${p.position_side === 'LONG' ? '↓' : '↑'} ${fmtPct(p.liquidation_distance_pct, { decimals: 2 })}`}
                      </div>
                    </td>
                    <td className={pnlColor(pnl)}>
                      <div className="lg:hidden text-[11px] text-[#6C6A64]">{columns[4]}</div>
                      <div>{fmtUsd(pnl, { signed: true, decimals: 2 })}</div>
                      <div className="text-[12px]">{fmtPct(p.account_pnl_pct, { signed: true, decimals: 2 })}</div>
                    </td>
                    <td className="text-[12px]">
                      <div className="lg:hidden text-[11px] text-[#6C6A64]">{columns[5]}</div>
                      <div className="text-[#228B67]" title={`峰值 ${fmtUtc8(p.mfe_at)} ${tzLabel} · ROE ${fmtPct(p.mfe_pct)}`}>
                        {fmtUsd(peak, { signed: true })}
                      </div>
                      <div className="text-[#C64545]" title={`谷底 ${fmtUtc8(p.mae_at)} ${tzLabel} · ROE ${fmtPct(p.mae_pct)}`}>
                        {fmtUsd(trough, { signed: true })}
                      </div>
                    </td>
                    <td className="text-[12px]" title={`开仓于 ${fmtUtc8(p.opened_at)} ${tzLabel}`}>
                      <div className="lg:hidden text-[11px] text-[#6C6A64]">{columns[6]}</div>
                      {fmtDurationFrom(p.opened_at)}
                      <div className="flex flex-wrap gap-1 mt-1 lg:justify-end">
                        {p.behavior_tags.map((tag) => (
                          <ContextTag key={tag} label={tag} />
                        ))}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          <div className="flex items-start gap-1.5 px-4 py-2.5 text-[11.5px] leading-relaxed text-[#6C6A64]">
            <Info className="h-3.5 w-3.5 shrink-0 mt-0.5" strokeWidth={1.5} />
            开仓占比按每次开仓、加仓时的参考权益累计，减仓按比例扣减。全仓强平价假设其他合约标记价不变，按币安公开维持保证金档位估算。
          </div>
        </>
      )}
    </section>
  );
}

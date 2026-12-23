import { Fragment, useState } from 'react';
import { LifecycleHistory } from './TradeRecordsSection';
import { Info } from 'lucide-react';
import type { PositionSnapshot } from '../../api/types';
import type { useLivePrices } from '../../hooks/useLivePrices';
import {
  fmtDurationFrom,
  fmtLeverage,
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
  traderId,
  portfolio,
  live,
  tzLabel,
}: {
  traderId: string;
  portfolio: PositionSnapshot;
  live: ReturnType<typeof useLivePrices>;
  tzLabel: string;
}) {
  const [expanded, setExpanded] = useState<string | null>(null);
  const { positions, liquidation_down_pct: down, liquidation_up_pct: up } = portfolio;
  const distances = [
    down == null ? null : `↓ ${fmtPct(down, { decimals: 2 })}`,
    up == null ? null : `↑ ${fmtPct(up, { decimals: 2 })}`,
  ].filter(Boolean).join(' / ');
  const downRange =
    portfolio.liquidation_down_pct_low != null &&
    portfolio.liquidation_down_pct_high != null &&
    portfolio.liquidation_down_pct_low !== portfolio.liquidation_down_pct_high
      ? `↓ ${fmtPct(portfolio.liquidation_down_pct_low, { decimals: 2 })} ~ ${fmtPct(portfolio.liquidation_down_pct_high, { decimals: 2 })}`
      : null;
  const upRange =
    portfolio.liquidation_up_pct_low != null &&
    portfolio.liquidation_up_pct_high != null &&
    portfolio.liquidation_up_pct_low !== portfolio.liquidation_up_pct_high
      ? `↑ ${fmtPct(portfolio.liquidation_up_pct_low, { decimals: 2 })} ~ ${fmtPct(portfolio.liquidation_up_pct_high, { decimals: 2 })}`
      : null;
  const rangeDetail = [downRange, upRange].filter(Boolean).join(' / ');
  const eqStatus = portfolio.equity_status ?? 'provisional';
  const eqBadge =
    eqStatus === 'verified'
      ? { label: '已校准', cls: 'bg-[#E4F5EE] border-[#B8E3D3] text-[#1D7455]' }
      : eqStatus === 'suspect'
      ? { label: '权益异常', cls: 'bg-[#FAEAEA] border-[#EFC6C6] text-[#C64545]' }
      : eqStatus === 'unavailable'
      ? { label: '权益待同步', cls: 'bg-[#EFE9DE] border-[#DDD6CC] text-[#6C6A64]' }
      : { label: '待校准', cls: 'bg-[#FBF1DF] border-[#EAD0A2] text-[#9E5E0A]' };
  const eqTip = [
    portfolio.equity_discrepancy && eqStatus === 'suspect'
      ? `差额 ${fmtUsd(portfolio.equity_discrepancy, { signed: true })}`
      : null,
    portfolio.wallet_lower != null && portfolio.wallet_upper != null && portfolio.wallet_lower !== portfolio.wallet_upper
      ? `钱包区间 ${fmtUsd(portfolio.wallet_lower)} ~ ${fmtUsd(portfolio.wallet_upper)}`
      : null,
    portfolio.equity_checked_at
      ? `上次校准 ${fmtUtc8(portfolio.equity_checked_at)}`
      : null,
  ].filter(Boolean).join(' · ');
  const columns = ['合约 / 数量', '开仓名义 / 占本金', '均价 / 标记价', '预估强平 / 距离', '浮盈亏 / 占本金', '最大浮盈 / 浮亏', '持仓时长'];
  return (
    <section className="surface-card overflow-hidden">
      <div className="flex flex-wrap items-center gap-x-5 gap-y-2 px-4 py-3 bg-[#F5F0E8] border-b border-[#E6DFD8]">
        <h2 className="text-[14px] font-medium">
          当前持仓 <span className="num text-[#6C6A64]">{positions.length}</span>
        </h2>
        <span
          className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[10.5px] font-medium ${eqBadge.cls}`}
          title={eqTip || undefined}
        >
          {eqBadge.label}
          {eqStatus === 'suspect' && portfolio.equity_discrepancy != null
            ? ` · 差 ${fmtUsd(portfolio.equity_discrepancy, { signed: true })}`
            : ''}
        </span>
        {live && (
          <span className="num text-[11px] text-[#1D7455]" title={live.source === 'ws' ? 'Binance WebSocket' : 'Binance REST'}>
            {live.partial ? '部分报价（保留上次完整估值）' : '1s 实时'} · {fmtUtc8(new Date(live.updatedAt).toISOString(), false)}
          </span>
        )}
        <div className="flex flex-wrap gap-x-5 gap-y-1 text-[12px] text-[#6C6A64] lg:ml-auto">
          <span>估算钱包余额 <strong className="num font-medium text-[#141413]">{fmtUsd(portfolio.wallet_balance)}</strong></span>
          <span>账户权益 <strong className="num font-medium text-[#141413]">{fmtUsd(portfolio.estimated_balance, { decimals: 2 })}</strong></span>
          {positions.length > 0 && (
            <span>实际杠杆 <strong className="num font-medium text-[#141413]">{fmtLeverage(portfolio.nominal_leverage)}</strong></span>
          )}
        </div>
      </div>
      {positions.length === 0 ? (
        <div className="p-8 text-center text-[13px] text-[#8E8B82]">当前无活跃持仓</div>
      ) : (
        <>
          <dl className="grid grid-cols-2 gap-x-3 gap-y-3 border-b border-[#EBE6DF] px-4 py-3 sm:grid-cols-3 xl:grid-cols-6">
            <Metric label={portfolio.principal_estimated ? '本轮本金（估算）' : '本轮本金'}
              value={fmtUsd(portfolio.round_principal)} detail={`初始 ${fmtUsd(portfolio.round_initial)}`} />
            <Metric label={`追加转入 · ${portfolio.deposit_count} 笔`} value={fmtUsd(portfolio.round_deposits)}
              detail={`追加 ${fmtLeverage(portfolio.deposit_multiple)} · 提现 ${fmtUsd(portfolio.round_withdrawals)}`} />
            <Metric label="总浮盈亏" value={fmtUsd(portfolio.floating_pnl, { signed: true })}
              detail={`占本金 ${fmtPct(portfolio.floating_pnl_pct, { signed: true, decimals: 2 })}`}
              color={pnlColor(portfolio.floating_pnl)} />
            <Metric label="本轮总盈亏" value={fmtUsd(portfolio.round_pnl, { signed: true })}
              detail={`占本金 ${fmtPct(portfolio.round_pnl_pct, { signed: true, decimals: 2 })}`}
              color={pnlColor(portfolio.round_pnl)} />
            <Metric label="保证金风险率" value={fmtPct(portfolio.margin_ratio_pct, { decimals: 2 })}
              detail={`强平缓冲 ${fmtUsd(portfolio.liquidation_buffer)}`} />
            <Metric label="组合距预估强平" value={portfolio.portfolio_liquidation_reason || distances || '档位内无交点'}
              detail={rangeDetail ? `区间 ${rangeDetail}` : '所有合约同幅涨跌'} color="text-[#995F12]" />
          </dl>
          <div className="flex flex-wrap gap-x-5 gap-y-1 px-4 py-2 text-[12px] text-[#6C6A64]">
            <span>本轮已结算 <strong className={`num font-medium ${pnlColor(portfolio.round_realized_pnl)}`}>{fmtUsd(portfolio.round_realized_pnl, { signed: true })}</strong></span>
            <span>本轮净转入 <b className="num font-medium">{fmtUsd(portfolio.net_transfer, { signed: true })}</b></span>
            <span>净敞口 <b className="num font-medium">{fmtUsd(portfolio.net_exposure, { signed: true })}</b></span>
            <span>齐跌 1% <b className={`num font-medium ${pnlColor(portfolio.one_pct_down_pnl)}`}>{fmtUsd(portfolio.one_pct_down_pnl, { signed: true })}</b></span>
            <span>当前持仓名义 <strong className="num font-medium text-[#141413]">{fmtUsd(portfolio.total_notional)}</strong></span>
          </div>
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
                  <Fragment key={p.lifecycle_id}>
                  <tr
                    className="grid grid-cols-2 gap-y-3 p-4 text-left sm:grid-cols-3 lg:table-row lg:text-right border-b border-[#EBE6DF] num text-[13px] [&>td]:min-w-0 lg:[&>td]:px-3 lg:[&>td]:py-3"
                  >
                    <td className="col-span-full text-left">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <DirectionBadge side={p.position_side} />
                        <button type="button" className="cursor-pointer font-medium text-[#97533E] underline-offset-2 hover:underline"
                          aria-expanded={expanded === p.lifecycle_id}
                          onClick={() => setExpanded(expanded === p.lifecycle_id ? null : p.lifecycle_id)}>
                          {p.symbol} {expanded === p.lifecycle_id ? '▴' : '▾'}
                        </button>
                        <span className="text-[11px] text-[#6C6A64]">{p.isolated ? '逐仓' : p.is_estimated ? '按全仓估算' : '全仓'}</span>
                      </div>
                      <div className="mt-1 text-[11.5px] text-[#6C6A64]">
                        数量 {fmtQty(p.quantity)} · 峰值 {fmtQty(p.max_open_interest)}
                        <div>加 {p.add_count} 次 · 减 {p.reduce_count} 次</div>
                      </div>
                    </td>
                    <td>
                      <div className="lg:hidden text-[11px] text-[#6C6A64]">{columns[1]}</div>
                      <div>{fmtUsd(p.entry_notional, { decimals: 2 })}</div>
                      <div className="font-medium text-[#97533E]">
                        {fmtPct(p.entry_notional_pct, { decimals: 2 })}
                      </div>
                      <div className="text-[11px] text-[#6C6A64]">当前名义 {fmtUsd(p.notional_value)}</div>
                    </td>
                    <td>
                      <div className="lg:hidden text-[11px] text-[#6C6A64]">{columns[2]}</div>
                      <div>{fmtPrice(p.entry_price)}</div>
                      <div className="text-[12px] text-[#6C6A64]">{fmtPrice(p.mark_price)}</div>
                    </td>
                    <td>
                      <div className="lg:hidden text-[11px] text-[#6C6A64]">{columns[3]}</div>
                      <div className="font-medium">{fmtPrice(p.liquidation_price)}</div>
                      {p.liquidation_price_low != null &&
                        p.liquidation_price_high != null &&
                        p.liquidation_price_low !== p.liquidation_price_high && (
                          <div className="text-[10.5px] text-[#8E8B82]">
                            {fmtPrice(p.liquidation_price_low)} ~ {fmtPrice(p.liquidation_price_high)}
                          </div>
                        )}
                      <div className="text-[12px] text-[#995F12]">
                        {p.liquidation_reason ?? `${p.position_side === 'LONG' ? '↓' : '↑'} ${fmtPct(p.liquidation_distance_pct, { decimals: 2 })}`}
                      </div>
                    </td>
                    <td className={pnlColor(pnl)}>
                      <div className="lg:hidden text-[11px] text-[#6C6A64]">{columns[4]}</div>
                      <div>{fmtUsd(pnl, { signed: true, decimals: 2 })}</div>
                      <div className="text-[12px]">{fmtPct(p.account_pnl_pct, { signed: true, decimals: 2 })}</div>
                      <div className={`text-[11px] ${pnlColor(p.lifetime_pnl)}`}>整仓 {fmtUsd(p.lifetime_pnl, { signed: true })}</div>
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
                  {expanded === p.lifecycle_id && (
                    <tr className="block lg:table-row"><td colSpan={7} className="block text-left lg:table-cell">
                      <LifecycleHistory traderId={traderId} position={p} />
                    </td></tr>
                  )}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
          <div className="flex items-start gap-1.5 px-4 py-2.5 text-[11.5px] leading-relaxed text-[#6C6A64]">
            <Info className="h-3.5 w-3.5 shrink-0 mt-0.5" strokeWidth={1.5} />
            <div>
              <p>本轮本金为首次开仓前权益加本轮累计转入，全部平仓后重置。本轮总盈亏为权益加提现再减本金，扣除浮盈亏后为本轮已结算金额。</p>
              {portfolio.principal_estimated && <p>中途开始监控，初始本金按首次持仓快照、已知成交与划转回推。</p>}
              <p>保证金风险率为维持保证金占权益的比例，100% 为预估强平线。组合按全部标记价同幅变动估算，单仓按其他合约价格不变估算。</p>
            </div>
          </div>
        </>
      )}
    </section>
  );
}

function Metric({ label, value, detail, color = 'text-[#141413]' }: {
  label: string;
  value: string;
  detail: string;
  color?: string;
}) {
  return (
    <div className="min-w-0">
      <dt className="text-[11.5px] text-[#6C6A64]">{label}</dt>
      <dd className={`num my-0.5 break-words text-[15px] font-medium ${color}`}>{value}</dd>
      <dd className="num text-[11.5px] text-[#6C6A64]">{detail}</dd>
    </div>
  );
}

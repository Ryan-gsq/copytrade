import { useMemo } from 'react';
import type { ClosedPosition, OrdersPage, TransfersPage } from '../../api/types';
import {
  fmtDecimal,
  fmtPct,
  fmtPrice,
  fmtQty,
  fmtUsd,
  fmtUtc8,
  pnlColor,
  toNum,
} from '../../lib/format';
import { ContextTag, DirectionBadge } from '../Badges';

interface DisplayOrderRow {
  key: string;
  time: string;
  symbol: string;
  side: string;
  position_side: string;
  order_type: string;
  avg_price: number;
  qty: number;
  quote_value: number;
  realized_pnl: number;
  count: number;
}

function fmtHoldDuration(openedIso: string, closedIso: string): string {
  const diffMin = Math.max(0, Math.floor((new Date(closedIso).getTime() - new Date(openedIso).getTime()) / 60_000));
  if (diffMin < 60) return `${diffMin}m`;
  const h = Math.floor(diffMin / 60);
  const m = diffMin % 60;
  if (h >= 48) return `${Math.floor(h / 24)}d ${h % 24}h`;
  return `${h}h ${m}m`;
}

export function TradeRecordsSection({
  subTab,
  onSubTabChange,
  orders,
  closedPositions,
  transfers,
  symbol,
  onSymbolChange,
  side,
  onSideChange,
  fold,
  onFoldChange,
  page,
  onPageChange,
  trDir,
  onTrDirChange,
  trPage,
  onTrPageChange,
  tzLabel,
}: {
  subTab: 'orders' | 'closed' | 'transfers';
  onSubTabChange: (t: 'orders' | 'closed' | 'transfers') => void;
  orders?: OrdersPage;
  closedPositions: ClosedPosition[];
  transfers?: TransfersPage;
  symbol: string;
  onSymbolChange: (s: string) => void;
  side: string;
  onSideChange: (s: string) => void;
  fold: boolean;
  onFoldChange: (v: boolean) => void;
  page: number;
  onPageChange: (p: number) => void;
  trDir: string;
  onTrDirChange: (d: string) => void;
  trPage: number;
  onTrPageChange: (p: number) => void;
  tzLabel: string;
}) {
  const displayOrders = useMemo<DisplayOrderRow[]>(() => {
    const raw = orders?.items ?? [];
    if (!fold) {
      return raw.map((o) => ({
        key: o.id,
        time: o.order_update_time,
        symbol: o.symbol,
        side: o.side,
        position_side: o.position_side,
        order_type: o.order_type,
        avg_price: toNum(o.avg_price),
        qty: toNum(o.executed_qty),
        quote_value: toNum(o.quote_value),
        realized_pnl: toNum(o.realized_pnl),
        count: 1,
      }));
    }
    const grouped: DisplayOrderRow[] = [];
    for (const o of raw) {
      const prev = grouped[grouped.length - 1];
      const oMs = new Date(o.order_update_time).getTime();
      const prevMs = prev ? new Date(prev.time).getTime() : 0;
      const qty = toNum(o.executed_qty);
      const price = toNum(o.avg_price);
      const exactNotional = price * qty;
      const val = exactNotional > 0 ? exactNotional : toNum(o.quote_value);
      const pnl = toNum(o.realized_pnl);
      if (
        prev &&
        prev.symbol === o.symbol &&
        prev.side === o.side &&
        prev.position_side === o.position_side &&
        prev.order_type === o.order_type &&
        Math.abs(prevMs - oMs) <= 15_000
      ) {
        const nextQty = prev.qty + qty;
        const nextVal = prev.avg_price * prev.qty + val;
        prev.qty = nextQty;
        prev.quote_value = nextVal;
        prev.avg_price = nextQty > 0 ? nextVal / nextQty : prev.avg_price;
        prev.realized_pnl += pnl;
        prev.count += 1;
      } else {
        grouped.push({
          key: o.id,
          time: o.order_update_time,
          symbol: o.symbol,
          side: o.side,
          position_side: o.position_side,
          order_type: o.order_type,
          avg_price: toNum(o.avg_price),
          qty,
          quote_value: val,
          realized_pnl: pnl,
          count: 1,
        });
      }
    }
    return grouped;
  }, [orders?.items, fold]);

  return (
    <section className="surface-card overflow-hidden">
      <div className="px-4 py-3 bg-[#F5F0E8] border-b border-[#E6DFD8] flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => onSubTabChange('orders')}
            className={`h-[30px] px-3 rounded-[7px] text-[13px] font-medium border cursor-pointer ${
              subTab === 'orders'
                ? 'bg-[#181715] text-[#FAF9F5] border-[#181715]'
                : 'bg-white text-[#3D3D3A] border-[#E6DFD8]'
            }`}
          >
            买入 / 卖出成交 <span className="num opacity-80 ml-1">{orders?.total ?? 0}</span>
          </button>
          <button
            type="button"
            onClick={() => onSubTabChange('closed')}
            className={`h-[30px] px-3 rounded-[7px] text-[13px] font-medium border cursor-pointer ${
              subTab === 'closed'
                ? 'bg-[#181715] text-[#FAF9F5] border-[#181715]'
                : 'bg-white text-[#3D3D3A] border-[#E6DFD8]'
            }`}
          >
            历史已平仓位 <span className="num opacity-80 ml-1">{closedPositions.length || ''}</span>
          </button>
          <button
            type="button"
            onClick={() => onSubTabChange('transfers')}
            className={`h-[30px] px-3 rounded-[7px] text-[13px] font-medium border cursor-pointer ${
              subTab === 'transfers'
                ? 'bg-[#181715] text-[#FAF9F5] border-[#181715]'
                : 'bg-white text-[#3D3D3A] border-[#E6DFD8]'
            }`}
          >
            转入 / 转出明细 <span className="num opacity-80 ml-1">{transfers?.total ?? 0}</span>
          </button>
        </div>

        {subTab === 'orders' ? (
          <div className="flex flex-wrap items-center gap-1.5">
            {(orders?.symbols?.length ?? 0) > 0 ? (
              <select
                value={symbol}
                onChange={(e) => onSymbolChange(e.target.value)}
                className="input-warm h-[28px] text-[12px]"
              >
                <option value="">全部合约</option>
                {(orders?.symbols ?? []).map((s) => (
                  <option key={s} value={s}>
                    {s}
                  </option>
                ))}
              </select>
            ) : null}
            {[
              { k: '', label: '全部' },
              { k: 'BUY', label: '买入' },
              { k: 'SELL', label: '卖出' },
            ].map((opt) => (
              <button
                key={opt.k}
                type="button"
                onClick={() => onSideChange(opt.k)}
                className={`h-[28px] px-2.5 rounded-[6px] text-[12px] border cursor-pointer ${
                  side === opt.k
                    ? 'bg-[#181715] text-[#FAF9F5] border-[#181715]'
                    : 'bg-white text-[#3D3D3A] border-[#E6DFD8]'
                }`}
              >
                {opt.label}
              </button>
            ))}
            <label className="inline-flex items-center gap-1 text-[11.5px] text-[#3D3D3A] ml-1 cursor-pointer">
              <input
                type="checkbox"
                checked={fold}
                onChange={(e) => onFoldChange(e.target.checked)}
                className="accent-[#CC785C]"
              />
              合并 15s 碎单
            </label>
          </div>
        ) : subTab === 'transfers' ? (
          <div className="flex items-center gap-1.5">
            {[
              { k: '', label: '全部' },
              { k: 'DEPOSIT', label: '仅转入' },
              { k: 'WITHDRAW', label: '仅转出' },
            ].map((opt) => (
              <button
                key={opt.k}
                type="button"
                onClick={() => onTrDirChange(opt.k)}
                className={`h-[28px] px-2.5 rounded-[6px] text-[12px] border cursor-pointer ${
                  trDir === opt.k
                    ? 'bg-[#181715] text-[#FAF9F5] border-[#181715]'
                    : 'bg-white text-[#3D3D3A] border-[#E6DFD8]'
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>
        ) : null}
      </div>

      {subTab === 'orders' ? (
        displayOrders.length === 0 ? (
          <div className="p-8 text-center text-[13px] text-[#8E8B82]">
            暂无买卖成交记录，后台同步后会自动更新。
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse min-w-[780px]">
              <thead>
                <tr className="border-b border-[#E6DFD8] bg-[#FAF9F5] text-[11.5px] font-medium text-[#6C6A64]">
                  <th className="py-2.5 px-4">时间 ({tzLabel})</th>
                  <th className="py-2.5 px-3">合约</th>
                  <th className="py-2.5 px-3">方向</th>
                  <th className="py-2.5 px-3">类型</th>
                  <th className="py-2.5 px-3 text-right">成交均价</th>
                  <th className="py-2.5 px-3 text-right">数量 / 成交额</th>
                  <th className="py-2.5 px-4 text-right">已实现盈亏</th>
                </tr>
              </thead>
              <tbody>
                {displayOrders.map((o) => {
                  const isBuy = o.side === 'BUY';
                  const hasPnl = Math.abs(o.realized_pnl) > 0.0001;
                  return (
                    <tr key={o.key} className="border-b border-[#EBE6DF] last:border-b-0">
                      <td className="py-2.5 px-4 num text-[12px] text-[#3D3D3A]">{fmtUtc8(o.time)}</td>
                      <td className="py-2.5 px-3 num text-[12.5px] font-medium text-[#141413]">
                        {o.symbol}
                        {o.count > 1 ? (
                          <span className="ml-1.5 rounded-[5px] bg-[#EFE9DE] border border-[#DDD6CC] px-1.5 py-0.5 text-[10.5px] font-normal text-[#6C6A64]">
                            {o.count} 笔
                          </span>
                        ) : null}
                      </td>
                      <td className="py-2.5 px-3">
                        <span
                          className={`inline-flex rounded-[6px] px-2 py-0.5 text-[11px] font-medium border ${
                            isBuy
                              ? 'bg-[#E4F5EE] border-[#B8E3D3] text-[#1D7455]'
                              : 'bg-[#FAEAEA] border-[#EFC6C6] text-[#C64545]'
                          }`}
                        >
                          {isBuy ? '买入' : '卖出'}
                          {o.position_side === 'LONG' ? ' · 多' : o.position_side === 'SHORT' ? ' · 空' : ''}
                        </span>
                      </td>
                      <td className="py-2.5 px-3 num text-[11.5px] text-[#6C6A64]">{o.order_type}</td>
                      <td className="py-2.5 px-3 text-right num text-[12.5px] text-[#141413]">{fmtPrice(o.avg_price)}</td>
                      <td className="py-2.5 px-3 text-right">
                        <div className="num text-[12.5px] text-[#141413]">{fmtQty(o.qty)}</div>
                        <div className="num text-[11px] text-[#8E8B82]">{fmtUsd(o.quote_value, { compact: true })}</div>
                      </td>
                      <td className={`py-2.5 px-4 text-right num text-[12.5px] ${hasPnl ? pnlColor(o.realized_pnl) : 'text-[#8E8B82]'}`}>
                        {hasPnl ? fmtUsd(o.realized_pnl, { signed: true }) : '—'}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )
      ) : subTab === 'closed' ? (
        closedPositions.length === 0 ? (
          <div className="p-8 text-center text-[13px] text-[#8E8B82]">暂无历史已平仓位</div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse min-w-[820px]">
              <thead>
                <tr className="border-b border-[#E6DFD8] bg-[#FAF9F5] text-[11.5px] font-medium text-[#6C6A64]">
                  <th className="py-2.5 px-4">平仓时间 ({tzLabel})</th>
                  <th className="py-2.5 px-3">合约 / 方向</th>
                  <th className="py-2.5 px-3 text-right">开仓 → 平仓价</th>
                  <th className="py-2.5 px-3 text-right">最大持仓 / 成交量</th>
                  <th className="py-2.5 px-3 text-right">已实现盈亏</th>
                  <th className="py-2.5 px-3 text-right">最大浮盈 / 浮亏</th>
                  <th className="py-2.5 px-4 text-right">持仓时长</th>
                </tr>
              </thead>
              <tbody>
                {closedPositions.map((c) => {
                  const maxOi = toNum(c.max_open_interest);
                  const closedVol = toNum(c.closed_volume);
                  const churn = maxOi > 0 ? closedVol / maxOi : 0;
                  return (
                    <tr key={c.lifecycle_id} className="border-b border-[#EBE6DF] last:border-b-0">
                      <td className="py-2.5 px-4 num text-[12px] text-[#3D3D3A]">{fmtUtc8(c.closed_at)}</td>
                      <td className="py-2.5 px-3">
                        <div className="flex items-center gap-1.5">
                          <DirectionBadge side={c.position_side} />
                          <span className="num text-[12.5px] font-medium text-[#141413]">{c.symbol}</span>
                          <span className="num text-[11px] text-[#6C6A64]">{fmtDecimal(c.leverage)}x</span>
                        </div>
                      </td>
                      <td className="py-2.5 px-3 text-right num text-[12px] text-[#3D3D3A]">
                        {fmtPrice(c.avg_cost)} → {fmtPrice(c.avg_close_price)}
                      </td>
                      <td className="py-2.5 px-3 text-right num text-[12px] text-[#3D3D3A]">
                        <div>
                          {fmtQty(maxOi)}
                          {churn > 1.25 ? (
                            <span className="text-[10.5px] text-[#8E8B82] ml-1" title="累计成交量 / 最大持仓">
                              ({churn.toFixed(1)}×)
                            </span>
                          ) : null}
                        </div>
                        {churn > 1.01 ? <div className="text-[10.5px] text-[#8E8B82]">成交 {fmtQty(closedVol)}</div> : null}
                      </td>
                      <td className="py-2.5 px-3 text-right">
                        <div className={`num text-[12.5px] font-medium ${pnlColor(c.realized_pnl)}`}>
                          {fmtUsd(c.realized_pnl, { signed: true })}
                        </div>
                        <div className={`num text-[11px] ${pnlColor(c.roi_pct)}`}>{fmtPct(c.roi_pct, { signed: true })}</div>
                      </td>
                      <td className="py-2.5 px-3 text-right num text-[11.5px]">
                        {c.mfe_pct !== null && c.mae_pct !== null ? (
                          <div>
                            <span className="text-[#228B67]">+{Math.abs(toNum(c.mfe_pct)).toFixed(1)}%</span>
                            <span className="text-[#8E8B82] mx-1">/</span>
                            <span className="text-[#C64545]">-{Math.abs(toNum(c.mae_pct)).toFixed(1)}%</span>
                          </div>
                        ) : c.source === 'binance_no_kline' || c.source === 'binance_short' ? (
                          <span className="text-[#8E8B82]">—</span>
                        ) : (
                          <span className="text-[#8E8B82]">回补中</span>
                        )}
                      </td>
                      <td className="py-2.5 px-4 text-right num text-[12px] text-[#6C6A64]">
                        {fmtHoldDuration(c.opened_at, c.closed_at)}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )
      ) : (transfers?.items ?? []).length === 0 ? (
        <div className="p-8 text-center text-[13px] text-[#8E8B82]">暂无出入金台账记录</div>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-left border-collapse min-w-[780px]">
            <thead>
              <tr className="border-b border-[#E6DFD8] bg-[#FAF9F5] text-[11.5px] font-medium text-[#6C6A64]">
                <th className="py-2.5 px-4">时间 ({tzLabel})</th>
                <th className="py-2.5 px-3">方向</th>
                <th className="py-2.5 px-3 text-right">金额</th>
                <th className="py-2.5 px-3 text-right">划转前权益 / 占比</th>
                <th className="py-2.5 px-3 text-right">当时持仓浮盈亏</th>
                <th className="py-2.5 px-4">上下文标记</th>
              </tr>
            </thead>
            <tbody>
              {(transfers?.items ?? []).map((tr) => (
                <tr key={tr.id} className="border-b border-[#EBE6DF] last:border-b-0">
                  <td className="py-2.5 px-4 num text-[12px] text-[#3D3D3A]">{fmtUtc8(tr.occurred_at)}</td>
                  <td className="py-2.5 px-3">
                    <span
                      className={`inline-flex rounded-[6px] px-2 py-0.5 text-[11px] font-medium border ${
                        tr.direction === 'DEPOSIT'
                          ? 'bg-[#E4F5EE] border-[#B8E3D3] text-[#1D7455]'
                          : 'bg-[#FAEAEA] border-[#EFC6C6] text-[#C64545]'
                      }`}
                    >
                      {tr.direction === 'DEPOSIT' ? '转入' : '转出'}
                    </span>
                  </td>
                  <td className={`py-2.5 px-3 text-right num text-[13px] font-medium ${tr.direction === 'DEPOSIT' ? 'text-[#228B67]' : 'text-[#C64545]'}`}>
                    {tr.direction === 'DEPOSIT' ? '+' : '-'}
                    {toNum(tr.amount).toLocaleString('en-US', { maximumFractionDigits: 2 })} {tr.coin}
                  </td>
                  <td className="py-2.5 px-3 text-right num text-[12px] text-[#3D3D3A]">
                    {tr.equity_before ? fmtUsd(tr.equity_before) : '—'}
                    {tr.equity_ratio_pct ? <span className="text-[#8E8B82] ml-1">({fmtPct(tr.equity_ratio_pct)})</span> : null}
                  </td>
                  <td className={`py-2.5 px-3 text-right num text-[12px] ${pnlColor(tr.in_position_flag ? tr.floating_pnl_at_time : null)}`}>
                    {tr.in_position_flag && tr.floating_pnl_at_time !== null ? fmtUsd(tr.floating_pnl_at_time, { signed: true }) : '—'}
                  </td>
                  <td className="py-2.5 px-4">
                    <div className="flex flex-wrap gap-1">
                      {tr.context_tags.map((tag) => (
                        <ContextTag key={tag} label={tag} />
                      ))}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {subTab === 'orders' && orders && orders.total > orders.page_size ? (
        <div className="px-4 py-2.5 bg-[#FAF9F5] border-t border-[#EBE6DF] flex items-center justify-between text-[12px]">
          <span className="num text-[#6C6A64]">
            第 {page} 页 / 共 {Math.ceil(orders.total / orders.page_size)} 页（共 {orders.total} 笔）
          </span>
          <div className="flex gap-2">
            <button type="button" disabled={page <= 1} onClick={() => onPageChange(page - 1)} className="btn-secondary h-[28px] text-[12px]">
              上一页
            </button>
            <button
              type="button"
              disabled={page * orders.page_size >= orders.total}
              onClick={() => onPageChange(page + 1)}
              className="btn-secondary h-[28px] text-[12px]"
            >
              下一页
            </button>
          </div>
        </div>
      ) : null}

      {subTab === 'transfers' && transfers && transfers.total > transfers.page_size ? (
        <div className="px-4 py-2.5 bg-[#FAF9F5] border-t border-[#EBE6DF] flex items-center justify-between text-[12px]">
          <span className="num text-[#6C6A64]">
            第 {trPage} 页 / 共 {Math.ceil(transfers.total / transfers.page_size)} 页（共 {transfers.total} 笔）
          </span>
          <div className="flex gap-2">
            <button type="button" disabled={trPage <= 1} onClick={() => onTrPageChange(trPage - 1)} className="btn-secondary h-[28px] text-[12px]">
              上一页
            </button>
            <button
              type="button"
              disabled={trPage * transfers.page_size >= transfers.total}
              onClick={() => onTrPageChange(trPage + 1)}
              className="btn-secondary h-[28px] text-[12px]"
            >
              下一页
            </button>
          </div>
        </div>
      ) : null}
    </section>
  );
}

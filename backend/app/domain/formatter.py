from __future__ import annotations

import json
import re
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Any

from .types import EventAction

_LONG_DECIMAL = re.compile(r"(?<![a-zA-Z0-9_.])[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{5,}(?![\d.])")


def format_event_numbers(text: str) -> str:
    """Limit decimal tokens in generated and previously saved event text, leaving payloads intact."""
    def rounded(match: re.Match[str]) -> str:
        token = match.group()
        value = Decimal(token.replace(",", ""))
        if value.is_zero():
            return "0"
        if abs(value) < Decimal("0.0001"):
            return ">-0.0001" if value < 0 else "<0.0001"
        with localcontext() as ctx:
            ctx.rounding = ROUND_HALF_UP
            shown = format(value, ",.4f" if "," in token else ".4f")
        return ("+" if token.startswith("+") else "") + shown.rstrip("0").rstrip(".")

    return _LONG_DECIMAL.sub(rounded, text)


def risk_summary(action: str, fields: dict[str, Any]) -> str:
    """Keep the same event-time numbers in the feed, Telegram and Web Push."""
    parts = []
    if fields.get("change_notional") is not None:
        labels: dict[str, str] = {
            EventAction.OPEN: "开仓名义",
            EventAction.ADD: "本次加仓名义",
            EventAction.REDUCE: "本次减仓名义",
            EventAction.CLOSE: "平仓名义",
        }
        label = labels.get(action, "本次名义")
        if fields.get("reference_price"):
            label += "估值"
        change = f"{label} {fields['change_notional']} U"
        if fields.get("change_notional_pct") is not None:
            change += f"（占本金 {fields['change_notional_pct']}%）"
        parts.append(change)
    if fields.get("entry_notional_pct") is not None and action != EventAction.OPEN:
        before = fields.get("before_entry_notional_pct")
        prefix = f"{before}% → " if before is not None else ""
        parts.append(f"持仓成本占本金 {prefix}{fields['entry_notional_pct']}%")
    if fields.get("account_pnl_pct") is not None:
        label = "平仓盈亏" if action == EventAction.CLOSE else "该仓浮盈亏"
        parts.append(f"{label}占本金 {fields['account_pnl_pct']}%")
    if fields.get("round_principal") is not None:
        label = "本轮本金（估算）" if fields.get("principal_estimated") else "本轮本金"
        parts.append(f"{label} {fields['round_principal']} U")
    elif "round_principal" in fields:
        parts.append("本轮本金待确认")
    if fields.get("floating_pnl") is not None and fields.get("floating_pnl_pct") is not None:
        parts.append(f"合计浮盈亏 {fields['floating_pnl']} U（占本金 {fields['floating_pnl_pct']}%）")
    if fields.get("round_pnl_pct") is not None:
        parts.append(f"本轮盈亏 {fields['round_pnl']} U（{fields['round_pnl_pct']}%）")
    if fields.get("round_deposits") not in (None, "0"):
        parts.append(f"累计追加 {fields['round_deposits']} U（{fields['deposit_count']} 笔）")
    if fields.get("nominal_leverage") is not None and fields.get("metric") != "nominal_leverage":
        before = fields.get("before_leverage")
        prefix = f"{before}x → " if before is not None else ""
        parts.append(f"实际杠杆 {prefix}{fields['nominal_leverage']}x")
    if fields.get("margin_ratio_pct") is not None and fields.get("metric") != "margin_ratio_pct":
        parts.append(f"保证金风险率 {fields['margin_ratio_pct']}%")
    if fields.get("liquidation_buffer") is not None:
        parts.append(f"强平缓冲 {fields['liquidation_buffer']} U")
    for key, direction in (("liquidation_down_pct", "跌"), ("liquidation_up_pct", "涨")):
        if fields.get(key) is not None:
            before = fields.get("before_down_pct" if direction == "跌" else "before_up_pct")
            prefix = f"{before}% → " if before is not None else ""
            parts.append(f"组合齐{direction} {prefix}{fields[key]}% 预估强平")
    if fields.get("portfolio_liquidation_reason") and not fields.get("liquidation_reason"):
        parts.append(f"组合预估强平 —（{fields['portfolio_liquidation_reason']}）")
    if fields.get("nearest_symbol"):
        side = "多" if fields["nearest_side"] == "LONG" else "空"
        parts.append(f"单仓距强平最近 {fields['nearest_symbol']} {side}")
    if fields.get("liquidation_price") is not None:
        parts.append(f"全仓预估强平 {fields['liquidation_price']}（距 {fields['liquidation_distance_pct']}%）")
    elif fields.get("liquidation_reason"):
        parts.append(f"全仓预估强平 —（{fields['liquidation_reason']}）")
    eq_status = fields.get("equity_status")
    if eq_status == "suspect":
        parts.append("权益异常（待复核）")
    elif eq_status == "provisional":
        parts.append("权益待校准")
    return " · ".join(parts)


def format_telegram_message(
    *,
    event_id: str,
    trader_name: str,
    title: str,
    summary: str,
    primary_topic: str,
    has_risk: bool,
    risk_reason: str | None,
    payload: dict[str, Any],
    base_url: str = "",
) -> str:
    """Render concise, plain-text Warm Editorial style Telegram private message (no emojis)."""
    topic_label = {"position": "仓位变动", "funds": "资金划转", "risk": "风险提醒"}.get(primary_topic, "动态")
    lines = [summary]
    if payload.get("merge_count", 1) > 1:
        win = payload.get("merge_window_seconds")
        win_txt = (
            f" · {win // 60} 分钟" if isinstance(win, int) and win >= 60
            else f" · {win} 秒" if isinstance(win, int) and win > 0 else ""
        )
        lines.append(f"窗口合并 {payload['merge_count']} 笔{win_txt}")
    if payload.get("estimated_balance") is not None:
        lines.append(f"参考权益 {payload['estimated_balance']} USDT")
    elif payload.get("symbol"):
        side_cn = "多" if payload.get("position_side") == "LONG" else "空" if payload.get("position_side") == "SHORT" else ""
        qty_b = payload.get("qty_before")
        qty_a = payload.get("qty_after")
        if qty_b is not None and qty_a is not None:
            lines.append(f"合约：{payload['symbol']} {side_cn} | 数量：{qty_b} -> {qty_a}")
    if has_risk and risk_reason:
        lines.append(f"风险提醒：{risk_reason}")
    body = format_event_numbers("\n".join(lines))
    message = f"[{topic_label}] {trader_name} · {title}\n{body}"
    if base_url:
        message += f"\n详情：{base_url.rstrip('/')}/events/{event_id}"
    return message


def format_webpush_payload(
    *,
    event_id: str,
    trader_id: str,
    trader_name: str,
    title: str,
    summary: str,
    primary_topic: str,
    has_risk: bool,
    risk_reason: str | None,
) -> str:
    """Render compact JSON payload (< 4KB) for iOS/Desktop PWA Service Worker."""
    body = summary
    if has_risk and risk_reason and primary_topic != "risk":
        body = f"{summary} | {risk_reason}"
    body = format_event_numbers(body)
    if len(body) > 640:
        body = body[:637] + "..."
    prefix = "风险 · " if has_risk else ""
    data = {
        "title": f"{prefix}{trader_name} · {title}",
        "body": body,
        "tag": f"ct-{event_id}",
        "url": f"/events/{event_id}",
        "eventId": event_id,
        "traderId": trader_id,
        "topic": primary_topic,
        "hasRisk": has_risk,
    }
    return json.dumps(data, ensure_ascii=False)

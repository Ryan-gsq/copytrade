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
    if fields.get("portfolio_notional_pct") is not None:
        parts.append(f"持仓名义占比 {fields['portfolio_notional_pct']}%")
    if fields.get("nearest_symbol"):
        side = "多" if fields["nearest_side"] == "LONG" else "空"
        parts.append(f"距强平最近 {fields['nearest_symbol']} {side}")
    if fields.get("change_notional") is not None:
        labels: dict[str, str] = {
            EventAction.OPEN: "开仓名义",
            EventAction.REVERSE: "反手新仓名义",
            EventAction.ADD: "本次加仓名义",
            EventAction.REDUCE: "本次减仓名义",
            EventAction.CLOSE: "平仓名义",
        }
        label = labels.get(action, "本次名义")
        if fields.get("reference_price"):
            label += "估值"
        change = f"{label} {fields['change_notional']} U"
        if fields.get("change_notional_pct") is not None:
            change += f"（{fields['change_notional_pct']}%）"
        parts.append(change)
    if fields.get("entry_notional_pct") is not None and action not in (EventAction.OPEN, EventAction.REVERSE):
        label = "按当前权益估算" if fields.get("entry_pct_estimated") else "累计开仓占比"
        parts.append(f"{label} {fields['entry_notional_pct']}%")
    if fields.get("liquidation_price") is not None:
        parts.append(f"全仓预估强平 {fields['liquidation_price']}（距 {fields['liquidation_distance_pct']}%）")
    elif fields.get("liquidation_reason"):
        parts.append(f"全仓预估强平 —（{fields['liquidation_reason']}）")
    if fields.get("account_pnl_pct") is not None:
        parts.append(f"盈亏占账户 {fields['account_pnl_pct']}%")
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
        lines.append(f"窗口合并：{payload['merge_count']} 笔 · {payload.get('merge_window_seconds', 15)}s")
    if payload.get("account_equity") is not None:
        lines.append(f"参考权益 {payload['account_equity']} USDT")
    elif payload.get("symbol"):
        side_cn = "多" if payload.get("position_side") == "LONG" else "空" if payload.get("position_side") == "SHORT" else ""
        qty_b = payload.get("qty_before")
        qty_a = payload.get("qty_after")
        if qty_b is not None and qty_a is not None:
            lines.append(f"合约：{payload['symbol']} {side_cn} | 数量：{qty_b} -> {qty_a}")
    if payload.get("amount"):
        coin = payload.get("coin", "USDT")
        ratio = payload.get("equity_ratio_pct")
        extra = f"（占划转前权益 {ratio}%）" if ratio else ""
        lines.append(f"金额：{payload['amount']} {coin}{extra}")
    if payload.get("floating_pnl") is not None:
        lines.append(f"当时浮盈亏：{payload['floating_pnl']} USDT")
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
    if len(body) > 220:
        body = body[:217] + "..."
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

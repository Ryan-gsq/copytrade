from __future__ import annotations

import json
from typing import Any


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
    lines = [f"[{topic_label}] {trader_name} · {title}", summary]
    if payload.get("merge_count", 1) > 1:
        lines.append(f"窗口合并：{payload['merge_count']} 笔 · {payload.get('merge_window_seconds', 15)}s")
    if payload.get("symbol"):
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
    if base_url:
        lines.append(f"详情：{base_url.rstrip('/')}/events/{event_id}")
    return "\n".join(lines)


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

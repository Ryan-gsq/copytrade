from __future__ import annotations

import httpx

from ..domain.formatter import format_telegram_message
from ..ports.channel import DeliveryResult, PermanentDeliveryError, TransientDeliveryError


class TelegramAdapter:
    channel = "telegram"

    def __init__(self, default_bot_token: str = "", timeout: float = 10.0) -> None:
        self._default_token = default_bot_token.strip()
        self._timeout = timeout

    async def send(
        self,
        *,
        destination: str,
        config: dict[str, str],
        event_id: str,
        trader_id: str,
        trader_name: str,
        title: str,
        summary: str,
        primary_topic: str,
        has_risk: bool,
        risk_reason: str | None,
        payload: dict[str, object],
        base_url: str,
    ) -> DeliveryResult:
        token = (config.get("bot_token") or self._default_token).strip()
        if not token:
            raise PermanentDeliveryError("未配置 Telegram Bot Token")
        text = format_telegram_message(
            event_id=event_id,
            trader_name=trader_name,
            title=title,
            summary=summary,
            primary_topic=primary_topic,
            has_risk=has_risk,
            risk_reason=risk_reason,
            payload=payload,
            base_url=base_url,
        )
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.post(
                    url,
                    json={
                        "chat_id": destination,
                        "text": text,
                        "disable_web_page_preview": True,
                    },
                )
        except httpx.HTTPError as exc:
            raise TransientDeliveryError(f"Telegram 网络异常 ({type(exc).__name__})") from exc

        if resp.status_code in (400, 401, 403, 404):
            raise PermanentDeliveryError(f"Telegram 拒绝发送 (HTTP {resp.status_code})")
        if resp.status_code == 429 or resp.status_code >= 500:
            raise TransientDeliveryError(f"Telegram 临时失败 (HTTP {resp.status_code})")
        try:
            body = resp.json()
            msg_id = body.get("result", {}).get("message_id")
            return DeliveryResult(receipt=f"tg:msg:{msg_id}" if msg_id else "tg:ok")
        except ValueError:
            return DeliveryResult(receipt="tg:ok")

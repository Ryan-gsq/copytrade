from __future__ import annotations

import asyncio

from pywebpush import WebPushException, webpush

from ..domain.formatter import format_webpush_payload
from .base import DeliveryResult, PermanentDeliveryError, TransientDeliveryError


class WebPushAdapter:
    channel = "webpush"

    def __init__(self, *, vapid_private_key: str, vapid_subject: str) -> None:
        self._private_key = vapid_private_key.strip()
        self._subject = vapid_subject.strip() or "mailto:admin@copytrade.local"

    def update_keys(self, *, vapid_private_key: str, vapid_subject: str) -> None:
        self._private_key = vapid_private_key.strip()
        self._subject = vapid_subject.strip() or "mailto:admin@copytrade.local"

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
        if not self._private_key:
            raise PermanentDeliveryError("未配置 VAPID 私钥")
        p256dh = config.get("p256dh", "").strip()
        auth = config.get("auth", "").strip()
        if not p256dh or not auth:
            raise PermanentDeliveryError("设备订阅密钥不完整", disable_target=True)

        data = format_webpush_payload(
            event_id=event_id,
            trader_id=trader_id,
            trader_name=trader_name,
            title=title,
            summary=summary,
            primary_topic=primary_topic,
            has_risk=has_risk,
            risk_reason=risk_reason,
        )
        subscription_info = {
            "endpoint": destination,
            "keys": {"p256dh": p256dh, "auth": auth},
        }
        try:
            resp = await asyncio.to_thread(
                webpush,
                subscription_info=subscription_info,
                data=data,
                vapid_private_key=self._private_key,
                vapid_claims={"sub": self._subject},
                ttl=3600,
            )
            code = getattr(resp, "status_code", 201)
            return DeliveryResult(receipt=f"webpush:{code}")
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in (404, 410):
                raise PermanentDeliveryError("推送订阅已失效，已自动停用设备", disable_target=True) from exc
            if status in (400, 401, 403):
                raise PermanentDeliveryError(f"Web Push 拒绝发送 (HTTP {status})") from exc
            raise TransientDeliveryError(f"Web Push 临时失败 (HTTP {status or 'ERR'})") from exc
        except Exception as exc:
            raise TransientDeliveryError(f"Web Push 网络异常 ({type(exc).__name__})") from exc

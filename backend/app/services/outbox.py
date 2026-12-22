from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from ..config import Settings
from ..db import immediate_transaction, now_ms
from ..domain.formatter import format_event_numbers
from ..models import FeedEvent, NotificationTarget, OutboxTask, Trader
from ..ports.channel import ChannelAdapter, PermanentDeliveryError, TransientDeliveryError
from ..security import InvalidEncryptionKey, decrypt_secret, sanitize_log_text
from .policies import get_quiet_hours_dict

logger = logging.getLogger(__name__)

LEASE_DURATION_MS = 60_000
BACKOFF_BASE_SECONDS = 15
MAX_CANCEL_SKIP_PER_DISPATCH = 20


class ClaimStatus(StrEnum):
    CLAIMED = "claimed"
    CANCELLED = "cancelled"
    EMPTY = "empty"


@dataclass(frozen=True)
class ClaimResult:
    status: ClaimStatus
    task: ClaimedTask | None = None


@dataclass
class ClaimedTask:
    task_id: int
    lease_expires_at_ms: int
    event_id: str
    target_id: str
    channel: str
    destination: str
    config: dict[str, str]
    trader_id: str
    trader_name: str
    title: str
    summary: str
    primary_topic: str
    has_risk: bool
    risk_reason: str | None
    payload: dict[str, Any]


def _public_base_url(settings: Settings) -> str:
    addr = settings.site_address.strip()
    if not addr or addr.startswith(":"):
        return ""
    if addr.startswith("http://") or addr.startswith("https://"):
        return addr.rstrip("/")
    return f"https://{addr}"


class OutboxDispatcher:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        adapters: dict[str, ChannelAdapter],
    ) -> None:
        self._sf = session_factory
        self._settings = settings
        self._adapters = adapters
        self._secret_key = settings.resolved_secret_key()

    def claim_next(self, *, current_ms: int | None = None) -> ClaimResult:
        ts = current_ms if current_ms is not None else now_ms()
        with self._sf() as session, immediate_transaction(session):
            task = session.scalar(
                select(OutboxTask)
                .where(
                    or_(
                        (OutboxTask.status == "pending") & (OutboxTask.next_attempt_at_ms <= ts),
                        (OutboxTask.status == "leased") & (OutboxTask.lease_expires_at_ms <= ts),
                    )
                )
                .order_by(OutboxTask.next_attempt_at_ms.asc(), OutboxTask.id.asc())
                .limit(1)
            )
            if task is None:
                return ClaimResult(ClaimStatus.EMPTY)

            target = session.get(NotificationTarget, task.target_id)
            event = session.scalar(select(FeedEvent).where(FeedEvent.id == task.event_id))
            trader = session.get(Trader, event.trader_id) if event is not None else None
            quiet = get_quiet_hours_dict(session)

            # Pre-send validity checks (revoked device, unfollowed trader, global mute)
            if target is None or not target.enabled:
                task.status = "cancelled"
                task.last_error = "目标已停用或删除"
                return ClaimResult(ClaimStatus.CANCELLED)
            if event is None or trader is None:
                task.status = "cancelled"
                task.last_error = "动态或组合已移除"
                return ClaimResult(ClaimStatus.CANCELLED)
            if bool(quiet.get("global_mute", False)) or trader.muted:
                task.status = "cancelled"
                task.last_error = "已开启静音，取消投递"
                return ClaimResult(ClaimStatus.CANCELLED)

            cfg: dict[str, str] = {}
            if target.config_encrypted:
                try:
                    raw_cfg = decrypt_secret(target.config_encrypted, self._secret_key)
                except InvalidEncryptionKey:
                    task.status = "failed"
                    task.last_error = "凭据解密失败，请检查 SECRET_KEY"
                    task.lease_expires_at_ms = None
                    return ClaimResult(ClaimStatus.CANCELLED)
                if raw_cfg:
                    try:
                        parsed = json.loads(raw_cfg)
                        if isinstance(parsed, dict):
                            cfg = {str(k): str(v) for k, v in parsed.items()}
                    except ValueError:
                        cfg = {}

            if task.channel == "telegram" and task.receipt and task.receipt.startswith("tg:msg:"):
                cfg["edit_message_id"] = task.receipt.split(":")[-1]
            task.claimed_seq = event.seq
            task.status = "leased"
            task.attempts += 1
            task.lease_expires_at_ms = ts + LEASE_DURATION_MS
            try:
                payload = json.loads(event.payload_json)
            except ValueError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}

            return ClaimResult(
                ClaimStatus.CLAIMED,
                ClaimedTask(
                    task_id=task.id,
                    lease_expires_at_ms=task.lease_expires_at_ms,
                    event_id=event.id,
                    target_id=target.id,
                    channel=task.channel,
                    destination=target.destination,
                    config=cfg,
                    trader_id=event.trader_id,
                    trader_name=event.trader_name,
                    title=event.title,
                    summary=format_event_numbers(event.summary),
                    primary_topic=event.primary_topic,
                    has_risk=event.has_risk,
                    risk_reason=event.risk_reason,
                    payload=payload,
                ),
            )

    async def dispatch_one(self, *, current_ms: int | None = None) -> bool:
        claimed: ClaimedTask | None = None
        for _ in range(MAX_CANCEL_SKIP_PER_DISPATCH + 1):
            res = self.claim_next(current_ms=current_ms)
            if res.status == ClaimStatus.EMPTY:
                return False
            if res.status == ClaimStatus.CANCELLED:
                # Skip cancelled/invalid tasks without head-of-line blocking valid ones
                continue
            claimed = res.task
            break
        if claimed is None:
            # Hit cancel cap; signal caller there may still be more tasks next iteration
            return True

        adapter = self._adapters.get(claimed.channel)
        if adapter is None:
            self._finish_failure(claimed, f"未知渠道 {claimed.channel}", permanent=True)
            return True

        # Execute network send strictly OUTSIDE the database transaction
        try:
            result = await adapter.send(
                destination=claimed.destination,
                config=claimed.config,
                event_id=claimed.event_id,
                trader_id=claimed.trader_id,
                trader_name=claimed.trader_name,
                title=claimed.title,
                summary=claimed.summary,
                primary_topic=claimed.primary_topic,
                has_risk=claimed.has_risk,
                risk_reason=claimed.risk_reason,
                payload=claimed.payload,
                base_url=_public_base_url(self._settings),
            )
            self._finish_success(claimed, result.receipt)
        except PermanentDeliveryError as exc:
            self._finish_failure(
                claimed,
                str(exc),
                permanent=True,
                disable_target=exc.disable_target,
            )
        except TransientDeliveryError as exc:
            self._finish_failure(claimed, str(exc), permanent=False)
        except Exception as exc:
            self._finish_failure(claimed, f"发送异常 ({type(exc).__name__})", permanent=False)
        return True

    def _finish_success(self, claimed: ClaimedTask, receipt: str) -> None:
        ts = now_ms()
        with self._sf() as session, immediate_transaction(session):
            task = session.get(OutboxTask, claimed.task_id)
            if task is None or task.status != "leased" or task.lease_expires_at_ms != claimed.lease_expires_at_ms:
                return
            current_seq = session.scalar(select(FeedEvent.seq).where(FeedEvent.id == task.event_id))
            if current_seq is not None and current_seq != task.claimed_seq:
                task.status = "pending"
                task.attempts = 0
                task.next_attempt_at_ms = ts
            else:
                task.status = "sent"
            task.receipt = receipt[:480]
            task.last_error = None
            task.lease_expires_at_ms = None
            task.sent_at_ms = ts
            target = session.get(NotificationTarget, claimed.target_id)
            if target is not None:
                target.last_sent_at_ms = ts
                target.last_error = None

    def _finish_failure(
        self,
        claimed: ClaimedTask,
        error: str,
        *,
        permanent: bool,
        disable_target: bool = False,
    ) -> None:
        ts = now_ms()
        safe_error = sanitize_log_text(error)[:480]
        with self._sf() as session, immediate_transaction(session):
            task = session.get(OutboxTask, claimed.task_id)
            if task is None or task.status != "leased" or task.lease_expires_at_ms != claimed.lease_expires_at_ms:
                return
            task.last_error = safe_error
            task.lease_expires_at_ms = None
            if permanent or task.attempts >= task.max_attempts:
                task.status = "failed"
            else:
                delay_s = BACKOFF_BASE_SECONDS * (2 ** max(0, task.attempts - 1))
                task.status = "pending"
                task.next_attempt_at_ms = ts + min(delay_s, 1800) * 1000
            target = session.get(NotificationTarget, claimed.target_id)
            if target is not None:
                target.last_error = safe_error
                if disable_target:
                    target.enabled = False

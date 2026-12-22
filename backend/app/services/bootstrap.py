from __future__ import annotations

import json
import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..db import immediate_transaction, now_ms
from ..models import AppSetting, Position, ProxyNode, RiskRule, Trader
from .credentials import (
    ADMIN_PASSWORD_HASH_KEY,
    VAPID_PRIVATE_SECRET,
    VAPID_PUBLIC_SECRET,
    ensure_vapid_keypair,
    get_vapid_keys,
    verify_stored_secrets_readable,
)
from .demo import seed_demo_if_empty
from .policies import DEFAULT_QUIET_HOURS, DEFAULT_RISK_RULES, QUIET_HOURS_KEY, get_quiet_hours_dict
from .position_risk import initialize_round

logger = logging.getLogger(__name__)


def ensure_bootstrap(session: Session, settings: Settings) -> tuple[str, str]:
    """Ensure DIRECT proxy, global risk rules, quiet-hours default, and VAPID keypair exist."""
    ts = now_ms()
    with immediate_transaction(session):
        verify_stored_secrets_readable(session, settings)
        if session.get(ProxyNode, "DIRECT") is None:
            session.add(
                ProxyNode(
                    id="DIRECT",
                    name="DIRECT",
                    protocol="DIRECT",
                    region="本机直连",
                    enabled=True,
                    is_builtin=True,
                    status="online",
                    created_at_ms=ts,
                )
            )
        for item in DEFAULT_RISK_RULES:
            existing_rule = session.get(RiskRule, item["id"])
            if existing_rule is None:
                session.add(
                    RiskRule(
                        id=str(item["id"]),
                        trader_id=None,
                        metric=str(item["metric"]),
                        name=str(item["name"]),
                        description=str(item["description"]),
                        unit=str(item["unit"]),
                        comparator=str(item["comparator"]),
                        trigger_value=str(item["trigger_value"]),
                        recover_value=str(item["recover_value"]),
                        enabled=bool(item["enabled"]),
                        version=1,
                        updated_at_ms=ts,
                    )
                )
            for rule in session.scalars(select(RiskRule).where(RiskRule.metric == item["metric"])):
                rule.name = str(item["name"])
                rule.description = str(item["description"])
        if session.get(AppSetting, QUIET_HOURS_KEY) is None:
            session.add(
                AppSetting(
                    key=QUIET_HOURS_KEY,
                    value_json=json.dumps(DEFAULT_QUIET_HOURS),
                    updated_at_ms=ts,
                )
            )

        # Resolve VAPID keys safely (never overwrite existing undecryptable ciphertext!)
        pub, priv, _fp = ensure_vapid_keypair(session, settings, ts_ms=ts)

    if settings.seed_demo:
        seed_demo_if_empty(session, settings)
    with immediate_transaction(session):
        for trader in session.scalars(select(Trader).where(
            Trader.id.in_(select(Position.trader_id).where(Position.closed_at_ms == 0)),
        )):
            rows = list(session.scalars(select(Position).where(Position.closed_at_ms == 0, Position.trader_id == trader.id)))
            initialize_round(session, trader, rows)
    return pub, priv


__all__ = [
    "ADMIN_PASSWORD_HASH_KEY",
    "DEFAULT_RISK_RULES",
    "QUIET_HOURS_KEY",
    "VAPID_PRIVATE_SECRET",
    "VAPID_PUBLIC_SECRET",
    "ensure_bootstrap",
    "get_quiet_hours_dict",
    "get_vapid_keys",
    "seed_demo_if_empty",
]

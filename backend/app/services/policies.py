from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..domain.types import ZERO, HysteresisRule, QuietHoursConfig, TargetSubscription, to_decimal
from ..models import AppSetting, NotificationTarget, RiskRule, SubscriptionOverride

DEFAULT_RISK_RULES: list[dict[str, object]] = [
    {
        "id": "rule:underwater_deposit_pct",
        "metric": "underwater_deposit_pct",
        "name": "浮亏中大额转入",
        "description": "浮亏期间，单笔 USDT 转入占划转前本轮本金达到阈值时触发。",
        "unit": "%",
        "comparator": "gte",
        "trigger_value": "10",
        "recover_value": "0",
        "enabled": True,
    },
    {
        "id": "rule:nominal_leverage",
        "metric": "nominal_leverage",
        "name": "实际杠杆超限",
        "description": "组合总名义持仓价值除以实时账户权益达到阈值触发，降至恢复线后重新启用。",
        "unit": "x",
        "comparator": "gte",
        "trigger_value": "5",
        "recover_value": "4",
        "enabled": True,
    },
    {
        "id": "rule:open_position_loss_pct",
        "metric": "open_position_loss_pct",
        "name": "持仓浮亏占本金超限",
        "description": "合计浮亏占本轮投入本金达到阈值时触发，降至恢复线或全部平仓后复位。本金为首仓前权益加本轮累计转入。",
        "unit": "%",
        "comparator": "gte",
        "trigger_value": "20",
        "recover_value": "12",
        "enabled": True,
    },
    {
        "id": "rule:margin_ratio_pct",
        "metric": "margin_ratio_pct",
        "name": "接近预估强平线",
        "description": "全仓维持保证金占实时权益达到阈值时提醒，100% 为预估强平线。缺少可信持仓、行情或档位时暂停判断。",
        "unit": "%",
        "comparator": "gte",
        "trigger_value": "80",
        "recover_value": "60",
        "enabled": False,
    },
    {
        "id": "rule:concentration_pct",
        "metric": "concentration_pct",
        "name": "单一品种集中度",
        "description": "单一合约名义敞口占总名义持仓比例过高时提醒，降至恢复线后重新启用。",
        "unit": "%",
        "comparator": "gte",
        "trigger_value": "70",
        "recover_value": "50",
        "enabled": False,
    },
    {
        "id": "rule:underwater_hold_hours",
        "metric": "underwater_hold_hours",
        "name": "浮亏扛单超时",
        "description": "单笔活跃持仓连续浮亏时长超过阈值触发；浮盈 ≥0.5%、持续翻红 30 分钟或平仓后复位并重新计时。",
        "unit": "h",
        "comparator": "gte",
        "trigger_value": "48",
        "recover_value": "0",
        "enabled": False,
    },
]

QUIET_HOURS_KEY = "quiet_hours"

DEFAULT_QUIET_HOURS: dict[str, object] = {
    "global_mute": False,
    "dnd_enabled": False,
    "dnd_start_hhmm": "23:00",
    "dnd_end_hhmm": "08:00",
    "allow_risk_breakthrough": True,
}


HYSTERESIS_METRICS = frozenset({"nominal_leverage", "concentration_pct", "open_position_loss_pct", "margin_ratio_pct"})


def _parse_strict_decimal(raw: str, *, allow_zero: bool, label: str) -> Decimal:
    text = raw.strip()
    if not text:
        raise ValueError(f"{label}不能为空")
    try:
        val = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"{label}必须是有效数字") from exc
    if not val.is_finite():
        raise ValueError(f"{label}必须是有限数字")
    if allow_zero:
        if val < ZERO:
            raise ValueError(f"{label}不能小于 0")
    elif val <= ZERO:
        raise ValueError(f"{label}必须大于 0")
    return val


def parse_rule_thresholds(
    *,
    metric: str,
    comparator: str,
    current_trigger: str,
    current_recover: str,
    trigger_value: str | None,
    recover_value: str | None,
) -> tuple[Decimal, Decimal]:
    next_trig = (
        _parse_strict_decimal(trigger_value, allow_zero=False, label="触发线")
        if trigger_value is not None
        else to_decimal(current_trigger)
    )
    next_rec = (
        _parse_strict_decimal(recover_value, allow_zero=True, label="恢复线")
        if recover_value is not None
        else to_decimal(current_recover)
    )
    if metric in HYSTERESIS_METRICS:
        if comparator == "gte" and next_rec > next_trig:
            raise ValueError("恢复线不能高于触发线")
        if comparator == "lte" and next_rec < next_trig:
            raise ValueError("恢复线不能低于触发线")
    return next_trig, next_rec


def get_quiet_hours_dict(session: Session) -> dict[str, object]:
    row = session.get(AppSetting, QUIET_HOURS_KEY)
    if row is None:
        return dict(DEFAULT_QUIET_HOURS)
    try:
        parsed = json.loads(row.value_json)
        if isinstance(parsed, dict):
            return {**DEFAULT_QUIET_HOURS, **parsed}
    except ValueError:
        pass
    return dict(DEFAULT_QUIET_HOURS)


def load_quiet_hours(session: Session) -> QuietHoursConfig:
    raw = get_quiet_hours_dict(session)
    return QuietHoursConfig(
        global_mute=bool(raw.get("global_mute", False)),
        dnd_enabled=bool(raw.get("dnd_enabled", False)),
        dnd_start_hhmm=str(raw.get("dnd_start_hhmm", "23:00")),
        dnd_end_hhmm=str(raw.get("dnd_end_hhmm", "08:00")),
        allow_risk_breakthrough=bool(raw.get("allow_risk_breakthrough", True)),
    )


def get_effective_risk_rules(session: Session, trader_id: str) -> dict[str, HysteresisRule]:
    global_rules = list(session.scalars(select(RiskRule).where(RiskRule.trader_id.is_(None))).all())
    override_rules = list(session.scalars(select(RiskRule).where(RiskRule.trader_id == trader_id)).all())
    merged: dict[str, RiskRule] = {r.metric: r for r in global_rules}
    for r in override_rules:
        merged[r.metric] = r
    return {
        metric: HysteresisRule(
            rule_id=r.id,
            name=r.name,
            metric=r.metric,
            unit=r.unit,
            comparator=r.comparator,
            trigger_value=to_decimal(r.trigger_value),
            recover_value=to_decimal(r.recover_value),
            enabled=r.enabled,
            version=r.version,
        )
        for metric, r in merged.items()
    }


def load_target_subscriptions(session: Session, trader_id: str) -> list[TargetSubscription]:
    targets = list(session.scalars(select(NotificationTarget)).all())
    overrides = list(
        session.scalars(select(SubscriptionOverride).where(SubscriptionOverride.trader_id == trader_id)).all()
    )
    ov_map: dict[str, dict[str, str]] = {}
    for ov in overrides:
        ov_map.setdefault(ov.target_id, {})[ov.topic] = ov.state
    return [
        TargetSubscription(
            target_id=t.id,
            channel=t.channel,
            label=t.label,
            enabled=t.enabled,
            default_position=t.default_position,
            default_funds=t.default_funds,
            default_risk=t.default_risk,
            overrides=ov_map.get(t.id, {}),
        )
        for t in targets
    ]

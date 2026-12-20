from __future__ import annotations

import json
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..adapters.telegram import TelegramAdapter
from ..adapters.webpush import WebPushAdapter
from ..config import Settings
from ..db import check_db_ok, immediate_transaction, now_ms
from ..domain.types import ms_to_iso, to_decimal
from ..models import (
    AdminSession,
    AppSetting,
    NotificationTarget,
    OutboxTask,
    ProxyNode,
    RiskRule,
    RiskState,
    Trader,
    WorkerHeartbeat,
)
from ..ports.exchange import ExchangeAdapter
from ..schemas import (
    HealthOut,
    ProxyBatchImportRequest,
    ProxyNodeCreate,
    ProxyNodeOut,
    ProxyNodeUpdate,
    QuietHoursOut,
    QuietHoursUpdate,
    RiskRuleOut,
    RiskRuleUpdate,
    TargetOut,
    TargetUpdate,
    TelegramTargetCreate,
    WebPushTargetCreate,
)
from ..security import InvalidEncryptionKey, decrypt_secret, encrypt_secret, sanitize_log_text
from ..services.credentials import get_vapid_keys
from ..services.policies import QUIET_HOURS_KEY, get_quiet_hours_dict
from ..services.presenter import delivery_to_out, proxy_to_out, rule_to_out, target_to_out
from ..services.proxy import build_proxy_url, parse_proxy_batch, record_proxy_failure, record_proxy_success
from .deps import get_app_settings, get_binance, get_db, require_admin

router = APIRouter(tags=["settings"])


@router.get("/api/health")
def public_health(request: Request) -> dict[str, object]:
    ok = check_db_ok(request.app.state.engine)
    return {"status": "ok" if ok else "degraded", "db_ok": ok}


@router.get("/api/settings/health", response_model=HealthOut)
def detailed_health(
    request: Request,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> HealthOut:
    db_ok = check_db_ok(request.app.state.engine)
    hb = session.get(WorkerHeartbeat, "worker")
    ts = now_ms()
    worker_status = "offline"
    ws_connected = False
    if hb is not None and (ts - hb.updated_at_ms) < 45_000:
        worker_status = hb.status
        ws_connected = hb.ws_connected
    elif hb is not None:
        worker_status = "stale"

    traders = list(session.scalars(select(Trader)).all())
    healthy = sum(1 for t in traders if not t.paused and t.sync_status == "healthy")
    stale = sum(1 for t in traders if not t.paused and t.sync_status == "stale")
    paused = sum(1 for t in traders if t.paused)

    proxies = list(session.scalars(select(ProxyNode)).all())
    proxies_online = sum(1 for p in proxies if p.enabled and p.status == "online")

    pending = session.scalar(select(func.count(OutboxTask.id)).where(OutboxTask.status.in_(["pending", "leased"]))) or 0
    failed = session.scalar(select(func.count(OutboxTask.id)).where(OutboxTask.status == "failed")) or 0
    oldest_pending = session.scalar(
        select(func.min(OutboxTask.created_at_ms)).where(OutboxTask.status.in_(["pending", "leased"]))
    )
    oldest_age = int((ts - oldest_pending) / 1000) if oldest_pending is not None else None
    recent_failures = list(
        session.scalars(
            select(OutboxTask).where(OutboxTask.status == "failed").order_by(OutboxTask.id.desc()).limit(15)
        ).all()
    )
    pub, priv = get_vapid_keys(session, settings)
    return HealthOut(
        status="ok" if db_ok and worker_status == "running" else "degraded",
        db_ok=db_ok,
        worker_status=worker_status,
        worker_last_seen=ms_to_iso(hb.updated_at_ms) if hb else None,
        ws_connected=ws_connected,
        watched_traders=len(traders),
        healthy_traders=healthy,
        stale_traders=stale,
        paused_traders=paused,
        proxies_online=proxies_online,
        proxies_total=len(proxies),
        outbox_pending=pending,
        outbox_failed=failed,
        oldest_pending_age_seconds=oldest_age,
        recent_failures=[delivery_to_out(f) for f in recent_failures],
        telegram_env_configured=bool(settings.telegram_bot_token.strip()),
        vapid_configured=bool(pub and priv),
    )


@router.post("/api/settings/deliveries/{task_id}/retry")
def retry_delivery(
    task_id: int,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> dict[str, bool]:
    task = session.get(OutboxTask, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="未找到投递任务")
    with immediate_transaction(session):
        task.status = "pending"
        task.attempts = 0
        task.next_attempt_at_ms = now_ms()
        task.last_error = None
    return {"ok": True}


# === VAPID ===


@router.get("/api/settings/vapid-public-key")
def vapid_public_key(
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, str]:
    pub, _ = get_vapid_keys(session, settings)
    return {"public_key": pub}


# === Notification Targets ===


@router.get("/api/settings/targets", response_model=list[TargetOut])
def list_targets(
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> list[TargetOut]:
    rows = list(
        session.scalars(
            select(NotificationTarget).order_by(NotificationTarget.channel.asc(), NotificationTarget.created_at_ms.asc())
        ).all()
    )
    return [target_to_out(t) for t in rows]


@router.post("/api/settings/targets/telegram", response_model=TargetOut, status_code=201)
def add_telegram_target(
    body: TelegramTargetCreate,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> TargetOut:
    chat_id = body.chat_id.strip()
    if chat_id.startswith("-"):
        # Per user requirement: only Telegram private chat, no Telegram trade groups
        raise HTTPException(status_code=400, detail="当前仅支持 Telegram 私聊（chat_id 应为正数用户 ID，不支持群聊）")
    secret_key = settings.resolved_secret_key()
    cfg_enc = encrypt_secret(json.dumps({"bot_token": body.bot_token.strip()}), secret_key) if body.bot_token else ""
    ts = now_ms()
    with immediate_transaction(session):
        existing = session.scalar(
            select(NotificationTarget).where(
                NotificationTarget.channel == "telegram",
                NotificationTarget.destination == chat_id,
            )
        )
        if existing is not None:
            existing.label = body.label.strip()
            existing.enabled = True
            existing.default_position = body.default_position
            existing.default_funds = body.default_funds
            existing.default_risk = body.default_risk
            if cfg_enc:
                existing.config_encrypted = cfg_enc
            target = existing
        else:
            target = NotificationTarget(
                id=f"tgt:{uuid.uuid4().hex[:12]}",
                channel="telegram",
                label=body.label.strip(),
                destination=chat_id,
                config_encrypted=cfg_enc,
                enabled=True,
                default_position=body.default_position,
                default_funds=body.default_funds,
                default_risk=body.default_risk,
                created_at_ms=ts,
            )
            session.add(target)
    return target_to_out(target)


@router.post("/api/settings/targets/webpush", response_model=TargetOut, status_code=201)
def add_webpush_target(
    body: WebPushTargetCreate,
    request: Request,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> TargetOut:
    secret_key = settings.resolved_secret_key()
    cfg_enc = encrypt_secret(json.dumps({"p256dh": body.p256dh.strip(), "auth": body.auth.strip()}), secret_key)
    ua = (request.headers.get("user-agent") or "")[:400] or None
    ts = now_ms()
    with immediate_transaction(session):
        existing = session.scalar(
            select(NotificationTarget).where(
                NotificationTarget.channel == "webpush",
                NotificationTarget.destination == body.endpoint.strip(),
            )
        )
        if existing is not None:
            existing.label = body.label.strip()
            existing.config_encrypted = cfg_enc
            existing.enabled = True
            existing.last_error = None
            existing.default_position = body.default_position
            existing.default_funds = body.default_funds
            existing.default_risk = body.default_risk
            existing.user_agent = ua
            target = existing
        else:
            target = NotificationTarget(
                id=f"tgt:{uuid.uuid4().hex[:12]}",
                channel="webpush",
                label=body.label.strip(),
                destination=body.endpoint.strip(),
                config_encrypted=cfg_enc,
                enabled=True,
                default_position=body.default_position,
                default_funds=body.default_funds,
                default_risk=body.default_risk,
                user_agent=ua,
                created_at_ms=ts,
            )
            session.add(target)
    return target_to_out(target)


@router.patch("/api/settings/targets/{target_id}", response_model=TargetOut)
def update_target(
    target_id: str,
    body: TargetUpdate,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> TargetOut:
    t = session.get(NotificationTarget, target_id)
    if t is None:
        raise HTTPException(status_code=404, detail="未找到推送目标")
    with immediate_transaction(session):
        if body.label is not None:
            t.label = body.label.strip()
        if body.enabled is not None:
            t.enabled = body.enabled
        if body.default_position is not None:
            t.default_position = body.default_position
        if body.default_funds is not None:
            t.default_funds = body.default_funds
        if body.default_risk is not None:
            t.default_risk = body.default_risk
        if body.bot_token is not None and t.channel == "telegram":
            t.config_encrypted = (
                encrypt_secret(json.dumps({"bot_token": body.bot_token.strip()}), settings.resolved_secret_key())
                if body.bot_token.strip()
                else ""
            )
    return target_to_out(t)


@router.delete("/api/settings/targets/{target_id}")
def delete_target(
    target_id: str,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> dict[str, bool]:
    t = session.get(NotificationTarget, target_id)
    if t is None:
        raise HTTPException(status_code=404, detail="未找到推送目标")
    with immediate_transaction(session):
        session.delete(t)
    return {"ok": True}


@router.post("/api/settings/targets/{target_id}/test")
async def test_target(
    target_id: str,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, object]:
    t = session.get(NotificationTarget, target_id)
    if t is None:
        raise HTTPException(status_code=404, detail="未找到推送目标")
    cfg: dict[str, str] = {}
    if t.config_encrypted:
        try:
            raw = decrypt_secret(t.config_encrypted, settings.resolved_secret_key())
        except InvalidEncryptionKey as exc:
            raise HTTPException(status_code=500, detail="推送凭据解密失败，请检查 SECRET_KEY") from exc
        if raw:
            try:
                cfg = json.loads(raw)
            except ValueError:
                cfg = {}
    try:
        if t.channel == "telegram":
            adapter = TelegramAdapter(settings.telegram_bot_token)
            res = await adapter.send(
                destination=t.destination,
                config=cfg,
                event_id="test",
                trader_id="system",
                trader_name="Copytrade 监控台",
                title="推送连通性测试",
                summary="Telegram 私聊通道配置正常，后续将按你的仓位 / 资金 / 风险开关送达。",
                primary_topic="risk",
                has_risk=False,
                risk_reason=None,
                payload={},
                base_url="",
            )
        else:
            _, priv = get_vapid_keys(session, settings)
            wp = WebPushAdapter(vapid_private_key=priv, vapid_subject=settings.vapid_subject)
            res = await wp.send(
                destination=t.destination,
                config=cfg,
                event_id="test",
                trader_id="system",
                trader_name="Copytrade 监控台",
                title="推送连通性测试",
                summary="PWA 设备推送已就绪（仓位、资金、风险均已支持）。",
                primary_topic="position",
                has_risk=False,
                risk_reason=None,
                payload={},
                base_url="",
            )
        with immediate_transaction(session):
            t.last_sent_at_ms = now_ms()
            t.last_error = None
        return {"ok": True, "receipt": res.receipt}
    except Exception as exc:
        safe_msg = sanitize_log_text(str(exc))
        with immediate_transaction(session):
            t.last_error = safe_msg[:480]
        raise HTTPException(status_code=502, detail=f"测试推送失败：{safe_msg}") from exc


# === Risk Rules & Quiet Hours ===


@router.get("/api/settings/rules", response_model=list[RiskRuleOut])
def list_global_rules(
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> list[RiskRuleOut]:
    rows = list(session.scalars(select(RiskRule).where(RiskRule.trader_id.is_(None)).order_by(RiskRule.metric)).all())
    return [rule_to_out(r) for r in rows]


@router.patch("/api/settings/rules/{rule_id}", response_model=RiskRuleOut)
def update_global_rule(
    rule_id: str,
    body: RiskRuleUpdate,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> RiskRuleOut:
    rule = session.get(RiskRule, rule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail="未找到该风险规则")
    with immediate_transaction(session):
        next_trig = to_decimal(body.trigger_value) if body.trigger_value is not None else to_decimal(rule.trigger_value)
        next_rec = to_decimal(body.recover_value) if body.recover_value is not None else to_decimal(rule.recover_value)
        if rule.metric in {"nominal_leverage", "concentration_pct", "open_position_loss_pct"}:
            if rule.comparator == "gte" and next_rec > next_trig:
                raise HTTPException(status_code=400, detail="恢复线不能高于触发线")
            if rule.comparator == "lte" and next_rec < next_trig:
                raise HTTPException(status_code=400, detail="恢复线不能低于触发线")
        if body.trigger_value is not None:
            rule.trigger_value = str(next_trig)
        if body.recover_value is not None:
            rule.recover_value = str(next_rec)
        if body.enabled is not None:
            rule.enabled = body.enabled
            if not body.enabled:
                session.execute(delete(RiskState).where(RiskState.rule_id == rule.id))
        rule.version += 1
        rule.updated_at_ms = now_ms()
    return rule_to_out(rule)


@router.get("/api/settings/quiet-hours", response_model=QuietHoursOut)
def get_quiet_hours(
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> QuietHoursOut:
    return QuietHoursOut(**get_quiet_hours_dict(session))  # type: ignore[arg-type]


@router.put("/api/settings/quiet-hours", response_model=QuietHoursOut)
def update_quiet_hours(
    body: QuietHoursUpdate,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> QuietHoursOut:
    current = get_quiet_hours_dict(session)
    for k, v in body.model_dump(exclude_none=True).items():
        current[k] = v
    with immediate_transaction(session):
        session.merge(AppSetting(key=QUIET_HOURS_KEY, value_json=json.dumps(current), updated_at_ms=now_ms()))
    return QuietHoursOut(**current)  # type: ignore[arg-type]


# === Proxy Pool ===


@router.get("/api/settings/proxies", response_model=list[ProxyNodeOut])
def list_proxies(
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> list[ProxyNodeOut]:
    nodes = list(session.scalars(select(ProxyNode).order_by(ProxyNode.is_builtin.desc(), ProxyNode.created_at_ms.asc())).all())
    counts = dict(session.execute(select(Trader.primary_proxy_id, func.count(Trader.id)).group_by(Trader.primary_proxy_id)).all())
    return [proxy_to_out(n, int(counts.get(n.id, 0))) for n in nodes]


@router.post("/api/settings/proxies", response_model=ProxyNodeOut, status_code=201)
def create_proxy(
    body: ProxyNodeCreate,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> ProxyNodeOut:
    name = body.name.strip()
    if session.scalar(select(ProxyNode).where(ProxyNode.name == name)) is not None:
        raise HTTPException(status_code=400, detail="代理名称已存在")
    pwd_enc = encrypt_secret(body.password, settings.resolved_secret_key()) if body.password else None
    node = ProxyNode(
        id=f"proxy:{uuid.uuid4().hex[:12]}",
        name=name,
        protocol=body.protocol,
        host=body.host.strip(),
        port=body.port,
        username=body.username.strip() if body.username else None,
        password_encrypted=pwd_enc,
        region=body.region.strip() if body.region else None,
        enabled=body.enabled,
        is_builtin=False,
        status="online",
        created_at_ms=now_ms(),
    )
    with immediate_transaction(session):
        session.add(node)
    return proxy_to_out(node, 0)


@router.post("/api/settings/proxies/batch", response_model=list[ProxyNodeOut], status_code=201)
def batch_import_proxies(
    body: ProxyBatchImportRequest,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> list[ProxyNodeOut]:
    parsed = parse_proxy_batch(body.lines, settings.resolved_secret_key())
    if not parsed:
        raise HTTPException(status_code=400, detail="未能解析出有效的代理地址（示例：socks5://user:pass@host:1080#JP-1）")
    created: list[ProxyNode] = []
    with immediate_transaction(session):
        existing_names = set(session.scalars(select(ProxyNode.name)).all())
        for node in parsed:
            base_name = node.name
            suffix = 2
            while node.name in existing_names:
                node.name = f"{base_name}-{suffix}"
                suffix += 1
            existing_names.add(node.name)
            session.add(node)
            created.append(node)
    return [proxy_to_out(n, 0) for n in created]


@router.patch("/api/settings/proxies/{proxy_id}", response_model=ProxyNodeOut)
def update_proxy(
    proxy_id: str,
    body: ProxyNodeUpdate,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> ProxyNodeOut:
    node = session.get(ProxyNode, proxy_id)
    if node is None:
        raise HTTPException(status_code=404, detail="未找到代理节点")
    if node.is_builtin and body.enabled is False:
        raise HTTPException(status_code=400, detail="内置 DIRECT 直连节点不可禁用")
    with immediate_transaction(session):
        if body.name is not None and not node.is_builtin:
            node.name = body.name.strip()
        if body.protocol is not None and not node.is_builtin:
            node.protocol = body.protocol
        if body.host is not None and not node.is_builtin:
            node.host = body.host.strip()
        if body.port is not None and not node.is_builtin:
            node.port = body.port
        if body.username is not None and not node.is_builtin:
            node.username = body.username.strip() or None
        if body.password is not None and not node.is_builtin:
            node.password_encrypted = encrypt_secret(body.password, settings.resolved_secret_key()) if body.password else None
        if body.region is not None:
            node.region = body.region.strip() or None
        if body.enabled is not None:
            node.enabled = body.enabled
    return proxy_to_out(node, 0)


@router.delete("/api/settings/proxies/{proxy_id}")
def delete_proxy(
    proxy_id: str,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
) -> dict[str, bool]:
    node = session.get(ProxyNode, proxy_id)
    if node is None:
        raise HTTPException(status_code=404, detail="未找到代理节点")
    if node.is_builtin:
        raise HTTPException(status_code=400, detail="内置 DIRECT 直连节点不可删除")
    with immediate_transaction(session):
        bound = list(session.scalars(select(Trader).where(Trader.primary_proxy_id == proxy_id)).all())
        for t in bound:
            t.primary_proxy_id = "DIRECT"
            t.active_proxy_name = "DIRECT"
        session.delete(node)
    return {"ok": True}


@router.post("/api/settings/proxies/{proxy_id}/test", response_model=ProxyNodeOut)
async def test_proxy(
    proxy_id: str,
    _admin: AdminSession = Depends(require_admin),
    session: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    binance: ExchangeAdapter = Depends(get_binance),
) -> ProxyNodeOut:
    node = session.get(ProxyNode, proxy_id)
    if node is None:
        raise HTTPException(status_code=404, detail="未找到代理节点")
    url = build_proxy_url(node, settings.resolved_secret_key())
    try:
        latency = await binance.probe_latency(url)
        with immediate_transaction(session):
            record_proxy_success(session, proxy_id, latency)
    except Exception as exc:
        with immediate_transaction(session):
            record_proxy_failure(session, proxy_id, str(exc), count_toward_circuit=False)
            n = session.get(ProxyNode, proxy_id)
            if n is not None:
                n.status = "degraded"
    refreshed = session.get(ProxyNode, proxy_id)
    assert refreshed is not None
    return proxy_to_out(refreshed, 0)

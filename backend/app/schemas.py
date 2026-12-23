from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

# === Auth ===


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)


class AuthUserResponse(BaseModel):
    username: str
    expires_at: str
    session_ttl_days: int
    default_password_warning: bool = False


class LoginResponse(AuthUserResponse):
    access_token: str
    token_type: str = "bearer"


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=8, max_length=256)


# === Proxies ===


class ProxyNodeOut(BaseModel):
    id: str
    name: str
    protocol: str
    host: str | None = None
    port: int | None = None
    username: str | None = None
    has_password: bool = False
    region: str | None = None
    enabled: bool
    is_builtin: bool
    status: str
    latency_ms: int | None = None
    consecutive_failures: int
    last_error: str | None = None
    last_checked_at: str | None = None
    bound_trader_count: int = 0


class ProxyNodeCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    protocol: Literal["HTTP", "HTTPS", "SOCKS5", "SOCKS5H"]
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(ge=1, le=65535)
    username: str | None = None
    password: str | None = None
    region: str | None = None
    enabled: bool = True


class ProxyNodeUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    protocol: Literal["HTTP", "HTTPS", "SOCKS5", "SOCKS5H"] | None = None
    host: str | None = Field(default=None, min_length=1, max_length=255)
    port: int | None = Field(default=None, ge=1, le=65535)
    username: str | None = None
    password: str | None = None
    region: str | None = None
    enabled: bool | None = None


class ProxyBatchImportRequest(BaseModel):
    lines: str = Field(min_length=1)


# === Notification Targets & Subscriptions ===


class TargetOut(BaseModel):
    id: str
    channel: Literal["telegram", "webpush"]
    label: str
    destination_masked: str
    enabled: bool
    default_position: bool
    default_funds: bool
    default_risk: bool
    has_custom_token: bool = False
    user_agent: str | None = None
    last_sent_at: str | None = None
    last_error: str | None = None
    created_at: str


class TelegramTargetCreate(BaseModel):
    label: str = Field(default="Telegram 私聊", min_length=1, max_length=128)
    chat_id: str = Field(min_length=1, max_length=128)
    bot_token: str | None = None
    default_position: bool = True
    default_funds: bool = True
    default_risk: bool = True


class WebPushTargetCreate(BaseModel):
    label: str = Field(default="我的 PWA 设备", min_length=1, max_length=128)
    endpoint: str = Field(min_length=10, max_length=1024)
    p256dh: str = Field(min_length=10, max_length=512)
    auth: str = Field(min_length=10, max_length=512)
    # Per user requirement: PWA defaults to pushing position, funds, AND risk!
    default_position: bool = True
    default_funds: bool = True
    default_risk: bool = True


class TargetUpdate(BaseModel):
    label: str | None = Field(default=None, min_length=1, max_length=128)
    enabled: bool | None = None
    default_position: bool | None = None
    default_funds: bool | None = None
    default_risk: bool | None = None
    bot_token: str | None = None


class MatrixCellOut(BaseModel):
    topic: Literal["position", "funds", "risk"]
    state: Literal["inherit", "on", "off"]
    effective: bool
    source: Literal["global", "override"]


class TargetMatrixRowOut(BaseModel):
    target_id: str
    channel: str
    label: str
    enabled: bool
    cells: list[MatrixCellOut]


class SubscriptionOverrideUpdate(BaseModel):
    target_id: str
    topic: Literal["position", "funds", "risk"]
    state: Literal["inherit", "on", "off"]


# === Risk Rules & Quiet Hours ===


class RiskRuleOut(BaseModel):
    id: str
    trader_id: str | None = None
    metric: str
    name: str
    description: str
    unit: str
    comparator: str
    trigger_value: str
    recover_value: str
    enabled: bool
    version: int
    updated_at: str


class RiskRuleUpdate(BaseModel):
    trigger_value: str | None = None
    recover_value: str | None = None
    enabled: bool | None = None


class RiskHistoryOut(BaseModel):
    id: str
    trader_id: str
    rule_id: str
    rule_name: str
    metric: str
    scope_key: str
    transition: str
    observed_value: str
    threshold_value: str
    unit: str
    rule_version: int
    feed_event_id: str | None = None
    occurred_at: str


class QuietHoursOut(BaseModel):
    global_mute: bool = False
    dnd_enabled: bool = False
    dnd_start_hhmm: str = "23:00"
    dnd_end_hhmm: str = "08:00"
    allow_risk_breakthrough: bool = True


class QuietHoursUpdate(BaseModel):
    global_mute: bool | None = None
    dnd_enabled: bool | None = None
    dnd_start_hhmm: str | None = None
    dnd_end_hhmm: str | None = None
    allow_risk_breakthrough: bool | None = None


# === Traders & Positions ===


class LifecycleOut(BaseModel):
    status: Literal["OPEN", "CLOSED", "CONFIRMED", "DISCREPANCY"]
    round_start: str | None
    first_qty: str | None
    first_price: str | None
    first_notional: str | None
    extreme_source: str | None
    max_open_interest: str
    peak_notional: str
    add_count: int
    reduce_count: int
    adverse_count: int
    last_trade: str | None
    fill_pnl: str | None
    report_pnl: str | None
    difference: str | None
    lifetime_pnl: str | None
    max_underwater_ms: int
    max_leverage: str | None
    closest_pct: str | None
    closest_at: str | None
    giveback: str | None
    rebound: str | None


class ActivePositionOut(LifecycleOut):
    symbol: str
    position_side: str
    lifecycle_id: str
    quantity: str
    entry_price: str
    mark_price: str
    leverage: str
    isolated: bool
    unrealized_pnl: str
    unrealized_pnl_pct: str
    notional_value: str
    entry_notional: str | None
    entry_notional_pct: str | None
    account_pnl_pct: str | None
    liquidation_price: str | None
    liquidation_price_low: str | None = None
    liquidation_price_high: str | None = None
    liquidation_distance_pct: str | None
    liquidation_reason: str | None
    is_estimated: bool
    behavior_tags: list[str]
    opened_at: str
    updated_at: str
    mfe_pct: str
    mfe_pnl: str
    mfe_at: str
    mae_pct: str
    mae_pnl: str
    mae_at: str


class ClosedPositionOut(LifecycleOut):
    lifecycle_id: str
    symbol: str
    position_side: str
    leverage: str
    isolated: bool
    avg_cost: str
    avg_close_price: str
    closed_volume: str
    realized_pnl: str
    roi_pct: str
    opened_at: str
    closed_at: str
    mfe_pct: str | None = None
    mfe_pnl: str | None = None
    mae_pct: str | None = None
    mae_pnl: str | None = None
    mfe_capture_ratio: str | None = None
    source: str = "binance"
    behavior_tags: list[str]


class OrderRecordOut(BaseModel):
    matched: bool
    id: str
    source_id: str
    symbol: str
    base_asset: str | None = None
    quote_asset: str | None = None
    side: str  # BUY, SELL
    position_side: str
    order_type: str
    executed_qty: str
    avg_price: str
    quote_value: str
    realized_pnl: str
    order_time: str
    order_update_time: str


class OrdersPageOut(BaseModel):
    items: list[OrderRecordOut]
    total: int
    page: int
    page_size: int
    symbols: list[str] = Field(default_factory=list)


class TransferOut(BaseModel):
    id: str
    source_id: str
    occurred_at: str
    direction: str
    trans_type: str
    coin: str
    amount: str
    from_account: str | None = None
    to_account: str | None = None
    principal_before: str | None = None
    principal_ratio_pct: str | None = None
    floating_pnl_at_time: str | None = None
    in_position_flag: bool
    context_tags: list[str]
    rule_version: int | None = None
    feed_event_id: str | None = None


class TransfersPageOut(BaseModel):
    items: list[TransferOut]
    total: int
    page: int
    page_size: int


class PortfolioOut(BaseModel):
    estimated_balance: str
    wallet_balance: str
    wallet_lower: str | None = None
    wallet_upper: str | None = None
    equity_status: Literal["verified", "provisional", "suspect", "unavailable"] = "provisional"
    equity_suspect: bool = False
    equity_discrepancy: str | None = None
    equity_checked_at: str | None = None
    margin_balance_changed_at: str | None = None
    round_initial: str | None
    round_deposits: str
    round_withdrawals: str
    round_principal: str | None
    principal_estimated: bool
    round_realized_pnl: str | None
    round_pnl: str | None
    round_pnl_pct: str | None
    floating_pnl: str
    floating_pnl_pct: str | None
    total_notional: str
    net_exposure: str
    one_pct_down_pnl: str
    deposit_count: int
    deposit_multiple: str | None
    net_transfer: str
    nominal_leverage: str | None


class PortfolioRiskOut(BaseModel):
    margin_ratio_pct: str | None
    liquidation_buffer: str | None
    liquidation_down_pct: str | None
    liquidation_down_pct_low: str | None = None
    liquidation_down_pct_high: str | None = None
    liquidation_up_pct: str | None
    liquidation_up_pct_low: str | None = None
    liquidation_up_pct_high: str | None = None
    portfolio_liquidation_reason: str | None


class TraderSummaryOut(PortfolioOut):
    id: str
    exchange: str
    portfolio_id: str
    nickname: str
    avatar_url: str | None = None
    portfolio_type: str
    position_show: bool
    sign_tradfi: bool
    close_lead_count: int
    profit_sharing_rate: str
    start_time: str | None = None
    margin_balance: str
    copy_aum: str
    copier_pnl: str
    current_copy_count: int
    max_copy_count: int
    total_copy_count: int
    pnl_30d: str
    active_position_count: int
    in_position_deposit_ratio_pct: str
    sync_status: str
    paused: bool
    muted: bool
    priority: str
    poll_interval_seconds: int
    transfer_interval_seconds: int = 30
    history_interval_seconds: int = 60
    equity_interval_seconds: int = 300
    primary_proxy_id: str
    fallback_proxy_ids: list[str]
    active_proxy_name: str
    active_proxy_latency_ms: int | None = None
    initial_sync_done: bool
    backfill_progress: str | None = None
    last_trusted_at: str | None = None
    last_event_at: str | None = None
    last_error: str | None = None
    recent_event_title: str | None = None
    recent_event_topics: list[str] = Field(default_factory=list)
    recent_event_at: str | None = None
    has_active_risk: bool = False
    created_at: str


class TraderDetailOut(TraderSummaryOut, PortfolioRiskOut):
    description: str | None = None
    positions: list[ActivePositionOut]
    sampling_note: str = "最大浮盈 / 浮亏（MFE / MAE）已结合币安 K 线高低点回补，并在持仓期间按 1s 标记价持续刷新极值。"


class FollowTraderRequest(BaseModel):
    portfolio_id: str = Field(min_length=1, max_length=256)
    priority: Literal["S", "A"] = "A"
    poll_interval_seconds: int = Field(default=15, ge=5, le=300)
    transfer_interval_seconds: int = Field(default=30, ge=10, le=300)
    history_interval_seconds: int = Field(default=60, ge=30, le=600)
    equity_interval_seconds: int = Field(default=300, ge=60, le=3600)
    primary_proxy_id: str = "DIRECT"
    fallback_proxy_ids: list[str] = Field(default_factory=list)


class TraderConfigUpdate(BaseModel):
    priority: Literal["S", "A"] | None = None
    poll_interval_seconds: int | None = Field(default=None, ge=5, le=300)
    transfer_interval_seconds: int | None = Field(default=None, ge=10, le=300)
    history_interval_seconds: int | None = Field(default=None, ge=30, le=600)
    equity_interval_seconds: int | None = Field(default=None, ge=60, le=3600)
    primary_proxy_id: str | None = None
    fallback_proxy_ids: list[str] | None = None
    paused: bool | None = None
    muted: bool | None = None


class EquityCashflowPointOut(BaseModel):
    date_utc: str
    cumulative_pnl: str
    daily_pnl_change: str = "0"
    eod_real_balance: str
    daily_deposit: str
    daily_withdrawal: str
    drawdown_from_peak_pct: str
    annotation: str | None = None


class DrawdownZoneOut(BaseModel):
    start_date: str
    end_date: str
    trough_date: str | None = None
    recovered_date: str | None = None
    max_drawdown_pct: str
    label: str


class EquityCashflowOut(BaseModel):
    trader_id: str
    range: str
    timezone: str = "UTC+8"
    points: list[EquityCashflowPointOut]
    drawdown_zones: list[DrawdownZoneOut]
    summary_note: str


class AnalyticsOut(BaseModel):
    trader_id: str
    range: str
    kpis: dict[str, Any]
    locked_denominator: dict[str, str | None]
    cashflow_stats: dict[str, Any]
    symbol_pnl: list[dict[str, Any]]
    copyist_cohorts: dict[str, Any]
    mfe_mae: dict[str, Any]
    entry_hours: dict[str, Any]


# === Discover ===


class DiscoverCandidateOut(BaseModel):
    portfolio_id: str
    nickname: str
    avatar_url: str | None = None
    portfolio_type: str
    sign_tradfi: bool = False
    api_key_tag: bool = False
    roi: str
    pnl: str
    mdd: str
    win_rate: str
    copy_aum: str
    copier_pnl: str
    margin_balance: str | None = None
    current_copy_count: int
    max_copy_count: int
    start_time: str | None = None
    chart_items: list[dict[str, Any]] = Field(default_factory=list)
    already_followed: bool = False


class DiscoverSearchOut(BaseModel):
    items: list[DiscoverCandidateOut]
    total: int
    page: int
    page_size: int
    mode: str  # list, direct


class DiscoverPreviewOut(BaseModel):
    candidate: DiscoverCandidateOut
    position_show: bool
    close_lead_count: int
    profit_sharing_rate: str
    description: str | None = None
    aum_multiplier: str | None = None
    in_position_deposit_ratio_pct: str
    total_deposit: str
    total_withdrawal: str
    averaging_rounds: int
    recent_transfers: list[dict[str, Any]]
    sample_positions: list[dict[str, Any]]


# === Feed & Deliveries ===


class DeliveryReceiptOut(BaseModel):
    id: str
    event_id: str
    target_id: str
    channel: str
    target_label: str
    status: str
    attempts: int
    max_attempts: int
    receipt: str | None = None
    last_error: str | None = None
    next_attempt_at: str | None = None
    sent_at: str | None = None
    created_at: str


class FeedEventOut(BaseModel):
    seq: int
    id: str
    trader_id: str
    trader_name: str
    primary_topic: str
    matched_topics: list[str]
    action: str
    symbol: str | None = None
    position_side: str | None = None
    title: str
    summary: str
    merge_count: int
    merge_window_seconds: int | None = None
    has_risk: bool
    risk_reason: str | None = None
    rule_version: int | None = None
    payload: dict[str, Any]
    evidence: dict[str, Any]
    occurred_at: str
    created_at: str
    deliveries: list[DeliveryReceiptOut] = Field(default_factory=list)


class FeedPageOut(BaseModel):
    items: list[FeedEventOut]
    total: int
    page: int
    page_size: int


class EventLandingOut(BaseModel):
    event: FeedEventOut
    trader: TraderSummaryOut | None = None
    current_positions: list[ActivePositionOut] = Field(default_factory=list)
    cashflow_profile: dict[str, Any] = Field(default_factory=dict)


# === Health ===


class HealthOut(BaseModel):
    status: str
    db_ok: bool
    worker_status: str
    worker_last_seen: str | None = None
    ws_connected: bool
    watched_traders: int
    healthy_traders: int
    stale_traders: int
    paused_traders: int
    proxies_online: int
    proxies_total: int
    outbox_pending: int
    outbox_failed: int
    oldest_pending_age_seconds: int | None = None
    recent_failures: list[DeliveryReceiptOut]
    telegram_env_configured: bool
    vapid_configured: bool

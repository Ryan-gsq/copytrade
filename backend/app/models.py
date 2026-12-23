from __future__ import annotations

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .storage.base import Base


class AdminSession(Base):
    __tablename__ = "admin_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(128), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    last_seen_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    revoked_at_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)


class AppSecret(Base):
    __tablename__ = "app_secrets"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    encrypted_value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)


class AppSetting(Base):
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value_json: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)


class ProxyNode(Base):
    __tablename__ = "proxy_nodes"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    protocol: Mapped[str] = mapped_column(String(16), nullable=False)  # DIRECT, HTTP, HTTPS, SOCKS5, SOCKS5H
    host: Mapped[str | None] = mapped_column(String(255), nullable=True)
    port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    password_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    region: Mapped[str | None] = mapped_column(String(64), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_builtin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="online")  # online, degraded, circuit_open
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    circuit_open_until_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    last_checked_at_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)


class Trader(Base):
    __tablename__ = "traders"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # e.g. binance:5335182010065727745
    exchange: Mapped[str] = mapped_column(String(32), nullable=False, default="binance")
    portfolio_id: Mapped[str] = mapped_column(String(64), nullable=False)
    nickname: Mapped[str] = mapped_column(String(255), nullable=False)
    avatar_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    portfolio_type: Mapped[str] = mapped_column(String(32), nullable=False, default="PUBLIC")
    position_show: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    start_time_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    close_lead_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    profit_sharing_rate: Mapped[str] = mapped_column(String(32), nullable=False, default="0")
    sign_tradfi: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Latest cached metrics (Decimal strings)
    margin_balance: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    estimated_balance: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    wallet_anchor: Mapped[str | None] = mapped_column(String(48))
    wallet_anchor_at_ms: Mapped[int | None] = mapped_column(Integer)
    wallet_lower: Mapped[str | None] = mapped_column(String(48))
    wallet_upper: Mapped[str | None] = mapped_column(String(48))
    wallet_balance: Mapped[str | None] = mapped_column(String(48))
    margin_balance_changed_at_ms: Mapped[int | None] = mapped_column(Integer)
    equity_discrepancy: Mapped[str | None] = mapped_column(String(48))
    equity_suspect: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    current_round: Mapped[TradingRound | None] = relationship(
        primaryjoin="and_(Trader.id == TradingRound.trader_id, TradingRound.closed_at_ms == 0)",
        lazy="joined", viewonly=True,
    )
    copy_aum: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    copier_pnl: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    current_copy_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_copy_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_copy_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pnl_30d: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    performance_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Monitoring state
    sync_status: Mapped[str] = mapped_column(String(24), nullable=False, default="syncing")  # syncing, healthy, stale, paused
    paused: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    muted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    priority: Mapped[str] = mapped_column(String(8), nullable=False, default="A")  # S, A
    poll_interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=15)
    transfer_interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=30, server_default="30")
    history_interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=60, server_default="60")
    equity_interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=300, server_default="300")
    primary_proxy_id: Mapped[str] = mapped_column(String(64), ForeignKey("proxy_nodes.id"), nullable=False, default="DIRECT")
    fallback_proxy_ids_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    active_proxy_name: Mapped[str] = mapped_column(String(128), nullable=False, default="DIRECT")
    active_proxy_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    sync_started_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    initial_sync_done: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    backfill_progress: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_trusted_at_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    last_event_at_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_position_poll_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_order_poll_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_transfer_poll_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_detail_poll_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_copier_poll_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    force_refresh_requested_at_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    copier_observation_start_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    config_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (UniqueConstraint("exchange", "portfolio_id", name="uq_trader_exchange_portfolio"),)


class MaintenanceSchedule(Base):
    __tablename__ = "maintenance_schedules"

    symbol: Mapped[str] = mapped_column(String(64), primary_key=True)
    tiers_json: Mapped[str] = mapped_column(Text, nullable=False)
    fetched_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)


class TradingRound(Base):
    __tablename__ = "rounds"
    trader_id: Mapped[str] = mapped_column(ForeignKey("traders.id", ondelete="CASCADE"), primary_key=True)
    started_at_ms: Mapped[int] = mapped_column(Integer, primary_key=True)
    closed_at_ms: Mapped[int] = mapped_column(Integer, default=0)
    opening_balance: Mapped[str | None] = mapped_column(String(48))
    estimated_at_ms: Mapped[int | None] = mapped_column(Integer)
    closing_equity: Mapped[str | None] = mapped_column(String(48))
    __table_args__ = (
        Index("uq_round_open", "trader_id", unique=True, sqlite_where=text("closed_at_ms = 0")),
    )


class PositionReport(Base):
    __tablename__ = "position_reports"
    trader_id: Mapped[str] = mapped_column(ForeignKey("traders.id", ondelete="CASCADE"), primary_key=True)
    source_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    observed_at_ms: Mapped[int] = mapped_column(Integer)
    payload_json: Mapped[str] = mapped_column(Text)


class WalletSettlement(Base):
    __tablename__ = "wallet_settlements"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trader_id: Mapped[str] = mapped_column(String(64), ForeignKey("traders.id", ondelete="CASCADE"), nullable=False)
    lifecycle_id: Mapped[str] = mapped_column(String(128), nullable=False)
    report_id: Mapped[str] = mapped_column(String(128), nullable=False)
    observed_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    effective_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    closed_volume: Mapped[str] = mapped_column(String(48), nullable=False)
    gross_pnl: Mapped[str] = mapped_column(String(48), nullable=False)
    net_pnl: Mapped[str] = mapped_column(String(48), nullable=False)
    revision_key: Mapped[str] = mapped_column(String(64), nullable=False)

    __table_args__ = (
        UniqueConstraint("trader_id", "lifecycle_id", "revision_key", name="uq_wallet_settlement_rev"),
        Index("ix_wallet_settlement_life", "trader_id", "lifecycle_id", "effective_at_ms", "id"),
    )


class Position(Base):
    __tablename__ = "positions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trader_id: Mapped[str] = mapped_column(String(64), ForeignKey("traders.id", ondelete="CASCADE"), nullable=False)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    position_side: Mapped[str] = mapped_column(String(16), nullable=False)  # LONG, SHORT
    lifecycle_id: Mapped[str] = mapped_column(String(128), nullable=False)
    quantity: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    entry_price: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    mark_price: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    leverage: Mapped[str] = mapped_column(String(16), nullable=False, default="1")
    isolated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    unrealized_pnl: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    unrealized_pnl_pct: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    notional_value: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    is_estimated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    behavior_tags_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    opened_at_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    closed_at_ms: Mapped[int] = mapped_column(Integer, default=0)
    round_start_ms: Mapped[int | None] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(32), default="snapshot")
    report_id: Mapped[str | None] = mapped_column(String(128))
    mfe_pct: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    mfe_pnl: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    mfe_at_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mae_pct: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    mae_pnl: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    mae_at_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    avg_close_price: Mapped[str] = mapped_column(String(48), default="0")
    max_open_interest: Mapped[str] = mapped_column(String(48), default="0")
    closed_volume: Mapped[str] = mapped_column(String(48), default="0")
    realized_pnl: Mapped[str] = mapped_column(String(48), default="0")
    roi_pct: Mapped[str] = mapped_column(String(48), default="0")
    mfe_capture_ratio: Mapped[str | None] = mapped_column(String(48))
    fill_pnl: Mapped[str | None] = mapped_column(String(48))
    first_qty: Mapped[str | None] = mapped_column(String(48))
    first_price: Mapped[str | None] = mapped_column(String(48))
    peak_notional: Mapped[str] = mapped_column(String(48), default="0")
    add_count: Mapped[int] = mapped_column(Integer, default=0)
    reduce_count: Mapped[int] = mapped_column(Integer, default=0)
    adverse_count: Mapped[int] = mapped_column(Integer, default=0)
    last_trade_ms: Mapped[int | None] = mapped_column(Integer)
    underwater_since_ms: Mapped[int | None] = mapped_column(Integer)
    profitable_since_ms: Mapped[int | None] = mapped_column(Integer)
    max_underwater_ms: Mapped[int] = mapped_column(Integer, default=0)
    max_leverage: Mapped[str | None] = mapped_column(String(48))
    closest_pct: Mapped[str | None] = mapped_column(String(48))
    closest_at_ms: Mapped[int | None] = mapped_column(Integer)

    __table_args__ = (
        UniqueConstraint("trader_id", "lifecycle_id"),
        UniqueConstraint("trader_id", "report_id"),
        Index("uq_open_position", "trader_id", "symbol", "position_side", unique=True,
              sqlite_where=text("closed_at_ms = 0")),
        Index("ix_positions_closed", "trader_id", "closed_at_ms"),
    )


class Operation(Base):
    __tablename__ = "operations"
    trader_id: Mapped[str] = mapped_column(ForeignKey("traders.id", ondelete="CASCADE"), primary_key=True)
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    lifecycle_id: Mapped[str] = mapped_column(String(128))
    round_start_ms: Mapped[int | None] = mapped_column(Integer)
    symbol: Mapped[str] = mapped_column(String(64))
    position_side: Mapped[str] = mapped_column(String(8))
    side: Mapped[str] = mapped_column(String(4))
    action: Mapped[str] = mapped_column(String(12))
    started_at_ms: Mapped[int] = mapped_column(Integer)
    ended_at_ms: Mapped[int] = mapped_column(Integer)
    qty_before: Mapped[str] = mapped_column(String(48))
    qty_after: Mapped[str] = mapped_column(String(48))
    entry_before: Mapped[str | None] = mapped_column(String(48))
    entry_after: Mapped[str | None] = mapped_column(String(48))
    avg_price: Mapped[str] = mapped_column(String(48))
    quote_value: Mapped[str] = mapped_column(String(48))
    realized_pnl: Mapped[str | None] = mapped_column(String(48))
    parts_json: Mapped[str] = mapped_column(Text)
    event_id: Mapped[str | None] = mapped_column(String(128))
    __table_args__ = (
        CheckConstraint("action IN ('OPEN','ADD','REDUCE','CLOSE')"),
        Index("ix_operation_time", "trader_id", "ended_at_ms"),
        Index("ix_operation_position", "trader_id", "lifecycle_id", "started_at_ms"),
    )


class AccountSnapshot(Base):
    __tablename__ = "account_snapshots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trader_id: Mapped[str] = mapped_column(ForeignKey("traders.id", ondelete="CASCADE"))
    round_start_ms: Mapped[int | None] = mapped_column(Integer)
    as_of_ms: Mapped[int] = mapped_column(Integer)
    collected_at_ms: Mapped[int] = mapped_column(Integer)
    balance_at_ms: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(32))
    reference: Mapped[str] = mapped_column(String(160))
    estimated: Mapped[bool] = mapped_column(Boolean)
    data_json: Mapped[str] = mapped_column(Text)
    __table_args__ = (
        UniqueConstraint("trader_id", "reason", "reference"),
        Index("ix_snapshot_time", "trader_id", "as_of_ms"),
        Index("ix_snapshot_round_time", "trader_id", "round_start_ms", "as_of_ms"),
    )


class OrderRecord(Base):
    __tablename__ = "order_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trader_id: Mapped[str] = mapped_column(String(64), ForeignKey("traders.id", ondelete="CASCADE"), nullable=False)
    source_id: Mapped[str] = mapped_column(String(64), nullable=False)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    base_asset: Mapped[str | None] = mapped_column(String(32), nullable=True)
    quote_asset: Mapped[str | None] = mapped_column(String(32), nullable=True)
    side: Mapped[str] = mapped_column(String(16), nullable=False)  # BUY, SELL
    position_side: Mapped[str] = mapped_column(String(16), nullable=False, default="BOTH")
    order_type: Mapped[str] = mapped_column(String(24), nullable=False, default="LIMIT")
    executed_qty: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    avg_price: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    quote_value: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    realized_pnl: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    order_time_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    order_update_time_ms: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        UniqueConstraint("trader_id", "source_id", name="uq_order_trader_source"),
        Index("ix_order_trader_time", "trader_id", "order_update_time_ms"),
    )


class TransferRecord(Base):
    __tablename__ = "transfer_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trader_id: Mapped[str] = mapped_column(String(64), ForeignKey("traders.id", ondelete="CASCADE"), nullable=False)
    source_id: Mapped[str] = mapped_column(String(255), nullable=False)
    occurred_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    direction: Mapped[str] = mapped_column(String(16), nullable=False)  # DEPOSIT, WITHDRAW
    trans_type: Mapped[str] = mapped_column(String(32), nullable=False)  # LEAD_INVEST, LEAD_DEPOSIT, LEAD_WITHDRAW
    coin: Mapped[str] = mapped_column(String(32), nullable=False, default="USDT")
    amount: Mapped[str] = mapped_column(String(48), nullable=False)
    from_account: Mapped[str | None] = mapped_column(String(128), nullable=True)
    to_account: Mapped[str | None] = mapped_column(String(128), nullable=True)
    principal_before: Mapped[str | None] = mapped_column(String(48), nullable=True)
    floating_pnl_at_time: Mapped[str | None] = mapped_column(String(48), nullable=True)
    in_position_flag: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    context_tags_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    rule_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    feed_event_id: Mapped[str | None] = mapped_column(String(128), nullable=True)

    __table_args__ = (
        UniqueConstraint("trader_id", "source_id", name="uq_transfer_source"),
        Index("ix_transfer_trader_time", "trader_id", "occurred_at_ms"),
    )


class DailyEquityCashflow(Base):
    __tablename__ = "daily_equity_cashflow"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trader_id: Mapped[str] = mapped_column(String(64), ForeignKey("traders.id", ondelete="CASCADE"), nullable=False)
    date_utc: Mapped[str] = mapped_column(String(10), nullable=False)  # YYYY-MM-DD
    cumulative_pnl: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    eod_real_balance: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    daily_deposit: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    daily_withdrawal: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    drawdown_from_peak_pct: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    annotation: Mapped[str | None] = mapped_column(String(255), nullable=True)

    __table_args__ = (
        UniqueConstraint("trader_id", "date_utc", name="uq_daily_eq_trader_date"),
        Index("ix_daily_eq_trader", "trader_id", "date_utc"),
    )


class CopyistLifecycle(Base):
    __tablename__ = "copyist_lifecycle"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trader_id: Mapped[str] = mapped_column(String(64), ForeignKey("traders.id", ondelete="CASCADE"), nullable=False)
    copy_portfolio_id: Mapped[str] = mapped_column(String(64), nullable=False)
    nickname: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")  # active, exited
    entry_time_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    first_seen_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    last_seen_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    exited_at_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    margin_balance: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    total_pnl: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    total_roi_pct: Mapped[str] = mapped_column(String(48), nullable=False, default="0")

    __table_args__ = (UniqueConstraint("trader_id", "copy_portfolio_id", name="uq_copier_life"),)


class RiskRule(Base):
    __tablename__ = "risk_rules"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    trader_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("traders.id", ondelete="CASCADE"), nullable=True)  # NULL = global
    metric: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    unit: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    comparator: Mapped[str] = mapped_column(String(8), nullable=False, default="gte")  # gte, lte
    trigger_value: Mapped[str] = mapped_column(String(48), nullable=False)
    recover_value: Mapped[str] = mapped_column(String(48), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (UniqueConstraint("trader_id", "metric", name="uq_risk_rule_scope_metric"),)


class RiskState(Base):
    __tablename__ = "risk_states"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trader_id: Mapped[str] = mapped_column(String(64), ForeignKey("traders.id", ondelete="CASCADE"), nullable=False)
    rule_id: Mapped[str] = mapped_column(String(64), nullable=False)
    scope_key: Mapped[str] = mapped_column(String(128), nullable=False, default="portfolio")
    triggered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_value: Mapped[str] = mapped_column(String(48), nullable=False, default="0")
    last_transition_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    rule_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    __table_args__ = (UniqueConstraint("trader_id", "rule_id", "scope_key", name="uq_risk_state_key"),)


class RiskHistory(Base):
    __tablename__ = "risk_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trader_id: Mapped[str] = mapped_column(String(64), ForeignKey("traders.id", ondelete="CASCADE"), nullable=False)
    rule_id: Mapped[str] = mapped_column(String(64), nullable=False)
    rule_name: Mapped[str] = mapped_column(String(128), nullable=False)
    metric: Mapped[str] = mapped_column(String(64), nullable=False)
    scope_key: Mapped[str] = mapped_column(String(128), nullable=False, default="portfolio")
    transition: Mapped[str] = mapped_column(String(16), nullable=False)  # TRIGGERED, RECOVERED
    observed_value: Mapped[str] = mapped_column(String(48), nullable=False)
    threshold_value: Mapped[str] = mapped_column(String(48), nullable=False)
    unit: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    rule_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    feed_event_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    occurred_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (Index("ix_risk_hist_trader_time", "trader_id", "occurred_at_ms"),)


class FeedEvent(Base):
    __tablename__ = "feed_events"

    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    id: Mapped[str] = mapped_column(String(128), nullable=False, unique=True, index=True)
    trader_id: Mapped[str] = mapped_column(String(64), ForeignKey("traders.id", ondelete="CASCADE"), nullable=False)
    trader_name: Mapped[str] = mapped_column(String(255), nullable=False)
    primary_topic: Mapped[str] = mapped_column(String(16), nullable=False)  # position, funds, risk
    matched_topics_json: Mapped[str] = mapped_column(Text, nullable=False)  # ["funds","risk"]
    action: Mapped[str] = mapped_column(String(32), nullable=False)  # OPEN, ADD, REDUCE, CLOSE, DEPOSIT, WITHDRAW, RISK_BREACH, RISK_RECOVERED
    symbol: Mapped[str | None] = mapped_column(String(64), nullable=True)
    position_side: Mapped[str | None] = mapped_column(String(16), nullable=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    summary: Mapped[str] = mapped_column(String(512), nullable=False)
    merge_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    merge_window_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    has_risk: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    risk_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    rule_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    evidence_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    occurred_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        Index("ix_feed_trader_time", "trader_id", "occurred_at_ms"),
        Index("ix_feed_time", "occurred_at_ms"),
    )


class NotificationTarget(Base):
    __tablename__ = "notification_targets"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    channel: Mapped[str] = mapped_column(String(24), nullable=False)  # telegram, webpush
    label: Mapped[str] = mapped_column(String(128), nullable=False)
    # telegram: chat_id; webpush: endpoint URL
    destination: Mapped[str] = mapped_column(String(1024), nullable=False)
    # encrypted JSON: telegram {"bot_token": "..."}, webpush {"p256dh": "...", "auth": "..."}
    config_encrypted: Mapped[str] = mapped_column(Text, nullable=False, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    default_position: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    default_funds: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    default_risk: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    last_sent_at_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (UniqueConstraint("channel", "destination", name="uq_target_channel_dest"),)


class SubscriptionOverride(Base):
    __tablename__ = "subscription_overrides"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trader_id: Mapped[str] = mapped_column(String(64), ForeignKey("traders.id", ondelete="CASCADE"), nullable=False)
    target_id: Mapped[str] = mapped_column(String(64), ForeignKey("notification_targets.id", ondelete="CASCADE"), nullable=False)
    topic: Mapped[str] = mapped_column(String(16), nullable=False)  # position, funds, risk
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="inherit")  # inherit, on, off
    updated_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (UniqueConstraint("trader_id", "target_id", "topic", name="uq_sub_override"),)


class OutboxTask(Base):
    __tablename__ = "outbox_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(128), ForeignKey("feed_events.id", ondelete="CASCADE"), nullable=False)
    target_id: Mapped[str] = mapped_column(String(64), ForeignKey("notification_targets.id", ondelete="CASCADE"), nullable=False)
    channel: Mapped[str] = mapped_column(String(24), nullable=False)
    target_label: Mapped[str] = mapped_column(String(128), nullable=False)
    config_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")  # pending, leased, sent, failed, cancelled
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    next_attempt_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    lease_expires_at_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    claimed_seq: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    receipt: Mapped[str | None] = mapped_column(String(512), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    sent_at_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        UniqueConstraint("event_id", "target_id", name="uq_outbox_event_target"),
        Index("ix_outbox_status_next", "status", "next_attempt_at_ms"),
    )


class WorkerHeartbeat(Base):
    __tablename__ = "worker_heartbeats"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="running")
    ws_connected: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    details_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    updated_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)


class SyncState(Base):
    __tablename__ = "sync_state"

    trader_id: Mapped[str] = mapped_column(String(64), ForeignKey("traders.id", ondelete="CASCADE"), primary_key=True)
    stream: Mapped[str] = mapped_column(String(48), primary_key=True)
    lane: Mapped[str] = mapped_column(String(24), primary_key=True)
    cursor_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    covered_from_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    covered_to_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    coverage: Mapped[str] = mapped_column(String(24), nullable=False, default="unknown")
    last_attempt_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_success_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    next_due_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    empty_streak: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    __table_args__ = (Index("ix_sync_state_due", "lane", "next_due_ms"),)


class ProjectionRun(Base):
    __tablename__ = "projection_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trader_id: Mapped[str] = mapped_column(String(64), ForeignKey("traders.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(48), nullable=False)
    algorithm_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    input_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    parameters_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="running")
    covered_from_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    covered_to_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    started_at_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    finished_at_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    result_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    quality_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (Index("ix_proj_runs_trader_name", "trader_id", "name", "id"),)


class ProjectionHead(Base):
    __tablename__ = "projection_heads"

    trader_id: Mapped[str] = mapped_column(String(64), ForeignKey("traders.id", ondelete="CASCADE"), primary_key=True)
    name: Mapped[str] = mapped_column(String(48), primary_key=True)
    input_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    dirty_from_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    active_run_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("projection_runs.id", ondelete="SET NULL"), nullable=True
    )

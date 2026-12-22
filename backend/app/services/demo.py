from __future__ import annotations

import json
import logging
import random
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import Settings
from ..db import immediate_transaction, now_ms
from ..models import (
    CopyistLifecycle,
    DailyEquityCashflow,
    FeedEvent,
    NotificationTarget,
    OutboxTask,
    Position,
    RiskHistory,
    RiskState,
    Trader,
    TransferRecord,
)
from .ledger import WINDOW_SECONDS

logger = logging.getLogger(__name__)


def seed_demo_if_empty(session: Session, settings: Settings) -> bool:
    """Populate realistic Warm Editorial forensic demo records when SEED_DEMO=true and DB is empty."""
    count = session.scalar(select(func.count(Trader.id))) or 0
    if count > 0:
        return False
    logger.info("SEED_DEMO=true and watchlist empty; seeding demonstration data")
    ts = now_ms()
    rng = random.Random(42)

    with immediate_transaction(session):
        # Demo targets: Telegram 私聊 + iPhone PWA (ALL 3 topics ON; NO Telegram 成交群!)
        session.add_all(
            [
                NotificationTarget(
                    id="tgt:tg-private",
                    channel="telegram",
                    label="Telegram 私聊",
                    destination="100000001",
                    enabled=True,
                    default_position=True,
                    default_funds=True,
                    default_risk=True,
                    last_sent_at_ms=ts - 180_000,
                    created_at_ms=ts - 86_400_000 * 10,
                ),
                NotificationTarget(
                    id="tgt:pwa-iphone",
                    channel="webpush",
                    label="iPhone PWA",
                    destination="https://web.push.apple.com/demo-device-placeholder",
                    enabled=False,  # disabled so worker doesn't hit Apple placeholder URL
                    default_position=True,
                    default_funds=True,
                    default_risk=True,
                    last_error="演示设备（请在真机 Safari 中点击「启用本机推送」）",
                    created_at_ms=ts - 86_400_000 * 8,
                ),
            ]
        )

        t1_id = "binance:demo-nomal"
        t2_id = "binance:demo-linzhou"
        t3_id = "binance:demo-chenmo"
        t4_id = "binance:demo-suhe"
        session.add_all(
            [
                Trader(
                    id=t1_id,
                    exchange="binance",
                    portfolio_id="5335182010065727745",
                    nickname="Nomal_Trader",
                    portfolio_type="SIGNAL",
                    position_show=False,
                    sign_tradfi=True,
                    close_lead_count=1,
                    profit_sharing_rate="10",
                    start_time_ms=ts - 86_400_000 * 19,
                    margin_balance="170420.50",
                    estimated_balance="694100.00",
                    copy_aum="389200.00",
                    copier_pnl="79163.27",
                    current_copy_count=300,
                    max_copy_count=1000,
                    total_copy_count=468,
                    pnl_7d="564108.70",
                    pnl_30d="1284108.70",
                    roi_30d="1393.40",
                    mdd_30d="65.55",
                    performance_json=json.dumps({
                        "7D": {"pnl": "564108.70", "roi": "57.56", "mdd": "26.2", "copierPnl": "18500"},
                        **{
                            period: {"pnl": "1284108.70", "roi": "1393.40", "mdd": "65.55", "copierPnl": "79163.27"}
                            for period in ("30D", "90D", "180D")
                        },
                    }),
                    win_rate_30d="88.80",
                    sync_status="healthy",
                    priority="S",
                    poll_interval_seconds=10,
                    primary_proxy_id="DIRECT",
                    active_proxy_name="DIRECT",
                    active_proxy_latency_ms=48,
                    sync_started_at_ms=ts - 86_400_000 * 19,
                    initial_sync_done=True,
                    last_trusted_at_ms=ts - 12_000,
                    last_event_at_ms=ts - 180_000,
                    copier_observation_start_ms=ts - 86_400_000 * 14,
                    description="演示样本 · 展示 3x 杠杆 ETF 永续（SOXL/KORU）与 BTC/ETH 同向高 Beta 风格及深度取证指标。",
                    created_at_ms=ts - 86_400_000 * 19,
                ),
                Trader(
                    id=t2_id,
                    exchange="binance",
                    portfolio_id="5341106085177484801",
                    nickname="林舟",
                    portfolio_type="PUBLIC",
                    position_show=True,
                    profit_sharing_rate="15",
                    start_time_ms=ts - 86_400_000 * 62,
                    margin_balance="12000.00",
                    estimated_balance="11280.00",
                    copy_aum="84500.00",
                    copier_pnl="18420.10",
                    current_copy_count=142,
                    max_copy_count=400,
                    total_copy_count=219,
                    pnl_7d="-1120.50",
                    pnl_30d="9420.00",
                    roi_30d="94.20",
                    mdd_30d="18.40",
                    performance_json=json.dumps({
                        "7D": {"pnl": "-1120.50", "roi": "-9.34", "mdd": "11.20", "copierPnl": "-1820.00"},
                        **{
                            period: {"pnl": "9420.00", "roi": "94.20", "mdd": "18.40", "copierPnl": "18420.10"}
                            for period in ("30D", "90D", "180D")
                        },
                    }),
                    win_rate_30d="68.50",
                    sync_status="healthy",
                    priority="S",
                    poll_interval_seconds=15,
                    primary_proxy_id="DIRECT",
                    active_proxy_name="DIRECT",
                    active_proxy_latency_ms=52,
                    sync_started_at_ms=ts - 86_400_000 * 30,
                    initial_sync_done=True,
                    last_trusted_at_ms=ts - 9_000,
                    last_event_at_ms=ts - 420_000,
                    copier_observation_start_ms=ts - 86_400_000 * 21,
                    description="演示样本 · 双向持仓、浮亏大额转入单行去重与 5 分钟窗口合并展示。",
                    created_at_ms=ts - 86_400_000 * 30,
                ),
                Trader(
                    id=t3_id,
                    exchange="binance",
                    portfolio_id="5341106085177484802",
                    nickname="陈默",
                    portfolio_type="PUBLIC",
                    position_show=True,
                    profit_sharing_rate="10",
                    start_time_ms=ts - 86_400_000 * 95,
                    margin_balance="48200.00",
                    estimated_balance="49150.00",
                    copy_aum="215000.00",
                    copier_pnl="42100.00",
                    current_copy_count=280,
                    max_copy_count=500,
                    total_copy_count=390,
                    pnl_7d="3210.00",
                    pnl_30d="14890.00",
                    roi_30d="38.60",
                    mdd_30d="9.20",
                    performance_json=json.dumps({
                        "7D": {"pnl": "3210.00", "roi": "7.10", "mdd": "3.40", "copierPnl": "6200.00"},
                        **{
                            period: {"pnl": "14890.00", "roi": "38.60", "mdd": "9.20", "copierPnl": "42100.00"}
                            for period in ("30D", "90D", "180D")
                        },
                    }),
                    win_rate_30d="62.40",
                    sync_status="stale",
                    priority="A",
                    poll_interval_seconds=30,
                    primary_proxy_id="DIRECT",
                    active_proxy_name="DIRECT",
                    active_proxy_latency_ms=310,
                    sync_started_at_ms=ts - 86_400_000 * 25,
                    initial_sync_done=True,
                    last_trusted_at_ms=ts - 720_000,
                    last_error="币安限频 code=90801003（保留上次可信状态）",
                    last_event_at_ms=ts - 3_600_000,
                    created_at_ms=ts - 86_400_000 * 25,
                ),
                Trader(
                    id=t4_id,
                    exchange="binance",
                    portfolio_id="5341106085177484803",
                    nickname="苏禾",
                    portfolio_type="PUBLIC",
                    position_show=True,
                    profit_sharing_rate="10",
                    margin_balance="25000.00",
                    estimated_balance="25000.00",
                    copy_aum="52000.00",
                    copier_pnl="6420.00",
                    current_copy_count=64,
                    max_copy_count=200,
                    total_copy_count=88,
                    pnl_7d="480.00",
                    pnl_30d="4120.00",
                    roi_30d="19.80",
                    mdd_30d="6.10",
                    performance_json=json.dumps({
                        "7D": {"pnl": "480.00", "roi": "1.96", "mdd": "1.80", "copierPnl": "920.00"},
                        **{
                            period: {"pnl": "4120.00", "roi": "19.80", "mdd": "6.10", "copierPnl": "6420.00"}
                            for period in ("30D", "90D", "180D")
                        },
                    }),
                    win_rate_30d="71.00",
                    sync_status="paused",
                    paused=True,
                    priority="A",
                    poll_interval_seconds=30,
                    primary_proxy_id="DIRECT",
                    active_proxy_name="DIRECT",
                    sync_started_at_ms=ts - 86_400_000 * 15,
                    initial_sync_done=True,
                    last_trusted_at_ms=ts - 14_400_000,
                    created_at_ms=ts - 86_400_000 * 15,
                ),
            ]
        )

        # Active positions (bidirectional BTCUSDT on 林舟, estimated on Nomal_Trader)
        session.flush()
        session.add_all(
            [
                Position(
                    trader_id=t1_id,
                    symbol="SOXLUSDT",
                    position_side="LONG",
                    lifecycle_id="demo-lc-soxl-1",
                    quantity="20000",
                    entry_price="42.43",
                    mark_price="41.18",
                    leverage="15",
                    isolated=False,
                    unrealized_pnl="-25000",
                    unrealized_pnl_pct="-44.2",
                    notional_value="823600",
                    is_estimated=True,
                    behavior_tags_json=json.dumps(["逆势摊平", "估算仓位"], ensure_ascii=False),
                    opened_at_ms=ts - 3600_000 * 28,
                    updated_at_ms=ts - 12_000,
                    mfe_pct="18.6",
                    mfe_pnl="10520",
                    mfe_at_ms=ts - 3600_000 * 19,
                    mae_pct="-51.4",
                    mae_pnl="-29080",
                    mae_at_ms=ts - 3600_000 * 4,
                ),
                Position(
                    trader_id=t1_id,
                    symbol="BTCUSDT",
                    position_side="LONG",
                    lifecycle_id="demo-lc-btc-1",
                    quantity="12",
                    entry_price="89809.90",
                    mark_price="90420.00",
                    leverage="20",
                    isolated=False,
                    unrealized_pnl="7321.20",
                    unrealized_pnl_pct="13.6",
                    notional_value="1085040",
                    is_estimated=True,
                    behavior_tags_json=json.dumps(["顺势加仓", "估算仓位"], ensure_ascii=False),
                    opened_at_ms=ts - 3600_000 * 14,
                    updated_at_ms=ts - 12_000,
                    mfe_pct="22.1",
                    mfe_pnl="11910",
                    mfe_at_ms=ts - 3600_000 * 6,
                    mae_pct="-8.4",
                    mae_pnl="-4520",
                    mae_at_ms=ts - 3600_000 * 11,
                ),
                Position(
                    trader_id=t2_id,
                    symbol="BTCUSDT",
                    position_side="LONG",
                    lifecycle_id="demo-lz-btc-l",
                    quantity="0.45",
                    entry_price="91420.00",
                    mark_price="90420.00",
                    leverage="5",
                    isolated=False,
                    unrealized_pnl="-450.00",
                    unrealized_pnl_pct="-5.47",
                    notional_value="40689.00",
                    is_estimated=False,
                    behavior_tags_json=json.dumps(["逆势摊平"], ensure_ascii=False),
                    opened_at_ms=ts - 3600_000 * 14 - 22 * 60_000,
                    updated_at_ms=ts - 9_000,
                    mfe_pct="6.8",
                    mfe_pnl="560.00",
                    mfe_at_ms=ts - 3600_000 * 10,
                    mae_pct="-9.2",
                    mae_pnl="-756.00",
                    mae_at_ms=ts - 3600_000 * 2,
                ),
                Position(
                    trader_id=t2_id,
                    symbol="BTCUSDT",
                    position_side="SHORT",
                    lifecycle_id="demo-lz-btc-s",
                    quantity="0.18",
                    entry_price="90980.00",
                    mark_price="90420.00",
                    leverage="5",
                    isolated=False,
                    unrealized_pnl="100.80",
                    unrealized_pnl_pct="3.08",
                    notional_value="16275.60",
                    is_estimated=False,
                    behavior_tags_json=json.dumps(["顺势加仓"], ensure_ascii=False),
                    opened_at_ms=ts - 3600_000 * 5,
                    updated_at_ms=ts - 9_000,
                    mfe_pct="4.2",
                    mfe_pnl="137.50",
                    mfe_at_ms=ts - 3600_000 * 1,
                    mae_pct="-1.9",
                    mae_pnl="-62.20",
                    mae_at_ms=ts - 3600_000 * 4,
                ),
                Position(
                    trader_id=t2_id,
                    symbol="ETHUSDT",
                    position_side="LONG",
                    lifecycle_id="demo-lz-eth-l",
                    quantity="4.5",
                    entry_price="3420.00",
                    mark_price="3337.60",
                    leverage="5",
                    isolated=True,
                    unrealized_pnl="-370.80",
                    unrealized_pnl_pct="-12.05",
                    notional_value="15019.20",
                    is_estimated=False,
                    behavior_tags_json=json.dumps(["顺势加仓"], ensure_ascii=False),
                    opened_at_ms=ts - 3600_000 * 21,
                    updated_at_ms=ts - 9_000,
                    mfe_pct="3.1",
                    mfe_pnl="95.40",
                    mfe_at_ms=ts - 3600_000 * 18,
                    mae_pct="-14.8",
                    mae_pnl="-455.50",
                    mae_at_ms=ts - 3600_000 * 3,
                ),
                Position(
                    trader_id=t3_id,
                    symbol="SOLUSDT",
                    position_side="LONG",
                    lifecycle_id="demo-cm-sol-l",
                    quantity="180",
                    entry_price="218.50",
                    mark_price="223.80",
                    leverage="3",
                    isolated=False,
                    unrealized_pnl="954.00",
                    unrealized_pnl_pct="7.28",
                    notional_value="40284.00",
                    is_estimated=False,
                    behavior_tags_json=json.dumps(["上次可信状态"], ensure_ascii=False),
                    opened_at_ms=ts - 3600_000 * 32,
                    updated_at_ms=ts - 720_000,
                    mfe_pct="11.4",
                    mfe_pnl="1494.00",
                    mfe_at_ms=ts - 3600_000 * 8,
                    mae_pct="-2.8",
                    mae_pnl="-367.00",
                    mae_at_ms=ts - 3600_000 * 29,
                ),
            ]
        )

        # Daily equity & cashflow for Nomal_Trader (19 days) and 林舟 (30 days)
        now_dt = datetime.fromtimestamp(ts / 1000.0, tz=UTC).date()
        nomal_curve = [
            (0, 80000, 80000, 0, 0, "开户入金"),
            (45000, 125000, 0, 0, 0, None),
            (182000, 262000, 0, 0, 0, None),
            (310000, 340000, 0, 50000, 0, "阶段提现"),
            (240000, 420000, 150000, 0, 8.2, "持仓中补仓"),
            (490000, 620000, 0, 50000, 0, None),
            (680000, 760000, 0, 50000, 0, None),
            (520000, 805000, 205249, 0, 18.4, "浮亏补仓"),
            (310000, 690000, 180000, 0, 36.2, "深度回撤"),
            (190000, 540000, 120000, 0, 48.5, "扛单波谷"),
            (440000, 790000, 0, 0, 22.1, None),
            (720000, 980000, 0, 90000, 0, None),
            (940000, 1260000, 0, 0, 0, "权益峰值"),
            (610000, 930000, 0, 0, 26.2, "回撤"),
            (890000, 1020000, 0, 190000, 19.0, "盈利提现"),
            (1120000, 980000, 0, 270000, 12.4, None),
            (1195000, 810000, 0, 245000, 6.0, None),
            (1260000, 720000, 0, 155000, 2.0, None),
            (1284108.70, 694100, 0, 50000, 0, None),
        ]
        for idx, (cpnl, bal, dep, wd, dd, note) in enumerate(nomal_curve):
            d_utc = (now_dt - timedelta(days=len(nomal_curve) - 1 - idx)).isoformat()
            session.add(
                DailyEquityCashflow(
                    trader_id=t1_id,
                    date_utc=d_utc,
                    cumulative_pnl=str(cpnl),
                    eod_real_balance=str(bal),
                    daily_deposit=str(dep),
                    daily_withdrawal=str(wd),
                    drawdown_from_peak_pct=str(dd),
                    annotation=note,
                )
            )
            if dep > 0:
                occ = ts - (len(nomal_curve) - 1 - idx) * 86_400_000 + 3600_000 * 6
                in_pos = idx > 0
                fpnl = str(-int(dep * 0.65)) if in_pos else "0"
                tags = ["持仓中补仓", "规则 v1"] if in_pos else ["初始建仓资金"]
                session.add(
                    TransferRecord(
                        trader_id=t1_id,
                        source_id=f"demo-tr-n-d-{idx}",
                        occurred_at_ms=occ,
                        direction="DEPOSIT",
                        trans_type="LEAD_DEPOSIT" if idx > 0 else "LEAD_INVEST",
                        coin="USDT",
                        amount=str(dep),
                        from_account="Fiat and Spot",
                        to_account="Lead Trading Account",
                        floating_pnl_at_time=fpnl,
                        in_position_flag=in_pos,
                        context_tags_json=json.dumps(tags, ensure_ascii=False),
                        rule_version=1 if in_pos else None,
                    )
                )
            if wd > 0:
                occ = ts - (len(nomal_curve) - 1 - idx) * 86_400_000 + 3600_000 * 14
                tags = ["全平后44m提走余款"] if idx == len(nomal_curve) - 2 else ["盈利提现"]
                session.add(
                    TransferRecord(
                        trader_id=t1_id,
                        source_id=f"demo-tr-n-w-{idx}",
                        occurred_at_ms=occ,
                        direction="WITHDRAW",
                        trans_type="LEAD_WITHDRAW",
                        coin="USDT",
                        amount=str(wd),
                        from_account="Lead Trading Account",
                        to_account="Fiat and Spot",
                        floating_pnl_at_time="12400",
                        in_position_flag=idx != len(nomal_curve) - 2,
                        context_tags_json=json.dumps(tags, ensure_ascii=False),
                    )
                )

        # 林舟 daily curve + transfers including the canonical 2,000 USDT underwater deposit
        run_pnl = 0
        for i in range(30):
            day_delta = rng.randint(-420, 780)
            run_pnl += day_delta
            dep = 10000 if i == 0 else (2000 if i == 29 else 0)
            wd = 1500 if i == 18 else 0
            bal = max(4000, 10000 + run_pnl - (1500 if i >= 18 else 0) + (2000 if i == 29 else 0))
            d_utc = (now_dt - timedelta(days=29 - i)).isoformat()
            session.add(
                DailyEquityCashflow(
                    trader_id=t2_id,
                    date_utc=d_utc,
                    cumulative_pnl=str(run_pnl),
                    eod_real_balance=str(bal),
                    daily_deposit=str(dep),
                    daily_withdrawal=str(wd),
                    drawdown_from_peak_pct="12.4" if 11 <= i <= 14 else "0",
                    annotation="浮亏中补仓 2,000 USDT" if i == 29 else None,
                )
            )

        ev_lz_transfer = "evt:demo:lz-transfer-2000"
        session.add_all(
            [
                TransferRecord(
                    trader_id=t2_id,
                    source_id="demo-tr-lz-0",
                    occurred_at_ms=ts - 86_400_000 * 29,
                    direction="DEPOSIT",
                    trans_type="LEAD_INVEST",
                    coin="USDT",
                    amount="10000",
                    from_account="Fiat and Spot",
                    to_account="Lead Trading Account",
                    floating_pnl_at_time="0",
                    in_position_flag=False,
                    context_tags_json=json.dumps(["初始建仓资金"], ensure_ascii=False),
                ),
                TransferRecord(
                    trader_id=t2_id,
                    source_id="demo-tr-lz-1",
                    occurred_at_ms=ts - 86_400_000 * 11,
                    direction="WITHDRAW",
                    trans_type="LEAD_WITHDRAW",
                    coin="USDT",
                    amount="1500",
                    from_account="Lead Trading Account",
                    to_account="Fiat and Spot",
                    floating_pnl_at_time="0",
                    in_position_flag=False,
                    context_tags_json=json.dumps(["全平后38m提走余款"], ensure_ascii=False),
                ),
                TransferRecord(
                    trader_id=t2_id,
                    source_id="demo-tr-lz-2",
                    occurred_at_ms=ts - 420_000,
                    direction="DEPOSIT",
                    trans_type="LEAD_DEPOSIT",
                    coin="USDT",
                    amount="2000",
                    from_account="Fiat and Spot",
                    to_account="Lead Trading Account",
                    principal_before="10000",
                    floating_pnl_at_time="-720",
                    in_position_flag=True,
                    context_tags_json=json.dumps(["持仓中补仓", "规则 v1"], ensure_ascii=False),
                    rule_version=1,
                    feed_event_id=ev_lz_transfer,
                ),
            ]
        )

        # Closed positions for Nomal_Trader (incl. arbitrary symbols SOXLUSDT, KORUUSDT)
        symbols_cfg = [
            ("SOXLUSDT", "LONG", 480000, 14),
            ("SOXLUSDT", "SHORT", -62000, 4),
            ("KORUUSDT", "LONG", 390000, 12),
            ("KORUUSDT", "SHORT", 28000, 3),
            ("BTCUSDT", "LONG", 310000, 11),
            ("BTCUSDT", "SHORT", -45000, 4),
            ("ETHUSDT", "LONG", 195000, 9),
            ("ETHUSDT", "SHORT", -18000, 3),
        ]
        cp_idx = 0
        for sym, side, total_pnl, cnt in symbols_cfg:
            for j in range(cnt):
                cp_idx += 1
                share = total_pnl / cnt
                pnl_val = round(share * rng.uniform(0.35, 1.85), 2)
                if j == cnt - 1 and total_pnl > 0:
                    pnl_val = round(-abs(share) * 0.6, 2)
                mfe_pct = round(rng.uniform(4.5, 42.0), 1)
                mae_pct = round(-rng.uniform(2.0, 38.0 if pnl_val < 0 else 24.0), 1)
                mfe_pnl = max(100.0, abs(pnl_val) * rng.uniform(1.1, 1.9))
                cap = round(pnl_val / mfe_pnl, 3) if mfe_pnl > 0 else None
                hour_bias = rng.choice([2, 3, 8, 9, 15, 20, 22, 22, 23, 23, 1, 10])
                closed_ms = ts - rng.randint(1, 18) * 86_400_000
                opened_ms = closed_ms - rng.randint(1, 36) * 3600_000
                # align open hour to hour_bias UTC+8
                dt8 = datetime.fromtimestamp(opened_ms / 1000.0, tz=UTC)
                opened_ms = int(dt8.replace(hour=(hour_bias - 8) % 24).timestamp() * 1000)
                if opened_ms >= closed_ms:
                    opened_ms = closed_ms - 7200_000
                session.add(
                    Position(
                        source="binance",
                        trader_id=t1_id,
                        lifecycle_id=f"demo-cp-n-{cp_idx}",
                        symbol=sym,
                        position_side=side,
                        leverage="15" if "SOXL" in sym or "KORU" in sym else "20",
                        isolated=False,
                        entry_price="100",
                        avg_close_price="102",
                        max_open_interest="1000",
                        closed_volume="1450",
                        realized_pnl=str(pnl_val),
                        roi_pct=str(round(pnl_val / 2500.0, 1)),
                        opened_at_ms=opened_ms,
                        closed_at_ms=closed_ms,
                        mfe_at_ms=closed_ms, mae_at_ms=closed_ms,
                        mfe_pct=str(mfe_pct),
                        mfe_pnl=str(round(mfe_pnl, 2)),
                        mae_pct=str(mae_pct),
                        mae_pnl=str(round(-abs(mae_pct) * 800, 2)),
                        mfe_capture_ratio=str(cap) if cap is not None else None,
                        behavior_tags_json=json.dumps(["扛单回本"] if (pnl_val > 0 and mae_pct <= -15) else [], ensure_ascii=False),
                    )
                )

        # Copyist lifecycle cohorts for Nomal_Trader
        cohort_specs = [(2, 48, -12000, -4.2), (5, 72, 18500, 8.6), (11, 95, 54200, 26.4), (20, 85, 92400, 48.1)]
        c_idx = 0
        for days_ago, cnt, grp_pnl, med_roi in cohort_specs:
            for _ in range(cnt):
                c_idx += 1
                p = round((grp_pnl / cnt) * rng.uniform(0.2, 2.1), 2)
                if rng.random() < (0.58 if grp_pnl < 0 else 0.24):
                    p = -abs(p)
                session.add(
                    CopyistLifecycle(
                        trader_id=t1_id,
                        copy_portfolio_id=f"535630{c_idx:012d}",
                        nickname=f"user***{c_idx:03d}",
                        status="active",
                        entry_time_ms=ts - days_ago * 86_400_000,
                        first_seen_at_ms=ts - min(days_ago, 14) * 86_400_000,
                        last_seen_at_ms=ts - 600_000,
                        margin_balance=str(round(rng.uniform(500, 8500), 2)),
                        total_pnl=str(p),
                        total_roi_pct=str(round(med_roi * rng.uniform(0.5, 1.6), 1)),
                    )
                )
        for ex_i in range(42):
            session.add(
                CopyistLifecycle(
                    trader_id=t1_id,
                    copy_portfolio_id=f"535699{ex_i:012d}",
                    nickname=f"exit***{ex_i:03d}",
                    status="exited",
                    entry_time_ms=ts - rng.randint(4, 17) * 86_400_000,
                    first_seen_at_ms=ts - 14 * 86_400_000,
                    last_seen_at_ms=ts - rng.randint(1, 5) * 86_400_000,
                    exited_at_ms=ts - rng.randint(1, 4) * 86_400_000,
                    margin_balance="0",
                    total_pnl=str(round(-rng.uniform(200, 3400), 2)),
                    total_roi_pct=str(round(-rng.uniform(8, 46), 1)),
                )
            )

        # Feed events (canonical multi-match, merged add, leverage risk, open)
        events = [
            FeedEvent(
                id="evt:demo:nomal-lev",
                trader_id=t1_id,
                trader_name="Nomal_Trader",
                primary_topic="risk",
                matched_topics_json=json.dumps(["risk"]),
                action="RISK_BREACH",
                title="实际杠杆超限 11.2x",
                summary="当前实际杠杆 11.2x，已越过触发线 5x（恢复线 4x）",
                has_risk=True,
                risk_reason="实际杠杆 11.2x ≥ 5x · 规则 v1",
                rule_version=1,
                payload_json=json.dumps({"metric": "nominal_leverage", "value": "11.2", "trigger": "5", "recover": "4", "unit": "x"}),
                evidence_json=json.dumps({"equity": "170420.50", "notional": "1908640.00", "positions": 2}),
                occurred_at_ms=ts - 180_000,
                created_at_ms=ts - 180_000,
            ),
            FeedEvent(
                id=ev_lz_transfer,
                trader_id=t2_id,
                trader_name="林舟",
                primary_topic="funds",
                matched_topics_json=json.dumps(["funds", "risk"]),
                action="DEPOSIT",
                title="转入 2,000 USDT",
                summary="占划转前本金 20% · 当时持仓浮亏 -720 USDT",
                has_risk=True,
                risk_reason="浮亏时转入占划转前本金 20% ≥ 10.0% · 规则 v1",
                rule_version=1,
                payload_json=json.dumps(
                    {
                        "direction": "DEPOSIT",
                        "amount": "2000",
                        "coin": "USDT",
                        "equity_before": "10000",
                        "principal_before": "10000",
                        "principal_ratio_pct": "20",
                        "floating_pnl": "-720",
                        "context_tags": ["持仓中补仓"],
                    },
                    ensure_ascii=False,
                ),
                evidence_json=json.dumps({"rule_id": "rule:underwater_deposit_pct", "trigger_pct": "10", "in_position": True}),
                occurred_at_ms=ts - 420_000,
                created_at_ms=ts - 420_000,
            ),
            FeedEvent(
                id="evt:demo:lz-add-merged",
                trader_id=t2_id,
                trader_name="林舟",
                primary_topic="position",
                matched_topics_json=json.dumps(["position"]),
                action="ADD",
                symbol="BTCUSDT",
                position_side="LONG",
                title="BTCUSDT 多 · 加仓",
                summary="0.25 -> 0.45 BTC · 均价 91,420 USDT · 逆势摊平",
                merge_count=10,
                merge_window_seconds=WINDOW_SECONDS,
                has_risk=False,
                payload_json=json.dumps(
                    {
                        "symbol": "BTCUSDT",
                        "position_side": "LONG",
                        "qty_before": "0.25",
                        "qty_after": "0.45",
                        "avg_price": "91420",
                        "behavior_tag": "逆势摊平",
                        "merge_count": 10,
                        "merge_window_seconds": WINDOW_SECONDS,
                    },
                    ensure_ascii=False,
                ),
                evidence_json=json.dumps({"window_seconds": WINDOW_SECONDS, "merged_fills": 10}),
                occurred_at_ms=ts - 900_000,
                created_at_ms=ts - 885_000,
            ),
            FeedEvent(
                id="evt:demo:cm-open",
                trader_id=t3_id,
                trader_name="陈默",
                primary_topic="position",
                matched_topics_json=json.dumps(["position"]),
                action="OPEN",
                symbol="SOLUSDT",
                position_side="LONG",
                title="SOLUSDT 多 · 开仓",
                summary="0 -> 180 SOL · 均价 218.50 USDT · 3x",
                has_risk=False,
                payload_json=json.dumps({"symbol": "SOLUSDT", "position_side": "LONG", "qty_before": "0", "qty_after": "180", "avg_price": "218.50", "leverage": "3"}),
                evidence_json=json.dumps({"source": "positions_snapshot"}),
                occurred_at_ms=ts - 3_600_000,
                created_at_ms=ts - 3_600_000,
            ),
        ]
        session.add_all(events)
        session.flush()

        # Sample delivery receipts (Telegram 私聊 + iPhone PWA — NO TG trade group!)
        session.add_all(
            [
                OutboxTask(
                    event_id=ev_lz_transfer,
                    target_id="tgt:tg-private",
                    channel="telegram",
                    target_label="Telegram 私聊",
                    status="sent",
                    attempts=1,
                    next_attempt_at_ms=ts - 420_000,
                    receipt="tg:msg:demo-1001",
                    created_at_ms=ts - 420_000,
                    sent_at_ms=ts - 419_500,
                ),
                OutboxTask(
                    event_id=ev_lz_transfer,
                    target_id="tgt:pwa-iphone",
                    channel="webpush",
                    target_label="iPhone PWA",
                    status="sent",
                    attempts=1,
                    next_attempt_at_ms=ts - 420_000,
                    receipt="webpush:201",
                    created_at_ms=ts - 420_000,
                    sent_at_ms=ts - 419_200,
                ),
                OutboxTask(
                    event_id="evt:demo:lz-add-merged",
                    target_id="tgt:tg-private",
                    channel="telegram",
                    target_label="Telegram 私聊",
                    status="sent",
                    attempts=1,
                    next_attempt_at_ms=ts - 885_000,
                    receipt="tg:msg:demo-1000",
                    created_at_ms=ts - 885_000,
                    sent_at_ms=ts - 884_700,
                ),
                OutboxTask(
                    event_id="evt:demo:lz-add-merged",
                    target_id="tgt:pwa-iphone",
                    channel="webpush",
                    target_label="iPhone PWA",
                    status="sent",
                    attempts=1,
                    next_attempt_at_ms=ts - 885_000,
                    receipt="webpush:201",
                    created_at_ms=ts - 885_000,
                    sent_at_ms=ts - 884_400,
                ),
            ]
        )

        # Risk history & state
        session.add_all(
            [
                RiskState(
                    trader_id=t1_id,
                    rule_id="rule:nominal_leverage",
                    scope_key="portfolio",
                    triggered=True,
                    last_value="11.2",
                    last_transition_at_ms=ts - 180_000,
                    rule_version=1,
                ),
                RiskHistory(
                    trader_id=t1_id,
                    rule_id="rule:nominal_leverage",
                    rule_name="实际杠杆超限",
                    metric="nominal_leverage",
                    scope_key="portfolio",
                    transition="TRIGGERED",
                    observed_value="11.2",
                    threshold_value="5",
                    unit="x",
                    rule_version=1,
                    feed_event_id="evt:demo:nomal-lev",
                    occurred_at_ms=ts - 180_000,
                ),
                RiskHistory(
                    trader_id=t2_id,
                    rule_id="rule:underwater_deposit_pct",
                    rule_name="浮亏中大额转入",
                    metric="underwater_deposit_pct",
                    scope_key="transfer:demo-tr-lz-2",
                    transition="TRIGGERED",
                    observed_value="20.0",
                    threshold_value="10",
                    unit="%",
                    rule_version=1,
                    feed_event_id=ev_lz_transfer,
                    occurred_at_ms=ts - 420_000,
                ),
            ]
        )
    return True

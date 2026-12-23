from __future__ import annotations

import importlib.util
import sys
from decimal import Decimal
from pathlib import Path

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "verify_live_equity.py"
_SPEC = importlib.util.spec_from_file_location("verify_live_equity", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _MOD
_SPEC.loader.exec_module(_MOD)


def test_verify_live_equity_pure_checks() -> None:
    assert _MOD.check_health({"db_ok": True, "worker_status": "running", "ws_connected": True}) == []
    assert len(_MOD.check_health({"db_ok": False, "worker_status": "stopped", "ws_connected": False})) == 3

    good_detail = {
        "wallet_balance": "10000.00",
        "estimated_balance": "10250.02",
        "floating_pnl": "250.00",
        "wallet_lower": "9950.00",
        "wallet_upper": "10050.00",
        "margin_balance_changed_at": "2026-01-01T00:00:00Z",
        "positions": [{"symbol": "BTCUSDT", "position_side": "LONG", "quantity": "1"}],
    }
    assert _MOD.check_trader_detail(good_detail) == []

    bad_detail = {
        **good_detail,
        "estimated_balance": "10500.00",
        "wallet_lower": "10100.00",
        "wallet_upper": "9900.00",
    }
    errs = _MOD.check_trader_detail(bad_detail)
    assert len(errs) == 2

    assert _MOD.check_operations_funds({"round": None, "account_series": [], "positions": []}) == []
    assert len(_MOD.check_operations_funds({"round": None})) >= 2

    ops = {
        "transfers": [{"source_id": "t1", "direction": "DEPOSIT", "amount": "1000", "coin": "USDT"}],
        "positions": [
            {
                "lifecycle_id": "lc:1",
                "status": "OPEN",
                "realized_pnl": "0",
                "difference": None,
                "operations": [{"trade": {"ended_at_ms": 12345}}],
            }
        ],
    }
    good_detail = {
        **good_detail,
        "equity_checked_at": "2026-01-01T00:00:00Z",
        "net_transfer": "1000",
        "round_deposits": "1000",
        "round_withdrawals": "0",
    }
    s1 = _MOD.extract_snapshot(good_detail, ops)
    s2_same = _MOD.extract_snapshot({**good_detail, "wallet_balance": "10000.03"}, ops)
    s2_drift = _MOD.extract_snapshot({**good_detail, "wallet_balance": "10001.00"}, ops)
    s2_checked_at_only = _MOD.extract_snapshot(
        {**good_detail, "equity_checked_at": "2026-01-01T00:05:00Z", "wallet_balance": "10005.00"},
        ops,
    )
    s2_changed_margin = _MOD.extract_snapshot(
        {**good_detail, "margin_balance_changed_at": "2026-01-01T00:05:00Z", "wallet_balance": "10200.00"},
        ops,
    )
    s2_deposit = _MOD.extract_snapshot(
        {**good_detail, "wallet_balance": "10500.00", "net_transfer": "1500", "round_deposits": "1500"},
        {
            **ops,
            "transfers": [
                *ops["transfers"],
                {"source_id": "t2", "direction": "DEPOSIT", "amount": "500", "coin": "USDT"},
            ],
        },
    )
    s2_withdraw_ops_only = _MOD.extract_snapshot(
        {**good_detail, "wallet_balance": "9800.00"},
        {
            **ops,
            "transfers": [
                *ops["transfers"],
                {"source_id": "t3", "direction": "WITHDRAW", "amount": "200", "coin": "USDT"},
            ],
        },
    )
    s2_settled = _MOD.extract_snapshot(
        {**good_detail, "wallet_balance": "9992.50"},
        {
            **ops,
            "positions": [
                {
                    **ops["positions"][0],
                    "status": "DISCREPANCY",
                    "realized_pnl": "-7.50",
                    "difference": "-7.50",
                }
            ],
        },
    )
    assert s1.wallet_balance == Decimal("10000.00")
    assert s1.latest_op_ms == 12345
    assert _MOD.check_consecutive_drift(s1, s2_same) == []
    assert len(_MOD.check_consecutive_drift(s1, s2_drift)) == 1
    assert len(_MOD.check_consecutive_drift(s1, s2_checked_at_only)) == 1
    assert _MOD.check_consecutive_drift(s1, s2_changed_margin) == []
    assert _MOD.check_consecutive_drift(s1, s2_deposit) == []
    assert _MOD.check_consecutive_drift(s1, s2_withdraw_ops_only) == []
    assert _MOD.check_consecutive_drift(s1, s2_settled) == []

#!/usr/bin/env python3
"""Standalone Stage 6 live equity & operations-funds verification script.

Never logs passwords, cookies, or tokens. Always logs out in a finally block.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

TOLERANCE = Decimal("0.05")
REPO_ROOT = Path(__file__).resolve().parents[2]


def _to_dec(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _resolve_env_value(keys: tuple[str, ...]) -> str | None:
    for key in keys:
        val = os.environ.get(key)
        if val:
            return val
    dotenv = REPO_ROOT / ".env"
    if dotenv.is_file():
        found: dict[str, str] = {}
        for raw_line in dotenv.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            if k in keys:
                cleaned = v.strip().strip('"').strip("'")
                if cleaned:
                    found[k] = cleaned
        for key in keys:
            if key in found:
                return found[key]
    return None


def resolve_admin_password(explicit: str | None) -> str | None:
    """Resolve password from CLI arg, ADMIN_PASSWORD/APP_ADMIN_PASSWORD env var, or repo root .env."""
    if explicit:
        return explicit
    return _resolve_env_value(("ADMIN_PASSWORD", "APP_ADMIN_PASSWORD"))


def resolve_admin_username(explicit: str | None = None) -> str:
    """Resolve admin username from CLI arg, ADMIN_USERNAME/APP_ADMIN_USERNAME env var, or repo root .env."""
    if explicit:
        return explicit
    return _resolve_env_value(("ADMIN_USERNAME", "APP_ADMIN_USERNAME")) or "admin"


@dataclass(frozen=True)
class SampleSnapshot:
    margin_balance_changed_at: str | None
    wallet_balance: Decimal | None
    estimated_balance: Decimal | None
    floating_pnl: Decimal | None
    equity_status: str | None
    position_signature: tuple[tuple[str, str, str], ...]
    transfer_signature: tuple[tuple[str, str, str, str], ...]
    transfer_totals: tuple[str | None, str | None, str | None]
    settlement_signature: tuple[tuple[str, str, str, str], ...]
    latest_op_ms: int | None


def extract_snapshot(detail: dict[str, Any], ops_funds: dict[str, Any]) -> SampleSnapshot:
    positions_raw = detail.get("positions")
    pos_sig: list[tuple[str, str, str]] = []
    if isinstance(positions_raw, list):
        for p in positions_raw:
            if isinstance(p, dict):
                pos_sig.append((
                    str(p.get("symbol") or ""),
                    str(p.get("position_side") or ""),
                    str(p.get("quantity") or ""),
                ))
        pos_sig.sort()

    transfer_sig: list[tuple[str, str, str, str]] = []
    transfers_raw = ops_funds.get("transfers")
    if isinstance(transfers_raw, list):
        for tr in transfers_raw:
            if isinstance(tr, dict):
                transfer_sig.append((
                    str(tr.get("source_id") or ""),
                    str(tr.get("direction") or ""),
                    str(tr.get("amount") or ""),
                    str(tr.get("coin") or ""),
                ))
        transfer_sig.sort()

    transfer_totals = (
        detail.get("net_transfer"),
        detail.get("round_deposits"),
        detail.get("round_withdrawals"),
    )

    settlement_sig: list[tuple[str, str, str, str]] = []
    latest_op_ms: int | None = None
    of_positions = ops_funds.get("positions")
    if isinstance(of_positions, list):
        for p in of_positions:
            if not isinstance(p, dict):
                continue
            settlement_sig.append((
                str(p.get("lifecycle_id") or ""),
                str(p.get("status") or ""),
                str(p.get("realized_pnl") or ""),
                str(p.get("difference") or ""),
            ))
            ops = p.get("operations")
            if not isinstance(ops, list):
                continue
            for op in ops:
                if not isinstance(op, dict):
                    continue
                trade = op.get("trade")
                if isinstance(trade, dict) and isinstance(trade.get("ended_at_ms"), int):
                    ms = trade["ended_at_ms"]
                    if latest_op_ms is None or ms > latest_op_ms:
                        latest_op_ms = ms
    settlement_sig.sort()

    return SampleSnapshot(
        margin_balance_changed_at=detail.get("margin_balance_changed_at"),
        wallet_balance=_to_dec(detail.get("wallet_balance")),
        estimated_balance=_to_dec(detail.get("estimated_balance")),
        floating_pnl=_to_dec(detail.get("floating_pnl")),
        equity_status=detail.get("equity_status"),
        position_signature=tuple(pos_sig),
        transfer_signature=tuple(transfer_sig),
        transfer_totals=transfer_totals,
        settlement_signature=tuple(settlement_sig),
        latest_op_ms=latest_op_ms,
    )


def check_health(payload: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    if payload.get("db_ok") is not True:
        errs.append(f"health.db_ok={payload.get('db_ok')!r} (expected True)")
    if payload.get("worker_status") != "running":
        errs.append(f"health.worker_status={payload.get('worker_status')!r} (expected 'running')")
    if payload.get("ws_connected") is not True:
        errs.append(f"health.ws_connected={payload.get('ws_connected')!r} (expected True)")
    return errs


def check_trader_detail(detail: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    wallet = _to_dec(detail.get("wallet_balance"))
    est = _to_dec(detail.get("estimated_balance"))
    floating = _to_dec(detail.get("floating_pnl"))
    if wallet is not None and est is not None and floating is not None:
        diff = abs((est - floating) - wallet)
        if diff > TOLERANCE:
            errs.append(
                f"identity violation: |(estimated={est} - floating={floating}) - wallet={wallet}| = {diff} > {TOLERANCE}"
            )
    low = _to_dec(detail.get("wallet_lower"))
    high = _to_dec(detail.get("wallet_upper"))
    if low is not None and high is not None and low > high:
        errs.append(f"bounds violation: wallet_lower={low} > wallet_upper={high}")
    return errs


def check_operations_funds(payload: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    for key in ("round", "account_series", "positions"):
        if key not in payload:
            errs.append(f"operations-funds missing key: {key}")
    if "account_series" in payload and not isinstance(payload["account_series"], list):
        errs.append("operations-funds.account_series is not a list")
    if "positions" in payload and not isinstance(payload["positions"], list):
        errs.append("operations-funds.positions is not a list")
    return errs


def check_consecutive_drift(prev: SampleSnapshot, curr: SampleSnapshot) -> list[str]:
    unchanged = (
        curr.margin_balance_changed_at == prev.margin_balance_changed_at
        and curr.position_signature == prev.position_signature
        and curr.transfer_signature == prev.transfer_signature
        and curr.transfer_totals == prev.transfer_totals
        and curr.settlement_signature == prev.settlement_signature
        and curr.latest_op_ms == prev.latest_op_ms
    )
    if not unchanged:
        return []
    if prev.wallet_balance is None or curr.wallet_balance is None:
        return []
    diff = abs(curr.wallet_balance - prev.wallet_balance)
    if diff > TOLERANCE:
        return [
            f"wallet drift with unchanged margin/positions/ops/transfers/settlements: prev={prev.wallet_balance} curr={curr.wallet_balance} diff={diff} > {TOLERANCE}"
        ]
    return []


def _wait_for_refresh(client: httpx.Client, tid_enc: str, max_wait_s: float = 20.0) -> None:
    resp = client.post(f"/api/traders/{tid_enc}/refresh")
    if resp.status_code != 200:
        raise RuntimeError(f"POST refresh failed: HTTP {resp.status_code}")
    deadline = time.monotonic() + max_wait_s
    while time.monotonic() < deadline:
        time.sleep(2.0)
        d_resp = client.get(f"/api/traders/{tid_enc}")
        if d_resp.status_code == 200:
            status = d_resp.json().get("sync_status")
            if status in ("healthy", "stale", "paused"):
                return


def _poll_once(client: httpx.Client, tid_enc: str) -> tuple[SampleSnapshot | None, list[str]]:
    errors: list[str] = []
    h_resp = client.get("/api/settings/health")
    if h_resp.status_code != 200:
        return None, [f"GET /api/settings/health HTTP {h_resp.status_code}"]
    errors.extend(check_health(h_resp.json()))

    d_resp = client.get(f"/api/traders/{tid_enc}")
    if d_resp.status_code != 200:
        return None, errors + [f"GET /api/traders/{tid_enc} HTTP {d_resp.status_code}"]
    detail = d_resp.json()
    errors.extend(check_trader_detail(detail))

    of_resp = client.get(f"/api/traders/{tid_enc}/operations-funds")
    if of_resp.status_code != 200:
        return None, errors + [f"GET /api/traders/{tid_enc}/operations-funds HTTP {of_resp.status_code}"]
    ops_funds = of_resp.json()
    errors.extend(check_operations_funds(ops_funds))

    return extract_snapshot(detail, ops_funds), errors


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Verify live equity and operations-funds invariants.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8080", help="API base URL")
    parser.add_argument("--trader-id", default="binance:5335182010065727745", help="Trader ID to verify")
    parser.add_argument("--username", default=None, help="Admin username (defaults to ADMIN_USERNAME env, .env, or 'admin')")
    parser.add_argument("--password", default=None, help="Admin password (defaults to ADMIN_PASSWORD/APP_ADMIN_PASSWORD env or .env)")
    parser.add_argument("--smoke", action="store_true", help="Single-pass immediate verification")
    parser.add_argument("--refresh", action="store_true", help="Trigger POST /refresh and wait up to 20s before checking")
    parser.add_argument("--cycles", type=int, default=2, help="Distinct margin_balance_changed_at cycles to observe")
    parser.add_argument("--interval", type=int, default=30, help="Seconds between polls")
    parser.add_argument("--timeout", type=int, default=1800, help="Overall timeout in seconds")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    username = resolve_admin_username(args.username)
    password = resolve_admin_password(args.password)
    if not password:
        print("FAIL: admin password not provided (pass --password, set ADMIN_PASSWORD, or configure .env)", file=sys.stderr)
        return 1

    base_url = args.base_url.rstrip("/")
    tid_enc = quote(args.trader_id, safe="")
    target_cycles = 1 if args.smoke else max(1, args.cycles)

    all_errors: list[str] = []
    seen_changes: set[str] = set()
    prev_snap: SampleSnapshot | None = None
    deadline = time.monotonic() + max(1, args.timeout)
    poll_num = 0

    with httpx.Client(base_url=base_url, timeout=15.0) as client:
        logged_in = False
        try:
            login_resp = client.post("/api/auth/login", json={"username": username, "password": password})
            if login_resp.status_code != 200:
                print(f"FAIL: login failed (HTTP {login_resp.status_code})", file=sys.stderr)
                return 1
            logged_in = True

            if args.refresh:
                _wait_for_refresh(client, tid_enc, max_wait_s=20.0)

            while True:
                poll_num += 1
                snap, errs = _poll_once(client, tid_enc)
                if snap is not None and prev_snap is not None and not args.smoke:
                    errs.extend(check_consecutive_drift(prev_snap, snap))

                status_tag = "OK" if not errs else "ERR"
                if snap is not None:
                    if snap.margin_balance_changed_at:
                        seen_changes.add(snap.margin_balance_changed_at)
                    print(
                        f"[{poll_num}] {status_tag} status={snap.equity_status} "
                        f"wallet={snap.wallet_balance} est={snap.estimated_balance} "
                        f"float={snap.floating_pnl} changed_at={snap.margin_balance_changed_at} "
                        f"cycles={len(seen_changes)}/{target_cycles}"
                    )
                else:
                    print(f"[{poll_num}] {status_tag} no snapshot")

                if errs:
                    for err in errs:
                        print(f"  ERROR: {err}", file=sys.stderr)
                    all_errors.extend(errs)

                prev_snap = snap or prev_snap
                if args.smoke or all_errors:
                    break
                if len(seen_changes) >= target_cycles:
                    break
                if time.monotonic() >= deadline:
                    msg = f"timeout after {args.timeout}s waiting for {target_cycles} distinct margin_balance_changed_at cycles (got {len(seen_changes)})"
                    print(f"  ERROR: {msg}", file=sys.stderr)
                    all_errors.append(msg)
                    break
                time.sleep(max(1, args.interval))
        finally:
            if logged_in:
                try:
                    client.post("/api/auth/logout")
                except Exception:
                    pass

    if all_errors:
        print(f"FAIL: {len(all_errors)} assertion error(s) across {poll_num} poll(s)")
        return 1
    print(f"PASS: verified {poll_num} poll(s), {len(seen_changes)} distinct margin_balance_changed_at cycle(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

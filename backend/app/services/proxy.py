from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from urllib.parse import quote, urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import now_ms
from ..models import ProxyNode, Trader
from ..ports.exchange import SourceUnavailableError
from ..security import InvalidEncryptionKey, decrypt_secret, encrypt_secret, sanitize_log_text

COOLDOWN_STEPS_MS = [120_000, 300_000, 900_000]  # 2m -> 5m -> 15m
FAILURE_THRESHOLD = 3


@dataclass(frozen=True)
class ResolvedProxy:
    id: str
    name: str
    url: str | None  # None for DIRECT


def build_proxy_url(node: ProxyNode, secret_key: str) -> str | None:
    if node.protocol == "DIRECT":
        return None
    scheme = node.protocol.lower()
    host = node.host or ""
    port = node.port or 0
    if not host or not port:
        return None
    if node.username:
        user = quote(node.username, safe="")
        try:
            pwd = quote(decrypt_secret(node.password_encrypted or "", secret_key), safe="")
        except InvalidEncryptionKey as exc:
            raise SourceUnavailableError("代理密码解密失败，请检查 SECRET_KEY") from exc
        return f"{scheme}://{user}:{pwd}@{host}:{port}"
    return f"{scheme}://{host}:{port}"


def candidate_proxies_for_trader(session: Session, trader: Trader, secret_key: str) -> list[ResolvedProxy]:
    """Return ordered list of enabled non-circuit-broken proxies (primary -> fallbacks -> DIRECT)."""
    try:
        fallbacks = json.loads(trader.fallback_proxy_ids_json)
        if not isinstance(fallbacks, list):
            fallbacks = []
    except ValueError:
        fallbacks = []

    ordered_ids: list[str] = []
    for pid in [trader.primary_proxy_id, *fallbacks, "DIRECT"]:
        if isinstance(pid, str) and pid and pid not in ordered_ids:
            ordered_ids.append(pid)

    ts = now_ms()
    active: list[ResolvedProxy] = []
    cooled: list[ResolvedProxy] = []
    for pid in ordered_ids:
        node = session.get(ProxyNode, pid)
        if node is None or not node.enabled:
            continue
        rp = ResolvedProxy(id=node.id, name=node.name, url=build_proxy_url(node, secret_key))
        if node.status == "circuit_open" and (node.circuit_open_until_ms or 0) > ts:
            cooled.append(rp)
        else:
            active.append(rp)
    return active or cooled or [ResolvedProxy(id="DIRECT", name="DIRECT", url=None)]


def candidate_proxies_global(
    session: Session, secret_key: str, *, preferred_id: str | None = None
) -> list[ResolvedProxy]:
    """Return ordered enabled proxies for global calls (Discover, live mark prices): preferred -> custom -> DIRECT."""
    nodes = list(
        session.scalars(
            select(ProxyNode)
            .where(ProxyNode.enabled.is_(True))
            .order_by(ProxyNode.is_builtin.asc(), ProxyNode.created_at_ms.asc())
        ).all()
    )
    if preferred_id:
        preferred = [n for n in nodes if n.id == preferred_id]
        others = [n for n in nodes if n.id != preferred_id]
        nodes = preferred + others
    ts = now_ms()
    active: list[ResolvedProxy] = []
    cooled: list[ResolvedProxy] = []
    for node in nodes:
        try:
            url = build_proxy_url(node, secret_key)
        except SourceUnavailableError:
            continue
        rp = ResolvedProxy(id=node.id, name=node.name, url=url)
        if node.status == "circuit_open" and (node.circuit_open_until_ms or 0) > ts:
            cooled.append(rp)
        else:
            active.append(rp)
    return active or cooled or [ResolvedProxy(id="DIRECT", name="DIRECT", url=None)]


def record_proxy_success(session: Session, proxy_id: str, latency_ms: int) -> None:
    node = session.get(ProxyNode, proxy_id)
    if node is None:
        return
    node.consecutive_failures = 0
    node.circuit_open_until_ms = None
    node.latency_ms = latency_ms
    node.last_error = None
    node.last_checked_at_ms = now_ms()
    node.status = "degraded" if latency_ms >= 1200 else "online"


def record_proxy_failure(session: Session, proxy_id: str, error: str, *, count_toward_circuit: bool = True) -> None:
    node = session.get(ProxyNode, proxy_id)
    if node is None:
        return
    ts = now_ms()
    node.last_error = sanitize_log_text(error)[:480]
    node.last_checked_at_ms = ts
    if not count_toward_circuit:
        return
    node.consecutive_failures += 1
    if node.consecutive_failures >= FAILURE_THRESHOLD:
        step_idx = min(node.consecutive_failures - FAILURE_THRESHOLD, len(COOLDOWN_STEPS_MS) - 1)
        node.status = "circuit_open"
        node.circuit_open_until_ms = ts + COOLDOWN_STEPS_MS[step_idx]
    else:
        node.status = "degraded"


def parse_proxy_batch(lines: str, secret_key: str) -> list[ProxyNode]:
    """Parse multiline proxy URIs like `socks5://user:pass@host:1080#JP-1`."""
    nodes: list[ProxyNode] = []
    ts = now_ms()
    for idx, raw in enumerate(lines.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "://" not in line:
            line = f"http://{line}"
        parsed = urlparse(line)
        scheme = (parsed.scheme or "http").upper()
        if scheme not in {"HTTP", "HTTPS", "SOCKS5", "SOCKS5H"}:
            continue
        if not parsed.hostname or not parsed.port:
            continue
        label = (parsed.fragment or "").strip() or f"{parsed.hostname}:{parsed.port}"
        nodes.append(
            ProxyNode(
                id=f"proxy:{uuid.uuid4().hex[:12]}",
                name=f"{label}" if label else f"Node-{idx}",
                protocol=scheme,
                host=parsed.hostname,
                port=int(parsed.port),
                username=parsed.username,
                password_encrypted=encrypt_secret(parsed.password or "", secret_key) if parsed.password else None,
                enabled=True,
                is_builtin=False,
                status="online",
                created_at_ms=ts,
            )
        )
    return nodes

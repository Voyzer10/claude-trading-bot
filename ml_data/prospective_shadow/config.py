"""Data-only configuration, host safety guards, and default-deny activation checks."""
from __future__ import annotations

import json
import os
import urllib.parse
from dataclasses import dataclass
from typing import Dict, Optional, Sequence, Tuple

from . import (
    ALLOWED_PILOT_SYMBOLS,
    DATA_REST_HOST,
    FAKEPACA_SYMBOL,
    FEED_IEX,
    FEED_SIP,
    FEED_TEST,
    FORBIDDEN_TRADING_HOSTS,
    IEX_WS_URL,
    LIVE_INGESTION_ENABLED,
    MAX_PILOT_SYMBOLS,
    PILOT_SYMBOL_EXCHANGES,
    STREAM_WS_HOST,
    TEST_WS_URL,
)

# Governance gate: NO Owner live IEX activation lock exists under Stage A / Stage A-H.
# This flag must NEVER be overridden by strings or environment variables.
_STAGE_A_LIVE_IEX_AUTHORIZED: bool = False


class ShadowConfigError(ValueError):
    """Raised when configuration or symbol/feed contracts fail closed."""


class ShadowSafetyError(PermissionError):
    """Raised when forbidden trading hosts, methods, paths, or redirects are detected."""


class ShadowActivationBlockedError(PermissionError):
    """Raised whenever live IEX activation is requested under default-deny governance."""


@dataclass(frozen=True)
class ShadowDataCredential:
    """Data-only credential with masked repr that never exposes raw secrets."""

    key_id: str
    secret_key: str
    source: str

    def __repr__(self) -> str:
        prefix = self.key_id[:4] if len(self.key_id) >= 4 else "****"
        return f"ShadowDataCredential(key_id={prefix}..., source={self.source})"

    def rest_headers(self) -> Dict[str, str]:
        return {
            "APCA-API-KEY-ID": self.key_id,
            "APCA-API-SECRET-KEY": self.secret_key,
        }

    def ws_auth_payload(self) -> Dict[str, str]:
        return {
            "action": "auth",
            "key": self.key_id,
            "secret": self.secret_key,
        }


def _check_not_v4_path(raw_path: str) -> None:
    real = os.path.realpath(raw_path).replace("\\", "/").lower()
    raw_norm = str(raw_path).replace("\\", "/").lower()
    for p in (real, raw_norm):
        if "/etc/trader/" in p or p.endswith("/etc/trader") or "/opt/trader" in p or os.path.basename(p) == "trader.env":
            raise ShadowSafetyError(f"Refusing V4 trading credential location: {raw_path}")


def load_data_only_credential_file(path: str) -> Optional[ShadowDataCredential]:
    """Load an Owner-supplied data-only JSON credential file without printing secrets."""
    _check_not_v4_path(path)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        payload = json.load(fh)
    if payload.get("purpose") not in ("shadow-data-only", "v6-data-only"):
        raise ShadowSafetyError(f"{path}: credential purpose must declare 'shadow-data-only' or 'v6-data-only'")
    k = str(payload.get("key_id") or "").strip()
    s = str(payload.get("secret_key") or payload.get("secret") or "").strip()
    if not k or not s:
        raise ShadowConfigError(f"{path}: missing non-empty key_id and secret")
    return ShadowDataCredential(key_id=k, secret_key=s, source=path)


def check_data_only_http_request(method: str, url: str) -> None:
    """Strictly allow HTTPS GET solely to data.alpaca.markets; block all trading hosts & verbs."""
    if str(method).upper() != "GET":
        raise ShadowSafetyError(f"Only GET is allowed in Stage A data pipeline (got {method!r})")
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https":
        raise ShadowSafetyError(f"Only https scheme allowed for REST requests (got {parsed.scheme!r})")
    if host in FORBIDDEN_TRADING_HOSTS:
        raise ShadowSafetyError(f"Trading/broker host is forbidden in Stage A: {host!r}")
    if host != DATA_REST_HOST:
        raise ShadowSafetyError(f"Host {host!r} is not {DATA_REST_HOST!r}")
    if not (parsed.path.startswith("/v2/stocks/") and parsed.path.endswith("/bars")) and parsed.path != "/v2/stocks/bars":
        raise ShadowSafetyError(f"Endpoint path {parsed.path!r} is outside Stage A stock bars scope")


def validate_symbol_list(symbols: Sequence[str], *, feed: str) -> Tuple[str, ...]:
    """Enforce exact explicit symbols, no wildcards, <= 24 pilot equities, or FAKEPACA on test."""
    if not symbols:
        raise ShadowConfigError("Subscription symbol list cannot be empty")
    normalized: list[str] = []
    seen = set()
    for raw in symbols:
        sym = str(raw or "").strip().upper()
        if not sym or "*" in sym:
            raise ShadowConfigError(f"Invalid or wildcard symbol rejected: {raw!r}")
        if sym not in seen:
            seen.add(sym)
            normalized.append(sym)
    if feed == FEED_TEST:
        if normalized != [FAKEPACA_SYMBOL]:
            raise ShadowConfigError(f"Test stream supports exclusively [{FAKEPACA_SYMBOL!r}], got {normalized!r}")
        return tuple(normalized)
    if feed in (FEED_IEX, FEED_SIP):
        if len(normalized) > MAX_PILOT_SYMBOLS:
            raise ShadowConfigError(f"Symbol count {len(normalized)} exceeds locked pilot limit {MAX_PILOT_SYMBOLS}")
        unknown = [s for s in normalized if s not in ALLOWED_PILOT_SYMBOLS]
        if unknown:
            raise ShadowConfigError(f"Symbols outside locked 24-symbol pilot roster rejected: {unknown}")
        return tuple(normalized)
    raise ShadowConfigError(f"Unsupported explicit feed identity (no fallback permitted): {feed!r}")


def resolve_symbol_exchange(symbol: str) -> str:
    sym = str(symbol or "").strip().upper()
    if sym == FAKEPACA_SYMBOL:
        return "XNAS"
    ex = PILOT_SYMBOL_EXCHANGES.get(sym)
    if ex is None:
        raise ShadowConfigError(f"Unknown primary exchange for symbol {sym!r}")
    return ex


@dataclass(frozen=True)
class ShadowRuntimeConfig:
    """Immutable Stage A configuration defaulting safely to LIVE_INGESTION_ENABLED = False."""

    feed: str = FEED_TEST
    ws_url: str = TEST_WS_URL
    symbols: Tuple[str, ...] = (FAKEPACA_SYMBOL,)
    live_ingestion_enabled: bool = LIVE_INGESTION_ENABLED
    live_activation_approval_id: Optional[str] = None
    t_shadow_start_utc: Optional[str] = None
    allow_network_fakepaca_smoke: bool = False

    def __post_init__(self) -> None:
        validate_stream_target(
            ws_url=self.ws_url,
            feed=self.feed,
            symbols=self.symbols,
            live_ingestion_enabled=self.live_ingestion_enabled,
            live_activation_approval_id=self.live_activation_approval_id,
            t_shadow_start_utc=self.t_shadow_start_utc,
        )


def validate_stream_target(
    *,
    ws_url: str,
    feed: str,
    symbols: Sequence[str],
    live_ingestion_enabled: bool = False,
    live_activation_approval_id: Optional[str] = None,
    t_shadow_start_utc: Optional[str] = None,
) -> Tuple[str, ...]:
    """Validate explicit WebSocket endpoint, feed lock, and unbypassable live activation gate."""
    parsed = urllib.parse.urlsplit(ws_url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "wss":
        raise ShadowSafetyError(f"WebSocket URL must use wss scheme (got {parsed.scheme!r})")
    if host in FORBIDDEN_TRADING_HOSTS:
        raise ShadowSafetyError(f"Trading host blocked on WebSocket route: {host!r}")
    if host != STREAM_WS_HOST:
        raise ShadowSafetyError(f"WebSocket host {host!r} is not {STREAM_WS_HOST!r}")

    if feed == FEED_TEST:
        if ws_url != TEST_WS_URL:
            raise ShadowConfigError(f"feed='test' requires exact URL {TEST_WS_URL!r}, got {ws_url!r}")
        if live_ingestion_enabled:
            raise ShadowActivationBlockedError("LIVE_INGESTION_ENABLED cannot be forced True in Stage A")
        return validate_symbol_list(symbols, feed=FEED_TEST)

    if feed == FEED_IEX:
        if ws_url != IEX_WS_URL:
            raise ShadowConfigError(f"feed='iex' requires exact URL {IEX_WS_URL!r} (no fallback), got {ws_url!r}")
        # F-04 hard default-deny: arbitrary non-empty strings or env vars can NEVER authorize v2/iex
        if not (_STAGE_A_LIVE_IEX_AUTHORIZED and LIVE_INGESTION_ENABLED and live_ingestion_enabled):
            raise ShadowActivationBlockedError(
                "Live IEX endpoint (wss://stream.data.alpaca.markets/v2/iex) is unconditionally BLOCKED under "
                "Stage A / Stage A-H governance regardless of caller strings or environment variables."
            )
        return validate_symbol_list(symbols, feed=FEED_IEX)

    raise ShadowConfigError(f"Explicit feed must be 'test' or 'iex' (silent fallback prohibited); got {feed!r}")

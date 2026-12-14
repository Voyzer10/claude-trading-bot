"""Feed health monitoring, 406-safe exponential backoff reconnect, and clock-skew detection."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import FEED_IEX, FEED_TEST
from .config import ShadowConfigError, ShadowSafetyError


class StreamStatus(str, Enum):
    DISCONNECTED = "DISCONNECTED"
    CONNECTING = "CONNECTING"
    AUTHENTICATING = "AUTHENTICATING"
    SUBSCRIBED = "SUBSCRIBED"
    ACTIVE = "ACTIVE"
    RECONNECT_BACKOFF = "RECONNECT_BACKOFF"
    AUTH_FAILED = "AUTH_FAILED"
    HALTED_RESERVE = "HALTED_RESERVE"


@dataclass(frozen=True)
class HealthEvent:
    event_ts_utc: datetime
    received_ts_utc: datetime
    feed_identity: str
    event_kind: str
    severity: str  # INFO | WARN | CRITICAL
    message: str
    details: Dict[str, Any] = field(default_factory=dict)


class FeedHealthMonitor:
    """Tracks WebSocket connection health, bounded backoff, clock skew, and subscription locking."""

    def __init__(
        self,
        *,
        feed_identity: str,
        locked_symbols: Sequence[str],
        clock_skew_warn_ms: int = 2000,
        base_backoff_seconds: float = 2.0,
        max_backoff_seconds: float = 60.0,
        cooloff_406_seconds: float = 10.0,
        now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.feed_identity = str(feed_identity)
        self.locked_symbols: Tuple[str, ...] = tuple(str(s).strip().upper() for s in locked_symbols)
        self.clock_skew_warn_ms = int(clock_skew_warn_ms)
        self.base_backoff_seconds = float(base_backoff_seconds)
        self.max_backoff_seconds = float(max_backoff_seconds)
        self.cooloff_406_seconds = float(cooloff_406_seconds)
        self._now_fn = now_fn

        self.status: StreamStatus = StreamStatus.DISCONNECTED
        self.disconnect_count: int = 0
        self.connection_limit_406_count: int = 0
        self.auth_failure_count: int = 0
        self.reconnect_attempts: int = 0
        self.clock_skew_warning_count: int = 0
        self.missing_bar_count: int = 0
        self.duplicate_suppressed_count: int = 0
        self.events: List[HealthEvent] = []

    def record_event(self, event_kind: str, severity: str, message: str, *, details: Optional[Dict[str, Any]] = None) -> HealthEvent:
        now = self._now_fn().astimezone(timezone.utc)
        ev = HealthEvent(
            event_ts_utc=now,
            received_ts_utc=now,
            feed_identity=self.feed_identity,
            event_kind=event_kind,
            severity=severity,
            message=message,
            details=dict(details or {}),
        )
        self.events.append(ev)
        return ev

    def on_connected(self) -> None:
        self.status = StreamStatus.AUTHENTICATING
        self.record_event("CONNECTED", "INFO", "WebSocket transport opened")

    def on_authenticated(self) -> None:
        self.status = StreamStatus.SUBSCRIBED
        self.reconnect_attempts = 0
        self.record_event("AUTHENTICATED", "INFO", "Data-only WebSocket authentication succeeded")

    def on_active(self) -> None:
        self.status = StreamStatus.ACTIVE
        self.record_event("ACTIVE", "INFO", "Locked subscription acknowledged", details={"symbol_count": len(self.locked_symbols)})

    def on_disconnect(self, reason: str, *, error_code: Optional[int] = None) -> float:
        """Record disconnect and return bounded exponential backoff delay in seconds."""
        self.disconnect_count += 1
        self.reconnect_attempts += 1
        attempt = self.reconnect_attempts
        if error_code == 406:
            self.connection_limit_406_count += 1
            delay = max(self.cooloff_406_seconds, min(self.max_backoff_seconds, self.base_backoff_seconds * (2 ** min(attempt - 1, 6))))
            self.status = StreamStatus.RECONNECT_BACKOFF
            self.record_event(
                "CONNECTION_LIMIT_406",
                "WARN",
                f"Alpaca 406 connection limit exceeded; cooling off {delay:.2f}s before reconnect",
                details={"reason": reason, "attempt": attempt, "delay_seconds": delay},
            )
            return delay

        raw_delay = min(self.max_backoff_seconds, self.base_backoff_seconds * (2 ** min(attempt - 1, 6)))
        # Deterministic micro-jitter in [0.0, 0.5] seconds to avoid retry storms without nondeterminism
        jitter_hash = int(hashlib.sha256(f"{self.feed_identity}:{attempt}".encode("utf-8")).hexdigest()[:4], 16) / 65535.0
        delay = min(self.max_backoff_seconds, round(raw_delay + 0.5 * jitter_hash, 3))
        self.status = StreamStatus.RECONNECT_BACKOFF
        self.record_event(
            "DISCONNECT",
            "WARN",
            f"Stream disconnected ({reason}); scheduled backoff {delay:.3f}s",
            details={"reason": reason, "attempt": attempt, "delay_seconds": delay},
        )
        return delay

    def on_auth_failure(self, code: int, msg: str) -> None:
        self.auth_failure_count += 1
        self.status = StreamStatus.AUTH_FAILED
        self.record_event("AUTH_FAILED", "CRITICAL", f"Authentication rejected ({code}): {msg}", details={"code": code})

    def assert_subscription_invariant(self, *, feed_identity: str, symbols: Sequence[str]) -> Tuple[str, ...]:
        """Prevent reconnect from silently expanding symbols or switching feeds."""
        if str(feed_identity) != self.feed_identity:
            raise ShadowSafetyError(f"Reconnect feed mutation blocked: expected {self.feed_identity!r}, got {feed_identity!r}")
        proposed = tuple(str(s).strip().upper() for s in symbols)
        if proposed != self.locked_symbols:
            raise ShadowConfigError(
                f"Reconnect symbol list mutation blocked: expected {len(self.locked_symbols)} locked symbols, got {proposed!r}"
            )
        return proposed

    def check_clock_skew(self, event_ts_utc: datetime, receive_ts_utc: datetime) -> Tuple[float, bool]:
        """Return (skew_ms, is_warning) where skew_ms = (receive - event) in milliseconds."""
        skew_ms = (receive_ts_utc.astimezone(timezone.utc) - event_ts_utc.astimezone(timezone.utc)).total_seconds() * 1000.0
        warn = abs(skew_ms) > float(self.clock_skew_warn_ms)
        if warn:
            self.clock_skew_warning_count += 1
            self.record_event(
                "CLOCK_SKEW_WARNING",
                "WARN",
                f"Clock delta {skew_ms:.1f}ms exceeds +/-{self.clock_skew_warn_ms}ms threshold",
                details={"skew_ms": round(skew_ms, 2)},
            )
        return skew_ms, warn

    def on_duplicates_suppressed(self, count: int) -> None:
        self.duplicate_suppressed_count += int(count)

    def on_missing_bar(self, symbol: str, bucket_start_utc: datetime, reason: str) -> None:
        self.missing_bar_count += 1
        self.record_event(
            "MISSING_BAR",
            "WARN",
            f"Missing 5m observation for {symbol} at {bucket_start_utc.isoformat()} ({reason})",
            details={"symbol": symbol, "bucket_start_utc": bucket_start_utc.isoformat(), "reason": reason},
        )

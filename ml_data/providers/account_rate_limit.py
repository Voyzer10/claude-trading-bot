"""Account-wide, cross-process Alpaca rate gate (Phase 2.4, Workstream B; closes R1-01).

Problem closed
--------------
``SharedAlpacaRateLimiter`` (``alpaca_rate_limit.py``) is process-local: a thread lock and in-memory grants. The
live price poller (``us_ticker.py`` through root ``alpaca.py``), the dashboard chart, the options helper, the V6
runtime and a historical download run are separate processes that all spend the same Alpaca account quota. Nothing
made them add up.

Model
-----
* One state file per account scope under ``state_dir`` (default ``~/.trading-bot/alpaca_account_limiter`` or
  ``$ALPACA_ACCOUNT_LIMITER_DIR``), guarded by an OS file lock (``_filelock.FileLock``). Every gated request, from any
  process, records its wall-clock grant time there.
* Effective ceiling per ``window_s`` = MIN(owner ceiling, plan limit, server-reported ``X-RateLimit-Limit`` when one
  has been seen). The owner ceiling may not exceed ``ACCOUNT_HARD_MAX_PER_MINUTE`` (100, owner decision 2026-12-09
  "100 RPM"); the plan limit is the documented Basic limit (200/min, PUBLIC_DOCS, not account-verified). A server
  value can only lower the ceiling, never raise it.
* Response adaptation (``observe_response``):
    - ``X-RateLimit-Remaining <= remaining_reserve`` blocks the account until ``X-RateLimit-Reset`` (epoch seconds),
      or for one full window when no usable reset is given;
    - ``Retry-After`` (seconds or HTTP-date) blocks the account for that long;
    - HTTP 429 without either header blocks for an exponential backoff (1, 2, 4 ... capped at 60 s);
    - ``max_consecutive_429`` 429s in a row trip a persistent breaker for ``trip_cooldown_s``: every process refuses
      until it expires or an operator resets it with a reference;
    - any 2xx resets the consecutive-429 count.
* Fail closed: lock timeout, unreadable / foreign / wrong-version state file, wall clock moving backwards by more
  than ``clock_tolerance_s``, a wait longer than ``max_wait_s`` and a tripped breaker all raise
  ``AccountRateLimitError`` subclasses before any request is sent. Unknown limits are never treated as unlimited.

Limits of the model (documented, not hidden): the gate is account-wide only for processes on this machine that
share ``state_dir``. A second machine (for example a deployed server) using the same key is invisible to it; the
server headers (``X-RateLimit-Remaining``) are the only signal of that, and they are honoured.

Clock and sleeper are injectable; tests never sleep for real and never touch the network.
"""
from __future__ import annotations

import email.utils
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

from ._filelock import FileLock, FileLockError, read_state, write_state

ACCOUNT_LIMITER_VERSION = "alpaca-account-gate-1.0.0"
ACCOUNT_HARD_MAX_PER_MINUTE = 100        # owner decision (100 RPM); the pilot brief caps at <= 100 req / 60 s
ALPACA_BASIC_PLAN_PER_MINUTE = 200       # public docs, read 2026-12-08; not account-verified
ALPACA_PLAN_SOURCE = "https://docs.alpaca.markets/docs/about-market-data-api (Basic: 200 calls/min; PUBLIC_DOCS)"
DEFAULT_STATE_DIR_ENV = "ALPACA_ACCOUNT_LIMITER_DIR"


class AccountRateLimitError(RuntimeError):
    """Base: the gate refused; no request may be sent."""


class AccountRateLimitConfigError(AccountRateLimitError):
    pass


class AccountRateLimitStateError(AccountRateLimitError):
    pass


class AccountRateLimitClockError(AccountRateLimitError):
    pass


class AccountRateLimitWaitExceeded(AccountRateLimitError):
    pass


class AccountRateLimitTripped(AccountRateLimitError):
    pass


@dataclass(frozen=True)
class AccountLimitConfig:
    scope: str = "alpaca:default"
    owner_ceiling: int = ACCOUNT_HARD_MAX_PER_MINUTE
    plan_limit: int = ALPACA_BASIC_PLAN_PER_MINUTE
    window_s: float = 60.0
    max_wait_s: float = 90.0
    remaining_reserve: int = 2
    max_consecutive_429: int = 3
    trip_cooldown_s: float = 900.0
    max_backoff_s: float = 60.0
    clock_tolerance_s: float = 5.0
    lock_timeout_s: float = 10.0
    max_server_block_s: float = 3600.0      # a Reset / Retry-After further ahead is treated as malformed (R4)
    plan_source: str = ALPACA_PLAN_SOURCE
    owner_ref: str = "owner decision 2026-12-09: E: drive, 100 RPM"

    def __post_init__(self) -> None:
        if not isinstance(self.scope, str) or not re.fullmatch(r"alpaca:[A-Za-z0-9_.-]{1,64}", self.scope):
            raise AccountRateLimitConfigError("scope must be 'alpaca:<account-label>'")
        for name in ("owner_ceiling", "plan_limit", "max_consecutive_429"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
                raise AccountRateLimitConfigError(f"{name} must be a positive int (unknown limits are not unlimited)")
        if self.owner_ceiling > ACCOUNT_HARD_MAX_PER_MINUTE:
            raise AccountRateLimitConfigError(
                f"owner_ceiling {self.owner_ceiling} exceeds the hard account maximum {ACCOUNT_HARD_MAX_PER_MINUTE}/min")
        if isinstance(self.remaining_reserve, bool) or not isinstance(self.remaining_reserve, int) \
                or self.remaining_reserve < 0:
            raise AccountRateLimitConfigError("remaining_reserve must be an int >= 0")
        if self.window_s != 60.0:
            raise AccountRateLimitConfigError("window_s is fixed at 60 s (ceilings are per minute)")
        for name in ("max_wait_s", "trip_cooldown_s", "max_backoff_s", "lock_timeout_s", "max_server_block_s"):
            if not (getattr(self, name) > 0):
                raise AccountRateLimitConfigError(f"{name} must be > 0")
        if not (0 <= self.clock_tolerance_s <= 60):
            raise AccountRateLimitConfigError("clock_tolerance_s must be in [0, 60]")
        if not self.plan_source.strip() or not self.owner_ref.strip():
            raise AccountRateLimitConfigError("plan_source and owner_ref are required")

    def to_dict(self) -> Dict[str, Any]:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


def _safe_scope(scope: str) -> str:
    return scope.replace(":", "__")


def default_state_dir() -> Path:
    env = os.environ.get(DEFAULT_STATE_DIR_ENV, "").strip()
    return Path(env) if env else Path.home() / ".trading-bot" / "alpaca_account_limiter"


def _parse_retry_after(value: str, now: float) -> Optional[float]:
    v = value.strip()
    try:
        secs = float(v)
        return secs if secs >= 0 and secs == secs and secs != float("inf") else None
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(v)
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None or dt.tzinfo is None:
        return None
    return max(0.0, dt.timestamp() - now)


class AlpacaAccountRateGate:
    """Cross-process gate for one Alpaca account scope."""

    def __init__(self, config: AccountLimitConfig, state_dir: Optional[Path] = None, *,
                 wall_clock: Callable[[], float] = time.time, sleeper: Callable[[float], None] = time.sleep,
                 lock_clock: Callable[[], float] = time.monotonic) -> None:
        if not isinstance(config, AccountLimitConfig):
            raise AccountRateLimitConfigError("an AccountLimitConfig is required")
        self.config = config
        self.state_dir = Path(state_dir) if state_dir is not None else default_state_dir()
        base = _safe_scope(config.scope)
        self.state_path = self.state_dir / f"{base}.gate.json"
        self.lock_path = self.state_dir / f"{base}.gate.lock"
        self._wall, self._sleep, self._lock_clock = wall_clock, sleeper, lock_clock
        self.local_waits: List[float] = []

    # -- state -------------------------------------------------------------------------------------------------
    def _lock(self) -> FileLock:
        return FileLock(self.lock_path, timeout_s=self.config.lock_timeout_s, clock=self._lock_clock,
                        sleeper=self._sleep)

    def _fresh(self) -> Dict[str, Any]:
        return {"version": ACCOUNT_LIMITER_VERSION, "scope": self.config.scope, "grants": [], "blocked_until": 0.0,
                "server_limit": None, "server_limit_seen_at": None, "consecutive_429": 0, "tripped_until": 0.0,
                "trip_reason": None, "total_granted": 0, "total_429": 0, "malformed_headers": 0,
                "last_grant": None, "events": []}

    def _load(self) -> Dict[str, Any]:
        try:
            st = read_state(self.state_path)
        except FileLockError as exc:
            raise AccountRateLimitStateError(str(exc)) from exc
        if st is None:
            return self._fresh()
        if st.get("version") != ACCOUNT_LIMITER_VERSION or st.get("scope") != self.config.scope:
            raise AccountRateLimitStateError(
                f"state file {self.state_path.name} has version/scope {st.get('version')!r}/{st.get('scope')!r}; "
                f"expected {ACCOUNT_LIMITER_VERSION!r}/{self.config.scope!r} (fail closed; operator review needed)")
        grants = st.get("grants")
        if not isinstance(grants, list) or not all(isinstance(g, (int, float)) and not isinstance(g, bool)
                                                   for g in grants):
            raise AccountRateLimitStateError(f"state file {self.state_path.name}: grants malformed")
        for k in ("blocked_until", "tripped_until"):
            if not isinstance(st.get(k), (int, float)) or isinstance(st.get(k), bool):
                raise AccountRateLimitStateError(f"state file {self.state_path.name}: {k} malformed")
        sl = st.get("server_limit")
        if sl is not None and (isinstance(sl, bool) or not isinstance(sl, int) or sl <= 0):
            raise AccountRateLimitStateError(f"state file {self.state_path.name}: server_limit malformed")
        for k in ("consecutive_429", "total_granted", "total_429", "malformed_headers"):
            v = st.get(k, 0)
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise AccountRateLimitStateError(f"state file {self.state_path.name}: {k} malformed")
        lg = st.get("last_grant")
        if lg is not None and (isinstance(lg, bool) or not isinstance(lg, (int, float))):
            raise AccountRateLimitStateError(f"state file {self.state_path.name}: last_grant malformed")
        if not isinstance(st.get("events", []), list):
            raise AccountRateLimitStateError(f"state file {self.state_path.name}: events malformed")
        return st

    def _save(self, st: Dict[str, Any]) -> None:
        st["events"] = st.get("events", [])[-50:]
        try:
            write_state(self.state_path, st)
        except FileLockError as exc:
            raise AccountRateLimitStateError(str(exc)) from exc

    def effective_ceiling(self, st: Mapping[str, Any]) -> int:
        vals = [self.config.owner_ceiling, self.config.plan_limit]
        if st.get("server_limit"):
            vals.append(int(st["server_limit"]))
        return min(vals)

    def _check_clock(self, st: Mapping[str, Any], now: float) -> None:
        last = st.get("last_grant")
        if last is not None and now < float(last) - self.config.clock_tolerance_s:
            raise AccountRateLimitClockError(
                f"wall clock moved backwards by {float(last) - now:.3f}s since the last grant (fail closed)")

    # -- public ------------------------------------------------------------------------------------------------
    def acquire(self, label: str = "") -> float:
        """Take one request slot for the account, sleeping until one is free. Returns seconds waited."""
        waited = 0.0
        while True:
            try:
                with self._lock():
                    st = self._load()
                    now = float(self._wall())
                    self._check_clock(st, now)
                    if float(st["tripped_until"]) > now:
                        raise AccountRateLimitTripped(
                            f"{self.config.scope}: breaker tripped until {st['tripped_until']:.0f} "
                            f"({st.get('trip_reason')}); no request sent")
                    window = self.config.window_s
                    grants = sorted(g for g in st["grants"] if g > now - window)
                    ceiling = self.effective_ceiling(st)
                    slot = max(now, float(st["blocked_until"]))
                    if len(grants) >= ceiling:
                        slot = max(slot, grants[len(grants) - ceiling] + window)
                    if slot <= now:
                        grants.append(now)
                        st["grants"] = grants
                        st["total_granted"] = int(st.get("total_granted", 0)) + 1
                        st["last_grant"] = now
                        self._save(st)
                        if waited:
                            self.local_waits.append(waited)
                        return waited
                    wait = slot - now
            except FileLockError as exc:
                raise AccountRateLimitStateError(f"{self.config.scope}: {exc}") from exc
            if waited + wait > self.config.max_wait_s:
                raise AccountRateLimitWaitExceeded(
                    f"{self.config.scope}: next slot in {wait:.1f}s; total wait would exceed {self.config.max_wait_s}s "
                    f"(fail closed{'; ' + label if label else ''})")
            self._sleep(wait)
            waited += wait

    def observe_response(self, status_code: Optional[int], headers: Optional[Mapping[str, Any]]) -> None:
        """Adapt to the server's view of the account. Called after every response (2xx and errors)."""
        low = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        try:
            with self._lock():
                st = self._load()
                now = float(self._wall())
                ev: Dict[str, Any] = {"t": round(now, 3), "status": status_code}
                lim = low.get("x-ratelimit-limit")
                if lim is not None:
                    try:
                        v = int(lim)
                        if v <= 0:
                            raise ValueError
                        st["server_limit"], st["server_limit_seen_at"] = v, now
                        ev["limit"] = v
                    except ValueError:
                        st["malformed_headers"] = int(st.get("malformed_headers", 0)) + 1
                block_until = float(st["blocked_until"])
                rem_raw, reset_raw = low.get("x-ratelimit-remaining"), low.get("x-ratelimit-reset")
                remaining: Optional[int] = None
                if rem_raw is not None:
                    try:
                        remaining = int(rem_raw)
                        ev["remaining"] = remaining
                    except ValueError:
                        st["malformed_headers"] = int(st.get("malformed_headers", 0)) + 1
                if remaining is not None and remaining <= self.config.remaining_reserve:
                    reset_at: Optional[float] = None
                    if reset_raw is not None:
                        try:
                            reset_at = float(reset_raw)
                            if reset_at != reset_at:
                                reset_at = None
                        except ValueError:
                            st["malformed_headers"] = int(st.get("malformed_headers", 0)) + 1
                    if reset_at is not None and reset_at > now + self.config.max_server_block_s:
                        # e.g. a millisecond epoch: honouring it would lock every entry point for years (R4)
                        st["malformed_headers"] = int(st.get("malformed_headers", 0)) + 1
                        reset_at = None
                    if reset_at is None or reset_at <= now:
                        reset_at = now + self.config.window_s      # no usable reset: one full window
                    block_until = max(block_until, reset_at)
                    ev["blocked_by"] = "remaining"
                ra_raw = low.get("retry-after")
                ra = _parse_retry_after(ra_raw, now) if ra_raw is not None else None
                if ra is not None and ra > self.config.max_server_block_s:
                    ra = None
                    block_until = max(block_until, now + self.config.window_s)
                if ra_raw is not None and ra is None:
                    st["malformed_headers"] = int(st.get("malformed_headers", 0)) + 1
                if ra is not None and ra > 0:
                    block_until = max(block_until, now + ra)
                    ev["blocked_by"] = "retry-after"
                if status_code == 429:
                    st["consecutive_429"] = int(st.get("consecutive_429", 0)) + 1
                    st["total_429"] = int(st.get("total_429", 0)) + 1
                    if block_until <= now:
                        backoff = min(self.config.max_backoff_s, 2.0 ** (st["consecutive_429"] - 1))
                        block_until = now + backoff
                        ev["blocked_by"] = "429-backoff"
                    if st["consecutive_429"] >= self.config.max_consecutive_429:
                        st["tripped_until"] = max(float(st["tripped_until"]), now + self.config.trip_cooldown_s)
                        st["trip_reason"] = f"{st['consecutive_429']} consecutive HTTP 429"
                        ev["tripped"] = True
                elif status_code is not None and 200 <= int(status_code) < 300:
                    st["consecutive_429"] = 0
                st["blocked_until"] = block_until
                st.setdefault("events", []).append(ev)
                self._save(st)
        except FileLockError as exc:
            raise AccountRateLimitStateError(f"{self.config.scope}: {exc}") from exc

    def reset_breaker(self, operator_ref: str) -> None:
        if not isinstance(operator_ref, str) or not operator_ref.strip():
            raise AccountRateLimitConfigError("an operator reference is required to reset the breaker")
        with self._lock():
            st = self._load()
            st["tripped_until"], st["consecutive_429"] = 0.0, 0
            st.setdefault("events", []).append({"t": round(float(self._wall()), 3), "reset_by": operator_ref.strip()})
            st["trip_reason"] = None
            self._save(st)

    def operator_reset(self, operator_ref: str) -> None:
        """Recovery after a fail-closed state (clock regression, wrong block): clears grants, blocks, breaker and the
        clock baseline, then blocks the account for one full window so no burst can exceed the ceiling. Requires an
        operator reference; recorded in the state's event log. An unreadable state file is not repaired here: the
        operator removes it after review."""
        if not isinstance(operator_ref, str) or not operator_ref.strip():
            raise AccountRateLimitConfigError("an operator reference is required for operator_reset")
        with self._lock():
            st = self._load()
            now = float(self._wall())
            st.update(grants=[], blocked_until=now + self.config.window_s, tripped_until=0.0, trip_reason=None,
                      consecutive_429=0, last_grant=None)
            st.setdefault("events", []).append({"t": round(now, 3), "operator_reset_by": operator_ref.strip()})
            self._save(st)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock():
            st = self._load()
        now = float(self._wall())
        return {"version": ACCOUNT_LIMITER_VERSION, "config": self.config.to_dict(),
                "effective_ceiling": self.effective_ceiling(st),
                "in_window": sum(1 for g in st["grants"] if g > now - self.config.window_s),
                "server_limit": st.get("server_limit"), "blocked_until": st["blocked_until"],
                "tripped_until": st["tripped_until"], "consecutive_429": st.get("consecutive_429", 0),
                "total_granted": st.get("total_granted", 0), "total_429": st.get("total_429", 0),
                "malformed_headers": st.get("malformed_headers", 0)}


def default_alpaca_gate(*, scope: str = "alpaca:default", state_dir: Optional[Path] = None) -> AlpacaAccountRateGate:
    """The gate every Alpaca entry point on this machine shares (same scope, same state directory)."""
    return AlpacaAccountRateGate(AccountLimitConfig(scope=scope), state_dir)

"""Shared, provider-wide request budgets (Downloader Readiness V2, section 6).

Model
-----
* A ``RateLimitBudget`` is an explicit, declared request budget for one *scope* (for example one provider account's
  market-data API). It states where the number came from (``LimitSource``). A budget whose limit is UNKNOWN cannot be
  constructed: unknown limits are never treated as unlimited (fail closed).
* A ``SharedRateLimiter`` enforces a budget as a sliding window of ``requests_per_window`` grants per ``window_s``.
  It reserves a slot under a lock and sleeps outside it, so it is safe across threads. Every network request, retry
  and pagination page must call ``acquire()`` at the request site.
* ``penalize(retry_after_s)`` honours a provider's Retry-After (or rate-limit reset) for the whole scope, plus bounded
  jitter from a seeded RNG. A Retry-After above the budget's ``max_retry_after_s`` raises instead of sleeping for an
  unbounded time.
* A ``RateLimiterRegistry`` owns the limiters for one run. The same scope always resolves to the same limiter, so all
  adapter instances of that scope share one budget. Registering a different budget for an existing scope is refused.
  ``close()`` ends the lifecycle: a closed registry's limiters refuse further grants.

Clock and sleeper are injectable, so tests are deterministic and never sleep for real.
"""
from __future__ import annotations

import itertools
import random
import threading
import time
from collections import deque
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Deque, Dict, List, Optional

from .contracts import ProviderPolicyError, RateLimitedError, RateLimitPolicy, canonical_sha256

RATE_LIMIT_MODULE_VERSION = "shared-rate-limit-1.0.0"
_REGISTRY_IDS = itertools.count(1)


class LimitSource(str, Enum):
    ACCOUNT_VERIFIED = "ACCOUNT_VERIFIED"      # measured or confirmed for the owner's account
    PUBLIC_DOCS = "PUBLIC_DOCS"                # provider's public documentation, not account-verified
    OWNER_CONFIGURED = "OWNER_CONFIGURED"      # conservative budget the owner chose below any known limit
    SYNTHETIC_TEST = "SYNTHETIC_TEST"          # fakes only; never valid for a network provider
    UNKNOWN = "UNKNOWN"                        # not allowed: construction fails closed


class RateLimitUnknownError(ProviderPolicyError):
    """The provider limit is unknown; no budget may be assumed."""


@dataclass(frozen=True)
class RateLimitBudget:
    scope: str
    requests_per_window: int
    window_s: float
    limit_source: LimitSource
    source_ref: str
    max_retry_after_s: float = 120.0
    jitter_max_s: float = 0.0
    notes: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.limit_source, LimitSource):
            raise ProviderPolicyError("limit_source must be a LimitSource")
        if self.limit_source is LimitSource.UNKNOWN:
            raise RateLimitUnknownError(f"{self.scope}: provider rate limit is UNKNOWN; refusing to assume any budget")
        if not isinstance(self.scope, str) or not self.scope.strip():
            raise ProviderPolicyError("rate-limit scope is required")
        if isinstance(self.requests_per_window, bool) or not isinstance(self.requests_per_window, int) \
                or self.requests_per_window <= 0:
            raise ProviderPolicyError("requests_per_window must be a positive int")
        if not (self.window_s > 0) or not (self.max_retry_after_s > 0):
            raise ProviderPolicyError("window_s and max_retry_after_s must be > 0")
        if not (0 <= self.jitter_max_s < self.window_s):
            raise ProviderPolicyError("jitter_max_s must be in [0, window_s)")
        if not self.source_ref.strip():
            raise ProviderPolicyError("source_ref is required (where the limit comes from)")

    @classmethod
    def from_policy(cls, scope: str, policy: RateLimitPolicy, *, limit_source: LimitSource, source_ref: str,
                    max_retry_after_s: float = 120.0, jitter_max_s: float = 0.0, notes: str = "") -> "RateLimitBudget":
        return cls(scope=scope, requests_per_window=policy.requests_per_minute, window_s=60.0,
                   limit_source=limit_source, source_ref=source_ref, max_retry_after_s=max_retry_after_s,
                   jitter_max_s=jitter_max_s, notes=notes)

    def to_dict(self) -> Dict[str, Any]:
        return {"scope": self.scope, "requests_per_window": self.requests_per_window, "window_s": self.window_s,
                "limit_source": self.limit_source.value, "source_ref": self.source_ref,
                "max_retry_after_s": self.max_retry_after_s, "jitter_max_s": self.jitter_max_s, "notes": self.notes,
                "module_version": RATE_LIMIT_MODULE_VERSION}

    @property
    def sha256(self) -> str:
        return canonical_sha256(self.to_dict())


class RateLimiterClosedError(ProviderPolicyError):
    """The owning registry was closed; no further grants."""


class SharedRateLimiter:
    """Sliding-window limiter shared by every caller of one scope. Thread-safe; deterministic with injected clock."""

    def __init__(self, budget: RateLimitBudget, *, registry_id: int, clock: Callable[[], float],
                 sleeper: Callable[[float], None], rng: random.Random) -> None:
        self.budget, self.registry_id = budget, registry_id
        self.clock, self.sleeper = clock, sleeper
        self._rng = rng
        self._lock = threading.Lock()
        self._grants: Deque[float] = deque(maxlen=budget.requests_per_window)
        self._blocked_until = float("-inf")
        self._closed = False
        self.granted = 0
        self.total_wait_s = 0.0
        self.penalties: List[Dict[str, float]] = []

    @property
    def scope(self) -> str:
        return self.budget.scope

    def _reserve(self) -> float:
        with self._lock:
            if self._closed:
                raise RateLimiterClosedError(f"{self.scope}: limiter registry is closed")
            now = self.clock()
            slot = max(now, self._blocked_until)
            if len(self._grants) >= self.budget.requests_per_window:
                slot = max(slot, self._grants[0] + self.budget.window_s)
            if self._grants:
                slot = max(slot, self._grants[-1])    # keep reservations ordered
            self._grants.append(slot)
            self.granted += 1
            wait = slot - now
            if wait > 0:
                self.total_wait_s += wait
            return wait

    def acquire(self) -> float:
        """Consume one request from the scope's budget, sleeping until a slot is free. Returns the wait in seconds."""
        wait = self._reserve()
        if wait > 0:
            self.sleeper(wait)
        return wait

    def penalize(self, retry_after_s: float, *, reason: str = "retry-after") -> float:
        """Block the whole scope for ``retry_after_s`` (+ bounded jitter). Refuses unbounded waits (fail closed)."""
        if retry_after_s is None or retry_after_s != retry_after_s or retry_after_s < 0:
            raise ProviderPolicyError(f"{self.scope}: invalid retry_after {retry_after_s!r}")
        if retry_after_s > self.budget.max_retry_after_s:
            raise RateLimitedError(f"{self.scope}: retry-after {retry_after_s}s exceeds the budget's cap "
                                   f"{self.budget.max_retry_after_s}s", retry_after_s=retry_after_s)
        with self._lock:
            jitter = self._rng.uniform(0.0, self.budget.jitter_max_s) if self.budget.jitter_max_s > 0 else 0.0
            until = self.clock() + retry_after_s + jitter
            self._blocked_until = max(self._blocked_until, until)
            self.penalties.append({"retry_after_s": float(retry_after_s), "jitter_s": jitter})
            return retry_after_s + jitter

    def jitter(self) -> float:
        with self._lock:
            return self._rng.uniform(0.0, self.budget.jitter_max_s) if self.budget.jitter_max_s > 0 else 0.0

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            return {"budget": self.budget.to_dict(), "budget_sha256": self.budget.sha256, "granted": self.granted,
                    "total_wait_s": round(self.total_wait_s, 6), "penalties": list(self.penalties),
                    "closed": self._closed}


class RateLimiterRegistry:
    """Owns the shared limiters of one ingestion run (one per scope). Create one per run; close it when the run ends."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic, sleeper: Callable[[float], None] = time.sleep,
                 rng_seed: int = 0) -> None:
        self.registry_id = next(_REGISTRY_IDS)
        self._clock, self._sleeper, self._seed = clock, sleeper, rng_seed
        self._lock = threading.Lock()
        self._limiters: Dict[str, SharedRateLimiter] = {}
        self._closed = False

    def limiter(self, budget: RateLimitBudget) -> SharedRateLimiter:
        with self._lock:
            if self._closed:
                raise RateLimiterClosedError("registry is closed")
            cur = self._limiters.get(budget.scope)
            if cur is not None:
                if cur.budget != budget:
                    raise ProviderPolicyError(f"scope {budget.scope!r} is already registered with a different budget")
                return cur
            rng = random.Random(f"{self._seed}|{budget.scope}")
            lim = SharedRateLimiter(budget, registry_id=self.registry_id, clock=self._clock, sleeper=self._sleeper, rng=rng)
            self._limiters[budget.scope] = lim
            return lim

    def get(self, scope: str) -> SharedRateLimiter:
        with self._lock:
            if scope not in self._limiters:
                raise ProviderPolicyError(f"no budget registered for scope {scope!r} (unknown limits are not unlimited)")
            return self._limiters[scope]

    def owns(self, limiter: Any) -> bool:
        with self._lock:
            return isinstance(limiter, SharedRateLimiter) and self._limiters.get(limiter.scope) is limiter

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            lims = dict(self._limiters)
        return {"closed": self._closed,       # registry_id is process-local, so it stays out of the snapshot
                "scopes": {s: lims[s].stats() for s in sorted(lims)}}

    def close(self) -> None:
        with self._lock:
            self._closed = True
            lims = list(self._limiters.values())
        for lim in lims:
            lim.close()

    @property
    def closed(self) -> bool:
        return self._closed


def require_shared_limiter(provider: Any, registry: Optional[RateLimiterRegistry], *, network_required: bool) -> Optional[SharedRateLimiter]:
    """A network provider must expose a ``rate_limiter`` owned by the run's registry (no unbounded local replacement)."""
    lim = getattr(provider, "rate_limiter", None)
    if not network_required:
        if lim is not None and registry is not None and not registry.owns(lim):
            raise ProviderPolicyError("provider rate_limiter is not owned by this run's registry")
        return lim
    if registry is None:
        raise ProviderPolicyError("network provider requires a RateLimiterRegistry (no unbounded fallback)")
    if not registry.owns(lim):
        raise ProviderPolicyError("network provider must use a SharedRateLimiter from this run's registry")
    return lim

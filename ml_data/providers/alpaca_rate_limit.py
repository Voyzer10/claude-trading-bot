"""Bridge from the existing ``AlpacaDataClient`` limiter hook to the central shared budget (section 6).

``AlpacaDataClient.request`` calls ``rate_limiter.acquire()`` before every attempt (retries included) and
``rate_limiter.update_from_headers(headers)`` after every response; ``get_paginated`` goes through ``request`` for
each page. ``SharedAlpacaRateLimiter`` keeps that interface but delegates the budget to one
``rate_limit.SharedRateLimiter`` scope, so every Alpaca client of a run (bars, assets, any adapter instance) draws from
the same budget. Response headers feed the shared scope:

* ``X-RateLimit-Remaining: 0`` with ``X-RateLimit-Reset`` blocks the scope until the reset time;
* ``Retry-After`` (seconds) blocks the scope for that long.

Both are capped by the budget's ``max_retry_after_s``. The headers arrive with every response, a 200 included, so
the bridge never raises here (that would throw away data already fetched): a larger value blocks the scope for the
cap and is recorded in ``over_cap_waits``. The next request then waits at most the cap; if Alpaca still refuses, the
client's bounded 429 retries end in ``AlpacaRateLimitError``. The wait is never unbounded.

The Alpaca budget below comes from Alpaca's public plan documentation (Basic: 200 requests per minute, read
2026-12-08). It is ``PUBLIC_DOCS``, not account-verified, and it is Alpaca-specific: no other provider may inherit it.
"""
from __future__ import annotations

from typing import Dict, Optional

from ..us.config import AlpacaRateLimiter
from .contracts import ProviderPolicyError
from .rate_limit import LimitSource, RateLimitBudget, SharedRateLimiter

ALPACA_BASIC_DOCS = "https://docs.alpaca.markets/docs/about-market-data-api"


def alpaca_basic_budget(*, account_scope: str = "default", jitter_max_s: float = 0.25,
                        max_retry_after_s: float = 120.0) -> RateLimitBudget:
    """One budget per Alpaca account. Trading-API and market-data calls of the same account share it (conservative:
    whether Alpaca counts them together is not verified, so they are assumed to)."""
    return RateLimitBudget(
        scope=f"alpaca:{account_scope}", requests_per_window=200, window_s=60.0, limit_source=LimitSource.PUBLIC_DOCS,
        source_ref=ALPACA_BASIC_DOCS + " (Basic plan, read 2026-12-08; not account-verified until probe A1)",
        max_retry_after_s=max_retry_after_s, jitter_max_s=jitter_max_s,
        notes="Alpaca-specific; never a default for another provider")


class SharedAlpacaRateLimiter(AlpacaRateLimiter):
    """``AlpacaRateLimiter`` interface, shared-scope budget."""

    def __init__(self, shared: SharedRateLimiter, *, wall_clock) -> None:
        if not isinstance(shared, SharedRateLimiter):
            raise ProviderPolicyError("SharedAlpacaRateLimiter needs a SharedRateLimiter from a RateLimiterRegistry")
        if not shared.scope.startswith("alpaca:"):
            raise ProviderPolicyError(f"scope {shared.scope!r} is not an Alpaca scope")
        super().__init__(requests_per_minute=shared.budget.requests_per_window, clock=shared.clock,
                         wall_clock=wall_clock, sleeper=shared.sleeper)
        self.shared = shared
        self.over_cap_waits: list = []

    def acquire(self) -> float:      # type: ignore[override]
        return self.shared.acquire()

    def update_from_headers(self, headers: Dict[str, str]) -> None:
        super().update_from_headers(headers)
        low = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        wait: Optional[float] = None
        ra = low.get("retry-after")
        if ra is not None:
            try:
                wait = max(0.0, float(ra))
            except ValueError:
                wait = None     # HTTP-date form is not parsed: the reset header / backoff still apply
        if self._remaining is not None and self._remaining <= 0 and self._reset_epoch is not None:
            reset_wait = max(0.0, self._reset_epoch - self._wall_clock())
            wait = reset_wait if wait is None else max(wait, reset_wait)
        if wait is not None and wait > 0:
            cap = self.shared.budget.max_retry_after_s
            if wait > cap:
                self.over_cap_waits.append(wait)
                wait = cap
            self.shared.penalize(wait, reason="alpaca-headers")

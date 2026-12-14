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

from typing import Any, Dict, Optional

from ..us.config import AlpacaRateLimiter
from .account_rate_limit import AccountRateLimitError, AlpacaAccountRateGate
from .contracts import ProviderPolicyError, RateLimitedError
from .request_budget import PersistentRequestBudget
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

    def __init__(self, shared: SharedRateLimiter, *, wall_clock, account_gate: Any = None,
                 request_budget: Any = None) -> None:
        if account_gate is not None and not isinstance(account_gate, AlpacaAccountRateGate):
            raise ProviderPolicyError("account_gate must be an AlpacaAccountRateGate")
        if request_budget is not None and not isinstance(request_budget, PersistentRequestBudget):
            raise ProviderPolicyError("request_budget must be a PersistentRequestBudget")
        if not isinstance(shared, SharedRateLimiter):
            raise ProviderPolicyError("SharedAlpacaRateLimiter needs a SharedRateLimiter from a RateLimiterRegistry")
        if not shared.scope.startswith("alpaca:"):
            raise ProviderPolicyError(f"scope {shared.scope!r} is not an Alpaca scope")
        super().__init__(requests_per_minute=shared.budget.requests_per_window, clock=shared.clock,
                         wall_clock=wall_clock, sleeper=shared.sleeper)
        self.shared = shared
        self.account_gate = account_gate
        self.request_budget = request_budget
        self.over_cap_waits: list = []

    def acquire(self) -> float:      # type: ignore[override]
        """Per HTTP attempt: the cross-process account gate first (a refusal sends nothing and costs no budget), then
        the persistent budget (counted before the send, so a crash after the send still counts), then the in-process
        shared scope. Any refusal raises before a request exists."""
        waited = 0.0
        if self.account_gate is not None:
            try:
                waited += self.account_gate.acquire(label=self.shared.scope)
            except AccountRateLimitError as exc:
                raise RateLimitedError(f"account gate refused: {exc}") from exc
        if self.request_budget is not None:
            self.request_budget.consume("alpaca_http_attempt", self.shared.scope)
        return waited + self.shared.acquire()

    def observe_status(self, status_code: int, headers: Optional[Dict[str, str]] = None) -> None:
        """Feeds status-aware adaptation (429 backoff, breaker) to the account gate."""
        if self.account_gate is not None:
            try:
                self.account_gate.observe_response(status_code, headers or {})
            except AccountRateLimitError as exc:
                raise RateLimitedError(f"account gate state error: {exc}") from exc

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

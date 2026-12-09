"""Provider-independent rate limiting, retry classification, pagination and time chunking (deterministic, offline)."""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, List, Optional, Sequence, Set, Tuple, TypeVar

from .contracts import (
    PaginationIncompleteError,
    PermanentProviderError,
    ProviderError,
    RateLimitedError,
    RateLimitPolicy,
    RequestValidationError,
    TransientProviderError,
    EntitlementError,
    MalformedResponseError,
)

T = TypeVar("T")


class RateLimiter:
    """Legacy per-instance minimum-interval limiter (requests_per_minute) with injectable clock and sleeper.

    It is not shared across adapter instances, so no provider adapter may use it as its budget: network adapters
    use ``rate_limit.SharedRateLimiter`` from the run's ``RateLimiterRegistry`` (enforced by
    ``rate_limit.require_shared_limiter``). Kept for backward compatibility of its unit test only.
    """

    def __init__(self, policy: RateLimitPolicy, *, clock: Callable[[], float] = time.monotonic,
                 sleeper: Callable[[float], None] = time.sleep) -> None:
        self._gap = 60.0 / policy.requests_per_minute
        self._clock, self._sleep = clock, sleeper
        self._last: Optional[float] = None
        self.waits: List[float] = []

    def acquire(self) -> None:
        now = self._clock()
        if self._last is not None:
            wait = self._last + self._gap - now
            if wait > 0:
                self.waits.append(wait)
                self._sleep(wait)
                now = self._last + self._gap
        self._last = now


def classify_http_status(status: int, message: str = "") -> Optional[ProviderError]:
    """Map an HTTP status to the provider error taxonomy (None for 2xx)."""
    if 200 <= status < 300:
        return None
    if status == 429:
        return RateLimitedError(f"HTTP 429 {message}".strip())
    if status in (401, 403):
        return EntitlementError(f"HTTP {status} {message}".strip())
    if status in (400, 404, 422):
        return RequestValidationError(f"HTTP {status} {message}".strip())
    if status >= 500 or status == 408:
        return TransientProviderError(f"HTTP {status} {message}".strip())
    return PermanentProviderError(f"HTTP {status} {message}".strip())


def backoff_delay(policy: RateLimitPolicy, attempt: int) -> float:
    return min(policy.max_backoff_s, policy.base_backoff_s * (2 ** attempt))


def call_with_retries(fn: Callable[[], T], policy: RateLimitPolicy, *, sleeper: Callable[[float], None] = time.sleep,
                      on_retry: Optional[Callable[[int, ProviderError], None]] = None, limiter: Any = None) -> T:
    """Retry only retryable ProviderErrors (rate limit / transient), deterministic exponential backoff.

    Budget accounting happens at the request site: every attempt and page calls the provider's shared limiter
    ``acquire()``. When ``limiter`` (a ``rate_limit.SharedRateLimiter``) is given, a RateLimitedError's Retry-After
    hint blocks the whole scope through ``limiter.penalize`` and the backoff gets the limiter's bounded jitter.
    """
    attempt = 0
    while True:
        try:
            return fn()
        except ProviderError as exc:
            if not exc.retryable or attempt >= policy.max_retries:
                raise
            if on_retry:
                on_retry(attempt, exc)
            ra = getattr(exc, "retry_after_s", None)
            if limiter is not None and ra is not None:
                limiter.penalize(float(ra))        # scope-wide; the next acquire() waits for it
            delay = backoff_delay(policy, attempt) + (limiter.jitter() if limiter is not None else 0.0)
            sleeper(delay)
            attempt += 1


@dataclass(frozen=True)
class PageOutcome:
    items: Tuple[Any, ...]
    pages_fetched: int
    complete: bool
    last_token: Optional[str]


def paginate(fetch_page: Callable[[Optional[str]], Tuple[Sequence[Any], Optional[str]]], *, max_pages: int,
             raise_on_incomplete: bool = True) -> PageOutcome:
    """Follow page tokens; repeated tokens always raise; hitting max_pages raises unless explicitly tolerated."""
    if max_pages <= 0:
        raise RequestValidationError("max_pages must be > 0")
    items: List[Any] = []
    seen: Set[str] = set()
    token: Optional[str] = None
    for n in range(1, max_pages + 1):
        page, nxt = fetch_page(token)
        if not isinstance(page, (list, tuple)):
            raise MalformedResponseError("page items must be a sequence")
        items.extend(page)
        if not nxt:
            return PageOutcome(tuple(items), n, True, None)
        if nxt in seen:
            raise PaginationIncompleteError(f"repeated page token {nxt!r} after {n} pages")
        seen.add(nxt)
        token = nxt
    if raise_on_incomplete:
        raise PaginationIncompleteError(f"max_pages={max_pages} reached with token {token!r}")
    return PageOutcome(tuple(items), max_pages, False, token)


def plan_time_chunks(start_utc: datetime, end_utc: datetime, chunk: timedelta) -> List[Tuple[datetime, datetime]]:
    """Contiguous half-open chunks covering [start, end) exactly."""
    if chunk <= timedelta(0) or end_utc <= start_utc:
        raise RequestValidationError("invalid chunk plan")
    out, cur = [], start_utc
    while cur < end_utc:
        nxt = min(cur + chunk, end_utc)
        out.append((cur, nxt))
        cur = nxt
    return out

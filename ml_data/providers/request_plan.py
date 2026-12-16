"""Deterministic request plan for the bounded Alpaca pilot (Phase 2.4, Workstream C; closes R2-05, R2-06 with
``request_budget``; R1-02/R1-07/R2-17 at plan level).

Chunking rule (declared, deterministic)
---------------------------------------
* One HTTP request series per (symbol, window): a single-symbol ``/v2/stocks/bars`` request covering the whole
  half-open window ``[start_utc, end_utc)``. Ingestion uses ``chunk = end_utc - start_utc`` so the resumable fetcher
  produces exactly one chunk per (symbol, window); DQ is evaluated per window (61 / 9 sessions for the pilot), not per
  month, so one missing session cannot by itself push a sub-month chunk over the 5 % threshold.
* Order: windows by start, then symbols ascending. Chunk id = ``<window_id>:<symbol>``.
* Expected regular bars per chunk = sum over calendar sessions of (regular session length / timeframe) from the
  verified exchange calendar (early closes included). Alpaca also returns pre/post-market bars, so pages are sized
  from the extended-hours upper bound (``extended_hours_bounds``: 04:00-20:00 ET, early-close aware): expected pages =
  ceil(max_bars / min(page_limit, OBSERVED_MIN_BARS_PER_PAGE)); page cap = expected pages + 1; reaching the cap is
  ``PaginationIncompleteError`` (fail closed), never a silent truncation.
* Plan v1.1.0 (owner pilot run 2026-12-15): Alpaca returned far fewer bars per page than ``limit=10000``
  (ABBV 2016 Q1: 5,260 SIP 5m bars over 3 pages), so v1.0.0's 10,000-bars-per-page sizing capped AAPL and FB 2016 Q1
  at 3 pages and both chunks failed closed with ``PAGINATION_INCOMPLETE``. Pages are now sized from a conservative
  observed minimum of ``OBSERVED_MIN_BARS_PER_PAGE`` bars per page.
* Worst case per chunk = page cap x (max_retries + 1) HTTP attempts. The plan is refused unless the sum of worst cases
  over all chunks fits the hard request budget (<= ``MAX_HTTP_REQUESTS`` = 150). The persistent budget still counts
  every real attempt; the plan proves the bound before the first request.
* Every window carries an explicit ``asof`` New York date inside the half-open window (< 2026-01-01); requests are
  built with ``require_asof=True``. No wall-clock default exists anywhere in the plan.
* Symbols: 1..6, unique, normalized; a placeholder (``UNFILLED``/``OPEN``/``TBD``) is refused.

The plan hash (canonical SHA-256 of its dict) is recorded in the run manifest by the operator runbook.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Sequence, Tuple
from zoneinfo import ZoneInfo

from .contracts import CANONICAL_TIMEFRAMES, BarsRequest, RequestValidationError, canonical_sha256, require_utc
from .policy import DEVELOPMENT_CUTOFF_UTC
from .request_budget import MAX_HTTP_REQUESTS
from .symbols import normalize_symbol

UTC = timezone.utc
_NY = ZoneInfo("America/New_York")
REQUEST_PLAN_VERSION = "alpaca-pilot-request-plan-1.1.0"
PILOT_MAX_SYMBOLS = 6
ALPACA_PAGE_LIMIT = 10_000
# Conservative bars-per-page used for page sizing; the provider returns fewer than ``limit`` per page in practice
# (owner pilot 2026-12-15: ABBV 2016 Q1, 5,260 bars over 3 pages, i.e. >= ~1,750 per full page).
OBSERVED_MIN_BARS_PER_PAGE = 1_500
_PLACEHOLDERS = ("UNFILLED", "OPEN", "TBD", "TODO", "NONE", "NULL")


class PlanError(RequestValidationError):
    pass


class PlanExceedsBudgetError(PlanError):
    pass


@dataclass(frozen=True)
class PilotWindow:
    window_id: str
    start_utc: datetime
    end_utc: datetime
    asof: date

    def __post_init__(self) -> None:
        s, e = require_utc(self.start_utc, "start_utc"), require_utc(self.end_utc, "end_utc")
        if not self.window_id or not self.window_id.replace("_", "").isalnum():
            raise PlanError("window_id must be alphanumeric/underscore")
        if e <= s:
            raise PlanError(f"{self.window_id}: end must be after start")
        if e > DEVELOPMENT_CUTOFF_UTC:
            raise PlanError(f"{self.window_id}: window reaches the sealed 2026+ partition")
        if isinstance(self.asof, datetime) or not isinstance(self.asof, date):
            raise PlanError(f"{self.window_id}: asof must be an explicit datetime.date")
        first_ny = s.astimezone(_NY).date()
        last_ny = (e - timedelta(microseconds=1)).astimezone(_NY).date()     # half-open end (R4)
        if not (first_ny <= self.asof <= last_ny):
            raise PlanError(f"{self.window_id}: asof {self.asof} must be a New York date inside the window "
                            f"[{first_ny}, {last_ny}]")
        if self.asof >= DEVELOPMENT_CUTOFF_UTC.date():
            raise PlanError(f"{self.window_id}: asof {self.asof} is in the sealed 2026+ partition")

    def to_dict(self) -> Dict[str, Any]:
        return {"window_id": self.window_id, "start_utc": self.start_utc.isoformat(), "end_utc": self.end_utc.isoformat(),
                "asof": self.asof.isoformat()}


@dataclass(frozen=True)
class PlannedChunk:
    chunk_id: str
    symbol: str
    window: PilotWindow
    sessions: int
    expected_bars: int          # regular-session slots (DQ denominator)
    max_bars: int               # extended-hours upper bound (page sizing)
    expected_pages: int
    page_cap: int
    attempts_per_page: int

    @property
    def worst_case_requests(self) -> int:
        return self.page_cap * self.attempts_per_page

    def bars_request(self, *, timeframe: str, feed: str, adjustment: str) -> BarsRequest:
        return BarsRequest(symbols=(self.symbol,), timeframe=timeframe, start_utc=self.window.start_utc,
                           end_utc=self.window.end_utc, feed=feed, adjustment=adjustment, asof=self.window.asof,
                           require_asof=True)

    def to_dict(self) -> Dict[str, Any]:
        return {"chunk_id": self.chunk_id, "symbol": self.symbol, "window": self.window.to_dict(),
                "sessions": self.sessions, "expected_bars": self.expected_bars, "max_bars": self.max_bars,
                "expected_pages": self.expected_pages,
                "page_cap": self.page_cap, "attempts_per_page": self.attempts_per_page,
                "worst_case_requests": self.worst_case_requests}


@dataclass(frozen=True)
class PilotRequestPlan:
    timeframe: str
    feed: str
    adjustment: str
    calendar_id: str
    max_retries: int
    budget: int
    chunks: Tuple[PlannedChunk, ...]
    version: str = field(default=REQUEST_PLAN_VERSION)

    @property
    def expected_requests(self) -> int:
        return sum(c.expected_pages for c in self.chunks)

    @property
    def worst_case_requests(self) -> int:
        return sum(c.worst_case_requests for c in self.chunks)

    def chunk_span(self, chunk: PlannedChunk) -> timedelta:
        """The ``chunk`` argument for ``IngestionRun.execute``: one fetcher chunk per (symbol, window)."""
        return chunk.window.end_utc - chunk.window.start_utc

    def to_dict(self) -> Dict[str, Any]:
        return {"version": self.version, "timeframe": self.timeframe, "feed": self.feed, "adjustment": self.adjustment,
                "calendar_id": self.calendar_id, "max_retries": self.max_retries, "budget": self.budget,
                "expected_requests": self.expected_requests, "worst_case_requests": self.worst_case_requests,
                "chunks": [c.to_dict() for c in self.chunks]}

    @property
    def sha256(self) -> str:
        return canonical_sha256(self.to_dict())


def count_session_slots(calendar: Any, start_utc: datetime, end_utc: datetime, step: timedelta) -> Tuple[int, int, int]:
    """(sessions, regular-session bar slots, extended-hours bar slots) inside [start, end) from a verified calendar
    (``session_bounds`` / ``extended_hours_bounds``)."""
    sessions = slots = ext = 0
    d = (start_utc - timedelta(days=1)).date()
    last = (end_utc + timedelta(days=1)).date()
    while d <= last:
        b = calendar.session_bounds(d, require_verified=True)
        if b is not None:
            o, c = b[0].astimezone(UTC), b[1].astimezone(UTC)
            lo, hi = max(o, start_utc), min(c, end_utc)
            if hi > lo:
                sessions += 1
                slots += int((hi - lo) // step)
            x = calendar.extended_hours_bounds(d, require_verified=True)
            xo, xc = x[0].astimezone(UTC), x[3].astimezone(UTC)
            xlo, xhi = max(xo, start_utc), min(xc, end_utc)
            if xhi > xlo:
                ext += int((xhi - xlo) // step)
        d += timedelta(days=1)
    return sessions, slots, ext


def build_pilot_plan(symbols: Sequence[str], windows: Sequence[PilotWindow], *, calendar: Any, calendar_id: str,
                     timeframe: str = "5m", feed: str = "sip", adjustment: str = "raw", max_retries: int = 2,
                     page_limit: int = ALPACA_PAGE_LIMIT, budget: int = MAX_HTTP_REQUESTS) -> PilotRequestPlan:
    if timeframe not in CANONICAL_TIMEFRAMES:
        raise PlanError(f"unknown timeframe {timeframe!r}")
    if not feed:
        raise PlanError("feed is required")
    if isinstance(budget, bool) or not isinstance(budget, int) or not (1 <= budget <= MAX_HTTP_REQUESTS):
        raise PlanError(f"budget must be in [1, {MAX_HTTP_REQUESTS}]")
    if isinstance(max_retries, bool) or not isinstance(max_retries, int) or not (0 <= max_retries <= 5):
        raise PlanError("max_retries must be an int in [0, 5]")
    if not (1 <= page_limit <= ALPACA_PAGE_LIMIT):
        raise PlanError(f"page_limit must be in [1, {ALPACA_PAGE_LIMIT}]")
    syms: List[str] = []
    for s in symbols:
        if not isinstance(s, str) or s.strip().upper() in _PLACEHOLDERS or not s.strip():
            raise PlanError(f"symbol slot {s!r} is a placeholder or empty: an unfilled slot stays out of the plan")
        syms.append(normalize_symbol(s))
    if not (1 <= len(syms) <= PILOT_MAX_SYMBOLS):
        raise PlanError(f"pilot takes 1..{PILOT_MAX_SYMBOLS} symbols, got {len(syms)}")
    if len(set(syms)) != len(syms):
        raise PlanError("duplicate symbols")
    if not windows:
        raise PlanError("at least one window is required")
    ws = sorted(windows, key=lambda w: w.start_utc)
    if len({w.window_id for w in ws}) != len(ws):
        raise PlanError("duplicate window ids")
    for a, b in zip(ws, ws[1:]):
        if b.start_utc < a.end_utc:
            raise PlanError(f"windows {a.window_id} and {b.window_id} overlap")
    step = CANONICAL_TIMEFRAMES[timeframe]
    chunks: List[PlannedChunk] = []
    for w in ws:
        sessions, slots, ext = count_session_slots(calendar, w.start_utc, w.end_utc, step)
        if sessions == 0:
            raise PlanError(f"{w.window_id}: no trading sessions in the window")
        pages = max(1, math.ceil(max(slots, ext) / min(page_limit, OBSERVED_MIN_BARS_PER_PAGE)))
        for s in sorted(syms):
            chunks.append(PlannedChunk(chunk_id=f"{w.window_id}:{s}", symbol=s, window=w, sessions=sessions,
                                       expected_bars=slots, max_bars=max(slots, ext), expected_pages=pages,
                                       page_cap=pages + 1,
                                       attempts_per_page=max_retries + 1))
    plan = PilotRequestPlan(timeframe=timeframe, feed=feed, adjustment=adjustment, calendar_id=calendar_id,
                            max_retries=max_retries, budget=budget, chunks=tuple(chunks))
    if plan.worst_case_requests > budget:
        raise PlanExceedsBudgetError(
            f"worst case {plan.worst_case_requests} HTTP requests exceeds the budget {budget} "
            f"({len(chunks)} chunks); narrow the plan")
    return plan


def phase2_4_pilot_windows() -> Tuple[PilotWindow, PilotWindow]:
    """The two windows of the Phase 2.4 bounded pilot specification (doc 12). asof = last session date."""
    return (PilotWindow("W1_2016Q1", datetime(2016, 1, 1, 5, tzinfo=UTC), datetime(2016, 4, 1, 4, tzinfo=UTC),
                        date(2016, 3, 31)),
            PilotWindow("W2_2017NOV", datetime(2017, 11, 20, 5, tzinfo=UTC), datetime(2017, 12, 2, 5, tzinfo=UTC),
                        date(2017, 12, 1)))

"""Deterministic in-memory fake providers for offline tests (no network, no files, no randomness).

Bars are generated only for verified regular-session timestamps of the requested exchange calendar. Prices are a
pure function of (seed, symbol, timestamp), so identical requests always return identical bars. The fakes can
simulate pagination (``page_size`` / ``max_pages``), missing bars, no-trade periods (zero-volume flat bars),
provider faults for retry tests, and unsupported feeds/timeframes (through the same fail-closed policy checks as
real adapters).
"""
from __future__ import annotations

import hashlib
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .contracts import (
    CANONICAL_TIMEFRAMES,
    BarsRequest,
    BarsResult,
    CapabilityDeclaration,
    CorporateAction,
    DataKind,
    EntitlementStatus,
    LatencyMode,
    LicenceTerms,
    ListingEvent,
    ProviderBar,
    ProviderDescriptor,
    ProviderError,
    RateLimitPolicy,
    RequestValidationError,
    SecurityRecord,
    StorageRights,
    Support,
)
from .policy import authorize_bars_request, authorize_date_range
from .transport import paginate

UTC = timezone.utc
FAKE_ADAPTER_VERSION = "fake-provider-1.1.0"
FAKE_TIMEFRAMES = ("1m", "5m", "15m", "1h")


def fake_descriptor(*, provider_id: str = "fake", coverage_start: Optional[date] = date(2016, 1, 1),
                    storage: StorageRights = StorageRights.NOT_CONFIRMED, is_paid: bool = False,
                    entitlement: EntitlementStatus = EntitlementStatus.CONFIRMED,
                    owner_confirmation_ref: Optional[str] = None,
                    timeframes: Tuple[str, ...] = FAKE_TIMEFRAMES, feeds: Tuple[str, ...] = ("synthetic",),
                    asof_support: Support = Support.SUPPORTED) -> ProviderDescriptor:
    common = dict(coverage_start=coverage_start, entitlement=entitlement, source="synthetic",
                  latency_mode=LatencyMode.HISTORICAL_ONLY, pagination="synthetic page tokens",
                  point_in_time=Support.SUPPORTED, delisted_coverage=Support.SUPPORTED,
                  asof_support=asof_support,
                  known_limitations=("synthetic data; no market meaning",))
    return ProviderDescriptor(
        provider_id=provider_id, adapter_version=FAKE_ADAPTER_VERSION, plan="TEST", is_paid=is_paid, network_required=False,
        capabilities=(
            CapabilityDeclaration(kind=DataKind.BARS, coverage_end_lag=timedelta(minutes=15), timeframes=timeframes,
                                  feeds=feeds, adjustments=("raw",), exchanges=("XNYS", "XNAS"), **common),  # type: ignore[arg-type]
            CapabilityDeclaration(kind=DataKind.SECURITY_METADATA, coverage_end_lag=timedelta(0), **common),  # type: ignore[arg-type]
            CapabilityDeclaration(kind=DataKind.LISTING_HISTORY, coverage_end_lag=timedelta(0), **common),  # type: ignore[arg-type]
            CapabilityDeclaration(kind=DataKind.CORPORATE_ACTIONS, coverage_end_lag=timedelta(0), **common),  # type: ignore[arg-type]
        ),
        licence=LicenceTerms(storage_rights=storage, redistribution_allowed=False, terms_source="synthetic test fixture",
                             terms_verified_on=None, owner_confirmation_ref=owner_confirmation_ref),
        rate_limit=RateLimitPolicy(requests_per_minute=600, max_retries=3, base_backoff_s=0.01, max_backoff_s=0.1),
    )


def _px(seed: int, symbol: str, ts: datetime) -> Decimal:
    h = int(hashlib.sha256(f"{seed}|{symbol}|{ts.isoformat()}".encode()).hexdigest()[:8], 16)
    return Decimal(100) + Decimal(h % 2000) / Decimal(100)


def regular_session_starts(exchange: str, day: date, step: timedelta) -> List[datetime]:
    from ..calendars.us_equity import USEquityCalendarAdapter

    b = USEquityCalendarAdapter(calendar_id=exchange).inner.session_bounds(day, require_verified=True)
    if b is None:
        return []
    o, c = b[0].astimezone(UTC), b[1].astimezone(UTC)
    out, t = [], o
    while t + step <= c:
        out.append(t)
        t += step
    return out


class FakeBarsProvider:
    """Deterministic synthetic bars with fault injection, missing bars, no-trade bars and simulated pagination."""

    def __init__(self, *, descriptor: Optional[ProviderDescriptor] = None, seed: int = 7, exchange: str = "XNYS",
                 now_utc: datetime = datetime(2026, 12, 8, tzinfo=UTC), faults: Sequence[ProviderError] = (),
                 missing: Iterable[Tuple[str, datetime]] = (), no_trade: Iterable[Tuple[str, datetime]] = (),
                 incomplete: bool = False, page_size: Optional[int] = None, max_pages: int = 10_000,
                 rate_limiter: Any = None,
                 symbol_mappings: Sequence[Tuple[str, Optional[date], Optional[date], str]] = ()) -> None:
        self._d = descriptor or fake_descriptor()
        # Optional rate_limit.SharedRateLimiter: when set, every call and every page consumes the shared budget,
        # exactly as a network adapter must (synthetic requests count like real ones, including failed attempts).
        self.rate_limiter = rate_limiter
        self.seed, self.exchange, self.now_utc = seed, exchange, now_utc
        self._faults: List[ProviderError] = list(faults)
        self._missing: Set[Tuple[str, datetime]] = set(missing)
        self._no_trade: Set[Tuple[str, datetime]] = set(no_trade)
        self._incomplete = incomplete
        self.page_size, self.max_pages = page_size, max_pages
        self._symbol_mappings = tuple(symbol_mappings)
        self.calls = 0
        self.page_requests = 0

    def _resolve_series_key(self, symbol: str, asof: Optional[date]) -> Optional[str]:
        if not self._symbol_mappings:
            return symbol
        if asof is None:
            raise RequestValidationError("explicit asof date is required when historical symbol_mappings are configured")
        matches = [entity for sym, s, e, entity in self._symbol_mappings
                   if sym == symbol and (s is None or s <= asof) and (e is None or asof < e)]
        if len(matches) > 1:
            raise RequestValidationError(f"ambiguous historical mapping for {symbol!r} at asof={asof.isoformat()}")
        return matches[0] if matches else None

    @property
    def descriptor(self) -> ProviderDescriptor:
        return self._d

    def _all_rows(self, request: BarsRequest) -> List[ProviderBar]:
        step = CANONICAL_TIMEFRAMES[request.timeframe]
        rows: List[ProviderBar] = []
        for sym in request.symbols:
            series_key = self._resolve_series_key(sym, request.asof)
            if series_key is None:
                continue
            prev_close: Optional[Decimal] = None
            d = request.start_utc.date() - timedelta(days=1)
            while d <= request.end_utc.date():
                for t in regular_session_starts(self.exchange, d, step):
                    if not (request.start_utc <= t < request.end_utc) or (sym, t) in self._missing:
                        continue
                    if (sym, t) in self._no_trade and prev_close is not None:
                        o = h = lo = c = prev_close
                        vol = Decimal(0)
                    else:
                        o, c = _px(self.seed, series_key, t), _px(self.seed, series_key, t + step)
                        h, lo, vol = max(o, c) + Decimal("0.05"), min(o, c) - Decimal("0.05"), Decimal(1000)
                    rec_sym = f"{sym}:{series_key}" if series_key != sym else sym
                    rows.append(ProviderBar(symbol=sym, timeframe=request.timeframe, start_utc=t, end_utc=t + step,
                                            open=o, high=h, low=lo, close=c, volume=vol, provider_id=self._d.provider_id,
                                            feed=request.feed, adjustment=request.adjustment,
                                            source_record_id=f"fake:{rec_sym}:{request.timeframe}:{t.isoformat()}",
                                            asof=request.asof))
                    prev_close = c
                d += timedelta(days=1)
        return rows

    def _acquire(self) -> None:
        if self.rate_limiter is not None:
            self.rate_limiter.acquire()

    def fetch_bars(self, request: BarsRequest) -> BarsResult:
        self.calls += 1
        authorize_bars_request(self._d, request, now_utc=self.now_utc)
        if self.page_size is None:
            self._acquire()            # one request
        if self._faults:
            if self.page_size is not None:
                self._acquire()        # the failed first-page request still consumed budget
            raise self._faults.pop(0)
        rows = self._all_rows(request)
        pages_fetched = 1
        if self.page_size is not None:
            size = self.page_size

            def page(token: Optional[str]) -> Tuple[Sequence[ProviderBar], Optional[str]]:
                self._acquire()        # one request per page
                self.page_requests += 1
                i = int(token or 0)
                nxt = i + size
                return rows[i:nxt], (str(nxt) if nxt < len(rows) else None)
            out = paginate(page, max_pages=self.max_pages)   # raises PaginationIncompleteError at the page cap
            rows, pages_fetched = list(out.items), out.pages_fetched
        by_sym: Dict[str, List[ProviderBar]] = {s: [] for s in request.symbols}
        for b in rows:
            by_sym[b.symbol].append(b)
        notes = (f"asof={request.asof.isoformat()}",) if request.asof is not None else ()
        return BarsResult(provider_id=self._d.provider_id, request=request,
                          bars_by_symbol={s: tuple(v) for s, v in by_sym.items()}, pages_fetched=pages_fetched,
                          pagination_complete=not self._incomplete, descriptor_sha256=self._d.sha256,
                          adapter_version=self._d.adapter_version, notes=notes, asof=request.asof)


class FakeSecurityMetadataProvider:
    def __init__(self, records: Sequence[Mapping[str, str]], *, descriptor: Optional[ProviderDescriptor] = None,
                 as_of_utc: datetime = datetime(2025, 12, 31, tzinfo=UTC)) -> None:
        self._d = descriptor or fake_descriptor()
        self._records = tuple(records)
        self.as_of_utc = as_of_utc

    @property
    def descriptor(self) -> ProviderDescriptor:
        return self._d

    def list_securities(self) -> Tuple[SecurityRecord, ...]:
        self._d.capability(DataKind.SECURITY_METADATA)
        return tuple(SecurityRecord(symbol=r["symbol"], name=r.get("name", ""), exchange_mic=r["exchange_mic"],
                                    security_class=r.get("security_class", "us_equity"), status=r.get("status", "ACTIVE"),
                                    provider_id=self._d.provider_id, provider_asset_id=r.get("id", r["symbol"]),
                                    as_of_utc=self.as_of_utc) for r in self._records)


class FakeReferenceProvider:
    """Listing history and corporate actions from fixed in-memory records, filtered by date range."""

    def __init__(self, *, listings: Sequence[ListingEvent] = (), actions: Sequence[CorporateAction] = (),
                 descriptor: Optional[ProviderDescriptor] = None, now_utc: datetime = datetime(2026, 12, 8, tzinfo=UTC)) -> None:
        self._d = descriptor or fake_descriptor()
        self._listings, self._actions, self.now_utc = tuple(listings), tuple(actions), now_utc

    @property
    def descriptor(self) -> ProviderDescriptor:
        return self._d

    def fetch_listing_history(self, *, start: date, end: date) -> Tuple[ListingEvent, ...]:
        authorize_date_range(self._d, DataKind.LISTING_HISTORY, start, end, now_utc=self.now_utc)
        return tuple(sorted((e for e in self._listings if start <= e.effective_date <= end),
                            key=lambda e: (e.effective_date, e.symbol, e.event_type)))

    def fetch_corporate_actions(self, symbols: Tuple[str, ...], *, start: date, end: date) -> Tuple[CorporateAction, ...]:
        authorize_date_range(self._d, DataKind.CORPORATE_ACTIONS, start, end, now_utc=self.now_utc)
        wanted = set(symbols)
        return tuple(sorted((a for a in self._actions if a.symbol in wanted and start <= a.ex_date <= end),
                            key=lambda a: (a.ex_date, a.symbol, a.action_type)))


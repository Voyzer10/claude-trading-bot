"""Deterministic in-memory fake providers for offline tests (no network, no files, no randomness).

Bars are generated only for verified regular-session timestamps of the requested exchange calendar. Prices are a
pure function of (seed, symbol, timestamp), so identical requests always return identical bars.
"""
from __future__ import annotations

import hashlib
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .contracts import (
    CANONICAL_TIMEFRAMES,
    BarsRequest,
    BarsResult,
    CapabilityDeclaration,
    DataKind,
    EntitlementStatus,
    LicenceTerms,
    ProviderBar,
    ProviderDescriptor,
    ProviderError,
    RateLimitPolicy,
    SecurityRecord,
    StorageRights,
)
from .policy import authorize_bars_request

UTC = timezone.utc
FAKE_ADAPTER_VERSION = "fake-provider-1.0.0"


def fake_descriptor(*, provider_id: str = "fake", coverage_start: date = date(2016, 1, 1),
                    storage: StorageRights = StorageRights.NOT_CONFIRMED, is_paid: bool = False,
                    entitlement: EntitlementStatus = EntitlementStatus.CONFIRMED,
                    owner_confirmation_ref: Optional[str] = None) -> ProviderDescriptor:
    return ProviderDescriptor(
        provider_id=provider_id, adapter_version=FAKE_ADAPTER_VERSION, plan="TEST", is_paid=is_paid, network_required=False,
        capabilities=(
            CapabilityDeclaration(kind=DataKind.BARS, coverage_start=coverage_start, coverage_end_lag=timedelta(minutes=15),
                                  entitlement=entitlement, source="synthetic", timeframes=("1m", "5m"), feeds=("synthetic",),
                                  adjustments=("raw",)),
            CapabilityDeclaration(kind=DataKind.SECURITY_METADATA, coverage_start=coverage_start, coverage_end_lag=timedelta(0),
                                  entitlement=entitlement, source="synthetic"),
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
    while t < c:
        out.append(t)
        t += step
    return out


class FakeBarsProvider:
    """Deterministic synthetic bars with optional fault injection and missing bars."""

    def __init__(self, *, descriptor: Optional[ProviderDescriptor] = None, seed: int = 7, exchange: str = "XNYS",
                 now_utc: datetime = datetime(2026, 12, 8, tzinfo=UTC), faults: Sequence[ProviderError] = (),
                 missing: Iterable[Tuple[str, datetime]] = (), incomplete: bool = False) -> None:
        self._d = descriptor or fake_descriptor()
        self.seed, self.exchange, self.now_utc = seed, exchange, now_utc
        self._faults: List[ProviderError] = list(faults)
        self._missing: Set[Tuple[str, datetime]] = set(missing)
        self._incomplete = incomplete
        self.calls = 0

    @property
    def descriptor(self) -> ProviderDescriptor:
        return self._d

    def fetch_bars(self, request: BarsRequest) -> BarsResult:
        self.calls += 1
        authorize_bars_request(self._d, request, now_utc=self.now_utc)
        if self._faults:
            raise self._faults.pop(0)
        step = CANONICAL_TIMEFRAMES[request.timeframe]
        out: Dict[str, Tuple[ProviderBar, ...]] = {}
        for sym in request.symbols:
            rows: List[ProviderBar] = []
            d = request.start_utc.date() - timedelta(days=1)
            while d <= request.end_utc.date():
                for t in regular_session_starts(self.exchange, d, step):
                    if not (request.start_utc <= t < request.end_utc) or (sym, t) in self._missing:
                        continue
                    o = _px(self.seed, sym, t)
                    c = _px(self.seed, sym, t + step)
                    rows.append(ProviderBar(symbol=sym, timeframe=request.timeframe, start_utc=t, end_utc=t + step,
                                            open=o, high=max(o, c) + Decimal("0.05"), low=min(o, c) - Decimal("0.05"), close=c,
                                            volume=Decimal(1000), provider_id=self._d.provider_id, feed=request.feed,
                                            adjustment=request.adjustment, source_record_id=f"fake:{sym}:{t.isoformat()}"))
                d += timedelta(days=1)
            out[sym] = tuple(rows)
        return BarsResult(provider_id=self._d.provider_id, request=request, bars_by_symbol=out, pages_fetched=1,
                          pagination_complete=not self._incomplete)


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

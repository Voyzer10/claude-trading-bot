"""Shared synthetic fixtures for the ingestion tests (offline, deterministic, temporary storage only)."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from ml_data.ingestion.identity import StaticIdentityResolver, SymbolIdentity
from ml_data.providers.contracts import BarsRequest, BarsResult, ProviderBar, StorageRights
from ml_data.providers.fake import FakeBarsProvider, fake_descriptor
from ml_data.providers.rate_limit import LimitSource, RateLimitBudget, RateLimiterRegistry

UTC = timezone.utc
NOW = datetime(2026, 12, 8, tzinfo=UTC)
SYNTH_REF = "SYNTHETIC-TEST-ONLY (no real provider data)"


class VClock:
    """Virtual monotonic clock: the sleeper advances it; nothing really sleeps."""

    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: List[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


def permitted_descriptor(**kw):
    return fake_descriptor(storage=StorageRights.PERMITTED, owner_confirmation_ref=SYNTH_REF, **kw)


def budget(scope: str = "fake:test", n: int = 1000, window: float = 60.0, **kw) -> RateLimitBudget:
    return RateLimitBudget(scope=scope, requests_per_window=n, window_s=window, limit_source=LimitSource.SYNTHETIC_TEST,
                           source_ref="synthetic test budget", **kw)


def registry(clock: Optional[VClock] = None, seed: int = 0) -> Tuple[RateLimiterRegistry, VClock]:
    c = clock or VClock()
    return RateLimiterRegistry(clock=c, sleeper=c.sleep, rng_seed=seed), c


def identities(symbols: Sequence[str] = ("AAPL", "MSFT")) -> StaticIdentityResolver:
    return StaticIdentityResolver([SymbolIdentity(s, f"US:SEC#{s.lower()}", "map-v1", "VERIFIED_PERMANENT_ID",
                                                  datetime(2016, 1, 1, tzinfo=UTC), None, "synthetic fixture")
                                   for s in symbols])


def request(symbols=("AAPL",), start=datetime(2024, 3, 7, tzinfo=UTC), end=datetime(2024, 3, 13, tzinfo=UTC),
            timeframe="5m") -> BarsRequest:
    return BarsRequest(symbols=tuple(symbols), timeframe=timeframe, start_utc=start, end_utc=end, feed="synthetic")


def provider(reg: RateLimiterRegistry, *, seed: int = 7, scope: str = "fake:test", **kw) -> FakeBarsProvider:
    return FakeBarsProvider(descriptor=permitted_descriptor(), seed=seed, rate_limiter=reg.limiter(budget(scope)), **kw)


def bar(sym: str, t: datetime, *, o="100", h="101", l="99", c="100.5", v="1000", tf="5m", feed="synthetic",
        provider_id="fake", adjustment="raw") -> ProviderBar:
    step = {"1m": timedelta(minutes=1), "5m": timedelta(minutes=5), "15m": timedelta(minutes=15), "1h": timedelta(hours=1)}[tf]
    return ProviderBar(symbol=sym, timeframe=tf, start_utc=t, end_utc=t + step, open=Decimal(o), high=Decimal(h),
                       low=Decimal(l), close=Decimal(c), volume=Decimal(v), provider_id=provider_id, feed=feed,
                       adjustment=adjustment, source_record_id=f"fx:{sym}:{t.isoformat()}")


def result(req: BarsRequest, bars: Dict[str, Iterable[ProviderBar]], *, complete: bool = True) -> BarsResult:
    return BarsResult(provider_id="fake", request=req, bars_by_symbol={s: tuple(bars.get(s, ())) for s in req.symbols},
                      pages_fetched=1, pagination_complete=complete, descriptor_sha256="d" * 64, adapter_version="fx")


def session_slots(day_open_utc: datetime, n: int, step_min: int = 5) -> List[datetime]:
    return [day_open_utc + timedelta(minutes=step_min * i) for i in range(n)]

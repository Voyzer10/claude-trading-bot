"""Provider-independent market-data contracts (B1, free-first policy).

Every provider adapter declares, in a :class:`ProviderDescriptor`, exactly what it can serve (data kind, timeframes,
feeds, adjustments, historical coverage, entitlement) and under which licence terms. Anything not declared is
unavailable: callers fail closed (see :mod:`ml_data.providers.policy`). Prices are exact ``Decimal``; timestamps are
timezone-aware UTC; bars are half-open ``[start_utc, end_utc)``.

This module has no network, no credentials and no provider-specific imports.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, Mapping, Optional, Protocol, Tuple, runtime_checkable
from zoneinfo import ZoneInfo

UTC = timezone.utc
NY_TZ = ZoneInfo("America/New_York")
PROVIDER_CONTRACT_VERSION = "provider-contract-1.1.0"

# Canonical provider-independent timeframes (adapters map these to their own spellings).
CANONICAL_TIMEFRAMES: Dict[str, timedelta] = {
    "1m": timedelta(minutes=1),
    "5m": timedelta(minutes=5),
    "15m": timedelta(minutes=15),
    "1h": timedelta(hours=1),
    "1d": timedelta(days=1),
}
CANONICAL_ADJUSTMENTS = frozenset({"raw", "split", "dividend", "all"})


# ---------------------------------------------------------------- enums
class DataKind(str, Enum):
    BARS = "BARS"
    TRADES = "TRADES"
    QUOTES = "QUOTES"
    SECURITY_METADATA = "SECURITY_METADATA"
    CORPORATE_ACTIONS = "CORPORATE_ACTIONS"
    LISTING_HISTORY = "LISTING_HISTORY"
    REFERENCE = "REFERENCE"


class StorageRights(str, Enum):
    """Whether retrieved data may be written to persistent storage."""

    PERMITTED = "PERMITTED"            # non-Alpaca synthetic test fixtures only (Alpaca requires APPROVED + O-2 verification)
    APPROVED = "APPROVED"              # verified archived O-2 owner authorization record
    NOT_CONFIRMED = "NOT_CONFIRMED"    # default: in-memory use only
    REVOKED = "REVOKED"                # archived authorization explicitly revoked
    EXPIRED = "EXPIRED"                # archived authorization past expires_utc
    PROHIBITED = "PROHIBITED"          # e.g. Tiingo Starter ToS s.1.6(a)


class EntitlementStatus(str, Enum):
    CONFIRMED = "CONFIRMED"                              # verified against the account
    ASSUMED_FROM_PUBLIC_DOCS = "ASSUMED_FROM_PUBLIC_DOCS"  # provider's public plan docs; not account-verified
    UNKNOWN = "UNKNOWN"
    DENIED = "DENIED"


class ErrorCategory(str, Enum):
    CAPABILITY_UNAVAILABLE = "CAPABILITY_UNAVAILABLE"
    ENTITLEMENT = "ENTITLEMENT"
    LICENCE = "LICENCE"
    HOLDOUT = "HOLDOUT"
    POLICY = "POLICY"
    REQUEST_INVALID = "REQUEST_INVALID"
    RATE_LIMITED = "RATE_LIMITED"
    TRANSIENT = "TRANSIENT"
    PERMANENT = "PERMANENT"
    MALFORMED_RESPONSE = "MALFORMED_RESPONSE"
    PAGINATION_INCOMPLETE = "PAGINATION_INCOMPLETE"


# ---------------------------------------------------------------- errors
class ProviderError(RuntimeError):
    category: ErrorCategory = ErrorCategory.PERMANENT
    retryable: bool = False


class CapabilityUnavailableError(ProviderError):
    category = ErrorCategory.CAPABILITY_UNAVAILABLE


class EntitlementError(ProviderError):
    category = ErrorCategory.ENTITLEMENT


class LicenceError(ProviderError):
    category = ErrorCategory.LICENCE


class HoldoutAccessError(ProviderError):
    category = ErrorCategory.HOLDOUT


class ProviderPolicyError(ProviderError):
    category = ErrorCategory.POLICY


class RequestValidationError(ProviderError):
    category = ErrorCategory.REQUEST_INVALID


class RateLimitedError(ProviderError):
    category = ErrorCategory.RATE_LIMITED
    retryable = True

    def __init__(self, *args: Any, retry_after_s: Optional[float] = None) -> None:
        super().__init__(*args)
        self.retry_after_s = retry_after_s     # provider Retry-After / reset hint (seconds), if any


class TransientProviderError(ProviderError):
    category = ErrorCategory.TRANSIENT
    retryable = True


class PermanentProviderError(ProviderError):
    category = ErrorCategory.PERMANENT


class MalformedResponseError(ProviderError):
    category = ErrorCategory.MALFORMED_RESPONSE


class PaginationIncompleteError(ProviderError):
    category = ErrorCategory.PAGINATION_INCOMPLETE


# ---------------------------------------------------------------- helpers
def require_utc(dt: Any, name: str) -> datetime:
    if not isinstance(dt, datetime) or dt.tzinfo is None or dt.utcoffset() is None:
        raise RequestValidationError(f"{name} must be a timezone-aware datetime")
    return dt.astimezone(UTC)


def normalize_asof_date(value: Any, *, tz: tzinfo = NY_TZ) -> date:
    """Normalize an explicit date or timezone-aware datetime into a calendar date without wall-clock fallback."""
    if isinstance(value, bool):
        raise RequestValidationError("asof cannot be a bool")
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise RequestValidationError("asof datetime must be timezone-aware for deterministic date normalization")
        return value.astimezone(tz).date()
    if isinstance(value, date):
        return value
    raise RequestValidationError(f"asof must be a date or timezone-aware datetime (got {type(value).__name__})")


def _validate_asof_date(value: Any) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, bool) or isinstance(value, datetime) or not isinstance(value, date):
        raise RequestValidationError("asof must be an explicit datetime.date (never datetime or wall-clock default)")
    if value < date(1900, 1, 1):
        raise RequestValidationError(f"asof date out of range: {value.isoformat()}")
    return value


def require_decimal(v: Any, name: str, *, allow_none: bool = False, non_negative: bool = False) -> Optional[Decimal]:
    if v is None and allow_none:
        return None
    if isinstance(v, bool) or not isinstance(v, Decimal) or not v.is_finite():
        raise MalformedResponseError(f"{name} must be a finite Decimal (got {type(v).__name__})")
    if non_negative and v < 0:
        raise MalformedResponseError(f"{name} must be >= 0")
    return v


def strict_decimal(v: Any, name: str) -> Decimal:
    """Finite Decimal, never None/float/bool (raises MalformedResponseError)."""
    if isinstance(v, bool) or not isinstance(v, Decimal) or not v.is_finite():
        raise MalformedResponseError(f"{name} must be a finite Decimal (got {type(v).__name__})")
    return v


def canonical_sha256(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- descriptors
@dataclass(frozen=True)
class LicenceTerms:
    storage_rights: StorageRights
    redistribution_allowed: bool
    terms_source: str
    terms_verified_on: Optional[str]
    owner_confirmation_ref: Optional[str] = None
    notes: str = ""
    authorization_record_path: Optional[str] = None
    authorization_manifest_sha256: Optional[str] = None
    evidence_base_dir: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.storage_rights, StorageRights):
            raise ProviderPolicyError("storage_rights must be a StorageRights value")
        if self.storage_rights in (StorageRights.PERMITTED, StorageRights.APPROVED) and not (
            self.owner_confirmation_ref or ""
        ).strip():
            raise ProviderPolicyError(f"{self.storage_rights.value} storage requires an owner_confirmation_ref")

    def to_dict(self) -> Dict[str, Any]:
        out = {"storage_rights": self.storage_rights.value, "redistribution_allowed": self.redistribution_allowed,
               "terms_source": self.terms_source, "terms_verified_on": self.terms_verified_on,
               "owner_confirmation_ref": self.owner_confirmation_ref, "notes": self.notes}
        if self.authorization_record_path is not None:
            out["authorization_record_path"] = self.authorization_record_path
        if self.authorization_manifest_sha256 is not None:
            out["authorization_manifest_sha256"] = self.authorization_manifest_sha256
        if self.evidence_base_dir is not None:
            out["evidence_base_dir"] = self.evidence_base_dir
        return out


class Support(str, Enum):
    """Tri-state support flag: anything not verified stays UNKNOWN (never assumed)."""
    SUPPORTED = "SUPPORTED"
    NOT_SUPPORTED = "NOT_SUPPORTED"
    UNKNOWN = "UNKNOWN"


class LatencyMode(str, Enum):
    REALTIME = "REALTIME"
    DELAYED = "DELAYED"
    HISTORICAL_ONLY = "HISTORICAL_ONLY"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class CapabilityDeclaration:
    """What one provider declares for one DataKind. ``coverage_start=None`` means UNKNOWN and every request for
    that kind is refused (fail closed); ``coverage_end=None`` means open-ended up to ``now - coverage_end_lag``."""

    kind: DataKind
    coverage_start: Optional[date]
    coverage_end_lag: timedelta
    entitlement: EntitlementStatus
    source: str
    timeframes: Tuple[str, ...] = ()
    feeds: Tuple[str, ...] = ()
    adjustments: Tuple[str, ...] = ()
    notes: str = ""
    coverage_end: Optional[date] = None
    exchanges: Tuple[str, ...] = ()
    latency_mode: LatencyMode = LatencyMode.UNKNOWN
    pagination: str = "UNKNOWN"
    point_in_time: Support = Support.UNKNOWN
    delisted_coverage: Support = Support.UNKNOWN
    asof_support: Support = Support.UNKNOWN
    known_limitations: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.kind, DataKind) or not isinstance(self.entitlement, EntitlementStatus):
            raise ProviderPolicyError("capability kind/entitlement must be enum members")
        if not isinstance(self.asof_support, Support):
            raise ProviderPolicyError("asof_support must be a Support enum member")
        for n in ("coverage_start", "coverage_end"):
            v = getattr(self, n)
            if v is not None and (not isinstance(v, date) or isinstance(v, datetime)):
                raise ProviderPolicyError(f"{n} must be a date or None (UNKNOWN)")
        if self.coverage_start and self.coverage_end and self.coverage_end < self.coverage_start:
            raise ProviderPolicyError("coverage_end before coverage_start")
        if not isinstance(self.coverage_end_lag, timedelta):
            raise ProviderPolicyError("coverage_end_lag must be a timedelta")
        if not isinstance(self.source, str) or not self.source.strip():
            raise ProviderPolicyError("capability source is required")
        if not isinstance(self.latency_mode, LatencyMode) or not isinstance(self.point_in_time, Support) \
                or not isinstance(self.delisted_coverage, Support):
            raise ProviderPolicyError("latency_mode / point_in_time / delisted_coverage must be enum members")
        if not isinstance(self.pagination, str) or not self.pagination.strip():
            raise ProviderPolicyError("pagination behaviour must be described (or 'UNKNOWN')")
        unknown_tf = [t for t in self.timeframes if t not in CANONICAL_TIMEFRAMES]
        if unknown_tf:
            raise ProviderPolicyError(f"non-canonical timeframes {unknown_tf}")
        unknown_adj = [a for a in self.adjustments if a not in CANONICAL_ADJUSTMENTS]
        if unknown_adj:
            raise ProviderPolicyError(f"non-canonical adjustments {unknown_adj}")
        if self.coverage_end_lag < timedelta(0):
            raise ProviderPolicyError("coverage_end_lag must be >= 0")

    def to_dict(self) -> Dict[str, Any]:
        return {"kind": self.kind.value,
                "coverage_start": self.coverage_start.isoformat() if self.coverage_start else "UNKNOWN",
                "coverage_end": self.coverage_end.isoformat() if self.coverage_end else None,
                "coverage_end_lag_s": int(self.coverage_end_lag.total_seconds()), "entitlement": self.entitlement.value,
                "source": self.source, "timeframes": list(self.timeframes), "feeds": list(self.feeds),
                "adjustments": list(self.adjustments), "exchanges": list(self.exchanges),
                "latency_mode": self.latency_mode.value, "pagination": self.pagination,
                "point_in_time": self.point_in_time.value, "delisted_coverage": self.delisted_coverage.value,
                "asof_support": self.asof_support.value,
                "known_limitations": list(self.known_limitations), "notes": self.notes}


@dataclass(frozen=True)
class RateLimitPolicy:
    requests_per_minute: int
    max_retries: int = 5
    base_backoff_s: float = 0.5
    max_backoff_s: float = 30.0

    def __post_init__(self) -> None:
        if self.requests_per_minute <= 0 or self.max_retries < 0 or self.base_backoff_s <= 0 or self.max_backoff_s < self.base_backoff_s:
            raise ProviderPolicyError("invalid rate-limit policy")

    def to_dict(self) -> Dict[str, Any]:
        return {"requests_per_minute": self.requests_per_minute, "max_retries": self.max_retries,
                "base_backoff_s": self.base_backoff_s, "max_backoff_s": self.max_backoff_s}


@dataclass(frozen=True)
class ProviderDescriptor:
    provider_id: str
    adapter_version: str
    plan: str
    is_paid: bool
    network_required: bool
    capabilities: Tuple[CapabilityDeclaration, ...]
    licence: LicenceTerms
    rate_limit: RateLimitPolicy
    contract_version: str = PROVIDER_CONTRACT_VERSION

    def __post_init__(self) -> None:
        if not self.provider_id.strip() or not self.adapter_version.strip():
            raise ProviderPolicyError("provider_id and adapter_version are required")
        kinds = [c.kind for c in self.capabilities]
        if len(kinds) != len(set(kinds)):
            raise ProviderPolicyError("one CapabilityDeclaration per DataKind")

    def capability(self, kind: DataKind) -> CapabilityDeclaration:
        for c in self.capabilities:
            if c.kind is kind:
                return c
        raise CapabilityUnavailableError(f"{self.provider_id} does not declare {kind.value}")

    def to_dict(self) -> Dict[str, Any]:
        return {"provider_id": self.provider_id, "adapter_version": self.adapter_version, "plan": self.plan,
                "is_paid": self.is_paid, "network_required": self.network_required,
                "capabilities": [c.to_dict() for c in self.capabilities], "licence": self.licence.to_dict(),
                "rate_limit": self.rate_limit.to_dict(), "contract_version": self.contract_version}

    @property
    def sha256(self) -> str:
        return canonical_sha256(self.to_dict())


# ---------------------------------------------------------------- requests / records
@dataclass(frozen=True)
class BarsRequest:
    symbols: Tuple[str, ...]
    timeframe: str
    start_utc: datetime
    end_utc: datetime
    feed: str
    adjustment: str = "raw"
    asof: Optional[date] = None
    require_asof: bool = False

    def __post_init__(self) -> None:
        from .symbols import normalize_symbol

        if isinstance(self.symbols, str) or not self.symbols:
            raise RequestValidationError("symbols must be a non-empty tuple")
        syms = tuple(normalize_symbol(s) for s in self.symbols)
        if len(set(syms)) != len(syms):
            raise RequestValidationError("duplicate symbols in request")
        object.__setattr__(self, "symbols", syms)
        if self.timeframe not in CANONICAL_TIMEFRAMES:
            raise RequestValidationError(f"unknown timeframe {self.timeframe!r}")
        if self.adjustment not in CANONICAL_ADJUSTMENTS:
            raise RequestValidationError(f"unknown adjustment {self.adjustment!r}")
        if not isinstance(self.feed, str) or not self.feed.strip():
            raise RequestValidationError("feed is required (no implicit default feed)")
        if not isinstance(self.require_asof, bool):
            raise RequestValidationError("require_asof must be a bool")
        asof_val = _validate_asof_date(self.asof)
        if self.require_asof and asof_val is None:
            raise RequestValidationError("asof date is required when require_asof=True (no wall-clock fallback)")
        object.__setattr__(self, "asof", asof_val)
        s, e = require_utc(self.start_utc, "start_utc"), require_utc(self.end_utc, "end_utc")
        if e <= s:
            raise RequestValidationError("end_utc must be after start_utc")
        object.__setattr__(self, "start_utc", s)
        object.__setattr__(self, "end_utc", e)

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "symbols": list(self.symbols),
            "timeframe": self.timeframe,
            "start_utc": self.start_utc.isoformat(),
            "end_utc": self.end_utc.isoformat(),
            "feed": self.feed,
            "adjustment": self.adjustment,
        }
        if self.asof is not None:
            d["asof"] = self.asof.isoformat()
        if self.require_asof:
            d["require_asof"] = True
        return d


@dataclass(frozen=True)
class ProviderBar:
    symbol: str
    timeframe: str
    start_utc: datetime
    end_utc: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    provider_id: str
    feed: str
    adjustment: str
    source_record_id: str
    trade_count: Optional[int] = None
    vwap: Optional[Decimal] = None
    asof: Optional[date] = None

    def __post_init__(self) -> None:
        s, e = require_utc(self.start_utc, "start_utc"), require_utc(self.end_utc, "end_utc")
        object.__setattr__(self, "start_utc", s)
        object.__setattr__(self, "end_utc", e)
        object.__setattr__(self, "asof", _validate_asof_date(self.asof))
        if self.timeframe not in CANONICAL_TIMEFRAMES or e - s != CANONICAL_TIMEFRAMES[self.timeframe]:
            raise MalformedResponseError(f"bar duration {e - s} does not match timeframe {self.timeframe!r}")
        o, h, l, c = (strict_decimal(getattr(self, k), k) for k in ("open", "high", "low", "close"))
        if strict_decimal(self.volume, "volume") < 0:
            raise MalformedResponseError("volume must be >= 0")
        require_decimal(self.vwap, "vwap", allow_none=True)
        if h < max(o, c, l) or l > min(o, c, h) or l <= 0:
            raise MalformedResponseError(f"OHLC invariants violated for {self.symbol} at {s.isoformat()}")
        if self.trade_count is not None and (isinstance(self.trade_count, bool) or not isinstance(self.trade_count, int) or self.trade_count < 0):
            raise MalformedResponseError("trade_count must be a non-negative int")
        if not self.source_record_id.strip():
            raise MalformedResponseError("source_record_id is required")


@dataclass(frozen=True)
class BarsResult:
    provider_id: str
    request: BarsRequest
    bars_by_symbol: Mapping[str, Tuple[ProviderBar, ...]]
    pages_fetched: int
    pagination_complete: bool
    duplicates_dropped: int = 0
    out_of_range_dropped: int = 0
    notes: Tuple[str, ...] = field(default_factory=tuple)
    descriptor_sha256: str = ""          # provenance: which declared capabilities/licence produced this result
    adapter_version: str = ""
    asof: Optional[date] = None

    def content_sha256(self) -> str:
        rows = [[b.symbol, b.start_utc.isoformat(), str(b.open), str(b.high), str(b.low), str(b.close), str(b.volume)]
                for s in sorted(self.bars_by_symbol) for b in self.bars_by_symbol[s]]
        return canonical_sha256(rows)


@dataclass(frozen=True)
class SecurityRecord:
    symbol: str
    name: str
    exchange_mic: str
    security_class: str
    status: str          # ACTIVE | INACTIVE
    provider_id: str
    provider_asset_id: str
    as_of_utc: datetime


# ---------------------------------------------------------------- provider protocols
@runtime_checkable
class HistoricalBarsProvider(Protocol):
    @property
    def descriptor(self) -> ProviderDescriptor: ...

    def fetch_bars(self, request: BarsRequest) -> BarsResult: ...


@runtime_checkable
class SecurityMetadataProvider(Protocol):
    @property
    def descriptor(self) -> ProviderDescriptor: ...

    def list_securities(self) -> Tuple[SecurityRecord, ...]: ...


@runtime_checkable
class HistoricalTradesProvider(Protocol):
    """Declared for future adapters; no free adapter implements it yet (fail closed via capability lookup)."""

    @property
    def descriptor(self) -> ProviderDescriptor: ...

    def fetch_trades(self, request: Any) -> Any: ...


@runtime_checkable
class HistoricalQuotesProvider(Protocol):
    """Declared for future adapters; no free adapter implements it yet (fail closed via capability lookup)."""

    @property
    def descriptor(self) -> ProviderDescriptor: ...

    def fetch_quotes(self, request: Any) -> Any: ...


@runtime_checkable
class ReferenceDataProvider(Protocol):
    """Reference datasets (corporate actions, listing history, calendars). Returned rows stay provider-shaped
    inside a hashed envelope until a dataset-specific normaliser exists."""

    @property
    def descriptor(self) -> ProviderDescriptor: ...

    def fetch_reference(self, dataset_id: str, *, as_of: date) -> "ReferenceDataset": ...


@dataclass(frozen=True)
class ListingEvent:
    """One listing-history event (LISTED, DELISTED, SYMBOL_CHANGE, EXCHANGE_CHANGE)."""
    symbol: str
    exchange_mic: str
    event_type: str
    effective_date: date
    previous_symbol: Optional[str]
    provider_id: str
    source_record_id: str

    def __post_init__(self) -> None:
        if self.event_type not in ("LISTED", "DELISTED", "SYMBOL_CHANGE", "EXCHANGE_CHANGE"):
            raise RequestValidationError(f"unknown listing event_type {self.event_type!r}")
        if self.event_type == "SYMBOL_CHANGE" and not self.previous_symbol:
            raise RequestValidationError("SYMBOL_CHANGE requires previous_symbol")
        if not isinstance(self.effective_date, date) or not self.source_record_id:
            raise RequestValidationError("listing events need an effective_date and a source_record_id")


@dataclass(frozen=True)
class CorporateAction:
    """One corporate action. Ratios and cash amounts are Decimal; which fields are required depends on the type."""
    symbol: str
    action_type: str            # SPLIT | CASH_DIVIDEND | STOCK_DIVIDEND | SPINOFF | MERGER | NAME_CHANGE
    ex_date: date
    ratio: Optional[Decimal]
    cash_amount: Optional[Decimal]
    currency: Optional[str]
    provider_id: str
    source_record_id: str

    def __post_init__(self) -> None:
        if self.action_type not in ("SPLIT", "CASH_DIVIDEND", "STOCK_DIVIDEND", "SPINOFF", "MERGER", "NAME_CHANGE"):
            raise RequestValidationError(f"unknown action_type {self.action_type!r}")
        require_decimal(self.ratio, "ratio", allow_none=True, non_negative=True)
        require_decimal(self.cash_amount, "cash_amount", allow_none=True, non_negative=True)
        if self.action_type in ("SPLIT", "STOCK_DIVIDEND") and (self.ratio is None or self.ratio <= 0):
            raise RequestValidationError(f"{self.action_type} requires a positive Decimal ratio")
        if self.action_type == "CASH_DIVIDEND" and (self.cash_amount is None or not self.currency):
            raise RequestValidationError("CASH_DIVIDEND requires cash_amount and currency")
        if not isinstance(self.ex_date, date) or not self.source_record_id:
            raise RequestValidationError("corporate actions need an ex_date and a source_record_id")


@runtime_checkable
class ListingHistoryProvider(Protocol):
    @property
    def descriptor(self) -> ProviderDescriptor: ...

    def fetch_listing_history(self, *, start: date, end: date) -> Tuple[ListingEvent, ...]: ...


@runtime_checkable
class CorporateActionsProvider(Protocol):
    @property
    def descriptor(self) -> ProviderDescriptor: ...

    def fetch_corporate_actions(self, symbols: Tuple[str, ...], *, start: date, end: date) -> Tuple[CorporateAction, ...]: ...


@dataclass(frozen=True)
class ReferenceDataset:
    provider_id: str
    dataset_id: str
    as_of: date
    rows: Tuple[Mapping[str, Any], ...]
    complete: bool

    @property
    def sha256(self) -> str:
        return canonical_sha256({"provider_id": self.provider_id, "dataset_id": self.dataset_id,
                                 "as_of": self.as_of.isoformat(), "rows": list(self.rows)})


def require_protocol(obj: Any, proto: type, name: str = "provider") -> Any:
    if not isinstance(obj, proto):
        raise CapabilityUnavailableError(f"{name} does not implement {proto.__name__}")
    return obj

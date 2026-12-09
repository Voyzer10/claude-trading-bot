"""Point-in-time listing history contract (Downloader Readiness V2, section 9).

``ListingHistoryEvent`` separates two times:

* ``effective_utc``: when the change took effect in the market;
* ``published_utc``: when it became knowable.

An as-of evaluation at (effective_at, knowledge_at) uses only events with ``effective_utc <= effective_at`` *and*
``published_utc <= knowledge_at``. ``knowledge_at`` defaults to ``effective_at``, so a backtest never sees an event
before it was public (no leakage). Hindsight evaluation (knowledge_at > effective_at) must be requested explicitly and
is labelled in the result.

Covered: listings and delistings, suspensions and resumptions, exchange (venue) migrations, symbol changes, identity
changes, share-class/ADR status, and mergers (announced / completed / terminated).

Fail closed:

* with no known listing event for a security, its status is UNKNOWN unless a COMPLETE_VERIFIED coverage record covers
  that exchange and date;
* a universe snapshot is COMPLETE only if every requested exchange is COMPLETE_VERIFIED for that date.

No free source is COMPLETE_VERIFIED: ``FREE_20Y_PIT_UNIVERSE_COMPLETE`` is False and SEC EDGAR alone is PARTIAL at best.

``symbol_mappings()`` bridges to the existing ``universes.security_master.SymbolMappingRecord``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .contracts import RequestValidationError, canonical_sha256
from .corporate_actions import CoverageStatus, VerificationStatus

UTC = timezone.utc
LISTING_CONTRACT_VERSION = "listing-history-contract-1.0.0"
FREE_20Y_PIT_UNIVERSE_COMPLETE = False
FREE_20Y_PIT_UNIVERSE_REASON = ("No verified free source gives complete 2006+ listing/delisting history for XNYS+XNAS. "
                                "SEC EDGAR covers filers, not exchange listing state; Alpaca/Nasdaq directories are "
                                "current snapshots. See O-4 (honest horizon).")


class ListingEventType(str, Enum):
    LISTED = "LISTED"
    DELISTED = "DELISTED"
    SUSPENDED = "SUSPENDED"
    RESUMED = "RESUMED"
    SYMBOL_CHANGE = "SYMBOL_CHANGE"
    EXCHANGE_CHANGE = "EXCHANGE_CHANGE"
    IDENTITY_CHANGE = "IDENTITY_CHANGE"
    CLASS_CHANGE = "CLASS_CHANGE"
    MERGER_ANNOUNCED = "MERGER_ANNOUNCED"
    MERGER_COMPLETED = "MERGER_COMPLETED"
    MERGER_TERMINATED = "MERGER_TERMINATED"


class SecurityClass(str, Enum):
    COMMON = "COMMON"
    ADR = "ADR"
    PREFERRED = "PREFERRED"
    ETF = "ETF"
    CLASS_SHARE = "CLASS_SHARE"     # e.g. class A / class B common
    UNKNOWN = "UNKNOWN"


class ListingStatus(str, Enum):
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    DELISTED = "DELISTED"
    NOT_LISTED = "NOT_LISTED"       # only when coverage is COMPLETE_VERIFIED
    UNKNOWN = "UNKNOWN"


def _utc(x: datetime, name: str) -> datetime:
    if not isinstance(x, datetime) or x.tzinfo is None:
        raise RequestValidationError(f"{name} must be a timezone-aware datetime")
    return x.astimezone(UTC)


@dataclass(frozen=True)
class ListingHistoryEvent:
    security_id: str
    event_type: ListingEventType
    effective_utc: datetime
    published_utc: datetime
    symbol: str
    exchange_mic: str
    source_id: str
    source_record_id: str
    verification_status: VerificationStatus
    previous_symbol: Optional[str] = None
    previous_exchange_mic: Optional[str] = None
    previous_security_id: Optional[str] = None
    security_class: SecurityClass = SecurityClass.UNKNOWN
    counterparty_security_id: Optional[str] = None
    limitations: Tuple[str, ...] = ()
    event_id: str = field(default="", compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.event_type, ListingEventType) or not isinstance(self.verification_status, VerificationStatus):
            raise RequestValidationError("event_type / verification_status must be enum values")
        object.__setattr__(self, "effective_utc", _utc(self.effective_utc, "effective_utc"))
        object.__setattr__(self, "published_utc", _utc(self.published_utc, "published_utc"))
        for f in ("security_id", "symbol", "exchange_mic", "source_id", "source_record_id"):
            if not str(getattr(self, f) or "").strip():
                raise RequestValidationError(f"{f} is required")
        t = self.event_type
        if t is ListingEventType.SYMBOL_CHANGE and not self.previous_symbol:
            raise RequestValidationError("SYMBOL_CHANGE requires previous_symbol")
        if t is ListingEventType.EXCHANGE_CHANGE and not self.previous_exchange_mic:
            raise RequestValidationError("EXCHANGE_CHANGE requires previous_exchange_mic")
        if t is ListingEventType.IDENTITY_CHANGE and not self.previous_security_id:
            raise RequestValidationError("IDENTITY_CHANGE requires previous_security_id")
        if t.value.startswith("MERGER_") and not self.counterparty_security_id:
            raise RequestValidationError(f"{t.value} requires counterparty_security_id")
        object.__setattr__(self, "limitations", tuple(self.limitations))
        object.__setattr__(self, "event_id", "LH#" + canonical_sha256(
            [self.source_id, self.source_record_id, self.security_id, t.value, self.effective_utc.isoformat()])[:32])


@dataclass(frozen=True)
class ListingCoverage:
    source_id: str
    exchanges: Tuple[str, ...]
    start: date
    end: date
    status: CoverageStatus
    evidence: str
    limitations: Tuple[str, ...] = ()

    def covers(self, exchange: str, d: date) -> bool:
        return self.status is CoverageStatus.COMPLETE_VERIFIED and exchange in self.exchanges and self.start <= d <= self.end


LISTING_SOURCE_REGISTRY: Tuple[Dict[str, str], ...] = (
    {"source_id": "fake", "status": "TEST_ONLY", "coverage": "UNKNOWN", "notes": "synthetic fixtures; never production"},
    {"source_id": "sec_edgar", "status": "NOT_IMPLEMENTED", "coverage": "PARTIAL",
     "notes": "filer registry/forms (Form 25, 8-K); not exchange listing state; needs O-1 contact"},
    {"source_id": "alpaca_assets", "status": "CURRENT_SNAPSHOT_ONLY", "coverage": "UNKNOWN",
     "notes": "/v2/assets active+inactive now; no history, no publication times"},
    {"source_id": "nasdaq_symbol_directory", "status": "CURRENT_SNAPSHOT_ONLY", "coverage": "UNKNOWN",
     "notes": "parser exists (universes.security_master); daily snapshot, no history"},
)


NEVER_PRODUCTION_LISTING_SOURCES = frozenset({"fake"})


def is_production_listing_source(source_id: str,
                                 registry: Sequence[Dict[str, str]] = LISTING_SOURCE_REGISTRY) -> bool:
    """Coverage counts only from a source the registry marks PRODUCTION_READY. None is, today; fake never is."""
    if source_id in NEVER_PRODUCTION_LISTING_SOURCES:
        return False
    return any(r.get("source_id") == source_id and r.get("status") == "PRODUCTION_READY" for r in registry)


@dataclass(frozen=True)
class SecurityStateAsOf:
    security_id: str
    effective_at_utc: str
    knowledge_at_utc: str
    hindsight: bool
    status: ListingStatus
    symbol: Optional[str]
    exchange_mic: Optional[str]
    security_class: str
    pending_merger_with: Optional[str]
    events_used: Tuple[str, ...]
    coverage_status: str


class ListingHistoryBook:
    def __init__(self, events: Sequence[ListingHistoryEvent], coverage: Sequence[ListingCoverage] = (), *,
                 source_registry: Sequence[Dict[str, str]] = LISTING_SOURCE_REGISTRY) -> None:
        ids = [e.event_id for e in events]
        if len(ids) != len(set(ids)):
            raise RequestValidationError("duplicate listing events")
        self.events = tuple(sorted(events, key=lambda e: (e.security_id, e.effective_utc, e.published_utc, e.event_id)))
        self.coverage = tuple(coverage)
        # A caller-asserted COMPLETE_VERIFIED status is not enough: only production sources count.
        self._verified_coverage = tuple(c for c in self.coverage if is_production_listing_source(c.source_id, source_registry))
        self.version_sha256 = canonical_sha256([[e.event_id, e.published_utc.isoformat()] for e in self.events])

    def _covered(self, exchange: Optional[str], d: date) -> bool:
        return exchange is not None and any(c.covers(exchange, d) for c in self._verified_coverage)

    def state_as_of(self, security_id: str, effective_at_utc: datetime, *, knowledge_at_utc: Optional[datetime] = None,
                    allow_hindsight: bool = False, exchange_hint: Optional[str] = None) -> SecurityStateAsOf:
        eff = _utc(effective_at_utc, "effective_at_utc")
        know = eff if knowledge_at_utc is None else _utc(knowledge_at_utc, "knowledge_at_utc")
        if know > eff and not allow_hindsight:
            raise RequestValidationError("knowledge_at after effective_at is hindsight; pass allow_hindsight=True")
        used = [e for e in self.events if e.security_id == security_id and e.effective_utc <= eff and e.published_utc <= know]
        status, sym, ex, cls, pending = ListingStatus.UNKNOWN, None, None, SecurityClass.UNKNOWN, None
        listed_seen = False
        for e in used:
            t = e.event_type
            if e.security_class is not SecurityClass.UNKNOWN:
                cls = e.security_class
            if t is ListingEventType.LISTED:
                status, sym, ex, listed_seen = ListingStatus.ACTIVE, e.symbol, e.exchange_mic, True
            elif t is ListingEventType.DELISTED:
                status, sym, ex = ListingStatus.DELISTED, e.symbol, e.exchange_mic
            elif t is ListingEventType.SUSPENDED and status is ListingStatus.ACTIVE:
                status = ListingStatus.SUSPENDED
            elif t is ListingEventType.RESUMED and status is ListingStatus.SUSPENDED:
                status = ListingStatus.ACTIVE
            elif t is ListingEventType.SYMBOL_CHANGE:
                sym = e.symbol
            elif t is ListingEventType.EXCHANGE_CHANGE:
                ex = e.exchange_mic
            elif t is ListingEventType.MERGER_ANNOUNCED:
                pending = e.counterparty_security_id
            elif t is ListingEventType.MERGER_TERMINATED:
                pending = None
            elif t is ListingEventType.MERGER_COMPLETED:
                pending = None
        if not listed_seen and status is ListingStatus.UNKNOWN:
            if self._covered(exchange_hint, eff.date()):
                status = ListingStatus.NOT_LISTED
        cov_ex = ex or exchange_hint
        cov = "COMPLETE_VERIFIED" if self._covered(cov_ex, eff.date()) else "UNKNOWN"
        return SecurityStateAsOf(security_id=security_id, effective_at_utc=eff.isoformat(), knowledge_at_utc=know.isoformat(),
                                 hindsight=know > eff, status=status, symbol=sym, exchange_mic=ex,
                                 security_class=cls.value, pending_merger_with=pending,
                                 events_used=tuple(e.event_id for e in used), coverage_status=cov)

    def universe_as_of(self, effective_at_utc: datetime, *, exchanges: Sequence[str]) -> Dict[str, Any]:
        eff = _utc(effective_at_utc, "effective_at_utc")
        members = []
        for sid in sorted({e.security_id for e in self.events}):
            st = self.state_as_of(sid, eff)
            if st.status in (ListingStatus.ACTIVE, ListingStatus.SUSPENDED) and st.exchange_mic in exchanges:
                members.append({"security_id": sid, "symbol": st.symbol, "exchange_mic": st.exchange_mic,
                                "status": st.status.value, "security_class": st.security_class})
        complete = all(self._covered(x, eff.date()) for x in exchanges)
        snap = {"contract": LISTING_CONTRACT_VERSION, "as_of_utc": eff.isoformat(), "exchanges": sorted(exchanges),
                "completeness": "COMPLETE_VERIFIED" if complete else "UNKNOWN",
                "survivorship_bias_free": complete, "members": members, "book_sha256": self.version_sha256}
        snap["snapshot_sha256"] = canonical_sha256(snap)
        return snap

    def symbol_mappings(self, *, provenance: str, knowledge_at_utc: Optional[datetime] = None) -> List[Any]:
        """Half-open ticker intervals as existing ``SymbolMappingRecord``s.

        Default (point-in-time): a change takes effect at max(effective_utc, published_utc), the first moment it could
        have been known, so no interval starts or ends before its event was published.

        With ``knowledge_at_utc`` (hindsight, labelled): only events published at or before that time are used, at
        their effective times, and every record's provenance says ``[hindsight knowledge_at=...]``."""
        from ..universes.security_master import SymbolMappingRecord

        if knowledge_at_utc is None:
            prov = provenance
            def when(e: ListingHistoryEvent) -> datetime:
                return max(e.effective_utc, e.published_utc)
            pool = list(self.events)
        else:
            know = _utc(knowledge_at_utc, "knowledge_at_utc")
            prov = f"{provenance} [hindsight knowledge_at={know.isoformat()}]"
            def when(e: ListingHistoryEvent) -> datetime:
                return e.effective_utc
            pool = [e for e in self.events if e.published_utc <= know]
        out: List[Any] = []
        for sid in sorted({e.security_id for e in pool}):
            evs = sorted((e for e in pool if e.security_id == sid), key=lambda e: (when(e), e.event_id))
            cur: Optional[Tuple[str, str, datetime, str]] = None
            for e in evs:
                t, at = e.event_type, when(e)
                if t is ListingEventType.LISTED:
                    cur = (e.symbol, e.exchange_mic, at, "INITIAL_LISTING")
                elif t in (ListingEventType.SYMBOL_CHANGE, ListingEventType.EXCHANGE_CHANGE) and cur is not None:
                    if at > cur[2]:
                        out.append(SymbolMappingRecord(sid, cur[0], cur[1], cur[2], at, cur[3], prov))
                    reason = "TICKER_CHANGE" if t is ListingEventType.SYMBOL_CHANGE else "EXCHANGE_TRANSFER"
                    cur = (e.symbol, e.exchange_mic, at, reason)
                elif t is ListingEventType.DELISTED and cur is not None:
                    if at > cur[2]:
                        out.append(SymbolMappingRecord(sid, cur[0], cur[1], cur[2], at, cur[3], prov))
                    cur = None
            if cur is not None:
                out.append(SymbolMappingRecord(sid, cur[0], cur[1], cur[2], None, cur[3], prov))
        return out

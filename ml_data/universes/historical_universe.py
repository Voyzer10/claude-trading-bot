"""Historical NASDAQ/NYSE point-in-time universe for 2016-01-01 .. 2019-12-31 (Historical Universe V1).

Discovery and design layer only: it never fetches anything and holds no market bars. It builds on the reviewed
contracts instead of replacing them:

* listing state comes from ``providers.listing_history.ListingHistoryBook`` (effective time vs publication time,
  no leakage, fail-closed coverage);
* stable IDs come from ``PointInTimeSecurityMaster.build_permanent_instrument_id`` (issuer/regulatory anchors only,
  never a ticker);
* downloader hand-off goes through ``ingestion.identity.SymbolIdentity`` (the writer's identity contract);
* the 2026+ seal reuses ``providers.policy.DEVELOPMENT_CUTOFF_UTC``.

Date semantics: the target window is inclusive in exchange-local (America/New_York) calendar dates:
``2016-01-01 <= session date <= 2019-12-31``. In UTC that is ``[2016-01-01T05:00Z, 2020-01-01T05:00Z)``. Anything at or
after ``TARGET_END_EXCLUSIVE_UTC`` belongs to the frozen 2020-2026 archive and is refused; anything at or after
``DEVELOPMENT_CUTOFF_UTC`` is the sealed holdout and is refused first.

Status vocabulary (``CoverageState``): VERIFIED, PARTIAL, UNKNOWN, BLOCKED, NOT_SUPPORTED. Missing values are UNKNOWN,
never an optimistic default, and a combined state is the weakest of its parts.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from ..providers.contracts import (
    BarsRequest,
    HoldoutAccessError,
    RequestValidationError,
    canonical_sha256,
)
from ..providers.listing_history import (
    ListingCoverage,
    ListingEventType,
    ListingHistoryBook,
    ListingHistoryEvent,
    ListingStatus,
    SecurityClass,
)
from ..providers.corporate_actions import CoverageStatus, VerificationStatus
from ..providers.policy import DEVELOPMENT_CUTOFF_UTC

UTC = timezone.utc
NY = ZoneInfo("America/New_York")
HISTORICAL_UNIVERSE_VERSION = "historical-universe-2016-2019-1.0.0"

TARGET_START_DATE = date(2016, 1, 1)
TARGET_END_DATE = date(2019, 12, 31)
TARGET_YEARS = (2016, 2017, 2018, 2019)
TARGET_EXCHANGES = ("XNAS", "XNYS")


def ny_midnight_utc(d: date) -> datetime:
    return datetime.combine(d, time(0, 0), tzinfo=NY).astimezone(UTC)


TARGET_START_UTC = ny_midnight_utc(TARGET_START_DATE)                          # 2016-01-01T05:00:00Z
TARGET_END_EXCLUSIVE_UTC = ny_midnight_utc(TARGET_END_DATE + timedelta(days=1))  # 2020-01-01T05:00:00Z
FROZEN_ARCHIVE_START_UTC = TARGET_END_EXCLUSIVE_UTC


class OutOfScopeWindowError(RequestValidationError):
    """Before 2016-01-01 (no 2006-2015 bulk work is authorised in this phase)."""


class FrozenArchiveBoundaryError(RequestValidationError):
    """Reaches the validated, frozen 2020-2026 archive."""


class CurrentListAsHistoryError(RequestValidationError):
    """A current-snapshot source was offered as historical membership evidence."""


class DuplicateSecurityError(RequestValidationError):
    pass


class AmbiguousMappingError(RequestValidationError):
    pass


class PilotNotAuthorizedError(RuntimeError):
    pass


def _utc(x: Any, name: str) -> datetime:
    if not isinstance(x, datetime) or x.tzinfo is None or x.utcoffset() is None:
        raise RequestValidationError(f"{name} must be a timezone-aware datetime")
    return x.astimezone(UTC)


def require_target_window(start_utc: datetime, end_utc: datetime) -> Tuple[datetime, datetime]:
    """Validate a half-open [start, end) range against the 2016-2019 scope. Holdout is checked first."""
    s, e = _utc(start_utc, "start_utc"), _utc(end_utc, "end_utc")
    if e <= s:
        raise RequestValidationError("end_utc must be after start_utc")
    if e > DEVELOPMENT_CUTOFF_UTC or s >= DEVELOPMENT_CUTOFF_UTC:
        raise HoldoutAccessError(f"range reaches the sealed 2026+ partition ({e.isoformat()})")
    if e > TARGET_END_EXCLUSIVE_UTC:
        raise FrozenArchiveBoundaryError(
            f"end {e.isoformat()} is after {TARGET_END_EXCLUSIVE_UTC.isoformat()} (2019-12-31 NY); "
            "2020+ is the frozen archive and is never re-downloaded or rewritten here")
    if s < TARGET_START_UTC:
        raise OutOfScopeWindowError(f"start {s.isoformat()} precedes {TARGET_START_UTC.isoformat()} (2016-01-01 NY)")
    return s, e


def require_target_instant(t: datetime, name: str = "as_of_utc") -> datetime:
    u = _utc(t, name)
    if u >= DEVELOPMENT_CUTOFF_UTC:
        raise HoldoutAccessError(f"{name} {u.isoformat()} is inside the sealed 2026+ partition")
    if not (TARGET_START_UTC <= u < TARGET_END_EXCLUSIVE_UTC):
        raise FrozenArchiveBoundaryError(f"{name} {u.isoformat()} is outside 2016-01-01..2019-12-31 (NY)")
    return u


def require_target_date(d: date) -> date:
    if not isinstance(d, date) or isinstance(d, datetime):
        raise RequestValidationError("expected a date")
    if d >= DEVELOPMENT_CUTOFF_UTC.date():
        raise HoldoutAccessError(f"{d} is inside the sealed 2026+ partition")
    if d > TARGET_END_DATE:
        raise FrozenArchiveBoundaryError(f"{d} is after 2019-12-31")
    if d < TARGET_START_DATE:
        raise OutOfScopeWindowError(f"{d} is before 2016-01-01")
    return d


# ------------------------------------------------------------------------------------------------ status vocabulary
class CoverageState(str, Enum):
    VERIFIED = "VERIFIED"
    PARTIAL = "PARTIAL"
    UNKNOWN = "UNKNOWN"
    BLOCKED = "BLOCKED"
    NOT_SUPPORTED = "NOT_SUPPORTED"


_STATE_RANK = {CoverageState.BLOCKED: 0, CoverageState.NOT_SUPPORTED: 1, CoverageState.UNKNOWN: 2,
               CoverageState.PARTIAL: 3, CoverageState.VERIFIED: 4}


def as_state(x: Any) -> CoverageState:
    """None -> UNKNOWN (never optimistic). Anything not in the vocabulary is an error, not a guess."""
    if x is None:
        return CoverageState.UNKNOWN
    if isinstance(x, CoverageState):
        return x
    try:
        return CoverageState(str(x))
    except ValueError:
        raise RequestValidationError(f"unknown coverage state {x!r}") from None


def combine_states(states: Iterable[Any]) -> CoverageState:
    """Weakest wins: BLOCKED < NOT_SUPPORTED < UNKNOWN < PARTIAL < VERIFIED. Nothing known -> UNKNOWN."""
    ss = [as_state(s) for s in states]
    if not ss:
        return CoverageState.UNKNOWN
    return min(ss, key=lambda s: _STATE_RANK[s])


# ------------------------------------------------------------------------------------------- source capability
@dataclass(frozen=True)
class SourceCapability:
    """What one source can establish for the 2016-2019 NASDAQ/NYSE universe. Every claim is a CoverageState."""

    source_id: str
    source: str
    classification: str                     # PRIMARY | SECONDARY
    snapshot_only: bool                     # current-day list: never historical membership
    historical_coverage: str                # verified period, or "UNKNOWN"
    verified_years: Tuple[int, ...]
    exchanges: Tuple[str, ...]
    instrument_classes: str
    delisted_support: CoverageState
    pit_listing_history: CoverageState
    symbol_mappings: CoverageState
    effective_dates: CoverageState
    publication_dates: CoverageState
    provenance: CoverageState
    data_rights: CoverageState
    access_in_this_task: str                # e.g. NOT_ACCESSED | LOCAL_ARCHIVE_ONLY | DOCS_READ_ONLY
    limitations: Tuple[str, ...]
    evidence_refs: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.classification not in ("PRIMARY", "SECONDARY"):
            raise RequestValidationError("classification must be PRIMARY or SECONDARY")
        for f in ("delisted_support", "pit_listing_history", "symbol_mappings", "effective_dates",
                  "publication_dates", "provenance", "data_rights"):
            object.__setattr__(self, f, as_state(getattr(self, f)))
        if self.snapshot_only and self.pit_listing_history is not CoverageState.NOT_SUPPORTED:
            raise RequestValidationError(f"{self.source_id}: a current snapshot cannot claim PIT listing history")
        claims = (self.delisted_support, self.pit_listing_history, self.symbol_mappings, self.effective_dates,
                  self.publication_dates, self.provenance, self.data_rights)
        if any(c is not CoverageState.VERIFIED for c in claims) and not self.limitations:
            raise RequestValidationError(f"{self.source_id}: unverified claims need explicit limitations")
        object.__setattr__(self, "verified_years", tuple(sorted(set(self.verified_years))))

    def establishes_exchange_membership(self, exchange: str, year: int) -> bool:
        """True only when every membership-relevant claim is VERIFIED for that exchange and year."""
        if self.snapshot_only or exchange not in self.exchanges or year not in self.verified_years:
            return False
        return all(c is CoverageState.VERIFIED for c in (
            self.delisted_support, self.pit_listing_history, self.symbol_mappings, self.effective_dates,
            self.publication_dates, self.provenance, self.data_rights))

    def to_dict(self) -> Dict[str, Any]:
        d = {k: (v.value if isinstance(v, Enum) else v) for k, v in self.__dict__.items()}
        d["limitations"], d["evidence_refs"] = list(self.limitations), list(self.evidence_refs)
        d["verified_years"], d["exchanges"] = list(self.verified_years), list(self.exchanges)
        return d


_V, _P, _U, _B, _N = (CoverageState.VERIFIED, CoverageState.PARTIAL, CoverageState.UNKNOWN, CoverageState.BLOCKED,
                      CoverageState.NOT_SUPPORTED)

SOURCE_CAPABILITY_MATRIX: Tuple[SourceCapability, ...] = (
    SourceCapability(
        "nasdaq_symbol_directory", "Nasdaq Trader nasdaqlisted.txt / otherlisted.txt", "PRIMARY", True,
        "current day only (files 'updated periodically through-out each day'); no history stated", (),
        ("XNAS", "XNYS"), "Common/ADR not separated; ETF flag only in otherlisted.txt; Test Issue flag",
        _N, _N, _N, _U, _P, _P, _U, "DOCS_READ_ONLY (no file downloaded)",
        ("current snapshot: cannot show 2016-2019 membership or delisted names",
         "no ADR flag; ADR vs common needs another source",
         "file terms of use not verified"),
        ("https://www.nasdaqtrader.com/trader.aspx?id=symboldirdefs",)),
    SourceCapability(
        "nasdaq_daily_list", "Nasdaq Trader Daily List (monthly subscription)", "PRIMARY", False,
        "page states historical corporate-action data back to 1999 (not verified here)", (),
        ("XNAS",), "Nasdaq-listed securities; class detail UNKNOWN",
        _P, _P, _P, _U, _U, _U, _B, "DOCS_READ_ONLY",
        ("paid subscription + Nasdaq Global Data Agreement: blocked by the free-first / no-paid-data policy",
         "scope appears Nasdaq-only; NYSE coverage not stated",
         "claims taken from the product page only, nothing inspected"),
        ("https://www.nasdaqtrader.com/Trader.aspx?id=DailyListPD",)),
    SourceCapability(
        "nyse_listings_directory", "NYSE listings directory (web)", "PRIMARY", True,
        "UNKNOWN (page is a JavaScript shell; history not stated)", (),
        ("XNYS",), "Stocks/ETFs/REITs filter; ADR flag UNKNOWN",
        _N, _N, _N, _U, _U, _U, _U, "DOCS_READ_ONLY",
        ("treated as current-only until a historical archive is shown",
         "no public historical delisting archive found on the pages read"),
        ("https://www.nyse.com/listings_directory/stock",)),
    SourceCapability(
        "nyse_symbol_distribution", "NYSE 'Complete List of Eligible Securities' (Symbol_Distribution.xlsx)", "PRIMARY",
        True, "UNKNOWN (not downloaded)", (), ("XNYS",), "UNKNOWN",
        _N, _N, _N, _U, _U, _U, _U, "NOT_ACCESSED",
        ("data file, not downloaded in this task; assumed current-only until shown otherwise",),
        ("https://www.nyse.com/trading-data",)),
    SourceCapability(
        "sec_edgar_submissions", "SEC EDGAR submissions (filing index, formerNames, Forms 25/8-A/8-K/S-1/424B4/8-K12B)",
        "PRIMARY", False,
        "filings 1994+ observed in the local archive for 97 baseline-related CIKs only", (2016, 2017, 2018, 2019),
        ("XNAS", "XNYS"), "issuer-level; security class only from document text",
        _P, _P, _N, _P, _V, _V, _P, "LOCAL_ARCHIVE_ONLY (no new request; O-1 contact still missing)",
        ("filer registry, not exchange listing state: a filing date is not the listing effective date",
         "'tickers'/'exchanges' fields are current-only; formerNames are company names, not ticker history",
         "Form 25 / 8-A12B often concern notes or preferreds; the security must be read from the document",
         "local archive covers only the 93 baseline issuers and a few related CIKs",
         "new requests need a declared User-Agent contact (owner decision O-1)"),
        ("local_market_data/phase1_closure_v1/security_identity_evidence_*",)),
    SourceCapability(
        "sec_company_tickers_exchange", "SEC company_tickers_exchange.json", "SECONDARY", True,
        "current snapshot only", (), ("XNAS", "XNYS"), "issuer-level ticker list",
        _N, _N, _N, _N, _U, _P, _P, "LOCAL_ARCHIVE_ONLY",
        ("current snapshot: using it for 2016-2019 would be survivorship-biased and is refused",),),
    SourceCapability(
        "alpaca_assets", "Alpaca /v2/assets", "SECONDARY", True,
        "current snapshot (active + inactive by default); no listing/delisting dates", (), ("XNAS", "XNYS"),
        "class/tradable flags; ADR flag UNKNOWN",
        _P, _N, _N, _N, _N, _P, _B, "DOCS_READ_ONLY",
        ("inactive status has no date: cannot place a delisting in time",
         "only the current exchange is returned",
         "storage of provider data blocked until O-2"),
        ("https://docs.alpaca.markets/us/reference/get-v2-assets-1.md",)),
    SourceCapability(
        "alpaca_bars_asof", "Alpaca historical bars 'asof' symbol mapping", "SECONDARY", False,
        "bars 'Since 2016' (public docs; not account-verified)", (), ("US_CONSOLIDATED",), "bars only",
        _U, _N, _P, _U, _U, _P, _B, "DOCS_READ_ONLY",
        ("asof maps renames for an entity; documented limitation: available the day after the rename",
         "delisted-symbol behaviour NOT STATED in docs",
         "not a universe source: it cannot list what existed"),
        ("https://docs.alpaca.markets/reference/stockbars", "https://docs.alpaca.markets/docs/market-data-faq")),
    SourceCapability(
        "alpaca_corporate_actions", "Alpaca /v1/corporate-actions", "SECONDARY", False,
        "earliest coverage NOT STATED", (), ("US_CONSOLIDATED",),
        "types include name_change, cash/stock mergers, worthless_removal, spin_off, splits, dividends",
        _U, _N, _P, _U, _U, _P, _B, "DOCS_READ_ONLY",
        ("docs: 'no guarantees on the creation time of corporate actions' -> publication time UNKNOWN",
         "2016-2019 completeness unmeasured; storage blocked until O-2"),
        ("https://docs.alpaca.markets/us/reference/corporateactions-1.md",)),
    SourceCapability(
        "alpha_vantage_listing_status", "Alpha Vantage LISTING_STATUS (active/delisted)", "SECONDARY", False,
        "delisted list from 2010-01-01 per 2026-12-08 assessment (not re-read)", (), ("XNAS", "XNYS"),
        "assetType Stock/ETF; ADR UNKNOWN",
        _P, _P, _U, _U, _U, _U, _U, "NOT_ACCESSED",
        ("third-party; 25 requests/day free tier; terms not verified for storage",),
        ("local_market_data/free_first_policy_phase_ab_v1/01_FREE_SOURCE_ASSESSMENT.md",)),
    SourceCapability(
        "wayback_nasdaq_directory", "Internet Archive captures of Nasdaq Trader directory files", "SECONDARY", False,
        "sparse, capture-dependent; none archived locally", (), ("XNAS", "XNYS"), "as directory files",
        _P, _P, _U, _U, _P, _P, _U, "NOT_ACCESSED",
        ("capture dates are not exchange effective dates", "gaps between captures miss short-lived listings",
         "terms of reuse not verified"),),
    SourceCapability(
        "security_master_v4_2", "Existing Phase 1 security master v4.2 (93 equities)", "SECONDARY", False,
        "intervals start at the 2019-12-31 boundary; nothing before 2020 represented", (), ("XNAS", "XNYS"),
        "93 COMMON_STOCK records (0 ADR)",
        _N, _N, _P, _P, _U, _V, _V, "LOCAL_ARCHIVE_ONLY",
        ("survivor-selected watchlist: 0 delisted securities by construction",
         "listing starts clamped to 2019-12-31: no 2016-2019 listing interval evidence"),
        ("local_market_data/phase1_closure_v1/security_master_v4_2/security_master_v4_manifest.json",)),
    SourceCapability(
        "commercial_security_master", "Commercial vendors (e.g. Nasdaq Daily List, CRSP, Databento, Sharadar)",
        "SECONDARY", False, "vendor-stated; not evaluated", (), ("XNAS", "XNYS"), "vendor-specific",
        _U, _U, _U, _U, _U, _U, _B, "NOT_ACCESSED",
        ("paid data is excluded by the free-first policy; listed only so the gap is explicit",),),
)


def exchange_membership_sources(exchange: str, year: int,
                                matrix: Sequence[SourceCapability] = SOURCE_CAPABILITY_MATRIX) -> Tuple[str, ...]:
    return tuple(s.source_id for s in matrix if s.establishes_exchange_membership(exchange, year))


def pit_universe_completeness(matrix: Sequence[SourceCapability] = SOURCE_CAPABILITY_MATRIX) -> Dict[str, Any]:
    """Per exchange/year: VERIFIED only if some source fully establishes membership; else UNKNOWN."""
    out: Dict[str, Any] = {}
    for ex in TARGET_EXCHANGES:
        for y in TARGET_YEARS:
            srcs = exchange_membership_sources(ex, y, matrix)
            out[f"{ex}:{y}"] = {"state": (CoverageState.VERIFIED if srcs else CoverageState.UNKNOWN).value,
                                "sources": list(srcs)}
    out["overall"] = combine_states(v["state"] for v in out.values()).value
    return out


SNAPSHOT_ONLY_SOURCE_IDS = frozenset(s.source_id for s in SOURCE_CAPABILITY_MATRIX if s.snapshot_only)
# Sources that may supply listing facts or seed the historical roster: registered, not a current snapshot, and with
# some point-in-time listing-history capability (pit_listing_history not NOT_SUPPORTED). This refuses e.g. the
# survivor-selected security_master_v4_2 and the Alpaca asof/corporate-action feeds (iteration 03, R2-03).
HISTORICAL_SOURCE_IDS = frozenset(s.source_id for s in SOURCE_CAPABILITY_MATRIX
                                  if not s.snapshot_only and s.pit_listing_history is not CoverageState.NOT_SUPPORTED)
_SOURCE_BY_ID = {s.source_id: s for s in SOURCE_CAPABILITY_MATRIX}
_TEST_SOURCE_RE = re.compile(r"^(synthetic|fake)([_:.-][A-Za-z0-9_.:-]*)?$")


def is_test_source(source_id: str) -> bool:
    return bool(_TEST_SOURCE_RE.fullmatch((source_id or "").strip()))


def require_historical_source(source_id: str, *, allow_test: bool = False) -> str:
    """Listing facts and roster entries may come only from ``HISTORICAL_SOURCE_IDS``. Snapshot sources, unregistered
    names (aliases such as 'nasdaqlisted') and sources without PIT listing capability are refused. ``synthetic*`` /
    ``fake*`` test sources are refused unless the caller opts in explicitly with ``allow_test=True``."""
    sid = (source_id or "").strip()
    if sid in SNAPSHOT_ONLY_SOURCE_IDS:
        raise CurrentListAsHistoryError(f"{sid} is a current snapshot and cannot provide historical listing facts")
    if is_test_source(sid):
        if not allow_test:
            raise CurrentListAsHistoryError(f"{sid!r} is a test source; test sources need an explicit opt-in")
        return sid
    if sid not in HISTORICAL_SOURCE_IDS:
        raise CurrentListAsHistoryError(f"{sid!r} is not a registered source with point-in-time listing capability "
                                        "(see SOURCE_CAPABILITY_MATRIX)")
    return sid


def require_coverage_source(cov: ListingCoverage, *, allow_test: bool = False) -> None:
    """A COMPLETE_VERIFIED coverage record can make a snapshot survivorship-bias free, so its source must establish
    exchange membership for every covered exchange and year (``SourceCapability.establishes_exchange_membership``).
    No source in this task does; test sources only with an explicit opt-in."""
    sid = require_historical_source(cov.source_id, allow_test=allow_test)
    if cov.status is not CoverageStatus.COMPLETE_VERIFIED or is_test_source(sid):
        return
    cap = _SOURCE_BY_ID[sid]
    for ex in cov.exchanges:
        for y in range(cov.start.year, cov.end.year + 1):
            if not cap.establishes_exchange_membership(ex, y):
                raise CurrentListAsHistoryError(f"coverage from {sid} cannot be COMPLETE_VERIFIED for {ex} {y}: the "
                                                "source does not establish exchange membership")


# --------------------------------------------------------------------------------------------- securities
class InstrumentClass(str, Enum):
    COMMON_STOCK = "COMMON_STOCK"
    ADR = "ADR"
    ETF = "ETF"
    WARRANT = "WARRANT"
    PREFERRED = "PREFERRED"
    RIGHT = "RIGHT"
    UNIT = "UNIT"
    OTHER_UNSUPPORTED = "OTHER_UNSUPPORTED"
    UNKNOWN = "UNKNOWN"


ELIGIBLE_CLASSES = frozenset({InstrumentClass.COMMON_STOCK, InstrumentClass.ADR})


class Eligibility(str, Enum):
    ELIGIBLE = "ELIGIBLE"
    EXCLUDED = "EXCLUDED"
    UNRESOLVED = "UNRESOLVED"


_LISTING_CLASS = {InstrumentClass.COMMON_STOCK: SecurityClass.COMMON, InstrumentClass.ADR: SecurityClass.ADR,
                  InstrumentClass.ETF: SecurityClass.ETF, InstrumentClass.PREFERRED: SecurityClass.PREFERRED}


def stable_security_id(*, cik: Optional[str] = None, cusip: Optional[str] = None, figi: Optional[str] = None,
                       issuer_id: Optional[str] = None, instrument_class: InstrumentClass,
                       share_class: str = "COMMON") -> Optional[str]:
    """Reuses ``PointInTimeSecurityMaster.build_permanent_instrument_id``. No anchor -> None (never a ticker ID)."""
    from .security_master import PointInTimeSecurityMaster, SecurityType

    if instrument_class not in ELIGIBLE_CLASSES:
        return None
    st = SecurityType.COMMON_STOCK if instrument_class is InstrumentClass.COMMON_STOCK else SecurityType.ADR
    sid, status = PointInTimeSecurityMaster.build_permanent_instrument_id(
        issuer_id=issuer_id, cusip=cusip, figi=figi, cik=cik, security_type=st, share_class=share_class)
    return sid if status == "VERIFIED_PERMANENT_ID" else None


_SID_RE = re.compile(r"^(US:SEC#[0-9a-f]{24}|UNRESOLVED#(?!(?:ticker|symbol|sym|tkr):)[a-z][a-z0-9_.-]{1,40}:"
                     r"[A-Za-z0-9_.:-]{1,120})$")
# UNRESOLVED ids must be namespaced ``UNRESOLVED#<source-namespace>:<record>``; a bare ``UNRESOLVED#AAPL`` or a
# ``ticker:``/``symbol:`` namespace is a ticker label and is refused (iteration 03, R2-07).


@dataclass(frozen=True)
class DiscoveredSecurity:
    """One discovered security. Existence is not bar availability; UNKNOWN fields stay UNKNOWN."""

    security_id: str
    instrument_class: InstrumentClass
    classification_state: CoverageState
    primary_venue: Optional[str]
    source_id: str
    source_version: str
    source_published_utc: Optional[datetime]
    verification_state: CoverageState
    identifiers: Tuple[Tuple[str, str], ...] = ()      # e.g. (("CIK", "0000320193"), ("CUSIP", "..."))
    share_class: str = "COMMON"
    first_listing_date: Optional[date] = None
    delisting_date: Optional[date] = None
    known_gaps: Tuple[str, ...] = ()
    test_fixture: bool = False          # explicit opt-in for synthetic/fake sources (tests only)

    def __post_init__(self) -> None:
        if not isinstance(self.instrument_class, InstrumentClass):
            raise RequestValidationError("instrument_class must be an InstrumentClass")
        object.__setattr__(self, "classification_state", as_state(self.classification_state))
        object.__setattr__(self, "verification_state", as_state(self.verification_state))
        if not _SID_RE.fullmatch(self.security_id or ""):
            raise RequestValidationError(
                f"security_id {self.security_id!r} must be a permanent ID (US:SEC#...) or an explicit UNRESOLVED#...; "
                "a ticker is never a security identity")
        if self.security_id.startswith("UNRESOLVED#") and self.verification_state is CoverageState.VERIFIED:
            raise RequestValidationError("an UNRESOLVED identity cannot be VERIFIED")
        if not self.source_id.strip() or not self.source_version.strip():
            raise RequestValidationError("source_id and source_version are required")
        # the roster itself is historical knowledge: a current list cannot even seed it (iteration 03, R2-03)
        require_historical_source(self.source_id, allow_test=self.test_fixture)
        if self.source_published_utc is None:
            raise RequestValidationError("source_published_utc is required: it is when the security first became "
                                         "knowable (earliest public record), and gates point-in-time snapshots")
        object.__setattr__(self, "source_published_utc", _utc(self.source_published_utc, "source_published_utc"))
        for d_ in (self.first_listing_date, self.delisting_date, self.source_published_utc.date()):
            if d_ is not None and d_ >= DEVELOPMENT_CUTOFF_UTC.date():
                raise HoldoutAccessError(f"{self.security_id}: date {d_} is inside the sealed 2026+ partition")
        if self.first_listing_date and self.delisting_date and self.delisting_date <= self.first_listing_date:
            raise RequestValidationError("delisting_date must be after first_listing_date")
        ids = tuple(sorted((str(k).upper(), str(v).strip()) for k, v in self.identifiers if str(v).strip()))
        object.__setattr__(self, "identifiers", ids)
        object.__setattr__(self, "known_gaps", tuple(self.known_gaps))

    @property
    def identity_resolved(self) -> bool:
        return not self.security_id.startswith("UNRESOLVED#")

    @property
    def class_eligibility(self) -> Eligibility:
        """Class and identity only. Venue is NOT decided here: it is point-in-time (``HistoricalUniverse``);
        ``primary_venue`` is informational and undated."""
        if self.instrument_class is InstrumentClass.UNKNOWN or self.classification_state is not CoverageState.VERIFIED:
            return Eligibility.UNRESOLVED
        if self.instrument_class not in ELIGIBLE_CLASSES:
            return Eligibility.EXCLUDED
        if not self.identity_resolved:
            return Eligibility.UNRESOLVED
        return Eligibility.ELIGIBLE

    eligibility = class_eligibility

    def to_dict(self) -> Dict[str, Any]:
        return {"security_id": self.security_id, "instrument_class": self.instrument_class.value,
                "classification_state": self.classification_state.value, "primary_venue": self.primary_venue,
                "source_id": self.source_id, "source_version": self.source_version,
                "source_published_utc": self.source_published_utc.isoformat() if self.source_published_utc else None,
                "verification_state": self.verification_state.value, "identifiers": [list(p) for p in self.identifiers],
                "share_class": self.share_class,
                "first_listing_date": self.first_listing_date.isoformat() if self.first_listing_date else None,
                "delisting_date": self.delisting_date.isoformat() if self.delisting_date else None,
                "known_gaps": list(self.known_gaps), "eligibility": self.eligibility.value}


@dataclass(frozen=True)
class EventTiming:
    """The four times the brief separates. PIT knowledge uses ``published_utc`` (first authoritative public record of
    the effective change); announcement and researcher-availability are provenance, never shortcuts around it."""

    effective_utc: datetime
    published_utc: datetime
    announced_utc: Optional[datetime] = None
    available_to_researcher_utc: Optional[datetime] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "effective_utc", _utc(self.effective_utc, "effective_utc"))
        object.__setattr__(self, "published_utc", _utc(self.published_utc, "published_utc"))
        if self.announced_utc is not None:
            a = _utc(self.announced_utc, "announced_utc")
            if a > self.published_utc:
                raise RequestValidationError("announced_utc after published_utc: the announcement is a publication")
            object.__setattr__(self, "announced_utc", a)
        if self.available_to_researcher_utc is not None:
            r = _utc(self.available_to_researcher_utc, "available_to_researcher_utc")
            if r < self.published_utc:
                raise RequestValidationError("information cannot reach the researcher before it was published")
            object.__setattr__(self, "available_to_researcher_utc", r)


def listing_event(security: DiscoveredSecurity, event_type: ListingEventType, timing: EventTiming, *, symbol: str,
                  exchange_mic: str, source_id: str, source_record_id: str, verification_status: Any,
                  previous_symbol: Optional[str] = None, previous_exchange_mic: Optional[str] = None,
                  counterparty_security_id: Optional[str] = None,
                  limitations: Tuple[str, ...] = (), allow_test_source: bool = False,
                  security_class: Optional[SecurityClass] = None) -> ListingHistoryEvent:
    """Build a reviewed ``ListingHistoryEvent`` from a discovered security. Snapshot/unregistered sources refused."""
    require_historical_source(source_id, allow_test=allow_test_source)
    extra = []
    if timing.announced_utc is not None:
        extra.append(f"announced_utc={timing.announced_utc.isoformat()}")
    if timing.available_to_researcher_utc is not None:
        extra.append(f"available_to_researcher_utc={timing.available_to_researcher_utc.isoformat()}")
    return ListingHistoryEvent(
        security_id=security.security_id, event_type=event_type, effective_utc=timing.effective_utc,
        published_utc=timing.published_utc, symbol=symbol, exchange_mic=exchange_mic, source_id=source_id,
        source_record_id=source_record_id, verification_status=verification_status, previous_symbol=previous_symbol,
        previous_exchange_mic=previous_exchange_mic,
        security_class=(security_class if security_class is not None
                        else _LISTING_CLASS.get(security.instrument_class, SecurityClass.UNKNOWN)),
        counterparty_security_id=counterparty_security_id, limitations=tuple(limitations) + tuple(extra))


# ------------------------------------------------------------------------------------------------ the universe
CATEGORY_KEYS = (
    "active_on_2016_01_01", "first_listed_2016", "first_listed_2017", "first_listed_2018", "first_listed_2019",
    "delisted_2016_2019", "acquired_or_merged_2016_2019", "exchange_transfers_2016_2019", "symbol_changes_2016_2019",
    "adrs_active_2016_2019", "incomplete_identity_history", "unresolved_exchange_membership",
)


VERIFIED_EVENT_STATUSES = frozenset({VerificationStatus.VERIFIED_PRIMARY_SOURCE, VerificationStatus.CROSS_CHECKED})


class HistoricalUniverse:
    """2016-2019 NASDAQ/NYSE universe over a ``ListingHistoryBook``. Snapshots are point-in-time.

    A snapshot at ``t`` uses only events effective AND published by ``t``. Venue comes from that point-in-time state
    (never from ``DiscoveredSecurity.primary_venue``, which is informational). A security with no listing state known
    at ``t`` is ``unresolved`` (with id and reason) unless verified listing coverage for both exchanges says it was not
    listed, or a LISTED event already published by ``t`` takes effect later (announced listing -> ``pre_listing``).
    The roster is point-in-time too: a security enters snapshots only from its ``source_published_utc`` (earliest
    public record) or its first event publication. Adding securities or events published after ``t`` never changes the
    snapshot at ``t``, including ``snapshot_sha256``. Synthetic/fake sources need ``allow_test_sources=True``."""

    def __init__(self, securities: Sequence[DiscoveredSecurity], events: Sequence[ListingHistoryEvent], *,
                 coverage: Sequence[ListingCoverage] = (), source_registry: Optional[Sequence[Dict[str, str]]] = None,
                 allow_test_sources: bool = False) -> None:
        self.allow_test_sources = bool(allow_test_sources)
        by_id: Dict[str, DiscoveredSecurity] = {}
        anchors: Dict[Tuple[str, str, str, str], str] = {}
        for s in securities:
            if s.security_id in by_id:
                raise DuplicateSecurityError(f"duplicate security_id {s.security_id}")
            require_historical_source(s.source_id, allow_test=self.allow_test_sources)
            # (2026+ publication dates are already refused by DiscoveredSecurity itself)
            by_id[s.security_id] = s
            for k, v in s.identifiers:
                key = (k, v, s.instrument_class.value, s.share_class.upper())
                if key in anchors and anchors[key] != s.security_id:
                    raise DuplicateSecurityError(
                        f"identifier {k}={v} ({s.instrument_class.value}/{s.share_class}) maps to both "
                        f"{anchors[key]} and {s.security_id}")
                anchors[key] = s.security_id
        changes: Dict[str, List[Tuple[datetime, SecurityClass]]] = {}
        same_instant: Dict[Tuple[str, datetime], Tuple[SecurityClass, str]] = {}
        for e in events:
            if e.event_type is ListingEventType.CLASS_CHANGE:
                prior = same_instant.get((e.security_id, e.effective_utc))
                if prior is not None and prior[0] is not e.security_class:
                    # Phase 2.4 (R5-01): two CLASS_CHANGEs for one security at one instant that disagree have no
                    # defined order; refuse instead of letting input order decide the class in force
                    raise RequestValidationError(
                        f"events {prior[1]} and {e.event_id}: contradictory CLASS_CHANGEs for {e.security_id} at "
                        f"{e.effective_utc.isoformat()} ({prior[0].value} vs {e.security_class.value})")
                same_instant.setdefault((e.security_id, e.effective_utc), (e.security_class, e.event_id))
                changes.setdefault(e.security_id, []).append((e.effective_utc, e.security_class))

        def class_in_force(sid: str, at: datetime, strictly_before: bool = False) -> SecurityClass:
            """Class at ``at`` with complete loaded knowledge: discovered class, then CLASS_CHANGEs in effective order."""
            cls = _LISTING_CLASS.get(by_id[sid].instrument_class, SecurityClass.UNKNOWN)
            for when, c in sorted(changes.get(sid, ()), key=lambda x: x[0]):
                if when < at or (when == at and not strictly_before):
                    cls = c
            return cls

        for e in events:
            if e.security_id not in by_id:
                raise RequestValidationError(f"event {e.event_id} references unknown security {e.security_id}")
            require_historical_source(e.source_id, allow_test=self.allow_test_sources)
            # Phase 2.4 (R5-04): holdout first, so a sealed-partition event is reported as holdout access before
            # any class check reads it
            if e.effective_utc >= DEVELOPMENT_CUTOFF_UTC or e.published_utc >= DEVELOPMENT_CUTOFF_UTC:
                raise HoldoutAccessError(f"event {e.event_id} is dated inside the sealed 2026+ partition")
            if e.event_type is ListingEventType.CLASS_CHANGE:
                if e.security_class is class_in_force(e.security_id, e.effective_utc, strictly_before=True):
                    raise RequestValidationError(
                        f"event {e.event_id}: CLASS_CHANGE to the class already in force ({e.security_class.value}) "
                        "implies an unrecorded earlier class; record the earlier change instead")
            elif e.security_class is not SecurityClass.UNKNOWN:
                in_force = class_in_force(e.security_id, e.effective_utc)
                if e.security_class is not in_force:
                    raise RequestValidationError(
                        f"event {e.event_id} class {e.security_class.value} contradicts the class in force at its "
                        f"effective time ({in_force.value})")
        for c in coverage:
            require_coverage_source(c, allow_test=self.allow_test_sources)
            if c.start > c.end:
                raise RequestValidationError(f"coverage {c.source_id} starts after it ends")
            if c.end >= DEVELOPMENT_CUTOFF_UTC.date():
                raise HoldoutAccessError(f"coverage {c.source_id} reaches into the sealed 2026+ partition")
        self.coverage = tuple(coverage)
        self.securities = dict(sorted(by_id.items()))
        kw = {} if source_registry is None else {"source_registry": source_registry}
        self.book = ListingHistoryBook(events, coverage, **kw)
        self._by_sec: Dict[str, Tuple[ListingHistoryEvent, ...]] = {}
        for e in self.book.events:
            self._by_sec[e.security_id] = self._by_sec.get(e.security_id, ()) + (e,)
        self._check_ambiguous_symbols()

    # -- integrity
    def _check_ambiguous_symbols(self) -> None:
        """One ticker, one security at a time, across BOTH venues, checked on the retrospective member runs of EVERY
        loaded security (a superset of the exported intervals: securities the export later drops are included, which
        fails closed; iteration 05, R4-01; Phase 2.4, R5-05 wording): the consolidated tape and the
        downloader's ``SymbolIdentity`` are keyed by symbol only. Point-in-time views may transiently show two
        securities with one ticker (e.g. a late-published delisting before reuse); snapshot rows carry the
        security id, so that is not ambiguous there."""
        by_key: Dict[str, List[Tuple[datetime, datetime, str]]] = {}
        for sid in self.securities:
            for sym, s_, e_ in self._retro_runs(sid):
                by_key.setdefault(sym, []).append((s_, e_, sid))
        for tkr, rs in by_key.items():
            rs = sorted(rs)
            for i in range(len(rs)):
                for j in range(i + 1, len(rs)):
                    (s1, e1, a), (s2, e2, b) = rs[i], rs[j]
                    if a != b and s2 < e1:
                        raise AmbiguousMappingError(f"{tkr} maps to {a} and {b} over overlapping intervals "
                                                    f"({s2.isoformat()} .. {min(e1, e2).isoformat()})")

    def _retro_runs(self, sid: str) -> List[List[Any]]:
        """Member runs [symbol, start, end) inside the window, classified at every effective change point with all
        loaded knowledge (retrospective). The export and the ambiguity check both use this."""
        evs = self._by_sec.get(sid, ())
        know = max([TARGET_START_UTC] + [e.published_utc for e in evs])
        points = sorted({TARGET_START_UTC} | {e.effective_utc for e in evs
                                              if TARGET_START_UTC < e.effective_utc < TARGET_END_EXCLUSIVE_UTC})
        bounds = points + [TARGET_END_EXCLUSIVE_UTC]
        runs: List[List[Any]] = []
        for i, c in enumerate(points):
            b_, row = self._classify(sid, c, max(know, c), complete=False)
            sym = row["symbol"] if b_ == "member" else None
            if sym is not None and runs and runs[-1][0] == sym and runs[-1][2] == c:
                runs[-1][2] = bounds[i + 1]
            elif sym is not None:
                runs.append([sym, c, bounds[i + 1]])
        return runs

    def _covered_all(self, d: date) -> bool:
        return all(self.book._covered(x, d) for x in TARGET_EXCHANGES)

    def _events_verified(self, sid: str, upto: Optional[datetime] = None) -> bool:
        evs = [e for e in self._by_sec.get(sid, ()) if upto is None or e.published_utc <= upto]
        return bool(evs) and all(e.verification_status in VERIFIED_EVENT_STATUSES for e in evs)

    # -- point-in-time classification (single source of truth for snapshots AND the downloader export)
    def _known_at(self, sid: str, t: datetime) -> bool:
        """The security is part of the roster at ``t`` only once its own record (``source_published_utc``, which carries
        its class, classification and identity) was published by ``t`` (R2-01). Events about a security whose record is
        not yet published do not make it known: its attributes would be hindsight (iteration 05, R4-05)."""
        return self.securities[sid].source_published_utc <= t

    def _pit_class(self, sid: str, eff: datetime, know: datetime) -> str:
        """Class in force at ``eff`` with knowledge ``know``: the discovered class, changed only by CLASS_CHANGE
        events (iteration 04, R3-02), including a change to UNKNOWN (iteration 05, R4-02). Ordinary events never move
        the class."""
        cls = _LISTING_CLASS.get(self.securities[sid].instrument_class, SecurityClass.UNKNOWN).value
        for e in self._by_sec.get(sid, ()):
            if e.event_type is ListingEventType.CLASS_CHANGE and e.effective_utc <= eff and e.published_utc <= know:
                cls = e.security_class.value       # a change to UNKNOWN makes the class unknown (fails closed)
        return cls

    def _merger_open(self, sid: str, eff: datetime, know: datetime) -> bool:
        """A completed merger (effective and known) not followed by a later LISTED event: the listing state is
        inconsistent unless a DELISTED record ended it (then the status is no longer active anyway)."""
        last_merger, last_listed = None, None
        for e in self._by_sec.get(sid, ()):
            if e.effective_utc > eff or e.published_utc > know:
                continue
            if e.event_type is ListingEventType.MERGER_COMPLETED:
                last_merger = e.effective_utc
            elif e.event_type is ListingEventType.LISTED:
                last_listed = e.effective_utc
        return last_merger is not None and (last_listed is None or last_listed <= last_merger)

    def _classify(self, sid: str, eff: datetime, know: datetime, complete: bool) -> Tuple[str, Dict[str, Any]]:
        """Bucket for one known security: member / excluded / unresolved / pre_listing / inactive / not_listed."""
        sec = self.securities[sid]
        st = self.book.state_as_of(sid, eff, knowledge_at_utc=know, allow_hindsight=know > eff)
        row = {"security_id": sid, "symbol": st.symbol, "exchange_mic": st.exchange_mic, "status": st.status.value,
               "instrument_class": sec.instrument_class.value}
        cls = sec.class_eligibility
        if cls is Eligibility.EXCLUDED:
            return "excluded", dict(row, reason=f"class {sec.instrument_class.value} excluded")
        if st.status is ListingStatus.UNKNOWN:
            announced = [e for e in self._by_sec.get(sid, ()) if e.event_type is ListingEventType.LISTED
                         and e.published_utc <= know and eff < e.effective_utc and e.exchange_mic in TARGET_EXCHANGES]
            if announced:
                return "pre_listing", dict(row, reason="listing announced by as-of, effective "
                                           + announced[0].effective_utc.isoformat() + " on " + announced[0].exchange_mic)
            if complete:
                return "not_listed", row           # verified coverage: genuinely not listed on XNAS/XNYS
            return "unresolved", dict(row, reason="no listing event known at as-of (point-in-time)")
        if st.status not in (ListingStatus.ACTIVE, ListingStatus.SUSPENDED):
            return "inactive", row
        if st.exchange_mic not in TARGET_EXCHANGES:
            return "excluded", dict(row, reason=f"venue {st.exchange_mic} at as-of")
        if cls is Eligibility.UNRESOLVED:
            return "unresolved", dict(row, reason="classification or identity unresolved")
        pit_cls = self._pit_class(sid, eff, know)
        if pit_cls != _LISTING_CLASS[sec.instrument_class].value:
            return "unresolved", dict(row, reason=f"point-in-time class {pit_cls} differs from discovered class "
                                                  f"{sec.instrument_class.value}")
        if self._merger_open(sid, eff, know):
            return "unresolved", dict(row, reason="merger completed but no delisting record: listing state "
                                                  "inconsistent")
        return "member", row

    def _pit_knowledge_sha256(self, t: datetime, known: Sequence[str]) -> str:
        """Digest of the full content a snapshot at ``t`` may see: known securities (all attributes), events published
        by ``t`` (all fields), the coverage records and the test-mode flag (iteration 04, R3-03). Coverage records
        carry no publication time; they are treated as known at every ``t`` (documented)."""
        evs = sorted([e.event_id, e.event_type.value, e.effective_utc.isoformat(), e.published_utc.isoformat(),
                      e.symbol, e.exchange_mic, e.source_id, e.source_record_id, e.verification_status.value,
                      e.previous_symbol, e.previous_exchange_mic, e.previous_security_id, e.security_class.value,
                      e.counterparty_security_id, list(e.limitations)]
                     for e in self.book.events if e.published_utc <= t and e.security_id in known)
        secs = [self.securities[sid].to_dict() for sid in sorted(known)]
        cov = sorted([c.source_id, list(c.exchanges), c.start.isoformat(), c.end.isoformat(), c.status.value,
                      c.evidence, list(c.limitations)] for c in self.coverage)
        return canonical_sha256({"securities": secs, "events": evs, "coverage": cov,
                                 "test_sources_allowed": self.allow_test_sources,
                                 # Phase 2.4 (R5-03): the registry decides which coverage counts as verified
                                 "source_registry_sha256": self.book.source_registry_sha256})

    # -- snapshots
    def snapshot(self, as_of_utc: datetime) -> Dict[str, Any]:
        t = require_target_instant(as_of_utc)
        ny_day = t.astimezone(NY).date()
        complete = self._covered_all(ny_day)
        buckets: Dict[str, List[Dict[str, Any]]] = {k: [] for k in ("member", "excluded", "unresolved", "pre_listing",
                                                                    "inactive", "not_listed")}
        known = [sid for sid in self.securities if self._known_at(sid, t)]
        for sid in known:
            b, row = self._classify(sid, t, t, complete)
            if b == "member":
                row = dict(row, events_verified=self._events_verified(sid, t))
            buckets[b].append(row)
        snap = {"version": HISTORICAL_UNIVERSE_VERSION, "as_of_utc": t.isoformat(), "as_of_ny_date": ny_day.isoformat(),
                "knowledge": "point-in-time", "exchanges": list(TARGET_EXCHANGES),
                "eligible_classes": sorted(c.value for c in ELIGIBLE_CLASSES),
                "membership_completeness": (CoverageState.VERIFIED if complete else CoverageState.UNKNOWN).value,
                "survivorship_bias_free": complete, "test_sources_allowed": self.allow_test_sources,
                "members": buckets["member"], "excluded": buckets["excluded"], "unresolved": buckets["unresolved"],
                "pre_listing": buckets["pre_listing"], "inactive": buckets["inactive"],
                "not_listed_count": len(buckets["not_listed"]),
                "pit_knowledge_sha256": self._pit_knowledge_sha256(t, known)}
        snap["snapshot_sha256"] = canonical_sha256(snap)
        return snap

    def annual_snapshots(self) -> Dict[str, Dict[str, Any]]:
        out = {}
        for y in TARGET_YEARS:
            out[f"{y}-start"] = self.snapshot(ny_midnight_utc(date(y, 1, 1)))
            out[f"{y}-end"] = self.snapshot(ny_midnight_utc(date(y + 1, 1, 1)) - timedelta(microseconds=1))
        return out

    # -- counts
    def _window_instants(self, sid: str) -> List[datetime]:
        """Every instant in the window at which the PIT classification of ``sid`` can change: window start, its own
        record's publication, and max(effective, published) of each event."""
        ts_ = {TARGET_START_UTC}
        cands = [self.securities[sid].source_published_utc] + [max(e.effective_utc, e.published_utc)
                                                                for e in self._by_sec.get(sid, ())]
        for k in cands:
            if TARGET_START_UTC <= k < TARGET_END_EXCLUSIVE_UTC:
                ts_.add(k)
        return sorted(ts_)

    def _active_on_target_in_window(self, sid: str) -> bool:
        """Member of the point-in-time snapshot at some instant in the window (same classifier as snapshots)."""
        return any(self._known_at(sid, t) and self._classify(sid, t, t, complete=False)[0] == "member"
                   for t in self._window_instants(sid))

    def category_counts(self) -> Dict[str, Dict[str, Any]]:
        """Counts over the LOADED evidence only, restricted to class-eligible securities on XNAS/XNYS. Event categories
        are retrospective over the window (labelled). ``exchange_wide`` stays UNKNOWN unless verified listing coverage
        exists for both exchanges on EVERY NY date of the window."""
        d, complete = TARGET_START_DATE, True
        while d <= TARGET_END_DATE and complete:
            complete = self._covered_all(d)
            d += timedelta(days=1)
        scope = CoverageState.VERIFIED.value if complete else CoverageState.UNKNOWN.value
        eligible = {s for s, sec in self.securities.items() if sec.class_eligibility is Eligibility.ELIGIBLE}

        def in_window(e: ListingHistoryEvent) -> bool:
            return TARGET_START_UTC <= e.effective_utc < TARGET_END_EXCLUSIVE_UTC

        def on_target(e: ListingHistoryEvent) -> bool:
            return e.exchange_mic in TARGET_EXCHANGES or (e.previous_exchange_mic or "") in TARGET_EXCHANGES

        def distinct(kind: ListingEventType) -> int:
            return len({e.security_id for e in self.book.events if e.event_type is kind and e.security_id in eligible
                        and in_window(e) and on_target(e)})

        def firsts(year: int) -> int:
            n = 0
            for sid in eligible:
                lst = [e for e in self._by_sec.get(sid, ()) if e.event_type is ListingEventType.LISTED
                       and e.exchange_mic in TARGET_EXCHANGES]
                if lst and in_window(lst[0]) and lst[0].effective_utc.astimezone(NY).year == year:
                    n += 1
            return n

        start_snap = self.snapshot(TARGET_START_UTC)
        snaps = self.annual_snapshots()
        observed = {
            "active_on_2016_01_01": len(start_snap["members"]),
            "first_listed_2016": firsts(2016), "first_listed_2017": firsts(2017),
            "first_listed_2018": firsts(2018), "first_listed_2019": firsts(2019),
            "delisted_2016_2019": distinct(ListingEventType.DELISTED),
            "acquired_or_merged_2016_2019": distinct(ListingEventType.MERGER_COMPLETED),
            "exchange_transfers_2016_2019": distinct(ListingEventType.EXCHANGE_CHANGE),
            "symbol_changes_2016_2019": distinct(ListingEventType.SYMBOL_CHANGE),
            "adrs_active_2016_2019": sum(1 for sid in eligible
                                         if self.securities[sid].instrument_class is InstrumentClass.ADR
                                         and self._active_on_target_in_window(sid)),
            "incomplete_identity_history": sum(1 for s in self.securities.values()
                                               if s.class_eligibility is not Eligibility.EXCLUDED
                                               and (not s.identity_resolved or s.known_gaps)),
            "unresolved_exchange_membership": len({r["security_id"] for sn in snaps.values()
                                                   for r in sn["unresolved"]}),
        }
        basis = {"active_on_2016_01_01": "point-in-time snapshot at 2016-01-01T00:00 NY",
                 "unresolved_exchange_membership": "securities unresolved in any annual PIT snapshot",
                 "incomplete_identity_history": "not class-EXCLUDED, and UNRESOLVED identity or declared known_gaps "
                                                "(all loaded securities, retrospective)",
                 "first_listed_2016": "RETROSPECTIVE (not point-in-time; includes events published after the window): "
                                      "first LISTED event on XNAS/XNYS effective in that NY year (earlier listings "
                                      "on other venues are ignored)",
                 "acquired_or_merged_2016_2019": "RETROSPECTIVE: class-eligible securities carrying a MERGER_COMPLETED "
                                                 "record (recorded on the security that ceases) effective in the "
                                                 "window; a merger recorded on both sides counts twice",
                 "adrs_active_2016_2019": "POINT-IN-TIME: eligible ADRs that are members of the PIT snapshot (same "
                                          "classifier) at some instant in the window"}
        for y in TARGET_YEARS:
            basis[f"first_listed_{y}"] = basis["first_listed_2016"]
        return {k: {"observed_in_loaded_evidence": observed[k], "exchange_wide": scope,
                    "basis": basis.get(k, "RETROSPECTIVE (not point-in-time; includes events published after the "
                                          "window): class-eligible securities, XNAS/XNYS events effective in the "
                                          "window")} for k in CATEGORY_KEYS}

    # -- downloader hand-off
    def symbol_identities(self, *, mapping_version: str, allow_test_export: bool = False) -> List[Any]:
        """Ticker intervals as the writer's ``SymbolIdentity`` rows, clipped to the target window.

        Derived from the SAME classification as ``snapshot()`` (``_classify``), evaluated at every effective change
        point inside the window with all loaded knowledge (retrospective labelling of bars, labelled as such in the
        evidence): an interval is exported only while the security is a ``member`` there (target venue, eligible and
        PIT class, no open merger). Further gates: VERIFIED identity, every loaded event VERIFIED_PRIMARY_SOURCE or
        CROSS_CHECKED, and no test-source fact unless ``allow_test_export=True`` (then tagged ``TEST_ONLY:``)."""
        from ..ingestion.identity import SymbolIdentity

        out = []
        for sid, sec in self.securities.items():
            if sec.class_eligibility is not Eligibility.ELIGIBLE or sec.verification_state is not CoverageState.VERIFIED:
                continue
            evs = self._by_sec.get(sid, ())
            if not self._events_verified(sid):
                continue
            test_src = is_test_source(sec.source_id) or any(is_test_source(e.source_id) for e in evs)
            if test_src and not allow_test_export:
                continue                 # test-source facts never reach the downloader without explicit opt-in
            runs = self._retro_runs(sid)
            prov = f"{HISTORICAL_UNIVERSE_VERSION}:{mapping_version}:retrospective"
            for sym, s_, e_ in runs:
                out.append(SymbolIdentity(symbol=sym, security_id=sid, mapping_version=mapping_version,
                                          identity_status="VERIFIED_PERMANENT_ID", valid_from_utc=s_, valid_to_utc=e_,
                                          source=("TEST_ONLY:" if test_src else "") + prov))
        return sorted(out, key=lambda i: (i.symbol, i.valid_from_utc, i.security_id))


# --------------------------------------------------------------------------------------- coverage inventory
FEED_SCOPE = {"sip": "CONSOLIDATED_SIP", "iex": "SINGLE_VENUE_IEX"}


@dataclass(frozen=True)
class CoverageInventoryRow:
    """Per-security availability. Existence, published capability, entitlement and actual bars are separate."""

    security_id: str
    historical_symbols: Tuple[str, ...]
    listing_exchanges: Tuple[str, ...]
    listing_interval: Tuple[Optional[str], Optional[str]]
    instrument_type: str
    requested_start_utc: datetime
    requested_end_utc: datetime
    provider: str
    feed: str
    timeframes: Tuple[str, ...]
    existence: CoverageState = CoverageState.UNKNOWN
    delisting_status: CoverageState = CoverageState.UNKNOWN
    published_source_coverage: CoverageState = CoverageState.UNKNOWN
    account_entitlement: CoverageState = CoverageState.UNKNOWN
    actual_bar_availability: CoverageState = CoverageState.UNKNOWN
    corporate_action_coverage: CoverageState = CoverageState.UNKNOWN
    pit_membership_completeness: CoverageState = CoverageState.UNKNOWN
    data_rights: CoverageState = CoverageState.UNKNOWN

    _STATE_FIELDS = ("existence", "delisting_status", "published_source_coverage", "account_entitlement",
                     "actual_bar_availability", "corporate_action_coverage", "pit_membership_completeness",
                     "data_rights")

    def __post_init__(self) -> None:
        if not _SID_RE.fullmatch(self.security_id or ""):
            raise RequestValidationError("inventory security_id must be a permanent US:SEC# id or UNRESOLVED#...")
        for f in self._STATE_FIELDS:
            object.__setattr__(self, f, as_state(getattr(self, f)))
        s, e = require_target_window(self.requested_start_utc, self.requested_end_utc)
        object.__setattr__(self, "requested_start_utc", s)
        object.__setattr__(self, "requested_end_utc", e)
        if self.feed not in FEED_SCOPE:
            raise RequestValidationError(f"feed must be explicit: one of {sorted(FEED_SCOPE)} (no silent default)")
        if not self.timeframes or any(t not in ("1m", "5m", "15m") for t in self.timeframes):
            raise RequestValidationError("timeframes must be a non-empty subset of 1m/5m/15m (grid-verified)")
        if self.actual_bar_availability is CoverageState.VERIFIED and (
                self.account_entitlement is not CoverageState.VERIFIED or self.data_rights is not CoverageState.VERIFIED):
            raise RequestValidationError("actual bar availability cannot be VERIFIED before entitlement and data rights")
        if self.actual_bar_availability is CoverageState.VERIFIED and self.existence is not CoverageState.VERIFIED:
            raise RequestValidationError("bars cannot be VERIFIED for a security whose existence is not VERIFIED")

    @property
    def feed_scope(self) -> str:
        return FEED_SCOPE[self.feed]

    @property
    def overall_readiness(self) -> CoverageState:
        return combine_states(getattr(self, f) for f in self._STATE_FIELDS)

    def to_dict(self) -> Dict[str, Any]:
        d = {"security_id": self.security_id, "historical_symbols": list(self.historical_symbols),
             "listing_exchanges": list(self.listing_exchanges), "listing_interval": list(self.listing_interval),
             "instrument_type": self.instrument_type, "requested_start_utc": self.requested_start_utc.isoformat(),
             "requested_end_utc": self.requested_end_utc.isoformat(), "provider": self.provider, "feed": self.feed,
             "feed_scope": self.feed_scope, "timeframes": list(self.timeframes)}
        for f in self._STATE_FIELDS:
            d[f] = getattr(self, f).value
        d["overall_readiness"] = self.overall_readiness.value
        return d


# --------------------------------------------------------------------------------------------- pilot spec
class PilotStage(str, Enum):
    A_METADATA_DISCOVERY = "A_METADATA_DISCOVERY"
    B_PROVIDER_COVERAGE = "B_PROVIDER_COVERAGE"
    C_OWNER_PERMISSIONS = "C_OWNER_PERMISSIONS"
    D_BOUNDED_PILOT = "D_BOUNDED_PILOT"
    E_FULL_BACKFILL = "E_FULL_BACKFILL"


_OWNER_REF_RE = re.compile(r"^OWNER-AUTH-(\d{4}-\d{2}-\d{2})-[A-Za-z0-9]+$")
BAR_STAGES = frozenset({PilotStage.D_BOUNDED_PILOT, PilotStage.E_FULL_BACKFILL})


def valid_owner_ref(ref: Optional[str]) -> bool:
    m = _OWNER_REF_RE.fullmatch(ref or "")
    if not m:
        return False
    try:
        date.fromisoformat(m.group(1))
    except ValueError:
        return False
    return True


@dataclass(frozen=True)
class HistoricalPilotSpec:
    """Dormant specification. Nothing here executes; ``assert_authorized`` only reports whether it could."""

    stage: PilotStage
    symbols: Tuple[str, ...]
    start_date: date = TARGET_START_DATE
    end_date: date = TARGET_END_DATE
    timeframe: str = "5m"
    feed: str = "sip"
    adjustment: str = "raw"
    session_policy: str = "ALL_SESSIONS_STORED_RTH_GRID_DQ"
    storage_root: Optional[str] = None
    o1_sec_contact_ref: Optional[str] = None
    o2_storage_confirmation_ref: Optional[str] = None
    a1_entitlement_ref: Optional[str] = None
    owner_authorization_ref: Optional[str] = None
    stage_d_pass_ref: Optional[str] = None
    account_rpm_allocation: Optional[int] = None

    def __post_init__(self) -> None:
        if not isinstance(self.stage, PilotStage):
            raise RequestValidationError("stage must be a PilotStage")
        require_target_date(self.start_date)
        require_target_date(self.end_date)
        if self.end_date < self.start_date:
            raise RequestValidationError("end_date before start_date")
        if self.timeframe not in ("1m", "5m", "15m"):
            raise RequestValidationError("timeframe must be 1m, 5m or 15m (1h has no verified grid)")
        if self.feed not in FEED_SCOPE:
            raise RequestValidationError("feed must be 'sip' or 'iex' explicitly")
        if self.adjustment != "raw":
            raise RequestValidationError("adjusted history is BLOCKED: no production corporate-action source")
        if self.stage in (PilotStage.D_BOUNDED_PILOT, PilotStage.E_FULL_BACKFILL) and not self.symbols:
            raise RequestValidationError("stages D/E need an explicit symbol list")
        syms = tuple(str(x).strip().upper() for x in self.symbols)
        if any(not x for x in syms):
            raise RequestValidationError("blank symbol in pilot symbol list")
        object.__setattr__(self, "symbols", tuple(sorted(dict.fromkeys(syms))))

    @property
    def start_utc(self) -> datetime:
        return ny_midnight_utc(self.start_date)

    @property
    def end_exclusive_utc(self) -> datetime:
        return ny_midnight_utc(self.end_date + timedelta(days=1))

    @property
    def feed_scope(self) -> str:
        return FEED_SCOPE[self.feed]

    def blockers(self) -> List[str]:
        b: List[str] = []
        if self.stage is PilotStage.A_METADATA_DISCOVERY and not self.o1_sec_contact_ref:
            b.append("O-1: SEC EDGAR User-Agent contact not provided (network discovery blocked)")
        if self.stage is PilotStage.B_PROVIDER_COVERAGE and not self.a1_entitlement_ref:
            b.append("A1: account entitlement probe not executed/authorised (entitlement and actual coverage UNKNOWN)")
        if self.stage in (PilotStage.D_BOUNDED_PILOT, PilotStage.E_FULL_BACKFILL, PilotStage.C_OWNER_PERMISSIONS):
            if not self.o2_storage_confirmation_ref:
                b.append("O-2: written storage/retention permission missing")
            if not self.a1_entitlement_ref:
                b.append("A1: account entitlement probe not executed/authorised")
        if self.stage in (PilotStage.D_BOUNDED_PILOT, PilotStage.E_FULL_BACKFILL):
            if not valid_owner_ref(self.owner_authorization_ref):
                b.append("owner_authorization_ref (OWNER-AUTH-YYYY-MM-DD-<id>) missing")
            if not self.storage_root:
                b.append("storage root not authorised")
            if self.account_rpm_allocation is None:
                b.append("account RPM allocation vs live bot not decided")
        if self.stage is PilotStage.E_FULL_BACKFILL and not self.stage_d_pass_ref:
            b.append("Stage D bounded pilot has not passed")
        if self.stage in BAR_STAGES:
            b.append("universe discovery (Stage A) incomplete: PIT membership UNKNOWN")
        return b

    def assert_authorized(self) -> None:
        bl = self.blockers()
        if bl:
            raise PilotNotAuthorizedError("; ".join(bl))

    def bars_requests(self, *, months_per_chunk: int = 1) -> List[BarsRequest]:
        """Planned requests for stages D/E only, after authorisation. Stages A/B/C never produce bar requests.
        Every request is clipped to the 2016-2019 window and carries an explicit in-chunk asof (require_asof=True).
        Phase 2.4: this spec remains the full-universe (Stage E) gate and stays blocked while PIT membership is
        UNKNOWN; the bounded pilot's authoritative request plan is ``providers.request_plan.build_pilot_plan``."""
        if self.stage not in BAR_STAGES:
            raise PilotNotAuthorizedError(f"{self.stage.value} is metadata/permission work: it never produces bar requests")
        self.assert_authorized()
        out: List[BarsRequest] = []
        y, m = self.start_date.year, self.start_date.month
        while True:
            s = max(date(y, m, 1), self.start_date)
            ny_, nm = y + (m - 1 + months_per_chunk) // 12, (m - 1 + months_per_chunk) % 12 + 1
            e = min(date(ny_, nm, 1), self.end_date + timedelta(days=1))
            su, eu = require_target_window(ny_midnight_utc(s), ny_midnight_utc(e))
            # Phase 2.4 (R1-02): every planned historical request carries an explicit asof = last date of its chunk
            out.append(BarsRequest(symbols=self.symbols, timeframe=self.timeframe, start_utc=su, end_utc=eu,
                                   feed=self.feed, adjustment=self.adjustment, asof=e - timedelta(days=1),
                                   require_asof=True))
            if e > self.end_date:
                break
            y, m = ny_, nm
        return out

    def to_dict(self) -> Dict[str, Any]:
        return {"stage": self.stage.value, "symbols": list(self.symbols), "start_date": self.start_date.isoformat(),
                "end_date": self.end_date.isoformat(), "start_utc": self.start_utc.isoformat(),
                "end_exclusive_utc": self.end_exclusive_utc.isoformat(), "timeframe": self.timeframe,
                "feed": self.feed, "feed_scope": self.feed_scope, "adjustment": self.adjustment,
                "session_policy": self.session_policy, "storage_root": self.storage_root,
                "blockers": self.blockers()}


# ------------------------------------------------------------------------------- 93-symbol baseline comparison
WINDOW_FORMS_IPO = frozenset({"S-1", "F-1"})
PERIODIC_FORMS = frozenset({"10-K", "10-Q", "20-F", "40-F"})
_NAME_NORM_RE = re.compile(r"[^A-Z0-9]")


def _norm_name(n: str) -> str:
    s = _NAME_NORM_RE.sub("", (n or "").upper())
    for suf in ("INCORPORATED", "INC", "CORPORATION", "CORP", "COMPANY", "CO", "PLC", "LTD", "DE", "NEW"):
        if s.endswith(suf):
            s = s[: -len(suf)]
    return s


def filings_from_submissions(main_doc: Mapping[str, Any], pages: Sequence[Mapping[str, Any]] = ()
                             ) -> List[Tuple[str, str, str, str]]:
    """(filingDate, form, items, accession) rows from an EDGAR submissions document and its paged files."""
    rows: List[Tuple[str, str, str, str]] = []

    def add(r: Mapping[str, Any]) -> None:
        n = len(r.get("form", []))
        items = r.get("items") or [""] * n
        acc = r.get("accessionNumber") or [""] * n
        for i in range(n):
            rows.append((r["filingDate"][i], r["form"][i], items[i] or "", acc[i] or ""))

    add(main_doc.get("filings", {}).get("recent", {}))
    for p in pages:
        add(p)
    return sorted(set(rows))


@dataclass(frozen=True)
class BaselineEvidence:
    """Inputs for one baseline symbol. ``boundary_*`` come from the verified Phase 1 master at 2019-12-31."""

    ticker: str
    cik: Optional[str]
    master_listing_effective: date
    boundary_symbol: Optional[str]
    boundary_exchange: Optional[str]
    master_lifecycle: str
    submissions_available: bool
    pages_complete: bool
    earliest_filing: Optional[str]
    filings: Tuple[Tuple[str, str, str, str], ...] = ()
    former_names: Tuple[Tuple[str, str, str], ...] = ()     # (name, from, to)
    current_name: str = ""


def classify_baseline(ev: BaselineEvidence) -> Dict[str, Any]:
    """Classify one baseline symbol for 2016-2019 from offline evidence. Statuses are honest: SEC filer continuity is
    PARTIAL evidence of listing continuity, never VERIFIED."""
    lo, hi = TARGET_START_DATE.isoformat(), TARGET_END_DATE.isoformat()
    inwin = [f for f in ev.filings if lo <= f[0] <= hi]
    flags: List[str] = []
    notes: List[str] = []
    out: Dict[str, Any] = {"ticker": ev.ticker, "cik": ev.cik, "boundary_symbol_2019_12_31": ev.boundary_symbol,
                           "boundary_exchange_2019_12_31": ev.boundary_exchange}

    if ev.master_listing_effective > TARGET_END_DATE:
        out.update(boundary_symbol_2019_12_31=None, boundary_exchange_2019_12_31=None)
        out.update(presence="NOT_YET_LISTED", presence_state=CoverageState.VERIFIED.value,
                   flags=["LISTED_AFTER_2019"], notes=[f"master listing effective {ev.master_listing_effective}"],
                   identity_state=CoverageState.VERIFIED.value, subsequently_delisted="NO (master lifecycle "
                   f"{ev.master_lifecycle})")
        return out
    if not ev.submissions_available or not ev.cik:
        out.update(presence="UNKNOWN", presence_state=CoverageState.UNKNOWN.value, flags=["NO_LOCAL_SEC_EVIDENCE"],
                   notes=["no archived submissions for the master CIK"], identity_state=CoverageState.UNKNOWN.value,
                   subsequently_delisted="UNKNOWN")
        return out

    prosp = sorted(f[0] for f in inwin if f[1] == "424B4")
    a12b = sorted(f[0] for f in inwin if f[1] == "8-A12B")

    def _periodic_before(d: str) -> bool:
        return any(f[1] in PERIODIC_FORMS and f[0] < d for f in ev.filings)

    def _reg_within_year_before(d: str) -> List[str]:
        y = (date.fromisoformat(d) - timedelta(days=365)).isoformat()
        return sorted(f[0] for f in ev.filings if f[1] in WINDOW_FORMS_IPO and y <= f[0] <= d)

    # IPO: a 424B4 in the window, an S-1/F-1 within the prior year (may be before 2016), and no periodic report
    # (10-K/10-Q/20-F/40-F) before it -> excludes follow-on offerings by existing registrants.
    ipo: List[str] = []
    for d in prosp:
        regs = _reg_within_year_before(d)
        if regs and not _periodic_before(d):
            ipo, prosp = regs, [d]
            break
    if not ipo:
        prosp = []
    # direct listing candidate: S-1/F-1 and 8-A12B in the window, no 424B4, no periodic report before the 8-A12B
    direct = [d for d in a12b if not _periodic_before(d) and _reg_within_year_before(d) and not ipo]
    spin = sorted(f[0] for f in inwin if f[1] == "10-12B")
    succ = sorted(f[0] for f in inwin if f[1] == "8-K12B")
    item301 = sorted(f[0] for f in inwin if f[1].startswith("8-K") and "3.01" in f[2].split(","))
    filer_new = ev.earliest_filing is not None and ev.earliest_filing > lo
    if ipo and prosp:
        flags.append("IPO_IN_WINDOW")
        notes.append(f"S-1/F-1 {ipo[0]}, 424B4 {prosp[0]} (filing dates, not listing effective dates)")
    if direct:
        flags.append("POSSIBLE_DIRECT_LISTING_IN_WINDOW")
        notes.append(f"S-1/F-1 + 8-A12B {direct[0]} without 424B4 or prior periodic reports (needs the document)")
    if spin:
        flags.append("SPINOFF_REGISTRATION_IN_WINDOW")
        notes.append(f"Form 10-12B {spin[0]}")
    if succ:
        flags.append("SUCCESSOR_ISSUER_IN_WINDOW")
        notes.append(f"8-K12B {succ[0]} (successor issuer: identity transformation; predecessor not in local archive)")
    if item301:
        flags.append("ITEM_3_01_NOTICE_IN_WINDOW")
        notes.append(f"8-K Item 3.01 (delisting/transfer notice) {', '.join(item301)}; security and direction "
                     "need the document")
    names = []
    for n, f_, t_ in ev.former_names:
        if lo <= (t_ or "")[:10] <= hi and _norm_name(n) != _norm_name(ev.current_name):
            if not any(_norm_name(n) == _norm_name(x[0]) for x in names):
                names.append((n, t_[:10]))
    if names:
        flags.append("NAME_CHANGE_IN_WINDOW")
        notes.append("former names ending in window: " + "; ".join(f"{n} (to {t})" for n, t in names)
                     + " - ticker change UNKNOWN from names alone")
    if ev.boundary_symbol and ev.boundary_symbol != ev.ticker:
        flags.append("DIFFERENT_SYMBOL_AT_2019_12_31")
        notes.append(f"symbol at 2019-12-31 was {ev.boundary_symbol} (verified Phase 1 mapping)")
    if filer_new and not (ipo and prosp) and not direct:
        flags.append("FILER_CREATED_IN_WINDOW_OR_LATER")
        notes.append(f"earliest filing {ev.earliest_filing}: the 2016 trading entity is a different, unlinked filer")
    if filer_new and ev.earliest_filing and ev.earliest_filing > hi:
        flags.append("PREDECESSOR_REQUIRED")

    if any(f in flags for f in ("IPO_IN_WINDOW", "SPINOFF_REGISTRATION_IN_WINDOW", "POSSIBLE_DIRECT_LISTING_IN_WINDOW")):
        presence, pstate = "LISTED_PARTWAY", CoverageState.PARTIAL
    elif flags and any(f in flags for f in ("SUCCESSOR_ISSUER_IN_WINDOW", "FILER_CREATED_IN_WINDOW_OR_LATER",
                                            "PREDECESSOR_REQUIRED")):
        presence, pstate = "IDENTITY_TRANSFORMED_OR_UNLINKED", CoverageState.UNKNOWN
    else:
        presence, pstate = "FILER_CONTINUOUS_LISTING_UNVERIFIED", CoverageState.PARTIAL
    ident = CoverageState.UNKNOWN if presence == "IDENTITY_TRANSFORMED_OR_UNLINKED" else CoverageState.PARTIAL
    out.update(presence=presence, presence_state=pstate.value, flags=flags, notes=notes,
               identity_state=ident.value, pages_complete=ev.pages_complete, earliest_filing=ev.earliest_filing,
               subsequently_delisted=f"NO (master lifecycle {ev.master_lifecycle}; survivor-selected)")
    return out

"""Source-independent corporate-actions contract and reproducible adjustment (Downloader Readiness V2, section 8).

* ``CorporateActionEvent``: one action with identity, every date, the ratio or amount with its currency, source,
  provenance, retrieval time, verification status and limitations. Its ``event_id`` is deterministic.
* ``CoverageMetadata``: what a source claims to cover, with status COMPLETE_VERIFIED, PARTIAL or UNKNOWN. Unknown
  completeness stays UNKNOWN.
* ``CA_SOURCE_REGISTRY``: the honest production status of every known source. No source is PRODUCTION_READY today.
  The fake source is TEST_ONLY and can never be labelled production.
* ``build_adjustment_table``: a versioned, reproducible table of price and volume factors. It covers:
  - splits, reverse splits and stock dividends in ``split`` mode;
  - additionally cash dividends in ``all`` mode, which needs the prior close.

  Spinoffs, mergers and rights issues have no implemented adjustment, so an ``all`` table covering one is refused.
  UNKNOWN or PARTIAL coverage is refused unless explicitly allowed, and then the table is labelled
  UNVERIFIED_COVERAGE.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .contracts import CorporateAction, RequestValidationError, canonical_sha256

UTC = timezone.utc
CA_CONTRACT_VERSION = "corporate-actions-contract-1.0.0"
ADJUSTMENT_ALGO_VERSION = "ca-adjustment-1.0.0"


class CAType(str, Enum):
    SPLIT = "SPLIT"
    REVERSE_SPLIT = "REVERSE_SPLIT"
    CASH_DIVIDEND = "CASH_DIVIDEND"
    SPECIAL_CASH_DIVIDEND = "SPECIAL_CASH_DIVIDEND"
    STOCK_DIVIDEND = "STOCK_DIVIDEND"
    SYMBOL_CHANGE = "SYMBOL_CHANGE"
    NAME_CHANGE = "NAME_CHANGE"
    MERGER = "MERGER"
    SPINOFF = "SPINOFF"
    RIGHTS_ISSUE = "RIGHTS_ISSUE"


class VerificationStatus(str, Enum):
    VERIFIED_PRIMARY_SOURCE = "VERIFIED_PRIMARY_SOURCE"
    CROSS_CHECKED = "CROSS_CHECKED"
    PROVIDER_REPORTED = "PROVIDER_REPORTED"
    UNVERIFIED = "UNVERIFIED"
    SYNTHETIC_TEST = "SYNTHETIC_TEST"


class CoverageStatus(str, Enum):
    COMPLETE_VERIFIED = "COMPLETE_VERIFIED"
    PARTIAL = "PARTIAL"
    UNKNOWN = "UNKNOWN"


class ProductionStatus(str, Enum):
    PRODUCTION_READY = "PRODUCTION_READY"
    TEST_ONLY = "TEST_ONLY"
    NOT_IMPLEMENTED = "NOT_IMPLEMENTED"
    LEGACY_UNVERIFIED = "LEGACY_UNVERIFIED"


def _d(x: Any, name: str) -> Optional[Decimal]:
    if x is None:
        return None
    if isinstance(x, bool) or not isinstance(x, Decimal) or not x.is_finite():
        raise RequestValidationError(f"{name} must be a finite Decimal")
    return x


@dataclass(frozen=True)
class CorporateActionEvent:
    security_id: str
    symbol: str
    mapping_version: str
    action_type: CAType
    ex_date: Optional[date]
    effective_date: Optional[date]
    source_id: str
    source_record_id: str
    provenance: str                       # URL / document / filing reference
    retrieved_utc: datetime
    verification_status: VerificationStatus
    announcement_date: Optional[date] = None
    record_date: Optional[date] = None
    pay_date: Optional[date] = None
    ratio_new: Optional[Decimal] = None   # shares after (split 2-for-1: new=2, old=1)
    ratio_old: Optional[Decimal] = None
    cash_amount: Optional[Decimal] = None
    currency: Optional[str] = None
    new_symbol: Optional[str] = None
    counterparty_security_id: Optional[str] = None   # merger target/acquirer, spinoff child
    limitations: Tuple[str, ...] = ()
    contract_version: str = CA_CONTRACT_VERSION
    event_id: str = field(default="", compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.action_type, CAType) or not isinstance(self.verification_status, VerificationStatus):
            raise RequestValidationError("action_type / verification_status must be enum values")
        for f in ("security_id", "symbol", "mapping_version", "source_id", "source_record_id", "provenance"):
            if not str(getattr(self, f) or "").strip():
                raise RequestValidationError(f"{f} is required")
        if self.retrieved_utc.tzinfo is None:
            raise RequestValidationError("retrieved_utc must be timezone-aware")
        object.__setattr__(self, "retrieved_utc", self.retrieved_utc.astimezone(UTC))
        n, o = _d(self.ratio_new, "ratio_new"), _d(self.ratio_old, "ratio_old")
        amt = _d(self.cash_amount, "cash_amount")
        t = self.action_type
        if t in (CAType.SPLIT, CAType.REVERSE_SPLIT, CAType.STOCK_DIVIDEND, CAType.SPINOFF):
            if self.ex_date is None:
                raise RequestValidationError(f"{t.value} requires ex_date")
            if n is None or o is None or n <= 0 or o <= 0:
                raise RequestValidationError(f"{t.value} requires positive ratio_new and ratio_old")
            if t is CAType.SPLIT and not n > o:
                raise RequestValidationError("SPLIT requires ratio_new > ratio_old (use REVERSE_SPLIT)")
            if t is CAType.REVERSE_SPLIT and not n < o:
                raise RequestValidationError("REVERSE_SPLIT requires ratio_new < ratio_old")
        if t in (CAType.CASH_DIVIDEND, CAType.SPECIAL_CASH_DIVIDEND):
            if self.ex_date is None or amt is None or amt <= 0:
                raise RequestValidationError(f"{t.value} requires ex_date and a positive cash_amount")
            if not (isinstance(self.currency, str) and len(self.currency) == 3 and self.currency.isupper()):
                raise RequestValidationError("cash actions require an ISO-4217 currency")
        if t is CAType.SYMBOL_CHANGE and not (self.new_symbol and self.effective_date):
            raise RequestValidationError("SYMBOL_CHANGE requires new_symbol and effective_date")
        if t in (CAType.MERGER, CAType.SPINOFF) and not self.counterparty_security_id:
            raise RequestValidationError(f"{t.value} requires counterparty_security_id")
        if self.announcement_date and self.ex_date and self.announcement_date > self.ex_date:
            raise RequestValidationError("announcement_date after ex_date")
        if self.pay_date and self.ex_date and self.pay_date < self.ex_date:
            raise RequestValidationError("pay_date before ex_date")
        object.__setattr__(self, "limitations", tuple(self.limitations))
        object.__setattr__(self, "event_id", "CA#" + canonical_sha256(
            [self.source_id, self.source_record_id, self.security_id, t.value,
             self.ex_date.isoformat() if self.ex_date else None])[:32])

    def to_dict(self) -> Dict[str, Any]:
        def v(x: Any) -> Any:
            if isinstance(x, Enum):
                return x.value
            if isinstance(x, (date, datetime)):
                return x.isoformat()
            if isinstance(x, Decimal):
                return str(x)
            if isinstance(x, tuple):
                return list(x)
            return x
        return {k: v(getattr(self, k)) for k in self.__dataclass_fields__}


@dataclass(frozen=True)
class CoverageMetadata:
    source_id: str
    status: CoverageStatus
    start: Optional[date]
    end: Optional[date]
    action_types: Tuple[CAType, ...]
    security_scope: str                   # e.g. "93-symbol pilot", "all US common", "UNKNOWN"
    evidence: str
    limitations: Tuple[str, ...] = ()

    def covers(self, action_type: CAType, d0: date, d1: date) -> bool:
        return (self.status is CoverageStatus.COMPLETE_VERIFIED and action_type in self.action_types
                and self.start is not None and self.end is not None and self.start <= d0 and d1 <= self.end)

    def to_dict(self) -> Dict[str, Any]:
        return {"source_id": self.source_id, "status": self.status.value,
                "start": self.start.isoformat() if self.start else None, "end": self.end.isoformat() if self.end else None,
                "action_types": [a.value for a in self.action_types], "security_scope": self.security_scope,
                "evidence": self.evidence, "limitations": list(self.limitations)}


@dataclass(frozen=True)
class CASourceStatus:
    source_id: str
    production_status: ProductionStatus
    coverage: CoverageStatus
    notes: str


CA_SOURCE_REGISTRY: Tuple[CASourceStatus, ...] = (
    CASourceStatus("fake", ProductionStatus.TEST_ONLY, CoverageStatus.UNKNOWN,
                   "Synthetic fixtures (FakeReferenceProvider). Never production."),
    CASourceStatus("alpaca_corporate_actions", ProductionStatus.LEGACY_UNVERIFIED, CoverageStatus.UNKNOWN,
                   "A Phase 1 ingestor exists (ml_data/pipeline/corporate_actions_ingestion.py) outside the B1 contract. "
                   "No B1 adapter; completeness and delisted coverage unmeasured; storage needs O-2."),
    CASourceStatus("sec_edgar", ProductionStatus.NOT_IMPLEMENTED, CoverageStatus.UNKNOWN,
                   "Filings are text, not a structured action feed. Needs O-1 contact string. At best PARTIAL."),
    CASourceStatus("stooq", ProductionStatus.NOT_IMPLEMENTED, CoverageStatus.UNKNOWN,
                   "Terms unverified (O-3). Not evaluated."),
)


# Source ids that can never be production, whatever a registry says.
NEVER_PRODUCTION_SOURCES = frozenset({"fake"})
_PRODUCTION_EVENT_STATUSES = (VerificationStatus.VERIFIED_PRIMARY_SOURCE, VerificationStatus.CROSS_CHECKED)


def source_status(source_id: str, registry: Sequence[CASourceStatus] = CA_SOURCE_REGISTRY) -> CASourceStatus:
    for s in registry:
        if s.source_id == source_id:
            return s
    return CASourceStatus(source_id, ProductionStatus.NOT_IMPLEMENTED, CoverageStatus.UNKNOWN, "unregistered source")


def is_production_source(source_id: str, registry: Sequence[CASourceStatus] = CA_SOURCE_REGISTRY) -> bool:
    if source_id in NEVER_PRODUCTION_SOURCES:
        return False
    return source_status(source_id, registry).production_status is ProductionStatus.PRODUCTION_READY


def from_b1(action: CorporateAction, *, security_id: str, mapping_version: str, provenance: str,
            retrieved_utc: datetime, verification_status: VerificationStatus) -> CorporateActionEvent:
    """Lift a minimal B1 ``CorporateAction`` into the full contract. Ratios in B1 are new-per-old (old = 1)."""
    t = {"SPLIT": None, "CASH_DIVIDEND": CAType.CASH_DIVIDEND, "STOCK_DIVIDEND": CAType.STOCK_DIVIDEND,
         "SPINOFF": CAType.SPINOFF, "MERGER": CAType.MERGER, "NAME_CHANGE": CAType.NAME_CHANGE}[action.action_type]
    ratio_new, ratio_old = action.ratio, (Decimal(1) if action.ratio is not None else None)
    if t is None:
        t = CAType.SPLIT if action.ratio is not None and action.ratio > 1 else CAType.REVERSE_SPLIT
    if t is CAType.STOCK_DIVIDEND and action.ratio is not None:
        ratio_new, ratio_old = Decimal(1) + action.ratio, Decimal(1)
    return CorporateActionEvent(
        security_id=security_id, symbol=action.symbol, mapping_version=mapping_version, action_type=t,
        ex_date=action.ex_date, effective_date=action.ex_date, source_id=action.provider_id,
        source_record_id=action.source_record_id, provenance=provenance, retrieved_utc=retrieved_utc,
        verification_status=verification_status, ratio_new=ratio_new, ratio_old=ratio_old,
        cash_amount=action.cash_amount, currency=action.currency,
        limitations=("lifted from the minimal B1 contract: announcement/record/pay dates unknown",))


class AdjustmentRefusedError(RequestValidationError):
    pass


@dataclass(frozen=True)
class AdjustmentFactor:
    ex_date: date
    price_factor: Decimal     # multiply prices of bars whose trade date is before ex_date
    volume_factor: Decimal
    event_ids: Tuple[str, ...]


@dataclass(frozen=True)
class AdjustmentTable:
    security_id: str
    mode: str
    as_of: date
    status: str               # VERIFIED_COVERAGE | UNVERIFIED_COVERAGE
    factors: Tuple[AdjustmentFactor, ...]
    events_sha256: str
    coverage: Tuple[Dict[str, Any], ...]
    algo_version: str = ADJUSTMENT_ALGO_VERSION
    table_sha256: str = ""
    source_registry_sha256: str = ""      # which registry decided production status (R2-05)
    registry_is_default: bool = True

    def cumulative_price_factor(self, trade_date: date) -> Decimal:
        f = Decimal(1)
        for a in self.factors:
            if trade_date < a.ex_date:
                f *= a.price_factor
        return f

    def cumulative_volume_factor(self, trade_date: date) -> Decimal:
        f = Decimal(1)
        for a in self.factors:
            if trade_date < a.ex_date:
                f *= a.volume_factor
        return f


_SPLIT_LIKE = (CAType.SPLIT, CAType.REVERSE_SPLIT, CAType.STOCK_DIVIDEND)
_NO_PRICE_EFFECT = (CAType.SYMBOL_CHANGE, CAType.NAME_CHANGE)
_UNSUPPORTED_IN_ALL = (CAType.SPINOFF, CAType.MERGER, CAType.RIGHTS_ISSUE)


def build_adjustment_table(events: Sequence[CorporateActionEvent], *, security_id: str, mode: str, as_of: date,
                           coverage: Sequence[CoverageMetadata], start: date,
                           prev_close: Optional[Mapping[date, Decimal]] = None,
                           allow_unverified_coverage: bool = False,
                           source_registry: Sequence[CASourceStatus] = CA_SOURCE_REGISTRY) -> AdjustmentTable:
    """Deterministic adjustment factors for one security from events with ex_date in (start, as_of].

    VERIFIED_COVERAGE needs all of: coverage from a PRODUCTION_READY source (per ``source_registry``) that is
    COMPLETE_VERIFIED for every action type the mode needs over [start, as_of] (a caller-asserted coverage status
    alone is never enough); every event used from a PRODUCTION_READY source and VERIFIED_PRIMARY_SOURCE or
    CROSS_CHECKED; no synthetic event. Otherwise the call is refused, or, with ``allow_unverified_coverage``, the
    table is labelled UNVERIFIED_COVERAGE. The fake source is never production whatever the registry says, and no
    source in the default registry is PRODUCTION_READY today, so no default call can return VERIFIED_COVERAGE."""
    if mode not in ("split", "all"):
        raise AdjustmentRefusedError(f"unknown adjustment mode {mode!r}")
    synthetic = any(e.source_id in NEVER_PRODUCTION_SOURCES or e.verification_status is VerificationStatus.SYNTHETIC_TEST
                    for e in events)
    if synthetic and not allow_unverified_coverage:
        raise AdjustmentRefusedError("synthetic corporate actions cannot build a verified table")
    needed = list(_SPLIT_LIKE) + ([CAType.CASH_DIVIDEND, CAType.SPECIAL_CASH_DIVIDEND] if mode == "all" else [])
    prod_cov = [c for c in coverage if is_production_source(c.source_id, source_registry)]
    mine = sorted((e for e in events if e.security_id == security_id and e.ex_date is not None
                   and start < e.ex_date <= as_of), key=lambda e: (e.ex_date, e.event_id))
    events_ok = all(is_production_source(e.source_id, source_registry)
                    and e.verification_status in _PRODUCTION_EVENT_STATUSES for e in mine)
    verified = (not synthetic and events_ok
                and all(any(c.covers(t, start, as_of) for c in prod_cov) for t in needed))
    if not verified and not allow_unverified_coverage:
        raise AdjustmentRefusedError("corporate-action coverage or events are not from a PRODUCTION_READY, verified "
                                     f"source for {[t.value for t in needed]} over {start}..{as_of}; "
                                     "completeness UNKNOWN")
    ids = [e.event_id for e in mine]
    if len(ids) != len(set(ids)):
        raise AdjustmentRefusedError("duplicate corporate-action events")
    by_day: Dict[date, List[Tuple[Decimal, Decimal, str]]] = {}
    for e in mine:
        t = e.action_type
        if t in _NO_PRICE_EFFECT:
            continue
        if t in _SPLIT_LIKE:
            pf, vf = e.ratio_old / e.ratio_new, e.ratio_new / e.ratio_old         # type: ignore[operator]
        elif t in (CAType.CASH_DIVIDEND, CAType.SPECIAL_CASH_DIVIDEND):
            if mode == "split":
                continue
            if e.currency != "USD":
                raise AdjustmentRefusedError(f"{e.event_id}: non-USD dividend needs an FX source (not implemented)")
            pc = (prev_close or {}).get(e.ex_date)
            if pc is None or pc <= 0 or e.cash_amount >= pc:                       # type: ignore[operator]
                raise AdjustmentRefusedError(f"{e.event_id}: prior close for ex-date {e.ex_date} unavailable or invalid")
            pf, vf = (pc - e.cash_amount) / pc, Decimal(1)                          # type: ignore[operator]
        elif mode == "all" and t in _UNSUPPORTED_IN_ALL:
            raise AdjustmentRefusedError(f"{t.value} adjustment is NOT_IMPLEMENTED")
        else:
            continue
        by_day.setdefault(e.ex_date, []).append((pf, vf, e.event_id))             # type: ignore[arg-type]
    factors = []
    for d in sorted(by_day):
        pf = vf = Decimal(1)
        for p, v, _ in by_day[d]:
            pf, vf = pf * p, vf * v
        factors.append(AdjustmentFactor(d, pf, vf, tuple(sorted(i for _, _, i in by_day[d]))))
    events_sha = canonical_sha256([e.to_dict() for e in mine])
    reg_sha = canonical_sha256([[r.source_id, r.production_status.value, r.coverage.value] for r in source_registry])
    reg_default = tuple(source_registry) == tuple(CA_SOURCE_REGISTRY)
    cov = tuple(c.to_dict() for c in coverage)
    body = {"security_id": security_id, "mode": mode, "as_of": as_of.isoformat(), "start": start.isoformat(),
            "status": "VERIFIED_COVERAGE" if verified else "UNVERIFIED_COVERAGE", "algo": ADJUSTMENT_ALGO_VERSION,
            "contract": CA_CONTRACT_VERSION, "events_sha256": events_sha, "coverage": list(cov),
            "source_registry_sha256": reg_sha, "registry_is_default": reg_default,
            "factors": [[f.ex_date.isoformat(), str(f.price_factor), str(f.volume_factor), list(f.event_ids)] for f in factors]}
    return AdjustmentTable(security_id=security_id, mode=mode, as_of=as_of, status=body["status"], factors=tuple(factors),
                           events_sha256=events_sha, coverage=cov, table_sha256=canonical_sha256(body),
                           source_registry_sha256=reg_sha, registry_is_default=reg_default)

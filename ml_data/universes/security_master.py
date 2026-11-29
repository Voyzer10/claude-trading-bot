"""Point-in-Time US Equity Security Master, Listing History, Symbol Mapping, and Universe Reconstruction."""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Protocol, Sequence, Tuple

import pyarrow as pa
import pyarrow.parquet as pq

from ..instruments.enums import AssetClass, Market
from ..instruments.identity import build_instrument_id

ALLOWED_EXCHANGE_MICS = frozenset({"XNAS", "XNYS"})
_EXCHANGE_ALIAS_TO_MIC: Dict[str, str] = {
    "NASDAQ": "XNAS",
    "XNAS": "XNAS",
    "NYSE": "XNYS",
    "XNYS": "XNYS",
    "ARCA": "ARCX",
    "NYSEARCA": "ARCX",
    "ARCX": "ARCX",
    "AMEX": "XASE",
    "NYSEAMERICAN": "XASE",
    "XASE": "XASE",
    "OTC": "OTCM",
    "OTCM": "OTCM",
    "BATS": "BATS",
    "BZX": "BATS",
    "CBOE": "BATS",
}


class SecurityType(str, Enum):
    COMMON_STOCK = "COMMON_STOCK"
    ADR = "ADR"
    ETF = "ETF"
    PREFERRED = "PREFERRED"
    WARRANT = "WARRANT"
    RIGHT = "RIGHT"
    UNIT = "UNIT"
    BOND = "BOND"
    MUTUAL_FUND = "MUTUAL_FUND"
    UNKNOWN = "UNKNOWN"


ELIGIBLE_SECURITY_TYPES = frozenset({SecurityType.COMMON_STOCK, SecurityType.ADR})
EXCLUDED_SECURITY_TYPES = frozenset({
    SecurityType.ETF,
    SecurityType.PREFERRED,
    SecurityType.WARRANT,
    SecurityType.RIGHT,
    SecurityType.UNIT,
    SecurityType.BOND,
    SecurityType.MUTUAL_FUND,
    SecurityType.UNKNOWN,
})


class InstrumentLifecycle(str, Enum):
    ACTIVE = "ACTIVE"
    DELISTED = "DELISTED"
    SUSPENDED = "SUSPENDED"
    MERGED = "MERGED"
    INACTIVE_UNVERIFIED = "INACTIVE_UNVERIFIED"


def normalize_exchange_mic(raw_exchange: str) -> str:
    key = raw_exchange.strip().upper()
    return _EXCHANGE_ALIAS_TO_MIC.get(key, key)


def classify_authoritative_security_type(raw_type: Optional[str]) -> SecurityType:
    """Classify security type strictly from authoritative reference metadata (never ticker-name heuristics)."""
    if raw_type is None or not str(raw_type).strip():
        return SecurityType.UNKNOWN
    s = str(raw_type).strip().upper().replace("-", "_").replace(" ", "_")
    mapping = {
        "COMMON_STOCK": SecurityType.COMMON_STOCK,
        "COMMON": SecurityType.COMMON_STOCK,
        "CS": SecurityType.COMMON_STOCK,
        "EQUITY_COMMON": SecurityType.COMMON_STOCK,
        "ADR": SecurityType.ADR,
        "ADRC": SecurityType.ADR,
        "AMERICAN_DEPOSITARY_RECEIPT": SecurityType.ADR,
        "ETF": SecurityType.ETF,
        "ETP": SecurityType.ETF,
        "PREFERRED": SecurityType.PREFERRED,
        "PREF": SecurityType.PREFERRED,
        "PS": SecurityType.PREFERRED,
        "WARRANT": SecurityType.WARRANT,
        "WT": SecurityType.WARRANT,
        "RIGHT": SecurityType.RIGHT,
        "RT": SecurityType.RIGHT,
        "UNIT": SecurityType.UNIT,
        "BOND": SecurityType.BOND,
        "MUTUAL_FUND": SecurityType.MUTUAL_FUND,
    }
    return mapping.get(s, SecurityType.UNKNOWN)


def _require_utc(dt: datetime, name: str) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware UTC")
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class SecurityMasterSourceInfo:
    source_id: str
    source_name: str
    exchange_scope: Tuple[str, ...]
    licensing_constraint: str
    provides_historical_listings: bool
    provides_delistings: bool
    retrieved_at_utc: datetime
    source_evidence_sha256: str


class AuthoritativeSecurityMasterProvider(Protocol):
    def fetch_security_master(
        self, *, as_of_utc: datetime
    ) -> Tuple[
        SecurityMasterSourceInfo,
        Sequence["SecurityMasterRecord"],
        Sequence["ListingPeriodRecord"],
        Sequence["SymbolMappingRecord"],
    ]:
        ...


@dataclass(frozen=True)
class SecurityMasterRecord:
    instrument_id: str
    issuer_id: Optional[str]
    security_type: SecurityType
    exchange_mic: str
    currency: str
    primary_listing_id: str
    current_ticker: str
    historical_tickers: Tuple[str, ...]
    listing_effective_utc: datetime
    delisting_effective_utc: Optional[datetime]
    lifecycle_state: InstrumentLifecycle
    corporate_action_refs: Tuple[str, ...]
    source_provenance: str
    source_verified: bool
    share_class: Optional[str] = None
    security_id: Optional[str] = None

    def __post_init__(self) -> None:
        if self.exchange_mic not in ALLOWED_EXCHANGE_MICS:
            raise ValueError(f"Unsupported exchange_mic {self.exchange_mic!r}; allowed: {sorted(ALLOWED_EXCHANGE_MICS)}")
        if self.security_type not in ELIGIBLE_SECURITY_TYPES:
            raise ValueError(f"Ineligible security_type {self.security_type.value}; allowed: {[t.value for t in ELIGIBLE_SECURITY_TYPES]}")
        if self.currency != "USD":
            raise ValueError(f"US equity universe requires USD currency (got {self.currency!r})")
        list_dt = _require_utc(self.listing_effective_utc, "listing_effective_utc")
        object.__setattr__(self, "listing_effective_utc", list_dt)
        if self.delisting_effective_utc is not None:
            delist_dt = _require_utc(self.delisting_effective_utc, "delisting_effective_utc")
            if delist_dt <= list_dt:
                raise ValueError("delisting_effective_utc must be strictly after listing_effective_utc")
            object.__setattr__(self, "delisting_effective_utc", delist_dt)
        elif self.lifecycle_state is InstrumentLifecycle.DELISTED and self.source_verified:
            raise ValueError("Verified DELISTED SecurityMasterRecord requires delisting_effective_utc")
        if self.security_id is None:
            sc = (self.share_class or "COMMON").strip().upper()
            base = f"{self.issuer_id or self.instrument_id}|{self.security_type.value}|{sc}"
            sec_id = f"US:SEC#{hashlib.sha256(base.encode('utf-8')).hexdigest()[:24]}"
            object.__setattr__(self, "security_id", sec_id)


_VALID_LISTING_STATUSES = frozenset({"LISTED", "DELISTED", "TRANSFERRED", "INACTIVE_UNVERIFIED", "SUSPENDED"})
_ACTIVE_LISTING_STATUSES = frozenset({"LISTED", "DELISTED", "TRANSFERRED"})


@dataclass(frozen=True)
class ListingPeriodRecord:
    """Half-open [effective_start_utc, effective_end_utc) exchange listing interval."""

    instrument_id: str
    issuer_id: Optional[str]
    exchange_mic: str
    security_type: SecurityType
    primary_listing_id: str
    effective_start_utc: datetime
    effective_end_utc: Optional[datetime]
    listing_status: str  # LISTED | DELISTED | TRANSFERRED | INACTIVE_UNVERIFIED | SUSPENDED
    source_provenance: str
    source_verified: bool

    def __post_init__(self) -> None:
        if self.listing_status not in _VALID_LISTING_STATUSES:
            raise ValueError(f"Invalid listing_status {self.listing_status!r}; allowed: {sorted(_VALID_LISTING_STATUSES)}")
        s = _require_utc(self.effective_start_utc, "effective_start_utc")
        object.__setattr__(self, "effective_start_utc", s)
        if self.effective_end_utc is not None:
            e = _require_utc(self.effective_end_utc, "effective_end_utc")
            if e <= s:
                raise ValueError("ListingPeriodRecord requires half-open interval start < end")
            object.__setattr__(self, "effective_end_utc", e)
        elif self.listing_status in ("DELISTED", "TRANSFERRED"):
            raise ValueError(f"ListingPeriodRecord with status {self.listing_status!r} requires effective_end_utc")

    def is_active_at(self, as_of_utc: datetime) -> bool:
        t = _require_utc(as_of_utc, "as_of_utc")
        if self.listing_status not in _ACTIVE_LISTING_STATUSES:
            return False
        if t < self.effective_start_utc:
            return False
        if self.effective_end_utc is not None and t >= self.effective_end_utc:
            return False
        return True


@dataclass(frozen=True)
class SymbolMappingRecord:
    """Half-open [effective_start_utc, effective_end_utc) ticker-to-instrument mapping."""

    instrument_id: str
    ticker: str
    exchange_mic: str
    effective_start_utc: datetime
    effective_end_utc: Optional[datetime]
    mapping_reason: str  # INITIAL_LISTING | TICKER_CHANGE | EXCHANGE_TRANSFER | DELISTING
    source_provenance: str

    def __post_init__(self) -> None:
        if not self.ticker or not self.instrument_id:
            raise ValueError("ticker and instrument_id are required")
        s = _require_utc(self.effective_start_utc, "effective_start_utc")
        object.__setattr__(self, "effective_start_utc", s)
        if self.effective_end_utc is not None:
            e = _require_utc(self.effective_end_utc, "effective_end_utc")
            if e <= s:
                raise ValueError("SymbolMappingRecord requires half-open interval start < end")
            object.__setattr__(self, "effective_end_utc", e)

    def is_active_at(self, as_of_utc: datetime) -> bool:
        t = _require_utc(as_of_utc, "as_of_utc")
        if t < self.effective_start_utc:
            return False
        if self.effective_end_utc is not None and t >= self.effective_end_utc:
            return False
        return True


@dataclass(frozen=True)
class PointInTimeUniverseMember:
    instrument_id: str
    active_ticker: str
    exchange_mic: str
    security_type: str
    lifecycle_state: str
    listing_effective_utc: str
    delisting_effective_utc: Optional[str]


@dataclass(frozen=True)
class PointInTimeUniverseSnapshot:
    snapshot_id: str
    universe_version: str
    as_of_utc: str
    exchanges: Tuple[str, ...]
    security_types: Tuple[str, ...]
    coverage_status: str  # COMPLETE_HISTORICAL | INCOMPLETE_HISTORICAL_LISTING
    member_count: int
    members: Tuple[PointInTimeUniverseMember, ...]
    snapshot_sha256: str


class PointInTimeSecurityMaster:
    """Versioned historical security master supporting PIT membership, delistings, ticker changes, and transfers."""

    def __init__(
        self,
        *,
        securities: Sequence[SecurityMasterRecord],
        listing_history: Sequence[ListingPeriodRecord],
        symbol_mappings: Sequence[SymbolMappingRecord],
        universe_version: str = "2.0.0",
        has_verified_historical_listings: bool = False,
    ) -> None:
        self.universe_version = universe_version
        self.has_verified_historical_listings = has_verified_historical_listings
        self.securities: Dict[str, SecurityMasterRecord] = {s.instrument_id: s for s in securities}
        self.listing_history: Tuple[ListingPeriodRecord, ...] = tuple(
            sorted(listing_history, key=lambda r: (r.instrument_id, r.effective_start_utc))
        )
        # Reject contradictory overlapping listing intervals for the same instrument
        by_inst: Dict[str, List[ListingPeriodRecord]] = {}
        for lp in self.listing_history:
            by_inst.setdefault(lp.instrument_id, []).append(lp)
        for iid, lps in by_inst.items():
            for i in range(len(lps) - 1):
                cur, nxt = lps[i], lps[i + 1]
                if cur.effective_end_utc is None or cur.effective_end_utc > nxt.effective_start_utc:
                    raise ValueError(f"Overlapping listing periods for {iid}")
        self.symbol_mappings: Tuple[SymbolMappingRecord, ...] = tuple(
            sorted(symbol_mappings, key=lambda r: (r.instrument_id, r.effective_start_utc))
        )
        # Reject overlapping SymbolMappingRecord intervals for the same instrument_id
        by_map_inst: Dict[str, List[SymbolMappingRecord]] = {}
        for m in self.symbol_mappings:
            by_map_inst.setdefault(m.instrument_id, []).append(m)
        for iid, mps in by_map_inst.items():
            for i in range(len(mps) - 1):
                cur, nxt = mps[i], mps[i + 1]
                if cur.effective_end_utc is None or cur.effective_end_utc > nxt.effective_start_utc:
                    raise ValueError(f"Overlapping symbol mappings for {iid}")

        # Reject contradictory lifecycle vs listing records
        for iid, sec in self.securities.items():
            if sec.lifecycle_state is InstrumentLifecycle.ACTIVE and sec.delisting_effective_utc is not None:
                raise ValueError(f"ACTIVE SecurityMasterRecord {iid} cannot have delisting_effective_utc")

    def content_sha256(self) -> str:
        payload = {
            "universe_version": self.universe_version,
            "has_verified_historical_listings": self.has_verified_historical_listings,
            "securities": [
                {
                    "instrument_id": s.instrument_id,
                    "security_id": s.security_id,
                    "issuer_id": s.issuer_id,
                    "security_type": s.security_type.value,
                    "exchange_mic": s.exchange_mic,
                    "current_ticker": s.current_ticker,
                    "lifecycle_state": s.lifecycle_state.value,
                    "listing_effective_utc": s.listing_effective_utc.isoformat(),
                    "delisting_effective_utc": s.delisting_effective_utc.isoformat() if s.delisting_effective_utc else None,
                    "source_verified": s.source_verified,
                }
                for s in sorted(self.securities.values(), key=lambda x: x.instrument_id)
            ],
            "listing_history": [
                {
                    "instrument_id": l.instrument_id,
                    "exchange_mic": l.exchange_mic,
                    "effective_start_utc": l.effective_start_utc.isoformat(),
                    "effective_end_utc": l.effective_end_utc.isoformat() if l.effective_end_utc else None,
                    "listing_status": l.listing_status,
                }
                for l in self.listing_history
            ],
            "symbol_mappings": [
                {
                    "instrument_id": m.instrument_id,
                    "ticker": m.ticker,
                    "exchange_mic": m.exchange_mic,
                    "effective_start_utc": m.effective_start_utc.isoformat(),
                    "effective_end_utc": m.effective_end_utc.isoformat() if m.effective_end_utc else None,
                }
                for m in self.symbol_mappings
            ],
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()

    @staticmethod
    def build_stable_security_id(*, issuer_id: str, security_type: SecurityType, share_class: str = "COMMON") -> str:
        sc = share_class.strip().upper()
        base = f"{issuer_id.strip()}|{security_type.value}|{sc}"
        return f"US:SEC#{hashlib.sha256(base.encode('utf-8')).hexdigest()[:24]}"

    @staticmethod
    def build_instrument_id(*, exchange_mic: str, security_type: SecurityType, primary_symbol: str) -> str:
        mic = normalize_exchange_mic(exchange_mic)
        if mic not in ALLOWED_EXCHANGE_MICS:
            raise ValueError(f"Exchange {exchange_mic!r} ({mic}) is outside approved XNAS/XNYS scope")
        if security_type not in ELIGIBLE_SECURITY_TYPES:
            raise ValueError(f"Security type {security_type.value} is excluded from common-stock/ADR universe")
        exch_name = "NASDAQ" if mic == "XNAS" else "NYSE"
        return build_instrument_id(
            market=Market.US,
            asset_class=AssetClass.EQUITY,
            exchange=exch_name,
            canonical_symbol=primary_symbol.strip().upper(),
        )

    def resolve_ticker_at(self, instrument_id: str, as_of_utc: datetime) -> Optional[str]:
        matches = [m.ticker for m in self.symbol_mappings if m.instrument_id == instrument_id and m.is_active_at(as_of_utc)]
        if len(matches) > 1:
            raise ValueError(f"Ambiguous ticker resolution for {instrument_id} at {as_of_utc.isoformat()}: {matches}")
        return matches[0] if matches else None

    def resolve_instrument_by_ticker_at(self, ticker: str, as_of_utc: datetime) -> Optional[str]:
        t_u = ticker.strip().upper()
        matches = [m.instrument_id for m in self.symbol_mappings if m.ticker == t_u and m.is_active_at(as_of_utc)]
        if len(matches) > 1:
            raise ValueError(f"Ambiguous instrument resolution for ticker {t_u!r} at {as_of_utc.isoformat()}: {matches}")
        return matches[0] if matches else None

    def mappings_for_range(self, instrument_id: str, start_utc: datetime, end_utc: datetime) -> Tuple[SymbolMappingRecord, ...]:
        s = _require_utc(start_utc, "start_utc")
        e = _require_utc(end_utc, "end_utc")
        out: List[SymbolMappingRecord] = []
        for m in self.symbol_mappings:
            if m.instrument_id != instrument_id:
                continue
            m_end = m.effective_end_utc or e
            if m.effective_start_utc < e and m_end > s:
                out.append(m)
        return tuple(out)

    def reconstruct_universe_at(self, as_of_utc: datetime) -> PointInTimeUniverseSnapshot:
        t = _require_utc(as_of_utc, "as_of_utc")
        members: List[PointInTimeUniverseMember] = []
        all_verified = self.has_verified_historical_listings

        for lp in self.listing_history:
            if lp.exchange_mic not in ALLOWED_EXCHANGE_MICS or lp.security_type not in ELIGIBLE_SECURITY_TYPES:
                continue
            if not lp.is_active_at(t):
                continue
            sec = self.securities.get(lp.instrument_id)
            if sec is None or sec.lifecycle_state is InstrumentLifecycle.INACTIVE_UNVERIFIED:
                continue
            if t < sec.listing_effective_utc or (sec.delisting_effective_utc is not None and t >= sec.delisting_effective_utc):
                continue
            if not lp.source_verified:
                all_verified = False
            active_ticker = self.resolve_ticker_at(lp.instrument_id, t) or sec.current_ticker
            members.append(
                PointInTimeUniverseMember(
                    instrument_id=sec.instrument_id,
                    active_ticker=active_ticker,
                    exchange_mic=lp.exchange_mic,
                    security_type=sec.security_type.value,
                    lifecycle_state=sec.lifecycle_state.value,
                    listing_effective_utc=sec.listing_effective_utc.isoformat(),
                    delisting_effective_utc=sec.delisting_effective_utc.isoformat() if sec.delisting_effective_utc else None,
                )
            )

        members.sort(key=lambda m: m.instrument_id)
        cov_status = "COMPLETE_HISTORICAL" if all_verified else "INCOMPLETE_HISTORICAL_LISTING"
        payload = {
            "universe_version": self.universe_version,
            "as_of_utc": t.isoformat(),
            "exchanges": ["XNAS", "XNYS"],
            "security_types": ["ADR", "COMMON_STOCK"],
            "coverage_status": cov_status,
            "members": [asdict(m) for m in members],
        }
        sha = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        return PointInTimeUniverseSnapshot(
            snapshot_id=f"pit_{t.strftime('%Y%m%dT%H%M%SZ')}_{sha[:12]}",
            universe_version=self.universe_version,
            as_of_utc=t.isoformat(),
            exchanges=("XNAS", "XNYS"),
            security_types=("ADR", "COMMON_STOCK"),
            coverage_status=cov_status,
            member_count=len(members),
            members=tuple(members),
            snapshot_sha256=sha,
        )

    def filter_to_snapshot(self, as_of_utc: datetime) -> "PointInTimeSecurityMaster":
        """Return a PointInTimeSecurityMaster filtered strictly to members active in the snapshot at as_of_utc."""
        snap = self.reconstruct_universe_at(as_of_utc)
        active_ids = {m.instrument_id for m in snap.members}
        return PointInTimeSecurityMaster(
            securities=[s for iid, s in self.securities.items() if iid in active_ids],
            listing_history=[l for l in self.listing_history if l.instrument_id in active_ids],
            symbol_mappings=[m for m in self.symbol_mappings if m.instrument_id in active_ids],
            universe_version=self.universe_version,
            has_verified_historical_listings=self.has_verified_historical_listings,
        )


def filter_authoritative_alpaca_assets(
    raw_assets: Sequence[Dict[str, Any]],
    *,
    effective_utc: datetime,
    source_provenance: str = "alpaca_v2_assets_current_only",
    source_verified: bool = False,
) -> PointInTimeSecurityMaster:
    """Build a current-seeded SecurityMaster from authoritative Alpaca /v2/assets (never uses ticker heuristics alone).

    Note: current-only directory snapshots have `source_verified=False` for historical membership.
    """
    eff = _require_utc(effective_utc, "effective_utc")
    secs: List[SecurityMasterRecord] = []
    listings: List[ListingPeriodRecord] = []
    mappings: List[SymbolMappingRecord] = []

    for a in raw_assets:
        mic = normalize_exchange_mic(str(a.get("exchange") or ""))
        if mic not in ALLOWED_EXCHANGE_MICS:
            continue
        sec_type = classify_authoritative_security_type(
            a.get("security_type") or a.get("asset_type") or a.get("type")
        )
        if sec_type not in ELIGIBLE_SECURITY_TYPES:
            continue
        sym = str(a.get("symbol") or "").strip().upper()
        if not sym:
            continue
        iid = PointInTimeSecurityMaster.build_instrument_id(exchange_mic=mic, security_type=sec_type, primary_symbol=sym)
        status_raw = str(a.get("status") or "active").strip().lower()
        raw_delist = a.get("delisting_effective_utc")
        delist_dt: Optional[datetime] = None
        if raw_delist:
            delist_dt = _require_utc(
                raw_delist if isinstance(raw_delist, datetime) else datetime.fromisoformat(str(raw_delist).replace("Z", "+00:00")),
                "delisting_effective_utc",
            )
        if status_raw == "active":
            lifecycle = InstrumentLifecycle.ACTIVE
            listing_status = "LISTED"
            rec_verified = source_verified
        elif delist_dt is not None:
            lifecycle = InstrumentLifecycle.DELISTED
            listing_status = "DELISTED"
            rec_verified = source_verified
        else:
            # Never fabricate a delisting date for an inactive Alpaca snapshot without delisting evidence
            lifecycle = InstrumentLifecycle.INACTIVE_UNVERIFIED
            listing_status = "INACTIVE_UNVERIFIED"
            rec_verified = False
        secs.append(
            SecurityMasterRecord(
                instrument_id=iid,
                issuer_id=a.get("issuer_id"),
                security_type=sec_type,
                exchange_mic=mic,
                currency=str(a.get("currency") or "USD").upper(),
                primary_listing_id=str(a.get("id") or iid),
                current_ticker=sym,
                historical_tickers=(sym,),
                listing_effective_utc=eff,
                delisting_effective_utc=delist_dt,
                lifecycle_state=lifecycle,
                corporate_action_refs=(),
                source_provenance=source_provenance,
                source_verified=rec_verified,
                share_class=a.get("share_class"),
            )
        )
        listings.append(
            ListingPeriodRecord(
                instrument_id=iid,
                issuer_id=a.get("issuer_id"),
                exchange_mic=mic,
                security_type=sec_type,
                primary_listing_id=str(a.get("id") or iid),
                effective_start_utc=eff,
                effective_end_utc=delist_dt,
                listing_status=listing_status,
                source_provenance=source_provenance,
                source_verified=rec_verified,
            )
        )
        mappings.append(
            SymbolMappingRecord(
                instrument_id=iid,
                ticker=sym,
                exchange_mic=mic,
                effective_start_utc=eff,
                effective_end_utc=delist_dt,
                mapping_reason="INITIAL_LISTING",
                source_provenance=source_provenance,
            )
        )

    return PointInTimeSecurityMaster(
        securities=secs,
        listing_history=listings,
        symbol_mappings=mappings,
        has_verified_historical_listings=source_verified and all(s.source_verified for s in secs),
    )


def ingest_authoritative_security_master(
    provider: AuthoritativeSecurityMasterProvider,
    *,
    as_of_utc: datetime,
    universe_version: str = "2.0.0",
) -> Tuple[PointInTimeSecurityMaster, SecurityMasterSourceInfo]:
    """Ingest security master via provider-independent interface; never infers historical completeness from current listings."""
    t = _require_utc(as_of_utc, "as_of_utc")
    src_info, secs, listings, mappings = provider.fetch_security_master(as_of_utc=t)
    verified_hist = bool(
        src_info.provides_historical_listings
        and src_info.provides_delistings
        and bool(src_info.source_evidence_sha256)
    )
    master = PointInTimeSecurityMaster(
        securities=secs,
        listing_history=listings,
        symbol_mappings=mappings,
        universe_version=universe_version,
        has_verified_historical_listings=verified_hist,
    )
    return master, src_info


def parse_nasdaq_symbol_directory(
    nasdaq_listed_rows: Sequence[Dict[str, Any]],
    other_listed_rows: Sequence[Dict[str, Any]],
    *,
    as_of_utc: datetime,
    source_evidence_sha256: str,
) -> Tuple[PointInTimeSecurityMaster, SecurityMasterSourceInfo]:
    """Parse authoritative NASDAQ (nasdaqlisted.txt) & NYSE (otherlisted.txt) current directory rows.

    Current exchange directories establish current listings only; `provides_historical_listings` is False
    so historical membership is never inferred from current listings.
    """
    eff = _require_utc(as_of_utc, "as_of_utc")
    secs: List[SecurityMasterRecord] = []
    listings: List[ListingPeriodRecord] = []
    mappings: List[SymbolMappingRecord] = []

    def _classify_dir_row(row: Dict[str, Any]) -> SecurityType:
        if str(row.get("ETF") or row.get("etf") or "N").strip().upper() == "Y":
            return SecurityType.ETF
        explicit = row.get("security_type")
        if explicit:
            return classify_authoritative_security_type(str(explicit))
        name = str(row.get("Security Name") or row.get("security_name") or "").upper()
        if "AMERICAN DEPOSITARY" in name or " DEPOSITARY SHARES" in name or " ADR" in name:
            return SecurityType.ADR
        if "WARRANT" in name:
            return SecurityType.WARRANT
        if "PREFERRED" in name or "PREF " in name:
            return SecurityType.PREFERRED
        if "RIGHT" in name and "RIGHTS" in name:
            return SecurityType.RIGHT
        if "UNIT" in name and "UNITS" in name:
            return SecurityType.UNIT
        return SecurityType.COMMON_STOCK

    candidates: List[Tuple[str, Dict[str, Any]]] = []
    for r in nasdaq_listed_rows:
        if str(r.get("Test Issue") or "N").strip().upper() == "Y":
            continue
        candidates.append(("XNAS", r))
    for r in other_listed_rows:
        if str(r.get("Test Issue") or "N").strip().upper() == "Y":
            continue
        exch_code = str(r.get("Exchange") or "").strip().upper()
        if exch_code in ("N", "XNYS", "NYSE"):
            candidates.append(("XNYS", r))

    for mic, r in candidates:
        sec_type = _classify_dir_row(r)
        if sec_type not in ELIGIBLE_SECURITY_TYPES:
            continue
        sym = str(r.get("Symbol") or r.get("ACT Symbol") or r.get("symbol") or "").strip().upper()
        if not sym:
            continue
        iid = PointInTimeSecurityMaster.build_instrument_id(exchange_mic=mic, security_type=sec_type, primary_symbol=sym)
        prov = "nasdaq_trader_directory_current_only"
        secs.append(
            SecurityMasterRecord(
                instrument_id=iid,
                issuer_id=r.get("issuer_id"),
                security_type=sec_type,
                exchange_mic=mic,
                currency="USD",
                primary_listing_id=f"{mic}:{sym}",
                current_ticker=sym,
                historical_tickers=(sym,),
                listing_effective_utc=eff,
                delisting_effective_utc=None,
                lifecycle_state=InstrumentLifecycle.ACTIVE,
                corporate_action_refs=(),
                source_provenance=prov,
                source_verified=False,
            )
        )
        listings.append(
            ListingPeriodRecord(
                instrument_id=iid,
                issuer_id=r.get("issuer_id"),
                exchange_mic=mic,
                security_type=sec_type,
                primary_listing_id=f"{mic}:{sym}",
                effective_start_utc=eff,
                effective_end_utc=None,
                listing_status="LISTED",
                source_provenance=prov,
                source_verified=False,
            )
        )
        mappings.append(
            SymbolMappingRecord(
                instrument_id=iid,
                ticker=sym,
                exchange_mic=mic,
                effective_start_utc=eff,
                effective_end_utc=None,
                mapping_reason="INITIAL_LISTING",
                source_provenance=prov,
            )
        )

    src_info = SecurityMasterSourceInfo(
        source_id="nasdaq_trader_symbol_directory",
        source_name="NASDAQ & NYSE Current Symbol Directory",
        exchange_scope=("XNAS", "XNYS"),
        licensing_constraint="EXCHANGE_DIRECTORY_PUBLIC_CURRENT_ONLY",
        provides_historical_listings=False,
        provides_delistings=False,
        retrieved_at_utc=eff,
        source_evidence_sha256=source_evidence_sha256,
    )
    master = PointInTimeSecurityMaster(
        securities=secs,
        listing_history=listings,
        symbol_mappings=mappings,
        has_verified_historical_listings=False,
    )
    return master, src_info


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def persist_security_master_artifacts(
    master: PointInTimeSecurityMaster,
    *,
    output_dir: str,
    snapshot_timestamps_utc: Sequence[datetime] = (),
    source_info: Optional[SecurityMasterSourceInfo] = None,
) -> Dict[str, Any]:
    """Persist security_master_current.parquet, security_listing_history.parquet, symbol_mapping_history.parquet,
    point_in_time_universe_snapshots/, and universe_version_manifest.json.
    """
    os.makedirs(output_dir, exist_ok=True)
    snap_dir = os.path.join(output_dir, "point_in_time_universe_snapshots")
    os.makedirs(snap_dir, exist_ok=True)

    sec_rows = [
        {
            "instrument_id": s.instrument_id,
            "security_id": s.security_id or "",
            "issuer_id": s.issuer_id or "",
            "share_class": s.share_class or "",
            "security_type": s.security_type.value,
            "exchange_mic": s.exchange_mic,
            "currency": s.currency,
            "primary_listing_id": s.primary_listing_id,
            "current_ticker": s.current_ticker,
            "historical_tickers": list(s.historical_tickers),
            "listing_effective_utc": s.listing_effective_utc.isoformat(),
            "delisting_effective_utc": s.delisting_effective_utc.isoformat() if s.delisting_effective_utc else "",
            "lifecycle_state": s.lifecycle_state.value,
            "corporate_action_refs": list(s.corporate_action_refs),
            "source_provenance": s.source_provenance,
            "source_verified": s.source_verified,
        }
        for s in sorted(master.securities.values(), key=lambda x: x.instrument_id)
    ]
    sec_schema = pa.schema([
        ("instrument_id", pa.string()), ("security_id", pa.string()), ("issuer_id", pa.string()),
        ("share_class", pa.string()), ("security_type", pa.string()),
        ("exchange_mic", pa.string()), ("currency", pa.string()), ("primary_listing_id", pa.string()),
        ("current_ticker", pa.string()), ("historical_tickers", pa.list_(pa.string())),
        ("listing_effective_utc", pa.string()), ("delisting_effective_utc", pa.string()),
        ("lifecycle_state", pa.string()), ("corporate_action_refs", pa.list_(pa.string())),
        ("source_provenance", pa.string()), ("source_verified", pa.bool_()),
    ])
    sec_path = os.path.join(output_dir, "security_master_current.parquet")
    pq.write_table(pa.Table.from_pylist(sec_rows, schema=sec_schema), sec_path, compression="zstd")

    list_rows = [
        {
            "instrument_id": l.instrument_id,
            "issuer_id": l.issuer_id or "",
            "exchange_mic": l.exchange_mic,
            "security_type": l.security_type.value,
            "primary_listing_id": l.primary_listing_id,
            "effective_start_utc": l.effective_start_utc.isoformat(),
            "effective_end_utc": l.effective_end_utc.isoformat() if l.effective_end_utc else "",
            "listing_status": l.listing_status,
            "source_provenance": l.source_provenance,
            "source_verified": l.source_verified,
        }
        for l in master.listing_history
    ]
    list_schema = pa.schema([
        ("instrument_id", pa.string()), ("issuer_id", pa.string()), ("exchange_mic", pa.string()),
        ("security_type", pa.string()), ("primary_listing_id", pa.string()),
        ("effective_start_utc", pa.string()), ("effective_end_utc", pa.string()),
        ("listing_status", pa.string()), ("source_provenance", pa.string()), ("source_verified", pa.bool_()),
    ])
    list_path = os.path.join(output_dir, "security_listing_history.parquet")
    pq.write_table(pa.Table.from_pylist(list_rows, schema=list_schema), list_path, compression="zstd")

    map_rows = [
        {
            "instrument_id": m.instrument_id,
            "ticker": m.ticker,
            "exchange_mic": m.exchange_mic,
            "effective_start_utc": m.effective_start_utc.isoformat(),
            "effective_end_utc": m.effective_end_utc.isoformat() if m.effective_end_utc else "",
            "mapping_reason": m.mapping_reason,
            "source_provenance": m.source_provenance,
        }
        for m in master.symbol_mappings
    ]
    map_schema = pa.schema([
        ("instrument_id", pa.string()), ("ticker", pa.string()), ("exchange_mic", pa.string()),
        ("effective_start_utc", pa.string()), ("effective_end_utc", pa.string()),
        ("mapping_reason", pa.string()), ("source_provenance", pa.string()),
    ])
    map_path = os.path.join(output_dir, "symbol_mapping_history.parquet")
    pq.write_table(pa.Table.from_pylist(map_rows, schema=map_schema), map_path, compression="zstd")

    snap_paths: List[str] = []
    for ts in snapshot_timestamps_utc:
        snap = master.reconstruct_universe_at(ts)
        sp = os.path.join(snap_dir, f"{snap.snapshot_id}.json")
        with open(sp, "w", encoding="utf-8") as fh:
            json.dump(asdict(snap), fh, indent=2, sort_keys=True)
        snap_paths.append(sp)

    all_files = [sec_path, list_path, map_path] + snap_paths
    sm_sha = master.content_sha256()
    listing_evidence_sha = (
        source_info.source_evidence_sha256
        if source_info is not None
        else _file_sha256(list_path)
    )
    manifest = {
        "universe_version": master.universe_version,
        "exchanges": ["XNAS", "XNYS"],
        "eligible_security_types": ["ADR", "COMMON_STOCK"],
        "has_verified_historical_listings": master.has_verified_historical_listings,
        "coverage_status": "COMPLETE_HISTORICAL" if master.has_verified_historical_listings else "INCOMPLETE_HISTORICAL_LISTING",
        "security_master_content_sha256": sm_sha,
        "listing_evidence_sha256": listing_evidence_sha,
        "source_metadata": (
            {
                "source_id": source_info.source_id,
                "source_name": source_info.source_name,
                "exchange_scope": list(source_info.exchange_scope),
                "licensing_constraint": source_info.licensing_constraint,
                "provides_historical_listings": source_info.provides_historical_listings,
                "provides_delistings": source_info.provides_delistings,
                "retrieved_at_utc": source_info.retrieved_at_utc.isoformat(),
            }
            if source_info is not None
            else None
        ),
        "security_count": len(master.securities),
        "listing_period_count": len(master.listing_history),
        "symbol_mapping_count": len(master.symbol_mappings),
        "file_sha256s": {os.path.relpath(p, output_dir).replace("\\", "/"): _file_sha256(p) for p in all_files},
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    man_path = os.path.join(output_dir, "universe_version_manifest.json")
    with open(man_path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2, sort_keys=True)
    return manifest


def load_security_master_artifacts(
    input_dir: str,
    *,
    verify_hashes: bool = True,
) -> PointInTimeSecurityMaster:
    """Load persisted security master Parquet artifacts and verify manifest & content SHA-256."""
    man_path = os.path.join(input_dir, "universe_version_manifest.json")
    if not os.path.isfile(man_path):
        raise FileNotFoundError(f"Security master manifest not found: {man_path}")
    with open(man_path, encoding="utf-8") as fh:
        manifest = json.load(fh)

    if verify_hashes:
        file_shas = manifest.get("file_sha256s") or {}
        for req_rel in ("security_master_current.parquet", "security_listing_history.parquet", "symbol_mapping_history.parquet"):
            if req_rel not in file_shas:
                raise ValueError(f"Security master manifest missing required file hash: {req_rel}")
        for rel_path, expected_sha in file_shas.items():
            full_path = os.path.join(input_dir, rel_path)
            if not os.path.isfile(full_path):
                raise FileNotFoundError(f"Security master artifact missing: {full_path}")
            actual_sha = _file_sha256(full_path)
            if actual_sha != expected_sha:
                raise ValueError(f"SHA-256 mismatch for {rel_path}: expected {expected_sha}, got {actual_sha}")

    sec_rows = pq.read_table(os.path.join(input_dir, "security_master_current.parquet")).to_pylist()
    list_rows = pq.read_table(os.path.join(input_dir, "security_listing_history.parquet")).to_pylist()
    map_rows = pq.read_table(os.path.join(input_dir, "symbol_mapping_history.parquet")).to_pylist()

    secs = [
        SecurityMasterRecord(
            instrument_id=r["instrument_id"],
            issuer_id=r["issuer_id"] or None,
            security_type=SecurityType(r["security_type"]),
            exchange_mic=r["exchange_mic"],
            currency=r["currency"],
            primary_listing_id=r["primary_listing_id"],
            current_ticker=r["current_ticker"],
            historical_tickers=tuple(r.get("historical_tickers") or ()),
            listing_effective_utc=datetime.fromisoformat(r["listing_effective_utc"]),
            delisting_effective_utc=datetime.fromisoformat(r["delisting_effective_utc"]) if r.get("delisting_effective_utc") else None,
            lifecycle_state=InstrumentLifecycle(r["lifecycle_state"]),
            corporate_action_refs=tuple(r.get("corporate_action_refs") or ()),
            source_provenance=r["source_provenance"],
            source_verified=bool(r["source_verified"]),
            share_class=r.get("share_class") or None,
            security_id=r.get("security_id") or None,
        )
        for r in sec_rows
    ]
    listings = [
        ListingPeriodRecord(
            instrument_id=r["instrument_id"],
            issuer_id=r["issuer_id"] or None,
            exchange_mic=r["exchange_mic"],
            security_type=SecurityType(r["security_type"]),
            primary_listing_id=r["primary_listing_id"],
            effective_start_utc=datetime.fromisoformat(r["effective_start_utc"]),
            effective_end_utc=datetime.fromisoformat(r["effective_end_utc"]) if r.get("effective_end_utc") else None,
            listing_status=r["listing_status"],
            source_provenance=r["source_provenance"],
            source_verified=bool(r["source_verified"]),
        )
        for r in list_rows
    ]
    mappings = [
        SymbolMappingRecord(
            instrument_id=r["instrument_id"],
            ticker=r["ticker"],
            exchange_mic=r["exchange_mic"],
            effective_start_utc=datetime.fromisoformat(r["effective_start_utc"]),
            effective_end_utc=datetime.fromisoformat(r["effective_end_utc"]) if r.get("effective_end_utc") else None,
            mapping_reason=r["mapping_reason"],
            source_provenance=r["source_provenance"],
        )
        for r in map_rows
    ]
    master = PointInTimeSecurityMaster(
        securities=secs,
        listing_history=listings,
        symbol_mappings=mappings,
        universe_version=str(manifest.get("universe_version") or "2.0.0"),
        has_verified_historical_listings=bool(manifest.get("has_verified_historical_listings", False)),
    )
    if verify_hashes and manifest.get("security_master_content_sha256"):
        if master.content_sha256() != manifest["security_master_content_sha256"]:
            raise ValueError("Security master content SHA-256 mismatch against universe_version_manifest.json")
    return master

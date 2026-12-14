"""Canonical 95-symbol US ML candidate universe derived deterministically from legacy US_WATCH (96 symbols)."""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Tuple

from ..instruments.enums import AssetClass, ContractType, Market, Segment
from ..instruments.identity import build_instrument_id

US_UNIVERSE_VERSION = "1.0.0"
DEFAULT_US_UNIVERSE_PATH = os.path.join("ml_data", "universes", "us_candidate_universe_v1.json")

# Exact 96-symbol legacy list from auto_us.py (lines 344-348)
LEGACY_US_WATCH_96: Tuple[str, ...] = tuple(
    (
        "AAPL MSFT NVDA AMZN GOOGL META TSLA AVGO JPM V MA UNH HD PG COST JNJ XOM CVX ABBV MRK PEP KO WMT BAC "
        "WFC CSCO ORCL CRM ADBE AMD INTC QCOM TXN AMAT MU NFLX DIS NKE MCD SBUX MAR HLT BKNG ABNB UBER LYFT "
        "CAT DE BA GE HON LMT RTX UPS FDX GS MS C AXP BLK SCHW PYPL SQ SHOP COIN PLTR SNOW CRWD PANW NOW "
        "INTU ISRG LLY PFE TMO DHR AMGN GILD CVS CI T VZ TMUS CMCSA CHTR SPGI ICE CME MMM DOW LIN F GM RIVN "
        "SPY QQQ"
    ).split()
)

_ETFS = frozenset({"SPY", "QQQ"})
_NASDAQ_SYMBOLS = frozenset({
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "AVGO", "COST", "PEP",
    "CSCO", "ADBE", "AMD", "INTC", "QCOM", "TXN", "AMAT", "MU", "NFLX", "SBUX",
    "MAR", "BKNG", "ABNB", "PYPL", "COIN", "PLTR", "CRWD", "PANW", "INTU", "ISRG",
    "AMGN", "GILD", "TMUS", "CMCSA", "CHTR", "CME", "HON", "LIN", "RIVN", "QQQ",
})
_ARCA_SYMBOLS = frozenset({"SPY"})


@dataclass(frozen=True)
class UniverseExclusion:
    symbol: str
    reason_code: str
    rationale: str


@dataclass(frozen=True)
class UniverseMember:
    symbol: str
    instrument_id: str
    exchange: str
    asset_type: str
    currency: str
    active_status: str
    mapping_history: Tuple[Dict[str, str], ...]


@dataclass(frozen=True)
class USCandidateUniverse:
    universe_id: str
    universe_version: str
    source_legacy_count: int
    member_count: int
    members: Tuple[UniverseMember, ...]
    exclusions: Tuple[UniverseExclusion, ...]
    universe_sha256: str

    def symbols(self) -> Tuple[str, ...]:
        return tuple(m.symbol for m in self.members)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "universe_id": self.universe_id,
            "universe_version": self.universe_version,
            "source_legacy_count": self.source_legacy_count,
            "member_count": self.member_count,
            "members": [asdict(m) for m in self.members],
            "exclusions": [asdict(e) for e in self.exclusions],
            "universe_sha256": self.universe_sha256,
        }


def _exchange_for(sym: str) -> str:
    if sym in _ARCA_SYMBOLS:
        return "ARCA"
    if sym in _NASDAQ_SYMBOLS:
        return "NASDAQ"
    return "NYSE"


def build_us_candidate_universe_v1() -> USCandidateUniverse:
    """Build deterministic 95-symbol US candidate universe from the 96-symbol legacy US_WATCH."""
    if len(LEGACY_US_WATCH_96) != 96 or len(set(LEGACY_US_WATCH_96)) != 96:
        raise ValueError("LEGACY_US_WATCH_96 must contain 96 unique symbols")

    # Exclude SQ (Block, Inc. ticker changed SQ -> XYZ in Jan 2025) to yield 95 continuous-ticker candidates
    excluded_sym = "SQ"
    exclusions = (
        UniverseExclusion(
            symbol=excluded_sym,
            reason_code="TICKER_CHANGE_CONTINUITY",
            rationale="Block, Inc. changed ticker from SQ to XYZ in Jan 2025; excluded from v1 continuous-symbol 95-name set pending corporate-action mapping approval.",
        ),
    )

    members: List[UniverseMember] = []
    seen_ids: set[str] = set()
    for sym in LEGACY_US_WATCH_96:
        if sym == excluded_sym:
            continue
        exch = _exchange_for(sym)
        is_etf = sym in _ETFS
        ac = AssetClass.ETF if is_etf else AssetClass.EQUITY
        iid = build_instrument_id(
            market=Market.US,
            asset_class=ac,
            exchange=exch,
            canonical_symbol=sym,
        )
        if iid in seen_ids:
            raise ValueError(f"Duplicate instrument_id generated: {iid}")
        seen_ids.add(iid)
        members.append(
            UniverseMember(
                symbol=sym,
                instrument_id=iid,
                exchange=exch,
                asset_type=ac.value,
                currency="USD",
                active_status="ACTIVE",
                mapping_history=({"provider": "alpaca", "provider_symbol": sym, "segment": Segment.US_EQUITY.value},),
            )
        )

    assert len(members) == 95
    payload = {
        "universe_id": "us_candidate_universe",
        "universe_version": US_UNIVERSE_VERSION,
        "source_legacy_count": len(LEGACY_US_WATCH_96),
        "member_count": len(members),
        "members": [asdict(m) for m in members],
        "exclusions": [asdict(e) for e in exclusions],
    }
    sha = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return USCandidateUniverse(
        universe_id="us_candidate_universe",
        universe_version=US_UNIVERSE_VERSION,
        source_legacy_count=len(LEGACY_US_WATCH_96),
        member_count=len(members),
        members=tuple(members),
        exclusions=exclusions,
        universe_sha256=sha,
    )


def write_us_candidate_universe(universe: USCandidateUniverse, path: str = DEFAULT_US_UNIVERSE_PATH) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(universe.to_dict(), fh, indent=2, sort_keys=True)
    return path


def load_us_candidate_universe(path: str = DEFAULT_US_UNIVERSE_PATH) -> USCandidateUniverse:
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    members = tuple(
        UniverseMember(
            symbol=m["symbol"],
            instrument_id=m["instrument_id"],
            exchange=m["exchange"],
            asset_type=m["asset_type"],
            currency=m["currency"],
            active_status=m["active_status"],
            mapping_history=tuple(m["mapping_history"]),
        )
        for m in doc["members"]
    )
    exclusions = tuple(UniverseExclusion(**e) for e in doc["exclusions"])
    u = USCandidateUniverse(
        universe_id=doc["universe_id"],
        universe_version=doc["universe_version"],
        source_legacy_count=doc["source_legacy_count"],
        member_count=doc["member_count"],
        members=members,
        exclusions=exclusions,
        universe_sha256=doc["universe_sha256"],
    )
    if u.member_count != 95 or len(u.members) != 95:
        raise ValueError(f"Expected 95 members in US candidate universe, got {len(u.members)}")
    if len({m.instrument_id for m in u.members}) != 95:
        raise ValueError("Duplicate instrument_id in loaded US candidate universe")
    return u

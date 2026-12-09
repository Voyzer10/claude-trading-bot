"""Security identity for ingested bars.

Every normalized bar is keyed by a security identity, not by a bare ticker. A ``SymbolIdentity`` binds a provider
symbol, for a date range, to a ``security_id`` under a versioned symbol mapping. It reuses the identity statuses of
``universes.security_master`` (VERIFIED_PERMANENT_ID / LEGACY_TICKER_SCOPED / IDENTITY_UNRESOLVED).

An unresolved symbol is never guessed. The DQ report marks it CRITICAL and the chunk is not committed.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, Iterable, Optional, Sequence, Tuple

from ..providers.contracts import canonical_sha256

UTC = timezone.utc
IDENTITY_STATUSES = ("VERIFIED_PERMANENT_ID", "LEGACY_TICKER_SCOPED")


@dataclass(frozen=True)
class SymbolIdentity:
    symbol: str
    security_id: str
    mapping_version: str
    identity_status: str
    valid_from_utc: datetime
    valid_to_utc: Optional[datetime]           # half-open [from, to)
    source: str

    def __post_init__(self) -> None:
        if self.identity_status not in IDENTITY_STATUSES:
            raise ValueError(f"identity_status must be one of {IDENTITY_STATUSES} (unresolved identities are not stored)")
        if not self.security_id.strip() or not self.mapping_version.strip() or not self.source.strip():
            raise ValueError("security_id, mapping_version and source are required")
        for v in (self.valid_from_utc, self.valid_to_utc):
            if v is not None and v.tzinfo is None:
                raise ValueError("identity validity bounds must be timezone-aware")
        if self.valid_to_utc is not None and self.valid_to_utc <= self.valid_from_utc:
            raise ValueError("valid_to_utc must be after valid_from_utc")

    def covers(self, start_utc: datetime, end_utc: datetime) -> bool:
        return self.valid_from_utc <= start_utc and (self.valid_to_utc is None or end_utc <= self.valid_to_utc)


class StaticIdentityResolver:
    """Resolves symbols from an explicit, versioned mapping table. A chunk must lie inside one validity interval."""

    def __init__(self, identities: Sequence[SymbolIdentity]) -> None:
        self._by_sym: Dict[str, Tuple[SymbolIdentity, ...]] = {}
        for i in sorted(identities, key=lambda x: (x.symbol, x.valid_from_utc)):
            self._by_sym.setdefault(i.symbol, ())
            self._by_sym[i.symbol] += (i,)
        self.version_sha256 = canonical_sha256(sorted(
            [i.symbol, i.security_id, i.mapping_version, i.identity_status, i.valid_from_utc.isoformat(),
             i.valid_to_utc.isoformat() if i.valid_to_utc else None, i.source] for i in identities))

    def resolve(self, symbol: str, start_utc: datetime, end_utc: datetime) -> Optional[SymbolIdentity]:
        hits = [i for i in self._by_sym.get(symbol, ()) if i.covers(start_utc, end_utc)]
        return hits[0] if len(hits) == 1 else None        # none or ambiguous -> unresolved

    def resolve_all(self, symbols: Iterable[str], start_utc: datetime, end_utc: datetime) -> Tuple[Dict[str, SymbolIdentity], Tuple[str, ...]]:
        ok: Dict[str, SymbolIdentity] = {}
        bad = []
        for s in symbols:
            r = self.resolve(s, start_utc, end_utc)
            if r is None:
                bad.append(s)
            else:
                ok[s] = r
        return ok, tuple(sorted(bad))

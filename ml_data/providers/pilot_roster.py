"""Phase 2.4 (R5 review, R5D-10 / R5D-17): the frozen identity table and roster roles of the bounded pilot.

Evidence grade (stated honestly, C-RO2): the three positive identities are ticker-scoped (``LEGACY_TICKER_SCOPED``),
not permanent security identifiers. They rest on well-known public facts (AAPL and ABBV continuously listed under
these tickers through both windows; FB the ticker of Facebook Inc. until the 2022 rename), not on archived primary
filings: no network is allowed in this phase and the in-repo security-master rows start in 2026 and are not
source-verified. Validity is limited to the two pilot windows. The table cannot prove how Alpaca maps a ticker; the
LIN negative control is the empirical check.

LIN is a negative control and is deliberately ABSENT from the table: it has no identity in 2016-2017 (any LIN bars a
provider returns are unresolved, so the writer never commits them, and must be reported as a mapping finding without
presuming the issuer). ``assert_negative_controls_absent`` makes that a code check, not a runbook promise.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Tuple

from ..ingestion.identity import StaticIdentityResolver, SymbolIdentity
from .contracts import ProviderPolicyError

UTC = timezone.utc
PILOT_ROSTER_VERSION = "phase2_4_pilot_roster_v1"
VALID_FROM = datetime(2016, 1, 1, 5, tzinfo=UTC)       # W1 start
VALID_TO = datetime(2017, 12, 2, 5, tzinfo=UTC)        # W2 end (exclusive)
_SOURCE = ("Phase 2.4 pilot roster; ticker-scoped; public knowledge, not an archived primary source "
           "(R5D-10); valid for the two pilot windows only")

ROSTER_ROLES: Mapping[str, str] = {
    "AAPL": "positive",
    "ABBV": "positive",
    "FB": "positive_asof_sensitive",
    "LIN": "negative_control",
}
NEGATIVE_CONTROLS: Tuple[str, ...] = tuple(s for s, r in ROSTER_ROLES.items() if r == "negative_control")
UNFILLED_SLOTS: Tuple[str, ...] = ("ADR", "DELISTED")


def pilot_identities() -> Tuple[SymbolIdentity, ...]:
    return tuple(SymbolIdentity(sym, f"TICKER_SCOPED:{sym}:2016-01-01..2017-12-02", PILOT_ROSTER_VERSION,
                                "LEGACY_TICKER_SCOPED", VALID_FROM, VALID_TO, _SOURCE)
                 for sym, role in sorted(ROSTER_ROLES.items()) if role != "negative_control")


def pilot_resolver() -> StaticIdentityResolver:
    r = StaticIdentityResolver(pilot_identities())
    assert_negative_controls_absent(r)
    return r


def assert_negative_controls_absent(resolver: Any) -> None:
    """Refuse a resolver that gives a negative-control symbol any identity inside the pilot period (C-RO1)."""
    if not isinstance(resolver, StaticIdentityResolver):
        raise ProviderPolicyError("a StaticIdentityResolver is required for the pilot")
    for sym in NEGATIVE_CONTROLS:
        if resolver._by_sym.get(sym):
            raise ProviderPolicyError(f"negative control {sym} must have no identity in the pilot resolver (R5D-17)")


def roster_record(resolver: StaticIdentityResolver) -> Dict[str, Any]:
    return {"version": PILOT_ROSTER_VERSION, "roles": dict(ROSTER_ROLES), "unfilled_slots": list(UNFILLED_SLOTS),
            "identity_mapping_sha256": resolver.version_sha256, "evidence_grade": "LEGACY_TICKER_SCOPED/public"}

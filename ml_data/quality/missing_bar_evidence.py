"""Missing-bar cause classification with an explicit evidence standard (Phase 2.4, Workstream E; R2-01, R2-02).

Phase 2.2 (prepilot doc 04) promoted the 2,320 Final55 bars of 2022-03-08 to PROVIDER_DATA_GAP_CONFIRMED (HIGH) and
mapped zero-print provider gaps to "confirmed". The Phase 2.3 reviewer (R2, section 4.4) rejected both. This module
fixes the standard in code so a cause can only be CONFIRMED with the evidence that confirms it.

Confidence levels
-----------------
* CONFIRMED: the cause is established by evidence of the required kinds (``REQUIRED_EVIDENCE``), each present for the
  specific interval (not a date-level aggregate).
* PROBABLE: consistent with the cause, but one required evidence kind is missing (typically an authoritative
  provider/exchange acknowledgement, or per-interval rule validation). Zero prints alone never make a cause PROBABLE:
  at least one cause-specific evidence kind other than ``zero_eligible_prints`` must be held (R5D-02). A zero-print
  provider gap is PROBABLE only with rule validation AND an authoritative acknowledgement (R5D-03).
* UNRESOLVED: anything else.

Required evidence for CONFIRMED (all of them):
* PROVIDER_DATA_GAP: per-interval ``rules_validation_passed`` AND eligible trade prints (from an independent trade
  source) inside the missing bar's interval AND an authoritative provider or exchange acknowledgement reference.
  Zero prints in the missing interval can never confirm a provider gap (it is also what a no-trade interval looks like).
* HALTED_OR_SUSPENDED: an authoritative halt record (exchange/CTA/UTP halt archive or SEC/MWCB document) covering the
  interval AND zero eligible prints.
* NO_TRADE_POSSIBLE: per-interval ``rules_validation_passed`` AND zero eligible prints AND pagination complete.
* LISTING_BOUNDARY: an authoritative listing/delisting date outside the interval AND zero prints AND pagination complete.

Session quarantine (R2 section 4.5, stricter than the 5 % chunk ratio): any regular session with ``SESSION_QUARANTINE_BARS``
(12) or more missing bars whose cause is NOT CONFIRMED (UNRESOLVED or PROBABLE; R5D-01) is quarantined and
recheck-required, whatever the chunk ratio.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, FrozenSet, Iterable, List, Mapping, Optional, Tuple

MISSING_BAR_EVIDENCE_VERSION = "missing-bar-evidence-1.1.0"
SESSION_QUARANTINE_BARS = 12

CAUSES = ("PROVIDER_DATA_GAP", "HALTED_OR_SUSPENDED", "NO_TRADE_POSSIBLE", "LISTING_BOUNDARY")
CONFIDENCES = ("CONFIRMED", "PROBABLE", "UNRESOLVED")

REQUIRED_EVIDENCE: Mapping[str, FrozenSet[str]] = {
    "PROVIDER_DATA_GAP": frozenset({"rules_validation_passed", "eligible_prints_inside_interval",
                                    "authoritative_provider_or_exchange_ack"}),
    "HALTED_OR_SUSPENDED": frozenset({"authoritative_halt_record", "zero_eligible_prints"}),
    "NO_TRADE_POSSIBLE": frozenset({"rules_validation_passed", "zero_eligible_prints", "pagination_complete"}),
    "LISTING_BOUNDARY": frozenset({"authoritative_listing_date_outside_interval", "zero_eligible_prints",
                                   "pagination_complete"}),
}
EVIDENCE_KINDS = frozenset().union(*REQUIRED_EVIDENCE.values())
_MUTUALLY_EXCLUSIVE = (("eligible_prints_inside_interval", "zero_eligible_prints"),)


class EvidenceError(ValueError):
    pass


@dataclass(frozen=True)
class GapClassification:
    cause: Optional[str]
    confidence: str
    missing_evidence: Tuple[str, ...] = ()
    notes: Tuple[str, ...] = field(default_factory=tuple)


def classify_gap(candidate_cause: Optional[str], evidence: Iterable[str], *, per_interval: bool) -> GapClassification:
    """Classify one missing interval. ``evidence`` names evidence kinds held for THIS interval; ``per_interval``
    must be True (date-level aggregates never confirm)."""
    ev = frozenset(evidence)
    unknown = ev - EVIDENCE_KINDS
    if unknown:
        raise EvidenceError(f"unknown evidence kinds {sorted(unknown)}")
    for a, b in _MUTUALLY_EXCLUSIVE:
        if a in ev and b in ev:
            raise EvidenceError(f"contradictory evidence: {a} and {b}")
    if candidate_cause is None:
        return GapClassification(None, "UNRESOLVED", notes=("no candidate cause",))
    if candidate_cause not in CAUSES:
        raise EvidenceError(f"unknown cause {candidate_cause!r}")
    req = REQUIRED_EVIDENCE[candidate_cause]
    missing = tuple(sorted(req - ev))
    specific = (req & ev) - {"zero_eligible_prints"}      # zero prints alone never support a cause (R5D-02)
    if not per_interval:
        ok = len(missing) <= 1 and bool(specific)
        return GapClassification(candidate_cause, "PROBABLE" if ok else "UNRESOLVED", missing,
                                 ("aggregate (date-level) evidence never confirms a cause",))
    if candidate_cause == "PROVIDER_DATA_GAP" and "zero_eligible_prints" in ev:
        ok = {"rules_validation_passed", "authoritative_provider_or_exchange_ack"} <= ev      # R5D-03
        return GapClassification(candidate_cause, "PROBABLE" if ok else "UNRESOLVED",
                                 missing, ("zero prints cannot distinguish a provider gap from no trading",))
    if not missing:
        return GapClassification(candidate_cause, "CONFIRMED")
    return GapClassification(candidate_cause, "PROBABLE" if len(missing) == 1 and specific else "UNRESOLVED", missing)


def sessions_to_quarantine(unconfirmed_missing_by_session: Mapping[str, int], *,
                           threshold: int = SESSION_QUARANTINE_BARS) -> List[str]:
    """Sessions whose missing bars with a cause that is NOT CONFIRMED (UNRESOLVED + PROBABLE; R5D-01) reach
    ``threshold`` (>= 12 by default) bars: quarantine + recheck, sorted."""
    unresolved_missing_by_session = unconfirmed_missing_by_session
    if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold <= 0:
        raise EvidenceError("threshold must be a positive int")
    for k, v in unresolved_missing_by_session.items():
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise EvidenceError(f"session {k}: missing count must be an int >= 0")
    return sorted(k for k, v in unresolved_missing_by_session.items() if v >= threshold)


# Phase 1 reclassification (R2 section 4.4), recorded as data. Counts come from the Phase 1 aggregate reports as
# reconciled by R2 (21,995 = 1,759 + 10,907 + 9,329; 5,834 provider-gap = 1,511 + 1,487 + 2,836). Clusters marked
# "approx" are R2's approximate figures and are not summed into reconciled totals.
PHASE1_RECLASSIFICATION: Tuple[Dict[str, object], ...] = (
    {"cluster": "2021-10-25 NYSE whole-session (C1 770, C2 693, F55 ~2,465)", "bars": 3928, "approx": True,
     "previous": "PROVIDER_DATA_GAP_CONFIRMED / split", "cause": "PROVIDER_DATA_GAP", "confidence": "PROBABLE",
     "label": "PROBABLE_PROVIDER_GAP"},
    {"cluster": "2022-03-08 C1 + C2 zero-print", "bars": 1463, "approx": False,
     "previous": "lumped", "cause": "PROVIDER_DATA_GAP", "confidence": "UNRESOLVED",
     "label": "UNRESOLVED (probable SIP-archive gap)",
     "note": "zero prints + rule validation, no authoritative acknowledgement: UNRESOLVED under classify_gap (R2-02, R6-18)"},
    {"cluster": "2022-03-08 F55 reported eligible prints", "bars": 2320, "approx": False,
     "previous": "PROVIDER_DATA_GAP_CONFIRMED (HIGH)", "cause": "PROVIDER_DATA_GAP", "confidence": "PROBABLE",
     "label": "PROBABLE_PROVIDER_GAP",
     "upgrade_rule": "CONFIRMED only per interval with rules_validation_passed + eligible prints inside the bar + "
                     "authoritative acknowledgement; not verifiable from pre-2026 evidence"},
    {"cluster": "2022-03-08 C1 BAC 78; C2 CAT/KO opening bars", "bars": 80, "approx": False,
     "previous": "-", "cause": None, "confidence": "UNRESOLVED", "label": "UNRESOLVED"},
    {"cluster": "2022-01-26 15:00-16:00 S-Z tail", "bars": 168, "approx": True,
     "previous": "PROVIDER_DATA_GAP", "cause": "PROVIDER_DATA_GAP", "confidence": "PROBABLE",
     "label": "PROBABLE_PROVIDER_GAP"},
    {"cluster": "March 2020 MWCB", "bars": 763, "approx": False,
     "previous": "VERIFIED_MARKET_WIDE_HALT", "cause": "HALTED_OR_SUSPENDED", "confidence": "CONFIRMED",
     "label": "HALTED_OR_SUSPENDED"},
    {"cluster": "WMT / MCD 2023-01-24 opening bars", "bars": 2, "approx": False,
     "previous": "UNRESOLVED (MCD); '763 incl. WMT' (wrong)", "cause": None, "confidence": "UNRESOLVED",
     "label": "UNRESOLVED"},
    {"cluster": "VERIFIED_NO_TRADE", "bars": 10295, "approx": False,
     "previous": "NO_TRADE", "cause": "NO_TRADE_POSSIBLE", "confidence": "CONFIRMED", "label": "NO_TRADE_POSSIBLE"},
    {"cluster": "Pre-listing ABNB/COIN/PLTR/RIVN/SNOW", "bars": 2642, "approx": False,
     "previous": "PRE_LISTING", "cause": "LISTING_BOUNDARY", "confidence": "CONFIRMED", "label": "LISTING_BOUNDARY"},
    {"cluster": "F55 PDG FULL_WINDOW 145; F55 UNRESOLVED 56", "bars": 201, "approx": False,
     "previous": "mixed", "cause": None, "confidence": "UNRESOLVED", "label": "UNRESOLVED",
     "note": "PRE-2026 SUBSET NOT INDEPENDENTLY VERIFIABLE FROM AVAILABLE AGGREGATE EVIDENCE"},
)

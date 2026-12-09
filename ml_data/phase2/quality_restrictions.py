"""Versioned candidate-level data-quality restrictions for future ML training eligibility (Phase 2 audit safeguard).

The Phase 1 eligibility architecture (``ml_data.universes.eligibility``) is per instrument; it has no candidate-level
state. A scanner candidate whose 5-session scanner input window contains bars that are missing for an unverified reason
must not silently enter a training set. This module adds the minimal explicit mechanism:

* ``classify_input_window`` maps a candidate's recorded ``input_window_missing_bars`` ({gap class: bar count}, from
  the Phase 1 gap classification) to a restriction state:
    - ``COMPLETE_INPUT_WINDOW``          no missing bar; no restriction
    - ``VERIFIED_MARKET_EVENT``          every missing bar is a verified market event (market-wide halt / verified no
                                         trade): the bars never existed, so the window is complete as the market was;
                                         provenance kept, eligibility follows the existing calendar/eligibility rules
    - ``QUARANTINED_INPUT_WINDOW_UNRECOVERED``  any provider gap, unresolved or unclassified missing bar (or an unknown
                                         class: fail closed). Not ML-training eligible until the window is independently
                                         recovered and validated, and a new registry version lifts the restriction.
* ``build_registry`` produces a deterministic, hashed registry; ``ml_training_eligible`` / ``assert_training_eligible``
  are the gates a future training-dataset builder must call.

Nothing here deletes a candidate, edits raw data, rewrites a simulation outcome or alters a trade record: the registry
is a separate, versioned overlay.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Sequence, Tuple

RESTRICTIONS_VERSION = "phase2-candidate-quality-restrictions-v1"
COMPLETE = "COMPLETE_INPUT_WINDOW"
VERIFIED_MARKET_EVENT = "VERIFIED_MARKET_EVENT"
QUARANTINED = "QUARANTINED_INPUT_WINDOW_UNRECOVERED"
VERIFIED_MARKET_CLASSES = frozenset({"VERIFIED_MARKET_WIDE_HALT", "VERIFIED_NO_TRADE"})
DEFECT_CLASSES = frozenset({"PROVIDER_DATA_GAP", "UNRESOLVED", "UNCLASSIFIED"})


class QualityRestrictionError(ValueError):
    """A restricted candidate reached a training-eligibility gate, or the registry is invalid."""


def _sha(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()


def classify_input_window(missing: Mapping[str, int]) -> Tuple[str, str]:
    """(state, reason) for one candidate's recorded missing-bar classes."""
    counts = {k: int(v) for k, v in (missing or {}).items() if int(v) > 0}
    if not counts:
        return COMPLETE, "no missing REGULAR bar in the scanner input window"
    unverified = {k: v for k, v in counts.items() if k not in VERIFIED_MARKET_CLASSES}
    if not unverified:
        return VERIFIED_MARKET_EVENT, ("all missing bars are verified market events "
                                       f"({', '.join(f'{k} {v}' for k, v in sorted(counts.items()))}); no candle is "
                                       "synthesised; eligibility follows the existing calendar/eligibility rules")
    unknown = sorted(k for k in unverified if k not in DEFECT_CLASSES)
    why = ", ".join(f"{k} {v}" for k, v in sorted(unverified.items()))
    return QUARANTINED, (f"unrecovered missing bars in the scanner input window ({why})"
                         + (f"; unknown gap class(es) {unknown} treated as unverified" if unknown else "")
                         + "; not ML-training eligible until the window is independently recovered and validated")


def build_registry(candidates: Iterable[Mapping[str, Any]], *, source: Mapping[str, Any]) -> Dict[str, Any]:
    """Registry of every candidate with a non-empty missing-bar record (others are COMPLETE and implicit)."""
    rows: List[Dict[str, Any]] = []
    for c in candidates:
        miss = c.get("input_window_missing_bars") or {}
        state, reason = classify_input_window(miss)
        if state == COMPLETE:
            continue
        rows.append({"candidate_id": c["candidate_id"], "symbol": c["symbol"], "trading_date": c["trading_date"],
                     "decision_ts_utc": c["decision_ts_utc"], "partition": c.get("partition"),
                     "scanner_window_start_date": (c.get("source_5m") or {}).get("window_start_date"),
                     "missing_bars_by_class": dict(sorted((k, int(v)) for k, v in miss.items())),
                     "missing_bars_total": sum(int(v) for v in miss.values()),
                     "restriction_state": state, "ml_training_eligible": state != QUARANTINED, "reason": reason})
    rows.sort(key=lambda r: (r["decision_ts_utc"], r["symbol"], r["candidate_id"]))
    body = {"version": RESTRICTIONS_VERSION, "source": dict(source), "records": rows,
            "quarantined_candidate_ids": sorted(r["candidate_id"] for r in rows if r["restriction_state"] == QUARANTINED),
            "policy": {"COMPLETE_INPUT_WINDOW": "no restriction", "VERIFIED_MARKET_EVENT": "no quality restriction",
                       "QUARANTINED_INPUT_WINDOW_UNRECOVERED": "excluded from ML training eligibility until recovered",
                       "lifting": "only a new registry version backed by independently recovered and validated bars"}}
    return {**body, "registry_sha256": _sha(body)}


def validate_registry(reg: Mapping[str, Any]) -> None:
    if reg.get("version") != RESTRICTIONS_VERSION:
        raise QualityRestrictionError(f"unsupported registry version {reg.get('version')!r}")
    body = {k: v for k, v in reg.items() if k != "registry_sha256"}
    if _sha(body) != reg.get("registry_sha256"):
        raise QualityRestrictionError("registry content does not match its registry_sha256")
    q = sorted(r["candidate_id"] for r in reg["records"] if r["restriction_state"] == QUARANTINED)
    if q != list(reg["quarantined_candidate_ids"]):
        raise QualityRestrictionError("quarantined id list does not match the records")


@dataclass(frozen=True, slots=True)
class ValidatedRegistry:
    """Immutable, once-validated snapshot of a quality-restrictions registry for O(1) candidate lookups."""

    version: str
    registry_sha256: str
    quarantined_ids: FrozenSet[str]

    def ml_training_eligible(self, candidate_id: str) -> bool:
        return candidate_id not in self.quarantined_ids

    def assert_training_eligible(self, candidate_ids: Sequence[str]) -> None:
        bad = sorted(set(candidate_ids) & self.quarantined_ids)
        if bad:
            raise QualityRestrictionError(f"{len(bad)} quarantined candidate(s) in a training set: {bad}")


def prepare_registry(reg: Mapping[str, Any]) -> ValidatedRegistry:
    """Validate `reg` once and return an immutable ValidatedRegistry for repeated eligibility checks."""
    validate_registry(reg)
    return ValidatedRegistry(
        version=str(reg["version"]),
        registry_sha256=str(reg["registry_sha256"]),
        quarantined_ids=frozenset(reg["quarantined_candidate_ids"]),
    )


def ml_training_eligible(candidate_id: str, reg: Mapping[str, Any]) -> bool:
    if isinstance(reg, ValidatedRegistry):
        return reg.ml_training_eligible(candidate_id)
    validate_registry(reg)
    return candidate_id not in set(reg["quarantined_candidate_ids"])


def assert_training_eligible(candidate_ids: Sequence[str], reg: Mapping[str, Any]) -> None:
    """Gate for a future training-dataset builder: any quarantined id is an error (never silently dropped)."""
    if isinstance(reg, ValidatedRegistry):
        reg.assert_training_eligible(candidate_ids)
        return
    validate_registry(reg)
    bad = sorted(set(candidate_ids) & set(reg["quarantined_candidate_ids"]))
    if bad:
        raise QualityRestrictionError(f"{len(bad)} quarantined candidate(s) in a training set: {bad}")

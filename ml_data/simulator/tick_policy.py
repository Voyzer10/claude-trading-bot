"""OD-1 tick-schedule policy for execution paths (Phase 2.4, Workstream F; closes R2-15).

The US equity tick schedule for 2016-2019 (including the 2016-2018 SEC Tick Size Pilot, R2-16) is not verified from a
primary source. Several legacy paths carry a hard-coded $0.01 tick (``phase2/spec.py`` ``ExecutionSpec.tick``,
``pipeline/runner.py`` instrument specs ``"tick_size": "0.01"``). Raw OHLCV archival does not depend on the tick and
is not blocked here. Execution (fills, stops, targets, R multiples) does, so:

* ``ExecutionSimulator.run`` refuses any instrument whose effective spec has no primary-source tick reference unless
  the run declares ``data_provenance="SYNTHETIC"``. UNDECLARED provenance is treated as real data (fail closed).
* The Phase 2 command-line entry points refuse to simulate unless the operator passes an explicit
  ``--legacy-unverified-tick-ref`` (an exact-reproduction reference for an archived run). The hash-pinned Phase 2
  simulation modules themselves are unchanged, so verified checkpoints keep their fingerprint.

A tick source is accepted as verified only in the form ``PRIMARY_SOURCE_VERIFIED:<reference>``.
"""
from __future__ import annotations

from typing import Optional

VERIFIED_TICK_PREFIX = "PRIMARY_SOURCE_VERIFIED:"
LEGACY_TICK_SITES = (
    "ml_data/phase2/spec.py ExecutionSpec.tick = Decimal('0.01')",
    "ml_data/pipeline/runner.py _build_instrument_spec_version tick_size '0.01'",
    "ml_data/phase2/independent_check.py TICK = Decimal('0.01')",
    "ml_data/phase2/final_audit.py _grid 0.01",
)
DATA_PROVENANCES = ("SYNTHETIC", "REAL", "UNDECLARED")


class UnverifiedTickError(RuntimeError):
    """OD-1: an execution path would use a tick size that no primary source verifies."""


def tick_source_verified(source: Optional[str]) -> bool:
    return isinstance(source, str) and source.startswith(VERIFIED_TICK_PREFIX) and \
        len(source.strip()) > len(VERIFIED_TICK_PREFIX)


def require_legacy_tick_ref(ref: Optional[str], *, context: str) -> str:
    """Explicit operator acknowledgement for exact reproduction of an archived legacy-tick run."""
    if not isinstance(ref, str) or not ref.strip():
        raise UnverifiedTickError(
            f"{context}: refused (OD-1). This path uses the legacy unverified $0.01 tick; pass "
            "--legacy-unverified-tick-ref <archived-run-reference> only to reproduce an archived result exactly")
    return ref.strip()

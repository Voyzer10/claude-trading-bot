"""Isolated Gate 1 research-only foundation for Hypothesis H5 (CONTINUATION BOS).

This package is strictly scoped to Gate 1 owner authorization:
- Layer A (`h5-structure-extractor-1.0.0`): deterministic causal CONTINUATION BOS extraction
  over verified REGULAR 5m RAW bars via read-only `scanner_v6`.
- Layer B (`h5-candidate-schema-1.2.0` pre-tick): structural gating and provenance strictly prior
  to any tick-size selection, stop rounding, entry simulation, or outcome generation.
- Aggregate 2020-2025 development candidate-sufficiency summary (zero candidate Parquet
  persistence, zero 2026+ holdout reads, zero V6/Phase-2 core mutations).
"""
from __future__ import annotations

from datetime import date, datetime, timezone

UTC = timezone.utc

EXTRACTOR_VERSION = "h5-structure-extractor-1.0.0"
EXTRACTOR_ID_VERSION = "1.0.0"
CANDIDATE_SCHEMA_VERSION = "h5-candidate-schema-1.2.0"
PRE_TICK_BOUNDARY_STATUS = "STRICTLY_PRE_TICK_HQ07_OPTION_D_UNRESOLVED"

DEVELOPMENT_CUTOFF_UTC = datetime(2026, 1, 1, tzinfo=UTC)
DEFAULT_RTX_CUTOFF_DATE = date(2020, 4, 3)

MIN_ROWS_FOR_SCAN = 35
HISTORY_SESSIONS = 4


class PreTickBoundaryError(RuntimeError):
    """Raised when tick-dependent rounding, stop computation, or simulation is requested under Gate 1."""


class HoldoutBoundaryViolation(RuntimeError):
    """Raised when a >= 2026-01-01 bar, segment, or structure event reaches Gate 1 processing."""


def assert_pre_tick_only(
    *,
    tick_size: object = None,
    apply_tick_rounding: bool = False,
    compute_stop_loss: bool = False,
    simulate_outcomes: bool = False,
) -> None:
    """Fail closed if any caller requests functionality blocked by unresolved HQ-07 or Gate 2+."""
    if tick_size is not None or apply_tick_rounding or compute_stop_loss or simulate_outcomes:
        raise PreTickBoundaryError(
            "Gate 1 is strictly pre-tick only: HQ-07 Option D keeps tick policy UNRESOLVED "
            "and Gate 2/3 outcomes NOT AUTHORIZED."
        )


__all__ = [
    "CANDIDATE_SCHEMA_VERSION",
    "DEFAULT_RTX_CUTOFF_DATE",
    "DEVELOPMENT_CUTOFF_UTC",
    "EXTRACTOR_ID_VERSION",
    "EXTRACTOR_VERSION",
    "HISTORY_SESSIONS",
    "HoldoutBoundaryViolation",
    "MIN_ROWS_FOR_SCAN",
    "PRE_TICK_BOUNDARY_STATUS",
    "PreTickBoundaryError",
    "assert_pre_tick_only",
]

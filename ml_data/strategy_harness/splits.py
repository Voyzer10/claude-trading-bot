"""Chronological splits for the harness, reusing ``ml_data.phase2.folds.fold_windows`` (expanding walk-forward).

The sealed boundary is min(evaluation_end + 1 day, 2026-01-01): no fold window may reach past it.
"""
from __future__ import annotations

from datetime import datetime, time as dt_time, timedelta, timezone
from typing import List, Optional, Sequence

from ..phase2.folds import FoldWindow, fold_windows
from ..phase2.spec import FoldProtocol
from .spec import DEVELOPMENT_CUTOFF_UTC, SplitPlan

UTC = timezone.utc


def evaluation_bounds_utc(plan: SplitPlan) -> tuple:
    start = datetime.combine(plan.evaluation_start, dt_time(0), tzinfo=UTC)
    end_excl = min(datetime.combine(plan.evaluation_end + timedelta(days=1), dt_time(0), tzinfo=UTC), DEVELOPMENT_CUTOFF_UTC)
    return start, end_excl


def plan_folds(plan: SplitPlan) -> List[FoldWindow]:
    start, end_excl = evaluation_bounds_utc(plan)
    proto = FoldProtocol(train_window=timedelta(days=plan.train_days), val_window=timedelta(days=plan.val_days),
                         test_window=timedelta(days=plan.test_days), step_size=timedelta(days=plan.step_days),
                         embargo=timedelta(days=plan.embargo_days), final_holdout_start_utc=end_excl)
    folds = fold_windows(start, proto)
    validate_fold_windows(folds, end_excl=end_excl, embargo=timedelta(days=plan.embargo_days))
    return folds


class SplitContractError(ValueError):
    """Chronological split contract violated (order, embargo, overlap or sealed boundary)."""


def validate_fold_windows(folds: Sequence[FoldWindow], *, end_excl: datetime, embargo: timedelta) -> None:
    """Leakage invariants, re-checked rather than trusted: train < val < test with the embargo between them,
    contiguous fold indices, non-overlapping OOS test windows in time order, nothing at/after ``end_excl`` or the
    sealed 2026+ partition."""
    if end_excl > DEVELOPMENT_CUTOFF_UTC:
        raise SplitContractError("split boundary reaches the sealed 2026+ partition")
    prev: Optional[FoldWindow] = None
    for i, w in enumerate(folds):
        if w.fold_index != i:
            raise SplitContractError(f"fold indices must be contiguous from 0 (got {w.fold_index} at {i})")
        if not (w.train_start < w.train_end <= w.val_start < w.val_end <= w.test_start < w.test_end <= end_excl):
            raise SplitContractError(f"malformed or out-of-bounds fold {w.fold_index}")
        if (w.val_start - w.train_end) < embargo or (w.test_start - w.val_end) < embargo:
            raise SplitContractError(f"fold {w.fold_index} embargo smaller than {embargo}")
        if prev is not None and w.test_start < prev.test_end:
            raise SplitContractError(f"overlapping OOS test windows at fold {w.fold_index}")
        prev = w


def fold_id(i: int) -> str:
    return f"fold-{i:02d}"


def fold_of(ts: datetime, folds: List[FoldWindow]) -> Optional[int]:
    """Index of the fold whose OOS test window contains ts (None if outside every test window)."""
    for w in folds:
        if w.test_start <= ts < w.test_end:
            return w.fold_index
    return None

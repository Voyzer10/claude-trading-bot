"""Chronological splits for the harness, reusing ``ml_data.phase2.folds.fold_windows`` (expanding walk-forward).

The sealed boundary is min(evaluation_end + 1 day, 2026-01-01): no fold window may reach past it.
"""
from __future__ import annotations

from datetime import datetime, time as dt_time, timedelta, timezone
from typing import List, Optional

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
    prev: Optional[FoldWindow] = None
    for w in folds:  # leakage invariants, re-checked here rather than trusted
        if not (w.train_start < w.train_end <= w.val_start < w.val_end <= w.test_start < w.test_end <= end_excl):
            raise ValueError(f"malformed fold {w.fold_index}")
        if prev is not None and w.test_start < prev.test_end:
            raise ValueError("overlapping OOS test windows")
        prev = w
    return folds


def fold_of(ts: datetime, folds: List[FoldWindow]) -> Optional[int]:
    """Index of the fold whose OOS test window contains ts (None if outside every test window)."""
    for w in folds:
        if w.test_start <= ts < w.test_end:
            return w.fold_index
    return None

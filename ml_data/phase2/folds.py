"""Expanding walk-forward partitioning of simulated candidate outcomes (owner decision D3).

``fold_windows`` uses exactly the window arithmetic of ``research.validation.build_walk_forward_folds`` (v1.0.0):
    train [min_ts, train_end) -> embargo -> val [.., +val) -> embargo -> test [.., +test); train_end += step;
    stop when test_end > final_holdout_start.
It is a separate function only because that builder requires complete holdout label records, and the approved
holdout policy seals holdout outcomes (they are never simulated). A regression test proves the windows are identical
to the builder's on synthetic labels. No model is fitted: folds organise and validate outcomes, and each fold's
result is its OOS test window (test windows are contiguous, so the folds tile [first test start, last test end)).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .spec import FoldProtocol


@dataclass(frozen=True)
class FoldWindow:
    fold_index: int
    train_start: datetime
    train_end: datetime
    val_start: datetime
    val_end: datetime
    test_start: datetime
    test_end: datetime

    def to_dict(self) -> Dict[str, str]:
        return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in self.__dict__.items()}


def fold_windows(min_ts: datetime, p: FoldProtocol) -> List[FoldWindow]:
    out: List[FoldWindow] = []
    train_end = min_ts + p.train_window
    i = 0
    while True:
        val_start = train_end + p.embargo
        val_end = val_start + p.val_window
        test_start = val_end + p.embargo
        test_end = test_start + p.test_window
        if test_end > p.final_holdout_start_utc:
            break
        out.append(FoldWindow(i, min_ts, train_end, val_start, val_end, test_start, test_end))
        i += 1
        train_end = train_end + p.step_size
    return out


def _ts(o: Mapping[str, Any], k: str) -> datetime:
    return datetime.fromisoformat(o[k])


def assign(outcomes: Sequence[Mapping[str, Any]], windows: Sequence[FoldWindow], p: FoldProtocol) -> Dict[str, Any]:
    """Per fold: candidate ids per role (purged by label availability, as the builder does) plus leakage checks.
    ``outcomes`` are all DEVELOPMENT outcome records (any state); label-time rules apply to executed ones."""
    prev_w: Optional[FoldWindow] = None
    for w in windows:
        if not (w.train_start < w.train_end <= w.val_start < w.val_end <= w.test_start < w.test_end):
            raise ValueError(f"Malformed fold window bounds on fold {w.fold_index}")
        if (w.val_start - w.train_end) < p.embargo or (w.test_start - w.val_end) < p.embargo:
            raise ValueError(f"Fold window {w.fold_index} embargo smaller than protocol embargo {p.embargo}")
        if w.test_end > p.final_holdout_start_utc:
            raise ValueError(
                f"Fold {w.fold_index} test_end {w.test_end.isoformat()} overlaps final_holdout_start_utc "
                f"{p.final_holdout_start_utc.isoformat()}"
            )
        if prev_w is not None and w.test_start < prev_w.test_end:
            raise ValueError(
                f"Overlapping OOS test windows: fold {w.fold_index} test_start {w.test_start.isoformat()} "
                f"< fold {prev_w.fold_index} test_end {prev_w.test_end.isoformat()}"
            )
        prev_w = w

    folds = []
    for w in windows:
        roles: Dict[str, List[str]] = {"train": [], "val": [], "test": []}
        purged = {"train": 0, "val": 0, "test": 0}
        embargoed = 0
        for o in outcomes:
            d = _ts(o, "decision_ts_utc")
            if d >= p.final_holdout_start_utc:
                continue
            avail = _ts(o, "label_available_ts_utc") if o.get("label_available_ts_utc") else d
            if w.train_start <= d < w.train_end:
                role, limit = "train", w.val_start
            elif w.val_start <= d < w.val_end:
                role, limit = "val", w.test_start
            elif w.test_start <= d < w.test_end:
                role, limit = "test", p.final_holdout_start_utc
            else:
                if (w.train_end <= d < w.val_start) or (w.val_end <= d < w.test_start):
                    embargoed += 1
                continue
            if avail >= limit:
                purged[role] += 1
                continue
            roles[role].append(o["candidate_id"])
        folds.append({"window": w.to_dict(), "roles": roles, "purged": purged, "embargoed": embargoed})
    return {"folds": folds}


def check_no_leakage(
    fold: Mapping[str, Any],
    by_id: Mapping[str, Mapping[str, Any]],
    embargo: timedelta,
    *,
    final_holdout_start_utc: Optional[datetime] = None,
) -> List[str]:
    """Every train/val/test label respects chronological bounds, embargo, and final holdout isolation."""
    holdout_start = final_holdout_start_utc if final_holdout_start_utc is not None else FoldProtocol().final_holdout_start_utc
    w = fold["window"]
    probs: List[str] = []

    tr_s = datetime.fromisoformat(w["train_start"])
    tr_e = datetime.fromisoformat(w["train_end"])
    va_s = datetime.fromisoformat(w["val_start"])
    va_e = datetime.fromisoformat(w["val_end"])
    te_s = datetime.fromisoformat(w["test_start"])
    te_e = datetime.fromisoformat(w["test_end"])

    if not (tr_s < tr_e <= va_s < va_e <= te_s < te_e):
        probs.append("malformed fold window ordering")
    if (va_s - tr_e) < embargo:
        probs.append("train/val window embargo violated")
    if (te_s - va_e) < embargo:
        probs.append("val/test window embargo violated")
    if te_e > holdout_start:
        probs.append(f"fold test_end {w['test_end']} overlaps final_holdout_start_utc {holdout_start.isoformat()}")

    role_limits = (
        ("train", "val_start", va_s, tr_s, tr_e),
        ("val", "test_start", te_s, va_s, va_e),
        ("test", "final_holdout_start_utc", holdout_start, te_s, te_e),
    )
    for role, nxt_label, lim, lo_b, hi_b in role_limits:
        for cid in fold["roles"][role]:
            o = by_id[cid]
            d_dt = datetime.fromisoformat(o["decision_ts_utc"])
            if not (lo_b <= d_dt < hi_b):
                probs.append(f"{cid} {role} decision_ts {o['decision_ts_utc']} outside [{lo_b.isoformat()}, {hi_b.isoformat()})")
            avail = o.get("label_available_ts_utc") or o["decision_ts_utc"]
            if datetime.fromisoformat(avail) >= lim:
                probs.append(f"{cid} {role} label available {avail} >= {nxt_label} {lim.isoformat()}")

    tr = [datetime.fromisoformat(by_id[c]["decision_ts_utc"]) for c in fold["roles"]["train"]]
    va = [datetime.fromisoformat(by_id[c]["decision_ts_utc"]) for c in fold["roles"]["val"]]
    te = [datetime.fromisoformat(by_id[c]["decision_ts_utc"]) for c in fold["roles"]["test"]]
    if tr and va and max(tr) + embargo > min(va):
        probs.append("train/val embargo violated")
    if va and te and max(va) + embargo > min(te):
        probs.append("val/test embargo violated")
    return probs


def dsum(xs) -> Decimal:
    """Exact, order-independent Decimal sum."""
    from .metrics import exact_sum

    return exact_sum(xs)

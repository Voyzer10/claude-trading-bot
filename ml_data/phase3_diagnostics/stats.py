"""Pre-registered statistics: day-cluster bootstrap means / contrasts / Spearman, Benjamini-Hochberg.

Clusters are trading dates. One documented draw matrix per population: numpy default_rng(SEED).integers(0, n_days,
size=(N_BOOT, n_days)); resample b takes every row of each drawn day. No model is fitted here.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Optional, Sequence

import numpy as np
from scipy.stats import rankdata

from . import spec as S


def day_index(days: Sequence[str]):
    """(sorted unique days, per-row day position)."""
    uniq = sorted(set(days))
    pos = {d: i for i, d in enumerate(uniq)}
    return uniq, np.array([pos[d] for d in days], dtype=np.int64)


def draws(n_days: int, seed: int = S.SEED, n_boot: int = S.N_BOOT) -> np.ndarray:
    return np.random.default_rng(seed).integers(0, n_days, size=(n_boot, n_days))


def day_counts(dr: np.ndarray, n_days: int) -> np.ndarray:
    """(n_boot, n_days) multiplicity of each day in each resample."""
    out = np.zeros((dr.shape[0], n_days), dtype=np.int64)
    for b in range(dr.shape[0]):
        out[b] = np.bincount(dr[b], minlength=n_days)
    return out


def boot_p(vals: np.ndarray) -> float:
    """Two-sided bootstrap sign p = min(1, 2 x min((#<=0 + 1)/(B + 1), (#>=0 + 1)/(B + 1)))."""
    v = vals[~np.isnan(vals)]
    if len(v) == 0:
        return float("nan")
    b = len(v)
    lo = (int((v <= 0).sum()) + 1) / (b + 1)
    hi = (int((v >= 0).sum()) + 1) / (b + 1)
    return float(min(1.0, 2 * min(lo, hi)))


def ci(vals: np.ndarray) -> List[float]:
    v = vals[~np.isnan(vals)]
    if len(v) == 0:
        return [float("nan"), float("nan")]
    a = (1 - S.CI_LEVEL) / 2 * 100
    return [float(np.percentile(v, a)), float(np.percentile(v, 100 - a))]


class Population:
    """Rows with a trading-date cluster; caches the draw matrix and per-resample day multiplicities."""

    def __init__(self, days: Sequence[str], seed: int = S.SEED, n_boot: int = S.N_BOOT):
        self.uniq, self.pos = day_index(days)
        self.n = len(days)
        self.n_days = len(self.uniq)
        self.dr = draws(self.n_days, seed, n_boot)
        self.cnt = day_counts(self.dr, self.n_days)
        self._rows: Optional[List[np.ndarray]] = None

    def _day_sum(self, v: np.ndarray) -> np.ndarray:
        return np.bincount(self.pos, weights=v, minlength=self.n_days)

    def mean(self, y: np.ndarray, mask: Optional[np.ndarray] = None) -> Dict[str, Any]:
        m = np.ones(self.n, bool) if mask is None else mask
        n = int(m.sum())
        point = float(y[m].mean()) if n else float("nan")
        res = {"n": n, "mean": point, "sum": float(y[m].sum())}
        if n < S.MIN_N_INFERENCE:
            return {**res, "inference": "DESCRIPTIVE_ONLY"}
        s = self.cnt @ self._day_sum(np.where(m, y, 0.0))
        c = self.cnt @ self._day_sum(m.astype(float))
        bv = np.where(c > 0, s / np.where(c > 0, c, 1), np.nan)
        return {**res, "ci95": ci(bv), "p_vs_0": boot_p(bv), "n_days": int(len(set(self.pos[m])))}

    def contrast(self, y: np.ndarray, g: np.ndarray, base: Optional[np.ndarray] = None) -> Dict[str, Any]:
        """mean(y | g) - mean(y | base & ~g)."""
        base = np.ones(self.n, bool) if base is None else base
        a, b = g & base, (~g) & base
        na, nb = int(a.sum()), int(b.sum())
        point = float(y[a].mean() - y[b].mean()) if na and nb else float("nan")
        res = {"n_group": na, "n_rest": nb, "mean_group": float(y[a].mean()) if na else float("nan"),
               "mean_rest": float(y[b].mean()) if nb else float("nan"), "delta": point}
        if na < S.MIN_N_INFERENCE or nb < S.MIN_N_INFERENCE:
            return {**res, "inference": "DESCRIPTIVE_ONLY"}
        sa, ca = self.cnt @ self._day_sum(np.where(a, y, 0.0)), self.cnt @ self._day_sum(a.astype(float))
        sb, cb = self.cnt @ self._day_sum(np.where(b, y, 0.0)), self.cnt @ self._day_sum(b.astype(float))
        ok = (ca > 0) & (cb > 0)
        bv = np.where(ok, sa / np.where(ok, ca, 1) - sb / np.where(ok, cb, 1), np.nan)
        return {**res, "ci95": ci(bv), "p": boot_p(bv)}

    def rows(self) -> List[np.ndarray]:
        if self._rows is None:
            by = defaultdict(list)
            for i, p in enumerate(self.pos):
                by[int(p)].append(i)
            groups = [np.array(by[d], dtype=np.int64) for d in range(self.n_days)]
            self._rows = [np.concatenate([groups[d] for d in row]) for row in self.dr]
        return self._rows

    def spearman(self, x: np.ndarray, y: np.ndarray) -> Dict[str, Any]:
        ok = ~(np.isnan(x) | np.isnan(y))
        n = int(ok.sum())
        rho = spearman(x[ok], y[ok]) if n >= 3 else float("nan")
        res = {"n": n, "rho": rho}
        if n < S.MIN_N_INFERENCE:
            return {**res, "inference": "DESCRIPTIVE_ONLY"}
        bv = np.empty(len(self.dr))
        for b, idx in enumerate(self.rows()):
            k = idx[ok[idx]]
            bv[b] = spearman(x[k], y[k]) if len(k) >= 3 else np.nan
        return {**res, "ci95": ci(bv), "p": boot_p(bv)}


def spearman(x: np.ndarray, y: np.ndarray) -> float:
    rx, ry = rankdata(x), rankdata(y)
    sx, sy = rx.std(), ry.std()
    if sx == 0 or sy == 0:
        return float("nan")
    return float(((rx - rx.mean()) * (ry - ry.mean())).mean() / (sx * sy))


def rank_residual(x: np.ndarray, z: np.ndarray) -> np.ndarray:
    """Residual of rank(x) after an OLS fit on rank(z) (NaN where either is NaN). Removes the monotone-linear rank
    dependence of x on z; used only to separate reclaim from the stop distance (no outcome is involved)."""
    out = np.full(len(x), np.nan)
    ok = ~(np.isnan(x) | np.isnan(z))
    rx, rz = rankdata(x[ok]), rankdata(z[ok])
    beta = np.cov(rx, rz, bias=True)[0, 1] / rz.var() if rz.var() else 0.0
    out[ok] = rx - rx.mean() - beta * (rz - rz.mean())
    return out


def bh(pvals: Sequence[float]) -> List[float]:
    p = np.asarray(pvals, dtype=float)
    m = len(p)
    order = np.argsort(p, kind="mergesort")
    q = np.empty(m)
    prev = 1.0
    for rank in range(m, 0, -1):
        i = order[rank - 1]
        prev = min(prev, p[i] * m / rank)
        q[i] = prev
    return [float(v) for v in q]

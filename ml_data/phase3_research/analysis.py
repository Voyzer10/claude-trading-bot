"""Pre-registered association statistics (no model is fitted anywhere in this module).

All resampling is clustered by trading day: bootstrap resamples whole days; the permutation null shuffles day-level
label vectors among days with the same row count. Seeds are fixed, so every number is reproducible.
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
from scipy.stats import rankdata, spearmanr

from . import spec as S


# ============================================================================================== primitives
def auc(x: np.ndarray, y: np.ndarray) -> float:
    """Mann-Whitney AUC of x for y == 1 (ties count 0.5). NaN if a class is absent."""
    n1 = int(y.sum())
    n0 = len(y) - n1
    if n1 == 0 or n0 == 0:
        return float("nan")
    r = rankdata(x)
    return float((r[y == 1].sum() - n1 * (n1 + 1) / 2) / (n1 * n0))


def bh(pvals: Sequence[float]) -> List[float]:
    """Benjamini-Hochberg adjusted q-values (monotone, capped at 1)."""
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


def day_groups(days: Sequence[str]) -> List[np.ndarray]:
    g: Dict[str, List[int]] = defaultdict(list)
    for i, d in enumerate(days):
        g[d].append(i)
    return [np.array(v) for _, v in sorted(g.items())]


def boot_draws(n_days: int, seed: int = S.SEED, n_boot: int = S.N_BOOT) -> np.ndarray:
    """Documented draw matrix: numpy default_rng(seed).integers(0, n_days, size=(n_boot, n_days))."""
    return np.random.default_rng(seed).integers(0, n_days, size=(n_boot, n_days))


_CACHE: Dict[Tuple[Any, ...], np.ndarray] = {}


def _gkey(groups: Sequence[np.ndarray], *extra: Any) -> Tuple[Any, ...]:
    import hashlib

    h = hashlib.sha256()
    for g in groups:
        h.update(g.astype(np.int64).tobytes() + b"|")
    return (h.hexdigest(), *extra)


def boot_index(groups: Sequence[np.ndarray], draws: np.ndarray) -> List[np.ndarray]:
    return [np.concatenate([groups[j] for j in row]) for row in draws]


def perm_sources(groups: Sequence[np.ndarray], seed: int, n_perm: int) -> np.ndarray:
    """(n_perm, n_rows) source-row indices: row i of permutation t takes the label of row src[t, i]. Day label
    vectors are shuffled among days with equal row counts (strata visited in ascending size order)."""
    key = _gkey(groups, "perm", seed, n_perm)
    if key in _CACHE:
        return _CACHE[key]
    n = sum(len(g) for g in groups)
    rng = np.random.default_rng(seed)
    strata: Dict[int, List[int]] = defaultdict(list)
    for gi, g in enumerate(groups):
        strata[len(g)].append(gi)
    out = np.empty((n_perm, n), dtype=np.int64)
    for t in range(n_perm):
        for size in sorted(strata):
            gis = strata[size]
            perm = rng.permutation(len(gis))
            for a, b in zip(gis, perm):
                out[t, groups[a]] = groups[gis[b]]
    _CACHE[key] = out
    return out


def cluster_boot_ci(stat, x: np.ndarray, y: np.ndarray, groups: Sequence[np.ndarray], draws: np.ndarray) -> Tuple[float, float]:
    vals = []
    for idx in boot_index(groups, draws):
        v = stat(x[idx], y[idx])
        if v == v:
            vals.append(v)
    if not vals:
        return float("nan"), float("nan")
    return float(np.percentile(vals, 2.5)), float(np.percentile(vals, 97.5))


def cluster_perm_p(x: np.ndarray, y: np.ndarray, groups: Sequence[np.ndarray], seed: int = S.SEED,
                   n_perm: int = S.N_PERM) -> Tuple[float, List[float]]:
    """Two-sided p for |AUC - 0.5| under shuffling of day label vectors among equal-size days."""
    obs = abs(auc(x, y) - 0.5)
    r = rankdata(x)
    n1 = int(y.sum())
    n0 = len(y) - n1
    src = perm_sources(groups, seed, n_perm)
    Y = y[src]                                           # (n_perm, n)
    null = ((Y * r).sum(axis=1) - n1 * (n1 + 1) / 2) / (n1 * n0)
    ext = int((np.abs(null - 0.5) >= obs - 1e-15).sum())
    return (1 + ext) / (1 + n_perm), [float(v) for v in null]


def binned_mi(x: np.ndarray, y: np.ndarray, bins: int = S.MI_BINS) -> float:
    edges = np.unique(np.quantile(x, np.linspace(0, 1, bins + 1)))
    if len(edges) < 2:
        return 0.0
    b = np.clip(np.searchsorted(edges, x, side="right") - 1, 0, len(edges) - 2)
    mi = 0.0
    n = len(x)
    for bi in np.unique(b):
        pb = (b == bi).mean()
        for yv in (0, 1):
            pj = ((b == bi) & (y == yv)).mean()
            if pj > 0:
                mi += pj * math.log(pj / (pb * (y == yv).mean()))
    return float(mi)


def average_precision(x: np.ndarray, y: np.ndarray) -> float:
    """Average precision of ranking by x descending (tied scores handled as sklearn: step at each distinct score)."""
    from sklearn.metrics import average_precision_score  # metric only (no estimator)

    return float(average_precision_score(y, x))


# ============================================================================================== univariate
def univariate(name: str, x: np.ndarray, y: np.ndarray, netr: np.ndarray, days: Sequence[str],
               years: Sequence[int], folds: Sequence[Optional[int]], syms: Sequence[str]) -> Dict[str, Any]:
    ok = ~np.isnan(x)
    xv, yv, nv = x[ok], y[ok], netr[ok]
    dv = [d for d, m in zip(days, ok) if m]
    out: Dict[str, Any] = {"feature": name, "n_available": int(ok.sum()), "availability": float(ok.mean()),
                           "n_take": int(yv.sum()), "n_skip": int(len(yv) - yv.sum())}
    if ok.sum() < 30 or yv.sum() == 0 or yv.sum() == len(yv):
        out["status"] = "INSUFFICIENT"
        return out
    groups = day_groups(dv)
    draws = boot_draws(len(groups))
    a = auc(xv, yv)
    p, null = cluster_perm_p(xv, yv, groups)
    rho = float(spearmanr(xv, nv).correlation) if np.std(xv) > 0 else float("nan")
    lo, hi = cluster_boot_ci(auc, xv, yv, groups, draws)
    rlo, rhi = cluster_boot_ci(lambda a_, b_: float(spearmanr(a_, b_).correlation) if np.std(a_) > 0 else float("nan"),
                               xv, nv, groups, draws)
    mi = binned_mi(xv, yv)
    rng = np.random.default_rng(S.SEED + 1)
    mi_null = float(np.mean([binned_mi(xv, rng.permutation(yv)) for _ in range(200)]))
    sign = 1 if a >= 0.5 else -1
    out.update({
        "status": "EVALUATED", "auc": a, "auc_ci95_day_cluster": [lo, hi], "cliffs_delta": 2 * a - 1,
        "perm_p_day_cluster": p, "perm_null_sd": float(np.std(null)),
        "spearman_net_r": rho, "spearman_ci95_day_cluster": [rlo, rhi],
        "mean_take": float(xv[yv == 1].mean()), "mean_skip": float(xv[yv == 0].mean()),
        "median_take": float(np.median(xv[yv == 1])), "median_skip": float(np.median(xv[yv == 0])),
        "mean_diff": float(xv[yv == 1].mean() - xv[yv == 0].mean()),
        "pr_auc_oriented": average_precision(sign * xv, yv), "base_rate": float(yv.mean()),
        "mi_binned_nats": mi, "mi_perm_null_mean": mi_null, "direction": "higher->TAKE" if sign > 0 else "lower->TAKE",
    })
    out["stability"] = stability(x, y, years, folds, syms, sign)
    return out


def _sub_auc(x, y, mask) -> Optional[float]:
    m = mask & ~np.isnan(x)
    if m.sum() < 15 or y[m].sum() == 0 or y[m].sum() == m.sum():
        return None
    return auc(x[m], y[m])


def stability(x, y, years, folds, syms, sign: int) -> Dict[str, Any]:
    years, folds, syms = np.asarray(years), np.asarray([-1 if f is None else f for f in folds]), np.asarray(syms)
    res: Dict[str, Any] = {}
    yr = {}
    for yv in sorted(set(years.tolist())):
        m = years == yv
        if m.sum() >= 30:
            yr[str(yv)] = _sub_auc(x, y, m)
    fd = {str(f): _sub_auc(x, y, folds == f) for f in range(6)}
    sy = {}
    for s in sorted(set(syms.tolist())):
        m = syms == s
        if m.sum() >= 15:
            sy[s] = _sub_auc(x, y, m)

    def agree(d):
        vals = [v for v in d.values() if v is not None]
        return {"evaluable": len(vals), "agree": sum(1 for v in vals if (v - 0.5) * sign > 0)}
    res["by_year"], res["year_agreement"] = yr, agree(yr)
    res["by_fold_exploratory"], res["fold_agreement"] = fd, agree(fd)
    res["fold_label"] = S.EXPLORATORY_LABEL
    res["by_symbol"], res["symbol_agreement"] = sy, agree(sy)
    return res


# ============================================================================================== redundancy
def redundancy(mat: np.ndarray, names: Sequence[str]) -> Dict[str, Any]:
    k = len(names)
    pairs = []
    sp = np.full((k, k), np.nan)
    for i in range(k):
        for j in range(i + 1, k):
            m = ~np.isnan(mat[:, i]) & ~np.isnan(mat[:, j])
            if m.sum() < 30 or np.std(mat[m, i]) == 0 or np.std(mat[m, j]) == 0:
                continue
            rs = float(spearmanr(mat[m, i], mat[m, j]).correlation)
            rp = float(np.corrcoef(mat[m, i], mat[m, j])[0, 1])
            wi, wj = _winsor(mat[m, i]), _winsor(mat[m, j])
            rw = float(np.corrcoef(wi, wj)[0, 1])
            sp[i, j] = sp[j, i] = rs
            if abs(rs) >= 0.7 or abs(rp) >= 0.7:
                pairs.append({"a": names[i], "b": names[j], "spearman": rs, "pearson": rp, "pearson_winsorised": rw,
                              "n": int(m.sum()), "flag_0_90": abs(rs) >= 0.90, "affine_equivalent": abs(rp) > 0.999})
    return {"high_pairs": pairs, "spearman_matrix": [[None if v != v else float(v) for v in row] for row in sp],
            "names": list(names)}


def _winsor(v: np.ndarray) -> np.ndarray:
    lo, hi = np.percentile(v, [1, 99])
    return np.clip(v, lo, hi)


def distribution(x: np.ndarray) -> Dict[str, Any]:
    v = x[~np.isnan(x)]
    if not len(v):
        return {"n": 0}
    q = np.percentile(v, [0, 1, 5, 25, 50, 75, 95, 99, 100])
    iqr = q[5] - q[3]
    return {"n": int(len(v)), "missing": int(np.isnan(x).sum()), "distinct": int(len(np.unique(v))),
            "mean": float(v.mean()), "std": float(v.std()), "skew": float(((v - v.mean()) ** 3).mean() / (v.std() ** 3))
            if v.std() > 0 else 0.0, "percentiles": dict(zip(["p0", "p1", "p5", "p25", "p50", "p75", "p95", "p99", "p100"],
                                                              [float(t) for t in q])),
            "outliers_3iqr": int(((v < q[3] - 3 * iqr) | (v > q[5] + 3 * iqr)).sum()),
            "near_constant": bool(len(np.unique(v)) <= 1 or (np.mean(v == np.median(v)) > 0.95))}


# ============================================================================================== interactions
def interaction(a: np.ndarray, b: np.ndarray, y: np.ndarray, netr: np.ndarray, days: Sequence[str]) -> Dict[str, Any]:
    ok = ~np.isnan(a) & ~np.isnan(b)
    a, b, y, netr = a[ok], b[ok], y[ok], netr[ok]
    dv = [d for d, m in zip(days, ok) if m]
    ma, mb = float(np.median(a)), float(np.median(b))
    ha, hb = a > ma, b > mb
    groups = day_groups(dv)
    draws = boot_draws(len(groups), seed=S.SEED + 7)
    cells = {}
    for na, ca in (("H", ha), ("L", ~ha)):
        for nb, cb in (("H", hb), ("L", ~hb)):
            m = ca & cb
            cells[na + nb] = {"n": int(m.sum()), "take_rate": float(y[m].mean()) if m.sum() else None,
                              "mean_net_r": float(netr[m].mean()) if m.sum() else None}

    def contrast(yy, aa, bb):
        def r(mask):
            return yy[mask].mean() if mask.sum() else np.nan
        return (r(aa & bb) - r(aa & ~bb)) - (r(~aa & bb) - r(~aa & ~bb))
    obs = float(contrast(y, ha, hb))
    vals = []
    for row in draws:
        idx = np.concatenate([groups[j] for j in row])
        v = contrast(y[idx], ha[idx], hb[idx])
        if v == v:
            vals.append(v)
    ra = rankdata(a) / len(a) - 0.5
    rb = rankdata(b) / len(b) - 0.5
    prod = ra * rb
    p, _ = cluster_perm_p(prod, y, groups, seed=S.SEED + 9, n_perm=S.N_PERM)
    return {"n": int(ok.sum()), "median_a": ma, "median_b": mb, "cells": cells, "contrast_take_rate": obs,
            "contrast_ci95_day_cluster": [float(np.percentile(vals, 2.5)), float(np.percentile(vals, 97.5))],
            "rank_product_auc": auc(prod, y), "rank_product_perm_p": p, "label": S.EXPLORATORY_LABEL}


# ============================================================================================== classification
def classify(stats: Mapping[str, Mapping[str, Any]], qvals: Mapping[str, float], red: Mapping[str, Any],
             v1_names: Sequence[str], new_names: Sequence[str], problems: Mapping[str, List[str]]) -> Dict[str, Any]:
    order = list(v1_names) + list(new_names)
    sp = {(p["a"], p["b"]): p["spearman"] for p in red["high_pairs"]}
    sp.update({(b, a): v for (a, b), v in list(sp.items())})
    out = {}
    for name in new_names:
        st = stats[name]
        why = []
        if problems.get(name):
            out[name] = {"class": "D_REJECTED_UNAVAILABLE", "reasons": problems[name]}
            continue
        if st.get("status") != "EVALUATED" or st["availability"] < 0.80:
            out[name] = {"class": "D_REJECTED_UNAVAILABLE", "reasons": [f"availability {st.get('availability'):.3f}"]}
            continue
        earlier = order[:order.index(name)]
        dup = [e for e in earlier if abs(sp.get((name, e), 0.0)) >= 0.90]
        ci = st["auc_ci95_day_cluster"]
        ci_ex = not (ci[0] <= 0.5 <= ci[1])
        q = qvals[name]
        if dup:
            out[name] = {"class": "C_REDUNDANT_LOW_INFORMATION", "reasons": [f"|spearman| >= 0.90 with {dup}"]}
            continue
        if q >= S.BH_Q and not ci_ex:
            out[name] = {"class": "C_REDUNDANT_LOW_INFORMATION",
                         "reasons": [f"BH q {q:.3f} >= {S.BH_Q} and day-cluster AUC CI {ci} contains 0.5"]}
            continue
        ya, fa = st["stability"]["year_agreement"], st["stability"]["fold_agreement"]
        if q < S.BH_Q and ci_ex and ya["agree"] >= 4 and fa["agree"] >= 4:
            out[name] = {"class": "A_RESEARCH_CANDIDATE", "reasons": [f"q {q:.3f}, CI {ci}, years {ya}, folds {fa}"]}
        else:
            why.append(f"q {q:.3f}; CI excludes 0.5: {ci_ex}; years {ya}; folds {fa}")
            out[name] = {"class": "B_CONDITIONAL_RESEARCH_CANDIDATE", "reasons": why}
    return out

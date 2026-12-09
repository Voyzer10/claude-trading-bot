"""Confirmatory analysis (runs once, only when the pre-registered gate opens). No model is fitted here.

``analysis_gate`` decides from counts alone whether association statistics may be computed. ``confirm`` computes the
pre-registered statistics for the three primary features (one BH family), the comparator separately, secondary
stability (exploratory) and redundancy, and applies the frozen decision policy.
"""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import date
from typing import Any, Dict, List, Mapping, Optional, Sequence

import numpy as np
from scipy.stats import rankdata, spearmanr

from . import spec as S

SECONDARY_LABEL = "SECONDARY — EXPLORATORY (not part of the confirmatory family)"


# ============================================================================================== gate
def analysis_gate(summary: Mapping[str, Any], prereg: Mapping[str, Any], today: date) -> Dict[str, Any]:
    """summary: {n_primary, n_take, n_skip, sessions, first_date, last_date, all_partitions_final}."""
    target = prereg["power_analysis"]["frozen_target_n"]
    limit = date.fromisoformat(prereg["collection_end_limit_date"])
    expired = today > limit
    n = summary["n_primary"]
    span = ((date.fromisoformat(summary["last_date"]) - date.fromisoformat(summary["first_date"])).days
            if summary.get("first_date") else 0)
    classes_ok = (min(summary["n_take"], summary["n_skip"]) >= S.MIN_CLASS_COUNT and n > 0 and
                  min(summary["n_take"], summary["n_skip"]) / n >= S.MIN_MINORITY_SHARE)
    coverage_ok = summary["sessions"] >= S.MIN_SESSIONS and span >= S.MIN_CALENDAR_DAYS
    sample_ok = n >= target and summary["all_partitions_final"] and coverage_ok
    if sample_ok and classes_ok:
        return {"open": True, "mode": "CONFIRMATORY", "reason": "frozen target reached, all outcomes final"}
    if expired:
        return {"open": True, "mode": "HORIZON_EXPIRED_INSUFFICIENT",
                "reason": f"horizon expired with n={n} < target {target} or class/coverage requirement failed"}
    return {"open": False, "mode": "CLOSED",
            "reason": f"n_primary {n} of {target}; sessions {summary['sessions']}; horizon until {limit}"}


# ============================================================================================== primitives
def auc(x: np.ndarray, y: np.ndarray) -> float:
    n1 = int(y.sum())
    n0 = len(y) - n1
    if n1 == 0 or n0 == 0:
        return float("nan")
    r = rankdata(x)
    return float((r[y == 1].sum() - n1 * (n1 + 1) / 2) / (n1 * n0))


def bh(p: Sequence[float]) -> List[float]:
    p = np.asarray(p, float)
    m = len(p)
    o = np.argsort(p, kind="mergesort")
    q = np.empty(m)
    prev = 1.0
    for rank in range(m, 0, -1):
        i = o[rank - 1]
        prev = min(prev, p[i] * m / rank)
        q[i] = prev
    return [float(v) for v in q]


def groups_of(keys: Sequence[str]) -> List[np.ndarray]:
    g: Dict[str, List[int]] = defaultdict(list)
    for i, k in enumerate(keys):
        g[k].append(i)
    return [np.array(v) for _, v in sorted(g.items())]


def session_boot(stat, x: np.ndarray, y: np.ndarray, days: Sequence[str], seed: int = S.SEED,
                 n_boot: int = S.N_BOOT) -> List[float]:
    groups = groups_of(days)
    draws = np.random.default_rng(seed).integers(0, len(groups), size=(n_boot, len(groups)))
    vals = []
    for row in draws:
        idx = np.concatenate([groups[j] for j in row])
        v = stat(x[idx], y[idx])
        if v == v:
            vals.append(v)
    return [float(np.percentile(vals, 2.5)), float(np.percentile(vals, 97.5))] if vals else [float("nan")] * 2


def twoway_boot(x: np.ndarray, y: np.ndarray, days: Sequence[str], syms: Sequence[str], seed: int = S.SEED + 1,
                n_boot: int = S.N_BOOT) -> List[float]:
    """Pigeonhole bootstrap: sessions and symbols resampled independently; row multiplicity = product of counts."""
    du, di = np.unique(np.asarray(days), return_inverse=True)
    su, si = np.unique(np.asarray(syms), return_inverse=True)
    rng = np.random.default_rng(seed)
    vals = []
    for _ in range(n_boot):
        wd = np.bincount(rng.integers(0, len(du), len(du)), minlength=len(du))
        ws = np.bincount(rng.integers(0, len(su), len(su)), minlength=len(su))
        w = wd[di] * ws[si]
        idx = np.repeat(np.arange(len(x)), w)
        if len(idx):
            v = auc(x[idx], y[idx])
            if v == v:
                vals.append(v)
    return [float(np.percentile(vals, 2.5)), float(np.percentile(vals, 97.5))] if vals else [float("nan")] * 2


def perm_one_sided(x: np.ndarray, y: np.ndarray, days: Sequence[str], direction: int, seed: int = S.SEED,
                   n_perm: int = S.N_PERM) -> float:
    """One-sided p for direction x (AUC - 0.5): day label vectors shuffled among sessions with equal row counts."""
    groups = groups_of(days)
    strata: Dict[int, List[int]] = defaultdict(list)
    for gi, g in enumerate(groups):
        strata[len(g)].append(gi)
    rng = np.random.default_rng(seed)
    r = rankdata(x)
    n1 = int(y.sum())
    n0 = len(y) - n1
    obs = direction * (auc(x, y) - 0.5)
    ext = 0
    for _ in range(n_perm):
        yp = np.empty_like(y)
        for size in sorted(strata):
            gis = strata[size]
            perm = rng.permutation(len(gis))
            for a, b in zip(gis, perm):
                yp[groups[a]] = y[groups[gis[b]]]
        a_ = ((yp * r).sum() - n1 * (n1 + 1) / 2) / (n1 * n0)
        ext += direction * (a_ - 0.5) >= obs - 1e-15
    return (1 + ext) / (1 + n_perm)


def binned_mi(x: np.ndarray, y: np.ndarray, bins: int = S.MI_BINS) -> float:
    edges = np.unique(np.quantile(x, np.linspace(0, 1, bins + 1)))
    if len(edges) < 2:
        return 0.0
    b = np.clip(np.searchsorted(edges, x, side="right") - 1, 0, len(edges) - 2)
    mi = 0.0
    for bi in np.unique(b):
        pb = (b == bi).mean()
        for yv in (0, 1):
            pj = ((b == bi) & (y == yv)).mean()
            if pj > 0:
                mi += pj * math.log(pj / (pb * (y == yv).mean()))
    return float(mi)


def _rho(a: np.ndarray, b: np.ndarray) -> float:
    m = ~np.isnan(a) & ~np.isnan(b)
    if m.sum() < 10 or np.std(a[m]) == 0 or np.std(b[m]) == 0:
        return float("nan")
    return float(spearmanr(a[m], b[m]).correlation)


def partial_spearman(x: np.ndarray, t: np.ndarray, z: np.ndarray) -> float:
    rxt, rxz, rtz = _rho(x, t), _rho(x, z), _rho(t, z)
    den = math.sqrt(max((1 - rxz ** 2) * (1 - rtz ** 2), 0.0))
    return (rxt - rxz * rtz) / den if den > 0 else float("nan")


# ============================================================================================== one feature
def feature_stats(x: np.ndarray, y: np.ndarray, netr: np.ndarray, days: Sequence[str], syms: Sequence[str],
                  direction: int) -> Dict[str, Any]:
    a = auc(x, y)
    ci = session_boot(auc, x, y, days)
    ci2 = twoway_boot(x, y, days, syms)
    p = perm_one_sided(x, y, days, direction)
    rho = _rho(x, netr)
    rci = session_boot(lambda u, v: _rho(u, v), x, netr, days, seed=S.SEED + 2)
    loso = {}
    for s in sorted(set(syms)):
        m = np.asarray(syms) != s
        loso[s] = auc(x[m], y[m])
    eff = direction * (a - 0.5)
    ci_excl = (ci[0] > 0.5) if direction > 0 else (ci[1] < 0.5)
    return {"n": int(len(y)), "n_take": int(y.sum()), "n_skip": int(len(y) - y.sum()), "auc": a,
            "direction_registered": direction, "direction_adjusted_effect": eff, "cliffs_delta": 2 * a - 1,
            "auc_ci95_session_cluster": ci, "auc_ci95_two_way_sensitivity": ci2, "ci_excludes_null_registered_side":
            bool(ci_excl), "p_one_sided": p, "spearman_net_r": rho, "spearman_ci95_session_cluster": rci,
            "median_take": float(np.median(x[y == 1])), "median_skip": float(np.median(x[y == 0])),
            "mean_take": float(x[y == 1].mean()), "mean_skip": float(x[y == 0].mean()),
            "leave_one_symbol_out_auc": loso,
            "loso_all_on_registered_side": bool(all((v - 0.5) * direction > 0 for v in loso.values() if v == v)),
            "mi_binned_nats": binned_mi(x, y)}


def stability(x: np.ndarray, y: np.ndarray, meta: Mapping[str, Sequence[str]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"label": SECONDARY_LABEL}
    for dim, vals in meta.items():
        vals = np.asarray(vals)
        res = {}
        for v in sorted(set(vals.tolist())):
            m = vals == v
            if m.sum() >= 15 and 0 < y[m].sum() < m.sum():
                res[str(v)] = {"n": int(m.sum()), "auc": auc(x[m], y[m])}
        out[dim] = res
    return out


# ============================================================================================== full confirmation
def confirm(rows: Sequence[Mapping[str, Any]], *, integrity_ok: bool) -> Dict[str, Any]:
    """rows: PRIMARY_ELIGIBLE_CANDIDATE records (features, comparator, v1/reference features, net_r, label)."""
    y = np.array([r["label"] for r in rows], dtype=int)
    netr = np.array([float(r["net_r"]) for r in rows])
    days = [r["trading_date"] for r in rows]
    syms = [r["symbol"] for r in rows]
    n = len(rows)
    share_sym = max(np.unique(syms, return_counts=True)[1]) / n
    share_day = max(np.unique(days, return_counts=True)[1]) / n
    res: Dict[str, Any] = {}
    for f in S.PRIMARY_FEATURES:
        x = np.array([r["features"][f["name"]] for r in rows], dtype=float)
        res[f["name"]] = feature_stats(x, y, netr, days, syms, f["direction"])
    q = bh([res[f]["p_one_sided"] for f in S.PRIMARY_NAMES])
    decisions = {}
    for f, qv in zip(S.PRIMARY_NAMES, q):
        st = res[f]
        st["bh_q"] = qv
        req = {"1_decision_time_availability": integrity_ok, "2_sample": True, "3_class_representation": True,
               "4_direction": st["direction_adjusted_effect"] > 0, "5_ci_excludes_null": st["ci_excludes_null_registered_side"],
               "6_bh_q": qv < S.FDR_Q, "7_practical_effect": st["direction_adjusted_effect"] >= S.MIN_EFFECT_AUC,
               "8_robustness": bool(st["loso_all_on_registered_side"] and share_sym <= S.MAX_SYMBOL_SHARE and
                                    share_day <= S.MAX_SESSION_SHARE),
               "9_integrity": integrity_ok}
        decisions[f] = {"requirements": req, "decision": "CONFIRMED_RESEARCH_CANDIDATE" if all(req.values()) else
                        ("INVALID" if not integrity_ok else "NOT_CONFIRMED")}
    cx = np.array([r["comparator"][S.COMPARATOR["name"]] for r in rows], dtype=float)
    comp = {"label": "REFERENCE COMPARATOR — outside the confirmatory family",
            **feature_stats(cx, y, netr, days, syms, S.COMPARATOR["direction"])}
    meta = {"calendar_quarter": [f"{d[:4]}Q{(int(d[5:7]) - 1) // 3 + 1}" for d in days],
            "exchange": [r["exchange"] for r in rows], "side": [r["side"] for r in rows], "symbol": syms,
            "outcome_state": [r["outcome_state"] for r in rows]}
    stab = {f: stability(np.array([r["features"][f] for r in rows], float), y, meta) for f in S.PRIMARY_NAMES}
    refs = sorted({k for r in rows for k in list(r["v1_features"]) + list(r["reference_features"])})
    red = {}
    for f in S.PRIMARY_NAMES:
        x = np.array([r["features"][f] for r in rows], float)
        corr = {}
        for k in refs:
            z = np.array([r["v1_features"].get(k, r["reference_features"].get(k, float("nan"))) for r in rows], float)
            m = ~np.isnan(z)
            corr[k] = {"spearman": _rho(x, z),
                       "pearson": float(np.corrcoef(x[m], z[m])[0, 1]) if m.sum() > 10 and np.std(z[m]) > 0 else None}
        top = max((k for k in corr if corr[k]["spearman"] == corr[k]["spearman"]),
                  key=lambda k: abs(corr[k]["spearman"]), default=None)
        ztop = (np.array([r["v1_features"].get(top, r["reference_features"].get(top, float("nan"))) for r in rows],
                         float) if top else None)
        red[f] = {"correlations": corr, "most_correlated": top,
                  "partial_spearman_net_r_given_most_correlated": partial_spearman(x, netr, ztop) if top else None,
                  "flag_redundant_0_90": bool(top and abs(corr[top]["spearman"]) >= 0.90),
                  "mi_binned_nats": binned_mi(x, y)}
    return {"n_primary": n, "max_symbol_share": share_sym, "max_session_share": share_day, "primary": res,
            "multiple_testing": {"method": "Benjamini-Hochberg", "q": S.FDR_Q, "family": list(S.PRIMARY_NAMES),
                                 "p_one_sided": [res[f]["p_one_sided"] for f in S.PRIMARY_NAMES], "q_values": q},
            "decisions": decisions, "comparator": comp, "stability": stab, "redundancy": red}

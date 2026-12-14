"""Stages D-I: economic feasibility, H1 structure report, variant accounting / ledgers, matched comparison,
pre-registered statistics, classification and the failure register.

Every outcome-derived number is RETROSPECTIVE — EXPLORATORY — PREVIOUSLY OBSERVED PERIODS. Variant trades are the
frozen V6 simulation's own trades for the candidates whose pre-registered decision-time condition passed (the research
condition is a pre-entry gate; entry, stop, target, exit, costs and fills are unchanged), so no execution code is
forked. Counterfactual records are only used as an id set to prove disjointness.
"""
from __future__ import annotations

import csv
import hashlib
import io
from collections import Counter
from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from . import data as DA
from . import spec as S

NY = ZoneInfo("America/New_York")
EXECUTED = ("POSITIVE", "NEGATIVE", "NEUTRAL", "TIMEOUT", "AMBIGUOUS")
GATE_COL = {"P4-H6-CA": "ca", "P4-H2-DX": "dx", "P4-H3-HTF": "htf"}
SESSION_PHASES = (("OPEN_0930_1030", 0, 60), ("MIDDAY_1030_1400", 60, 270), ("LATE_1400_1555", 270, 386))
RISK_BUCKETS = (("RISK_LT_20BPS", 0, 20), ("RISK_20_40BPS", 20, 40), ("RISK_40_80BPS", 40, 80),
                ("RISK_GE_80BPS", 80, 1e9))
RR_LEVELS = (1.0, 1.5, 2.0, 3.0)
COST_LEVELS = (0.0, 0.035, 0.076, 0.143, 0.195, 0.391)


def _bucket(v: float, table) -> Optional[str]:
    for n, lo, hi in table:
        if lo <= v < hi:
            return n
    return None


def strategy_candidate_id(vid: str, v6_id: str) -> str:
    v = S.VARIANTS[vid] if vid in S.VARIANTS else {"strategy_id": S.BASELINE_ID, "version": S.SIMULATOR_VERSION}
    return hashlib.sha256(S.canonical({"strategy_id": v["strategy_id"], "version": v["version"],
                                       "v6_candidate_id": v6_id})).hexdigest()[:32]


# ============================================================================================== inputs
def disposition(o: Mapping[str, Any]) -> str:
    st = o["outcome_state"]
    if st in EXECUTED:
        return "EXECUTABLE_CANDIDATE"
    if st == "INVALID_DATA":
        return "INVALID_DATA"
    return o["outcome_reason"]


def fold_of(ts: str, wf: Mapping[str, Any]) -> Optional[int]:
    t = datetime.fromisoformat(ts)
    for f in wf["folds"]:
        w = f["window"]
        if datetime.fromisoformat(w["test_start"]) <= t < datetime.fromisoformat(w["test_end"]):
            return int(f["fold_index"])
    return None


def minutes_after_open(ts: str) -> int:
    et = datetime.fromisoformat(ts).astimezone(NY)
    return et.hour * 60 + et.minute - 570


def load(gates: pd.DataFrame) -> Dict[str, Any]:
    dev = DA.development_candidates()
    ids = {c["candidate_id"] for c in dev}
    if set(gates["candidate_id"]) != ids:
        raise RuntimeError("decision-time table does not cover exactly the DEV candidates")
    outs = DA.development_outcomes(ids)
    led = DA.development_ledger(ids)
    q = DA.quarantine()
    wf = DA.jload(DA.P2 / "walk_forward_v1/walk_forward_results.json")
    uni = DA.jload(DA.P2 / "input_release_v1/full_universe_input_manifest.json")["content"]["symbols"]
    cand = pd.DataFrame([{"candidate_id": c["candidate_id"], "exchange": c["exchange"],
                          "minutes_after_open": minutes_after_open(c["decision_ts_utc"]),
                          "v6_disposition": disposition(outs[c["candidate_id"]])} for c in dev])
    cand = cand.merge(gates, on="candidate_id", how="left")
    cand["session_phase"] = cand["minutes_after_open"].map(lambda m: _bucket(m, SESSION_PHASES))
    cand["year"] = cand["trading_date"].str[:4]
    tr = pd.DataFrame([{k: t[k] for k in ("candidate_id", "entry_ts_utc", "exit_ts_utc", "label_available_ts_utc",
                                          "exit_reason", "outcome_state", "entry_price", "exit_price",
                                          "stop_loss", "take_profit", "risk_per_share", "rr_at_entry",
                                          "holding_minutes", "bars_held", "entry_bar", "exit_bar")}
                       | {k: float(t[k]) for k in ("gross_r", "cost_r", "net_r", "spread_cost_r", "slippage_cost_r",
                                                   "mfe_r", "mae_r")} for t in led])
    tr = tr.merge(cand, on="candidate_id", how="left")
    tr["fold"] = tr["decision_ts_utc"].map(lambda s: fold_of(s, wf))
    tr["quarantined"] = tr["candidate_id"].isin(q["ids"])
    tr["actual_risk_bps"] = tr["risk_per_share"].astype(float) / tr["entry_price"].astype(float) * 1e4
    tr = tr.sort_values(["label_available_ts_utc", "decision_ts_utc", "candidate_id"]).reset_index(drop=True)
    cf_ids = DA.counterfactual_ids()
    return {"dev": dev, "cand": cand, "trades": tr, "clean": tr[~tr.quarantined].reset_index(drop=True),
            "wf": wf, "universe": {s: v["exchanges"][0] for s, v in sorted(uni.items())}, "cf_ids": cf_ids,
            "quarantine": q, "holdout": DA.holdout_count()}


# ============================================================================================== metrics
def econ(df: pd.DataFrame) -> Dict[str, Any]:
    n = len(df)
    if n == 0:
        return {"n": 0}
    net = df["net_r"].to_numpy(float)
    wins, losses = net[net > 0], net[net < 0]
    cum = np.r_[0.0, np.cumsum(net)]
    return {"n": n, "gross_r": float(df.gross_r.sum()), "cost_r": float(df.cost_r.sum()), "net_r": float(net.sum()),
            "gross_mean": float(df.gross_r.mean()), "cost_mean": float(df.cost_r.mean()),
            "net_mean": float(net.mean()), "net_median": float(np.median(net)), "win_rate": len(wins) / n,
            "profit_factor": float(wins.sum() / -losses.sum()) if len(losses) else None,
            "max_drawdown_r": float(np.max(np.maximum.accumulate(cum) - cum)),
            "avg_holding_minutes": float(df.holding_minutes.astype(float).mean()),
            "mean_risk_bps": float(df.actual_risk_bps.mean()),
            "gross_to_net_degradation_r_per_trade": float(df.cost_r.mean()),
            "outcome_states": dict(sorted(Counter(df.outcome_state).items())),
            "exit_reasons": dict(sorted(Counter(df.exit_reason).items())),
            "inference": "DESCRIPTIVE_ONLY" if n < S.MIN_N_INFERENCE else "SEE_STATISTICS"}


def quantiles(v: pd.Series) -> Dict[str, Any]:
    x = pd.to_numeric(v, errors="coerce").dropna().to_numpy(float)
    if not len(x):
        return {"n": 0}
    q = np.percentile(x, [5, 25, 50, 75, 95])
    return {"n": len(x), "missing": int(len(v) - len(x)), "mean": float(x.mean()), "min": float(x.min()),
            "p05": float(q[0]), "p25": float(q[1]), "p50": float(q[2]), "p75": float(q[3]), "p95": float(q[4]),
            "max": float(x.max())}


def payoff_break_even(df: pd.DataFrame) -> Dict[str, Any]:
    """p x W + (1 - p) x L - c > 0 with W / L the observed mean gross R of gross winners / non-winners."""
    if len(df) == 0:
        return {"n": 0}
    g = df.gross_r
    W, L = float(g[g > 0].mean()), float(g[g <= 0].mean())
    c = float(df.cost_r.mean())
    p_star = (-L + c) / (W - L)
    cls = {}
    for name, m in (("TARGET", df.exit_reason.str.startswith("TARGET")),
                    ("STOP", df.exit_reason.str.startswith("STOP") | (df.exit_reason == "AMBIGUOUS_STOP_FIRST")),
                    ("TIMEOUT", df.exit_reason == "TIMEOUT")):
        cls[name] = {"share": float(m.mean()), "gross_mean": float(g[m].mean()) if m.any() else None,
                     "cost_mean": float(df.cost_r[m].mean()) if m.any() else None,
                     "net_sum": float(df.net_r[m].sum())}
    return {"n": len(df), "avg_gross_win_R": W, "avg_gross_nonwin_R": L, "avg_cost_R": c,
            "break_even_gross_win_rate": p_star, "observed_gross_win_rate": float((g > 0).mean()),
            "gap_pct_points": 100 * (float((g > 0).mean()) - p_star),
            "required_gross_expectancy_R": c, "observed_gross_expectancy_R": float(g.mean()),
            "payoff_classes": cls}


# ============================================================================================== statistics
class Boot:
    """Cluster bootstrap with a documented draw matrix: default_rng(SEED).integers(0, n_clusters, (N_BOOT, n))."""

    def __init__(self, clusters: Sequence[str], seed: int = S.SEED, n_boot: int = S.N_BOOT):
        uniq = sorted(set(clusters))
        pos = {d: i for i, d in enumerate(uniq)}
        self.pos = np.array([pos[d] for d in clusters], dtype=np.int64)
        self.k = len(uniq)
        dr = np.random.default_rng(seed).integers(0, self.k, size=(n_boot, self.k))
        self.cnt = np.stack([np.bincount(r, minlength=self.k) for r in dr]).astype(float)

    def _sums(self, y: np.ndarray, m: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
        s = np.bincount(self.pos, weights=np.where(m, y, 0.0), minlength=self.k)
        c = np.bincount(self.pos, weights=m.astype(float), minlength=self.k)
        return self.cnt @ s, self.cnt @ c

    def mean_dist(self, y: np.ndarray, m: np.ndarray) -> np.ndarray:
        s, c = self._sums(y, m)
        return np.where(c > 0, s / np.where(c > 0, c, 1), np.nan)

    def diff_dist(self, y: np.ndarray, a: np.ndarray, b: np.ndarray) -> np.ndarray:
        return self.mean_dist(y, a) - self.mean_dist(y, b)


def ci(v: np.ndarray) -> List[float]:
    v = v[~np.isnan(v)]
    return [float(np.percentile(v, 2.5)), float(np.percentile(v, 97.5))] if len(v) else [None, None]


def p_two(v: np.ndarray) -> float:
    v = v[~np.isnan(v)]
    b = len(v)
    return float(min(1.0, 2 * min((int((v <= 0).sum()) + 1) / (b + 1), (int((v >= 0).sum()) + 1) / (b + 1))))


def p_greater(v: np.ndarray) -> float:
    v = v[~np.isnan(v)]
    return float((int((v <= 0).sum()) + 1) / (len(v) + 1))


def bh(p: Sequence[float]) -> List[float]:
    p = np.asarray(p, float)
    m = len(p)
    order = np.argsort(p, kind="mergesort")
    q = np.empty(m)
    prev = 1.0
    for r in range(m, 0, -1):
        i = order[r - 1]
        prev = min(prev, p[i] * m / r)
        q[i] = prev
    return [float(x) for x in q]


def variant_tests(clean: pd.DataFrame, clusters: str) -> List[Dict[str, Any]]:
    boot = Boot(list(clean[clusters].astype(str)))
    out = []
    for vid, col in GATE_COL.items():
        st = clean[f"{col}_status"].to_numpy()
        sel, rej = st == "PASS", st == "GATE_REJECTED"
        net, gross = clean.net_r.to_numpy(float), clean.gross_r.to_numpy(float)
        d = boot.mean_dist(net, sel)
        out.append({"variant": vid, "test": "T1_net_mean_gt_0", "n": int(sel.sum()), "estimate": float(net[sel].mean())
                    if sel.any() else None, "ci95": ci(d), "p": p_greater(d), "sided": "one (greater)"})
        for oc, y in (("gross_r", gross), ("net_r", net)):
            dd = boot.diff_dist(y, sel, rej)
            out.append({"variant": vid, "test": f"T{2 if oc == 'gross_r' else 3}_{oc}_selected_minus_rejected",
                        "n_selected": int(sel.sum()), "n_rejected": int(rej.sum()),
                        "estimate": float(y[sel].mean() - y[rej].mean()) if sel.any() and rej.any() else None,
                        "effect_size_sd": float((y[sel].mean() - y[rej].mean()) / y[sel | rej].std())
                        if sel.any() and rej.any() else None, "ci95": ci(dd), "p": p_two(dd), "sided": "two"})
    q = bh([t["p"] for t in out])
    for t, qq in zip(out, q):
        t["q_bh"] = qq
        t["bh_significant"] = qq <= S.BH_Q
    return out


# ============================================================================================== classification
def classify(vid: str, sel: pd.DataFrame, tests: List[Dict[str, Any]]) -> Dict[str, Any]:
    n = len(sel)
    e = econ(sel)
    t1 = next(t for t in tests if t["variant"] == vid and t["test"] == "T1_net_mean_gt_0")
    folds = {str(int(k)): float(g.net_r.sum()) for k, g in sel[sel.fold.notna()].groupby("fold")
             if len(g) >= S.MIN_FOLD_N}
    years = {k: float(g.net_r.sum()) for k, g in sel.groupby("year")}
    by_sym = sel.groupby("symbol").agg(net=("net_r", "sum"), n=("net_r", "size"))
    tot = float(sel.net_r.sum()) if n else 0.0
    loso = {s: (tot - r.net) / (n - r.n) for s, r in by_sym.iterrows() if n - r.n > 0}
    pos = by_sym.net[by_sym.net > 0]
    max_share = float(pos.max() / pos.sum()) if len(pos) else None
    crit = {"n_ge_min": n >= S.MIN_VARIANT_N, "t1_bh_significant": bool(t1["bh_significant"]),
            "net_ci_lower_gt_0": bool(t1["ci95"][0] is not None and t1["ci95"][0] > 0),
            "folds_positive": sum(v > 0 for v in folds.values()), "folds_eligible": len(folds),
            "years_positive": sum(v > 0 for v in years.values()),
            "loso_all_positive": bool(loso) and all(v > 0 for v in loso.values()),
            "max_symbol_share_of_positive_net": max_share}
    promising = (crit["n_ge_min"] and crit["t1_bh_significant"] and crit["net_ci_lower_gt_0"] and
                 crit["folds_positive"] >= 4 and crit["years_positive"] >= 4 and crit["loso_all_positive"] and
                 max_share is not None and max_share <= S.MAX_SYMBOL_SHARE)
    if promising:
        cls = "REQUIRES_PROSPECTIVE_CONFIRMATION"
    elif n >= S.MIN_VARIANT_N and e.get("net_mean", 0) <= 0:
        cls = "REJECTED"
    else:
        cls = "INCONCLUSIVE"
    if n == 0:
        cls = "INCONCLUSIVE"
    return {"classification": cls, "criteria": crit, "fold_net": folds, "year_net": years,
            "loso_net_mean_range": [min(loso.values()), max(loso.values())] if loso else None}


def failure_source(e: Mapping[str, Any], n: int, gross_ci: Sequence[Optional[float]]) -> str:
    if n < S.MIN_VARIANT_N:
        return "INSUFFICIENT_DATA"
    if gross_ci[1] is not None and gross_ci[1] < e["cost_mean"]:
        return "SIGNAL_QUALITY (gross edge CI upper bound below the mean cost)"
    if e["gross_mean"] > 0 >= e["net_mean"]:
        return "EXECUTION_ECONOMICS (positive gross edge consumed by cost)"
    return "SIGNAL_QUALITY_AND_ECONOMICS (gross edge not distinguishable from zero and below the cost)"


# ============================================================================================== reports
def feasibility(L: Mapping[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    cand, clean = L["cand"], L["clean"]
    dev_ok = cand.copy()
    dev_ok["risk_bucket"] = dev_ok.risk_bps.map(lambda v: _bucket(v, RISK_BUCKETS))
    clean = clean.assign(risk_bucket=clean.risk_bps.map(lambda v: _bucket(v, RISK_BUCKETS)))
    by_sym = cand.groupby("symbol").ex_ante_cost_r.agg(["size", "mean", "median"])
    exec_sym = clean.groupby("symbol").cost_r.mean()
    rr_b = cand.signal_rr.map(lambda v: "RR_LT_1" if v < 1 else "RR_1_1.5" if v < 1.5 else "RR_1.5_2" if v < 2 else
                              "RR_2_3" if v < 3 else "RR_GE_3")
    boot = Boot(list(clean.trading_date))
    g = boot.mean_dist(clean.gross_r.to_numpy(float), np.ones(len(clean), bool))
    to = clean.exit_reason == "TIMEOUT"
    env = {}
    for b, grp in clean.groupby("risk_bucket"):
        m = (clean.risk_bucket == b).to_numpy()
        env[b] = {"n": int(m.sum()), "required_gross_R": float(grp.cost_r.mean()),
                  "observed_gross_mean": float(grp.gross_r.mean()),
                  "observed_gross_ci95": ci(boot.mean_dist(clean.gross_r.to_numpy(float), m)),
                  "ex_ante_cost_mean": float(grp.ex_ante_cost_r.mean())}
    rep = {
        "classification": "ex-ante parts: decision-time only (no outcome); realised parts: " + S.RETRO_LABEL,
        "cost_model": {"formula": "total_cost_per_share = (entry + exit) x 0.0002", "spread_bps_per_fill": 1,
                       "slippage_bps_per_fill": 1, "commission": 0, "other_fees": 0,
                       "cost_profile_sha256": S.COST_SHA256, "changed": False,
                       "quote_data": "no historical quotes: the approved conservative model is kept; true spreads of "
                                     "liquid large caps are often below 1 bp, so real friction may be lower OR "
                                     "higher (slippage at stops / gaps) — not estimated here"},
        "ex_ante_dev_candidates": {"n": len(cand), "risk_bps": quantiles(cand.risk_bps),
                                   "ex_ante_cost_r": quantiles(cand.ex_ante_cost_r),
                                   "by_risk_bucket": dev_ok.groupby("risk_bucket").ex_ante_cost_r.agg(
                                       ["size", "mean"]).rename(columns={"size": "n"}).to_dict("index"),
                                   "by_session_phase": cand.groupby("session_phase").ex_ante_cost_r.agg(
                                       ["size", "mean", "median"]).rename(columns={"size": "n"}).to_dict("index"),
                                   "by_target_distance_rr": cand.groupby(rr_b).ex_ante_cost_r.agg(
                                       ["size", "mean"]).rename(columns={"size": "n"}).to_dict("index"),
                                   "by_reward_bps_quartile": cand.groupby(pd.qcut(cand.reward_bps, 4)).ex_ante_cost_r
                                   .agg(["size", "mean"]).rename(columns={"size": "n"}).rename(index=str)
                                   .to_dict("index")},
        "by_symbol": {s: {"dev_candidates": int(r["size"]), "ex_ante_cost_mean": float(r["mean"]),
                          "ex_ante_cost_median": float(r["median"]),
                          "realised_cost_mean_clean": float(exec_sym.get(s)) if s in exec_sym else None}
                      for s, r in by_sym.iterrows()},
        "ex_ante_vs_realised": {"n": len(clean), "ex_ante_mean": float(clean.ex_ante_cost_r.mean()),
                                "realised_mean": float(clean.cost_r.mean()),
                                "pearson": float(np.corrcoef(clean.ex_ante_cost_r, clean.cost_r)[0, 1]),
                                "mean_abs_diff": float((clean.ex_ante_cost_r - clean.cost_r).abs().mean()),
                                "note": "ex-ante uses the proposed entry for both fills and the planned stop; "
                                        "realised uses actual fills and the stop recomputed at the live entry"},
        "timeout_impact": {"share": float(to.mean()), "gross_sum": float(clean.gross_r[to].sum()),
                           "cost_sum": float(clean.cost_r[to].sum()), "net_sum": float(clean.net_r[to].sum()),
                           "gross_mean": float(clean.gross_r[to].mean()), "cost_mean": float(clean.cost_r[to].mean())},
        "minimum_gross_expectancy": {"required_R_per_trade": float(clean.cost_r.mean()),
                                     "observed_gross_mean": float(clean.gross_r.mean()), "observed_gross_ci95": ci(g)},
        "feasibility_envelope_by_risk_bucket": env,
        "variant_ex_ante_cost": {vid: {"pass_n_dev": int((cand[f"{c}_status"] == "PASS").sum()),
                                       "ex_ante_cost_mean_of_passes": float(cand.loc[cand[f"{c}_status"] == "PASS",
                                                                                     "ex_ante_cost_r"].mean())}
                                 for vid, c in GATE_COL.items()},
    }
    be = {"classification": "fixed-geometry table: arithmetic; payoff table: " + S.RETRO_LABEL,
          "condition": "p x avg_win_R + (1 - p) x avg_loss_R - avg_cost_R > 0",
          "fixed_geometry": {"assumption": "win = +rr R, loss = -1 R gross (no timeouts); p* = (1 + c) / (1 + rr)",
                             "table": {f"rr={rr}": {f"c={c}": (1 + c) / (1 + rr) for c in COST_LEVELS}
                                       for rr in RR_LEVELS}},
          "observed_payoff_clean": payoff_break_even(clean),
          "observed_payoff_by_risk_bucket": {b: payoff_break_even(grp) for b, grp in clean.groupby("risk_bucket")}}
    geo = {"classification": "decision-time geometry (no outcome)", "dev_candidates": len(cand),
           "distributions": {k: quantiles(cand[k]) for k in ("risk_bps", "reward_bps", "signal_rr", "ex_ante_cost_r",
                                                             "stop_atr_pre", "target_atr_pre",
                                                             "bars_sweep_to_decision", "move_sweep_to_close_atr_pre")},
           "risk_bucket_counts": {"dev": dev_ok.risk_bucket.value_counts().to_dict(),
                                  "executed_clean": clean.risk_bucket.value_counts().to_dict()},
           "planned_risk_in_R": "1.0 by construction (risk is the unit); planned reward in R = signal_rr",
           "window_verification": {"verified": int(cand.window_verified.sum()), "total": len(cand)}}
    return rep, be, geo


def structure_report(L: Mapping[str, Any]) -> Dict[str, Any]:
    cand, clean = L["cand"], L["clean"]
    boot = Boot(list(clean.trading_date))
    tables = {}
    for col in ("bars_sweep_to_decision", "move_sweep_to_close_atr_pre", "stop_atr_pre"):
        x = clean[col]
        ok = x.notna()
        edges = np.unique(np.percentile(x[ok], [0, 100 / 3, 200 / 3, 100]))
        lab = pd.cut(x, edges, include_lowest=True, duplicates="drop")
        t = {}
        for k in lab.cat.categories:
            m = (lab == k).to_numpy()
            t[str(k)] = {"n": int(m.sum()), "gross_mean": float(clean.gross_r[m].mean()),
                         "gross_ci95": ci(boot.mean_dist(clean.gross_r.to_numpy(float), m)),
                         "cost_mean": float(clean.cost_r[m].mean()), "net_mean": float(clean.net_r[m].mean())}
        tables[col] = {"tercile_edges": [float(e) for e in edges], "bins": t}
    ok = cand.stop_atr_pre.notna()
    return {"hypothesis": "H1", "status": "RESEARCHED (diagnostic only; the frozen V6 rule is the baseline)",
            "decision_time_geometry_dev": {k: quantiles(cand[k]) for k in (
                "bars_sweep_to_decision", "move_sweep_to_close_atr_pre", "stop_atr_pre", "target_atr_pre",
                "signal_rr")},
            "identity_check": {"corr_move_vs_stop_atr_pre": float(np.corrcoef(cand.move_sweep_to_close_atr_pre[ok],
                                                                              cand.stop_atr_pre[ok])[0, 1]),
                               "meaning": "entry distance from the sweep extreme IS the stop distance (stop = sweep "
                                          "extreme -/+ 2 ticks): the later the entry, the wider the stop and the "
                                          "lower the R:R to the same pool target"},
            "exploratory_terciles_clean": tables, "classification": S.RETRO_LABEL,
            "reading": "the reversal is entered after the sweep, pattern and a confirming close (median bars from "
                       "sweep to decision in decision_time_geometry_dev); the target is the nearest opposing pool, so "
                       "entry lateness converts directly into a smaller R:R and a min-R:R rejection (69% of DEV)"}


def symbol_csv(L: Mapping[str, Any], sets: Mapping[str, pd.DataFrame]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    names = list(sets)
    head = ["symbol", "exchange", "dev_candidates"]
    for n in names:
        head += [f"{n}:n", f"{n}:gross_r", f"{n}:cost_r", f"{n}:net_r"]
    w.writerow(head)
    dev_n = L["cand"].symbol.value_counts()
    for sym, ex in L["universe"].items():
        row = [sym, ex, int(dev_n.get(sym, 0))]
        for n in names:
            g = sets[n][sets[n].symbol == sym]
            row += [len(g), f"{g.gross_r.sum():.6f}", f"{g.cost_r.sum():.6f}", f"{g.net_r.sum():.6f}"]
        w.writerow(row)
    return buf.getvalue()


# ============================================================================================== orchestration
def run_all(pre: Mapping[str, Any], gates: pd.DataFrame, log: Callable = print) -> Dict[str, Any]:
    L = load(gates)
    cand, trades, clean = L["cand"], L["trades"], L["clean"]
    if set(trades.candidate_id) & L["cf_ids"]:
        raise RuntimeError("counterfactual ids among primary trades")
    log(f"dev {len(cand)}, executed {len(trades)}, clean {len(clean)}")
    feas, be, geo = feasibility(L)
    struct = structure_report(L)

    # ---------------------------------------------------------------- accounting + ledgers
    accounting, ledgers, sel_sets, all_sets = {}, {}, {S.BASELINE_ID: clean}, {S.BASELINE_ID: trades}
    base_cnt = Counter(cand.v6_disposition)
    accounting[S.BASELINE_ID] = {"dispositions": dict(sorted(base_cnt.items())), "total": len(cand)}
    for vid, col in GATE_COL.items():
        st = cand[f"{col}_status"]
        disp = np.where(st == "PASS", cand.v6_disposition, st)
        cnt = Counter(disp)
        if sum(cnt.values()) != len(cand):
            raise RuntimeError("non-exhaustive accounting")
        pass_ids = set(cand.candidate_id[st == "PASS"])
        vt = trades[trades.candidate_id.isin(pass_ids)].copy()
        vt.insert(0, "strategy_candidate_id", vt.candidate_id.map(lambda x: strategy_candidate_id(vid, x)))
        vt.insert(1, "strategy_id", S.VARIANTS[vid]["strategy_id"])
        vt.insert(2, "strategy_version", S.VARIANTS[vid]["version"])
        vt.insert(3, "variant", vid)
        vt["strategy_fingerprint"] = pre["_fingerprints"][vid]
        vt["outcome_provenance"] = "FROZEN_V6_SIMULATION " + S.SIMULATOR_VERSION + " (pre-entry gate subset)"
        vt["preregistration_sha256"] = pre["_sha256"]
        if vt.strategy_candidate_id.duplicated().any():
            raise RuntimeError("duplicate strategy candidate id")
        ledgers[f"simulation_runs_v1/{vid}/strategy_trade_ledger.parquet"] = vt.reset_index(drop=True)
        accounting[vid] = {"dispositions": dict(sorted(cnt.items())), "total": len(cand),
                           "gate_status": dict(sorted(Counter(st).items())),
                           "gate_unavailable_reasons": dict(Counter(cand.loc[st == "GATE_UNAVAILABLE",
                                                                             f"{col}_reason"].fillna("-")))
                           if col != "ca" else {},
                           "executed": len(vt), "executed_clean": int((~vt.quarantined).sum()),
                           "executed_quarantined_ids": sorted(vt.candidate_id[vt.quarantined])}
        sel_sets[vid] = vt[~vt.quarantined]
        all_sets[vid] = vt

    # ---------------------------------------------------------------- statistics
    tests_day = variant_tests(clean, "trading_date")
    tests_sym = variant_tests(clean, "symbol")
    boot = Boot(list(clean.trading_date))
    results, matched, failure, cls_all = {}, {}, {}, {}
    for name, sel in sel_sets.items():
        m = clean.candidate_id.isin(sel.candidate_id).to_numpy()
        e = econ(sel)
        gd, nd = boot.mean_dist(clean.gross_r.to_numpy(float), m), boot.mean_dist(clean.net_r.to_numpy(float), m)
        results[name] = {"economics_clean": e, "economics_all_executed": econ(all_sets[name]),
            "gross_mean_ci95": ci(gd), "net_mean_ci95": ci(nd), "break_even": payoff_break_even(sel),
            "accounting": accounting[name], "stop_bps_mean": float(sel.actual_risk_bps.mean()) if len(sel) else None,
            "target_rr_mean": float(sel.rr_at_entry.mean()) if len(sel) else None}
        if name == S.BASELINE_ID:
            continue
        col = GATE_COL[name]
        evaluable = clean[clean[f"{col}_status"] != "GATE_UNAVAILABLE"]
        rej = clean[clean[f"{col}_status"] == "GATE_REJECTED"]
        mm = clean[f"{col}_status"].ne("GATE_UNAVAILABLE").to_numpy()
        dd = boot.diff_dist(clean.net_r.to_numpy(float), m, mm)
        gdd = boot.diff_dist(clean.gross_r.to_numpy(float), m, mm)
        matched[name] = {"original_v6_full": econ(clean), "matched_v6_evaluable": econ(evaluable),
                         "variant": e, "gate_rejected_v6_trades": econ(rej), "no_trade_baseline": {"n": 0,
                         "net_r": 0.0, "net_mean": 0.0},
                         "variant_minus_matched_net_mean": {"estimate": e["net_mean"] - float(evaluable.net_r.mean()),
                                                            "ci95": ci(dd)},
                         "variant_minus_matched_gross_mean": {"estimate": e["gross_mean"] -
                                                              float(evaluable.gross_r.mean()), "ci95": ci(gdd)},
                         "coverage": len(sel) / len(evaluable) if len(evaluable) else None,
                         "trade_frequency_per_year": len(sel) / 6.0,
                         "matching": "identical instruments, development dates, eligible bars, costs, sessions and "
                                     "TAKE-ALL portfolio; matched = V6 CLEAN trades whose condition was evaluable"}
        c = classify(name, sel, tests_day)
        cls_all[name] = c
        failure[name] = {"hypothesis": S.VARIANTS[name]["hypothesis"], "strategy_id": S.VARIANTS[name]["strategy_id"],
                         "status": c["classification"], "n": e["n"], "gross_mean": e.get("gross_mean"),
                         "net_mean": e.get("net_mean"), "cost_mean": e.get("cost_mean"),
                         "gross_ci95": results[name]["gross_mean_ci95"], "net_ci95": results[name]["net_mean_ci95"],
                         "failure_source": failure_source(e, e["n"], results[name]["gross_mean_ci95"])
                         if c["classification"] != "REQUIRES_PROSPECTIVE_CONFIRMATION" else None,
                         "temporal": {"fold_net": c["fold_net"], "year_net": c["year_net"]},
                         "concentration": {"loso_net_mean_range": c["loso_net_mean_range"],
                                           "max_symbol_share": c["criteria"]["max_symbol_share_of_positive_net"]},
                         "data_quality": {"gate_unavailable": accounting[name]["gate_status"].get("GATE_UNAVAILABLE", 0),
                                          "quarantined_excluded": len(accounting[name]["executed_quarantined_ids"])},
                         "cost_sensitivity": {"gross_minus_cost_per_trade": (e.get("gross_mean", 0) -
                                                                             e.get("cost_mean", 0)) if e["n"] else None}}
    years = {n: {y: {**econ(g), "net_mean_ci95": ci(Boot(list(g.trading_date)).mean_dist(
        g.net_r.to_numpy(float), np.ones(len(g), bool))) if len(g) >= S.MIN_N_INFERENCE else "DESCRIPTIVE_ONLY"}
        for y, g in sorted(s.groupby("year"))} for n, s in sel_sets.items()}
    folds = {n: {str(int(k)): econ(g) for k, g in sorted(s[s.fold.notna()].groupby("fold"))}
             for n, s in sel_sets.items()}
    any_prom = any(c["classification"] == "REQUIRES_PROSPECTIVE_CONFIRMATION" for c in cls_all.values())
    all_small = all(len(sel_sets[v]) < S.MIN_VARIANT_N for v in GATE_COL)
    outcome = S.OUTCOME_B if any_prom else S.OUTCOME_C if all_small else S.OUTCOME_A
    registry = []
    final_status = {"H1": "RESEARCHED", "H4": "PROPOSED", "H5": "PROPOSED", "H7": "PROPOSED"}
    for h in S.HYPOTHESES:
        v = h.get("variant")
        registry.append({**h, "frozen_classification": h["classification"],
                         "status": cls_all[v]["classification"] if v else final_status[h["id"]],
                         "implemented": bool(v), "variant_fingerprint": pre["_fingerprints"].get(v) if v else None})
    J = {
        "economic_feasibility_v1/economic_feasibility_report.json": feas,
        "economic_feasibility_v1/break_even_analysis.json": be,
        "economic_feasibility_v1/risk_geometry_report.json": geo,
        "hypotheses_v1/strategy_hypothesis_registry.json": {"hypotheses": registry,
                                                            "statuses": ["PROPOSED", "READY", "IMPLEMENTED",
                                                                         "RESEARCHED", "REJECTED", "INCONCLUSIVE",
                                                                         "REQUIRES_PROSPECTIVE_CONFIRMATION"]},
        "hypotheses_v1/signal_structure_report.json": struct,
        "strategy_specs_v1/strategy_specifications.json": {
            "baseline": {"id": S.BASELINE_ID, "scanner_fingerprint": S.SCANNER_FINGERPRINT,
                         "simulator": DA.simulator_fingerprint(), "cost_profile_sha256": S.COST_SHA256,
                         "execution_spec_sha256": S.EXEC_SPEC_SHA256},
            "variants": {k: {**v, "fingerprint": pre["_fingerprints"][k], "common_execution": S.COMMON_EXECUTION}
                         for k, v in S.VARIANTS.items()},
            "decision_time_schema": list(gates.columns)},
        "simulation_runs_v1/strategy_candidate_accounting.json": {"strategies": accounting, "holdout": L["holdout"],
                                                                  "development_candidates": len(cand)},
        "comparison_v1/strategy_variant_results.json": {"results": results, "classification": S.RETRO_LABEL},
        "comparison_v1/matched_baseline_comparison.json": {"comparisons": matched, "classification": S.RETRO_LABEL},
        "comparison_v1/year_performance_comparison.json": {"years": years, "classification": S.RETRO_LABEL},
        "comparison_v1/walk_forward_exploratory_comparison.json": {"folds": folds, "classification": S.RETRO_LABEL,
                                                                   "note": "fold test windows were already observed "
                                                                           "in Phase 2 / 3; NOT OOS validation"},
        "statistical_analysis_v1/statistical_robustness_report.json": {
            "family": "9 tests, BH q = %.2f" % S.BH_Q, "tests_day_cluster": tests_day,
            "sensitivity_symbol_cluster": tests_sym, "classification_per_variant": cls_all,
            "final_outcome_if_audit_pass": outcome, "classification": S.RETRO_LABEL},
        "statistical_analysis_v1/strategy_failure_register.json": {
            "variants": failure, "not_implemented": {h["id"]: {"status": final_status[h["id"]],
                                                               "classification": h["classification"],
                                                               "reason": h["structural_rationale"]}
                                                     for h in S.HYPOTHESES if not h.get("variant")}},
    }
    summary = {"outcome_if_audit_pass": outcome,
               "variants": {k: {"status": c["classification"], "n": len(sel_sets[k]),
                                "net_mean": results[k]["economics_clean"].get("net_mean"),
                                "gross_mean": results[k]["economics_clean"].get("gross_mean"),
                                "net_ci": results[k]["net_mean_ci95"]} for k, c in cls_all.items()},
               "baseline": {"n": len(clean), "net_mean": results[S.BASELINE_ID]["economics_clean"]["net_mean"]},
               "tests": [(t["variant"], t["test"], t["estimate"], t["p"], t["q_bh"]) for t in tests_day]}
    return {"json": J, "text": {"comparison_v1/symbol_performance_comparison.csv": symbol_csv(L, sel_sets)},
            "parquet": ledgers, "summary": summary, "frames": {"clean": clean, "cand": cand, "trades": trades}}

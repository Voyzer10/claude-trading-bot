"""Stages C-L: funnel, trade, structure, liquidity, counterfactual, symbol / year / fold diagnostics and the
pre-registered statistics. Pure computation on the accepted, read-only Phase 2 / Phase 3.1 artifacts.

Every outcome-derived number is RETROSPECTIVE — EXPLORATORY — PREVIOUSLY OBSERVED DATA. Holdout candidates are counted
only; their outcome rows carry no result (FINAL_HOLDOUT_NOT_SIMULATED) and are reduced to identity + state on load.
"""
from __future__ import annotations

import csv
import io
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from . import spec as S
from . import stats as ST

NY = ZoneInfo("America/New_York")
EXECUTED_STATES = ("POSITIVE", "NEGATIVE", "NEUTRAL", "TIMEOUT", "AMBIGUOUS")
HOLDOUT_KEEP = ("candidate_id", "decision_ts_utc", "outcome_state", "outcome_reason", "symbol", "trading_date")
WINDOW_FEATURES = ("stop_atr", "reclaim_atr", "sweep_range_atr", "displacement_atr_6", "decision_body_frac",
                   "compression_12_atr", "efficiency_ratio_24", "htf15_ret_atr_signed", "htf1h_ret_atr_signed",
                   "trend_slope_atr_78_signed", "atr_pct_rank_window", "atr14_bps", "vol_ratio_6_78",
                   "target_atr", "stop_side_pool_dist_atr", "log_signal_rr")


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s)


def _f(x: Any) -> float:
    return float(x) if x is not None else float("nan")


# ============================================================================================== load
def load_inputs(repo: Path = S.REPO) -> Dict[str, Any]:
    from .run import gz_rows, sha256_file

    p2 = repo / S.P2_DIR
    cands = gz_rows(p2 / "candidate_inventory_v1/candidates.jsonl.gz")
    holdout = {c["candidate_id"] for c in cands if c["partition"] == "FINAL_HOLDOUT_SEALED"}
    outcomes = []
    for o in gz_rows(p2 / "primary_simulation_v1/outcomes.jsonl.gz"):
        if o["candidate_id"] in holdout:
            if o["outcome_state"] != "SEALED_HOLDOUT" or any(k in o for k in ("net_r", "gross_r", "exit_price")):
                raise RuntimeError("holdout outcome row carries a result")
            o = {k: o[k] for k in HOLDOUT_KEEP if k in o}
        outcomes.append(o)
    ledger = gz_rows(p2 / "primary_simulation_v1/trade_ledger.jsonl.gz")
    cf = gz_rows(p2 / "counterfactual_v1/counterfactual_outcomes.jsonl.gz")
    for name, rows in (("ledger", ledger), ("counterfactual", cf)):
        bad = [r["candidate_id"] for r in rows if r["candidate_id"] in holdout or r["decision_ts_utc"] >= S.HOLDOUT_START]
        if bad:
            raise RuntimeError(f"{name} contains holdout rows: {bad[:3]}")
    j = lambda rel: json.loads((p2 / rel).read_text("utf-8"))  # noqa: E731
    inv31 = json.loads((repo / S.P31_DIR / "artifact_hash_inventory.json").read_text("utf-8"))
    snap_sha = sha256_file(repo / S.P31_SNAPSHOT)
    if inv31["files"]["features_v1/feature_snapshot_v2.parquet"] != snap_sha:
        raise RuntimeError("Phase 3.1 snapshot hash mismatch")
    snap = pd.read_parquet(repo / S.P31_SNAPSHOT, columns=["candidate_id", *WINDOW_FEATURES])
    inp = json.loads((p2 / "input_release_v1/full_universe_input_manifest.json").read_text("utf-8"))
    universe = {s: v["exchanges"][0] for s, v in sorted(inp["content"]["symbols"].items())}
    return {"cands": cands, "outcomes": outcomes, "ledger": ledger, "cf": cf, "holdout_ids": holdout,
            "quality": j("primary_simulation_v1/candidate_quality_restrictions.json"),
            "accounting": j("candidate_inventory_v1/candidate_accounting.json"),
            "state_summary": j("primary_simulation_v1/outcome_state_summary.json"),
            "wf": j("walk_forward_v1/walk_forward_results.json"), "snap31": snap, "snap31_sha256": snap_sha,
            "universe": universe}


# ============================================================================================== row derivation
def disposition(o: Mapping[str, Any]) -> str:
    st = o["outcome_state"]
    if st in EXECUTED_STATES:
        return "EXECUTABLE_CANDIDATE"
    if st == "SEALED_HOLDOUT":
        return "FINAL_HOLDOUT_SEALED"
    if st == "INVALID_DATA":
        return "INVALID_DATA"
    return o["outcome_reason"]


def minutes_after_open(ts: str) -> int:
    et = _ts(ts).astimezone(NY)
    return et.hour * 60 + et.minute - 570


def bucket(v: float, table: Sequence[Tuple[str, float, float]]) -> Optional[str]:
    for name, lo, hi in table:
        if lo <= v < hi:
            return name
    return None


def swing_index(event_id: Optional[str], pos: int) -> Optional[int]:
    if not event_id:
        return None
    try:
        return int(event_id.split(":")[pos])
    except (ValueError, IndexError):
        return None


def repeat_flags(cands: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    """1 if a DEV candidate of the same symbol + side exists earlier the same trading date within 60 minutes."""
    by = defaultdict(list)
    for c in cands:
        if c["partition"] == "DEVELOPMENT":
            by[(c["symbol"], c["side"], c["trading_date"])].append(c)
    out = {}
    for grp in by.values():
        grp.sort(key=lambda c: (c["decision_ts_utc"], c["candidate_id"]))
        prev = None
        for c in grp:
            t = _ts(c["decision_ts_utc"])
            out[c["candidate_id"]] = int(prev is not None and timedelta(0) <= t - prev <= timedelta(minutes=60))
            prev = t
    return out


def candidate_context(c: Mapping[str, Any]) -> Dict[str, Any]:
    fs = c["feature_snapshot"]
    from ..phase3.spec import PATTERN_FAMILIES

    m = minutes_after_open(c["decision_ts_utc"])
    dec_idx = c["source_5m"]["window_rows"] - 1
    ch, bo = swing_index(fs.get("choch_id"), 4), swing_index(fs.get("bos_id"), 4)
    tp = swing_index(fs.get("target_pool"), 3)
    return {"candidate_id": c["candidate_id"], "symbol": c["symbol"], "exchange": c["exchange"], "side": c["side"],
            "trading_date": c["trading_date"], "year": c["trading_date"][:4], "decision_ts_utc": c["decision_ts_utc"],
            "minutes_after_open": m, "session_phase": bucket(m, S.SESSION_PHASES),
            "pattern_type": fs.get("pattern_type"), "pattern_family": PATTERN_FAMILIES.get(fs.get("pattern_type")),
            "signal_rr": _f(fs.get("rr")), "setup_sweeps": int(fs["raw_counts"]["setup_sweeps"]),
            "raw_sweeps": int(fs["raw_counts"]["raw_sweeps"]), "raw_patterns": int(fs["raw_counts"]["raw_patterns"]),
            "pools_active": int(fs["pools_active"]), "pools_total": int(fs["pools_total"]),
            "choch_direction": (fs.get("choch_id") or "::").split(":")[1],
            "bos_direction": (fs.get("bos_id") or "::").split(":")[1],
            "choch_swing_kind": (fs.get("choch_id") or "::::").split(":")[3],
            "bos_swing_kind": (fs.get("bos_id") or "::::").split(":")[3],
            "decision_index": dec_idx, "choch_swing_index": ch, "bos_swing_index": bo,
            "pattern_start_index": swing_index(fs.get("pattern_id"), 3), "target_swing_index": tp,
            "choch_ref_age_bars": (dec_idx - ch) if ch is not None else None,
            "bos_ref_age_bars": (dec_idx - bo) if bo is not None else None,
            "choch_to_bos_swing_gap": (bo - ch) if (ch is not None and bo is not None) else None,
            "target_pool_age_bars": (dec_idx - tp) if tp is not None else None,
            "minutes_since_sweep": (_ts(c["decision_ts_utc"]) - _ts(fs["sweep_at"])).total_seconds() / 60,
            "minutes_since_pattern": (_ts(c["decision_ts_utc"]) - _ts(fs["pattern_at"])).total_seconds() / 60,
            "sweep_range_bps": (float(fs["sweep_high"]) - float(fs["sweep_low"])) / float(c["proposed_entry"]) * 1e4,
            "window_rows": c["source_5m"]["window_rows"], "window_sessions": c["source_5m"]["window_sessions"]}


def fold_of(ts: str, wf: Mapping[str, Any]) -> Optional[int]:
    t = _ts(ts)
    for f in wf["folds"]:
        w = f["window"]
        if _ts(w["test_start"]) <= t < _ts(w["test_end"]):
            return int(f["fold_index"])
    return None


def trade_frame(inp: Mapping[str, Any]) -> pd.DataFrame:
    cmap = {c["candidate_id"]: c for c in inp["cands"]}
    rep = repeat_flags(inp["cands"])
    q = set(inp["quality"]["quarantined_candidate_ids"])
    rows = []
    for t in inp["ledger"]:
        c = cmap[t["candidate_id"]]
        ctx = candidate_context(c)
        entry, risk = float(t["entry_price"]), float(t["risk_per_share"])
        rb = risk / entry * 1e4
        rows.append({**ctx, "outcome_state": t["outcome_state"], "exit_reason": t["exit_reason"],
                     "gross_r": float(t["gross_r"]), "cost_r": float(t["cost_r"]), "net_r": float(t["net_r"]),
                     "spread_cost_r": float(t["spread_cost_r"]), "slippage_cost_r": float(t["slippage_cost_r"]),
                     "rr_at_entry": float(t["rr_at_entry"]), "risk_bps": rb, "log_risk_bps": float(np.log1p(rb)),
                     "rr_bucket": bucket(float(t["rr_at_entry"]), S.RR_BUCKETS),
                     "risk_bps_bucket": bucket(rb, S.RISK_BPS_BUCKETS), "bars_held": int(t["bars_held"]),
                     "holding_minutes": int(t["holding_minutes"]), "mfe_r": float(t["mfe_r"]),
                     "mae_r": float(t["mae_r"]), "entry_ts_utc": t["entry_ts_utc"], "exit_ts_utc": t["exit_ts_utc"],
                     "label_available_ts_utc": t["label_available_ts_utc"],
                     "setup_sweeps_bucket": "SETUP_SWEEPS_1" if ctx["setup_sweeps"] <= 1 else "SETUP_SWEEPS_2PLUS",
                     "repeat_signal": rep.get(t["candidate_id"], 0), "quarantined": t["candidate_id"] in q,
                     "fold": fold_of(t["decision_ts_utc"], inp["wf"]), "direction": t["side"]})
    df = pd.DataFrame(rows).merge(inp["snap31"], on="candidate_id", how="left")
    df["repeat_signal"] = df["repeat_signal"].map({0: "REPEAT_0", 1: "REPEAT_1"})
    df = df.sort_values(["label_available_ts_utc", "decision_ts_utc", "candidate_id"]).reset_index(drop=True)
    clean = ~df["quarantined"]
    df["reclaim_resid_stop"] = np.nan
    df.loc[clean, "reclaim_resid_stop"] = ST.rank_residual(df.loc[clean, "reclaim_atr"].to_numpy(float),
                                                           df.loc[clean, "stop_atr"].to_numpy(float))
    return df


# ============================================================================================== metric helpers
def econ(df: pd.DataFrame) -> Dict[str, Any]:
    n = len(df)
    if n == 0:
        return {"n": 0}
    net = df["net_r"].to_numpy()
    wins, losses = net[net > 0], net[net < 0]
    cum = np.cumsum(net)
    dd = float(np.max(np.maximum.accumulate(np.r_[0.0, cum]) - np.r_[0.0, cum]))
    return {"n": n, "gross_r": float(df["gross_r"].sum()), "cost_r": float(df["cost_r"].sum()),
            "net_r": float(net.sum()), "gross_mean": float(df["gross_r"].mean()), "net_mean": float(net.mean()),
            "cost_mean": float(df["cost_r"].mean()), "win_rate": len(wins) / n,
            "gross_win_rate": float((df["gross_r"] > 0).mean()),
            "profit_factor": float(wins.sum() / -losses.sum()) if len(losses) else None,
            "max_drawdown_r": dd, "inference": "DESCRIPTIVE_ONLY" if n < S.MIN_N_INFERENCE else "SEE_STATISTICS"}


def group_table(df: pd.DataFrame, col: str) -> Dict[str, Any]:
    return {str(k): econ(g) for k, g in sorted(df.groupby(col, dropna=False), key=lambda kv: str(kv[0]))}


def quantiles(v: pd.Series) -> Dict[str, Any]:
    x = v.dropna().to_numpy(float)
    if len(x) == 0:
        return {"n": 0}
    qs = np.percentile(x, [0, 5, 25, 50, 75, 95, 100])
    return {"n": len(x), "missing": int(v.isna().sum()), "mean": float(x.mean()),
            **{k: float(q) for k, q in zip(("min", "p05", "p25", "p50", "p75", "p95", "max"), qs)}}


def quartile_table(df: pd.DataFrame, col: str) -> Dict[str, Any]:
    """Descriptive: outcome economics by quartiles of a (label-free) feature distribution."""
    x = df[col]
    ok = x.notna()
    if ok.sum() < 8:
        return {"n": int(ok.sum()), "note": "too few values"}
    edges = np.unique(np.percentile(x[ok], [0, 25, 50, 75, 100]))
    lab = pd.cut(x[ok], edges, include_lowest=True, duplicates="drop")
    return {"edges": [float(e) for e in edges], "classification": S.RETRO_LABEL,
            "bins": {str(k): {kk: vv for kk, vv in econ(g).items() if kk in ("n", "gross_mean", "net_mean",
                                                                              "cost_mean", "win_rate")}
                     for k, g in df[ok].groupby(lab, observed=True)}}


# ============================================================================================== C funnel
def funnel(inp: Mapping[str, Any], cctx: pd.DataFrame) -> Dict[str, Any]:
    disp = {o["candidate_id"]: disposition(o) for o in inp["outcomes"]}
    cctx = cctx.assign(disposition=cctx["candidate_id"].map(disp))
    totals = dict(sorted(Counter(disp.values()).items()))
    acc = inp["accounting"]
    dev = cctx[cctx["partition"] == "DEVELOPMENT"]
    hold = cctx[cctx["partition"] == "FINAL_HOLDOUT_SEALED"]

    def tab(col):
        out = {}
        for k, g in sorted(dev.groupby(col, dropna=False), key=lambda kv: str(kv[0])):
            cnt = Counter(g["disposition"])
            out[str(k)] = {"dev_candidates": len(g), "executed": cnt.get("EXECUTABLE_CANDIDATE", 0),
                           "execution_rate": cnt.get("EXECUTABLE_CANDIDATE", 0) / len(g),
                           "dispositions": dict(sorted(cnt.items()))}
        return out

    ids = cctx["candidate_id"]
    key = cctx[["instrument_id", "decision_ts_utc", "setup"]].astype(str).agg("|".join, axis=1)
    same_sweep = dev.groupby(["symbol", "side", "sweep_at"]).size()
    led = pd.DataFrame(inp["ledger"])[["candidate_id", "symbol", "entry_ts_utc", "exit_ts_utc", "net_r"]]
    led = led.sort_values(["symbol", "entry_ts_utc"])
    overl = []
    for sym, g in led.groupby("symbol"):
        last_exit = None
        for r in g.itertuples():
            if last_exit is not None and r.entry_ts_utc < last_exit:
                overl.append((r.candidate_id, float(r.net_r)))
            last_exit = max(last_exit or r.exit_ts_utc, r.exit_ts_utc)
    rep_dev = dev["repeat_signal"].value_counts().to_dict()
    return {
        "classification": "COUNTS (dispositions are execution-rule results, not outcome associations)",
        "dispositions_total": totals, "baseline_dispositions": S.BASELINE["dispositions"],
        "dispositions_match_baseline": totals == dict(sorted(S.BASELINE["dispositions"].items())),
        "accounting_by_partition": acc.get("by_partition"),
        "partition_counts": dict(Counter(cctx["partition"])),
        "holdout": {"candidates": len(hold), "by_symbol": dict(sorted(Counter(hold["symbol"]).items())),
                    "policy": S.HOLDOUT_LABEL},
        "development_by": {c: tab(c) for c in ("year", "exchange", "side", "pattern_family", "pattern_type",
                                                 "session_phase", "setup_sweeps_bucket", "repeat_signal",
                                                 "quality_status")},
        "development_by_symbol": tab("symbol"),
        "duplicates": {"candidate_id_unique": bool(ids.is_unique),
                       "instrument_decision_setup_unique": bool(key.is_unique),
                       "dev_candidates_sharing_symbol_side_sweep_candle": int((same_sweep[same_sweep > 1]).sum()),
                       "dev_sweep_candles_with_multiple_candidates": int((same_sweep > 1).sum())},
        "repeated_signals": {"definition": "same symbol + side, earlier DEV candidate the same trading date within "
                                           "60 minutes (real candidate ids and timestamps only)",
                             "dev_counts": {str(k): int(v) for k, v in rep_dev.items()}},
        "overlapping_executed_trades": {"definition": "same-symbol trade entered before the previous trade exited",
                                        "count": len(overl), "net_r": float(sum(x for _, x in overl)),
                                        "candidate_ids": sorted(x for x, _ in overl)},
    }


def candidate_frame(inp: Mapping[str, Any]) -> pd.DataFrame:
    rep = repeat_flags(inp["cands"])
    q = {r["candidate_id"]: r.get("ml_training_eligible", True) for r in inp["quality"]["records"]}
    qset = set(inp["quality"]["quarantined_candidate_ids"])
    rows = []
    for c in inp["cands"]:
        base = {"candidate_id": c["candidate_id"], "partition": c["partition"], "symbol": c["symbol"],
                "instrument_id": c["instrument_id"], "decision_ts_utc": c["decision_ts_utc"], "setup": c["setup"]}
        if c["partition"] != "DEVELOPMENT":
            rows.append(base)                               # holdout: identity + partition only (count-only)
            continue
        ctx = candidate_context(c)
        rows.append({**base, **ctx, "sweep_at": c["feature_snapshot"]["sweep_at"],
                     "setup_sweeps_bucket": "SETUP_SWEEPS_1" if ctx["setup_sweeps"] <= 1 else "SETUP_SWEEPS_2PLUS",
                     "repeat_signal": "REPEAT_1" if rep.get(c["candidate_id"]) else "REPEAT_0",
                     "quality_status": ("QUARANTINED" if c["candidate_id"] in qset else
                                        "RESTRICTED_RECORD" if c["candidate_id"] in q else "COMPLETE_INPUT_WINDOW")})
    return pd.DataFrame(rows)


# ============================================================================================== D-H trade diagnostics
def setup_quality(df: pd.DataFrame, clean: pd.DataFrame) -> Dict[str, Any]:
    return {"population": "CLEAN executed trades", "classification": S.RETRO_LABEL,
            "by_pattern_family": group_table(clean, "pattern_family"),
            "by_pattern_type": group_table(clean, "pattern_type"), "by_direction": group_table(clean, "direction"),
            "by_setup_sweeps": group_table(clean, "setup_sweeps_bucket"),
            "by_repeat_signal": group_table(clean, "repeat_signal"),
            "by_session_phase": group_table(clean, "session_phase"),
            "quality_split_all_executed": group_table(df.assign(q=df["quarantined"].map(
                {True: "QUARANTINED", False: "CLEAN"})), "q"),
            "raw_counts_distribution": {k: quantiles(clean[k]) for k in ("raw_sweeps", "raw_patterns",
                                                                         "setup_sweeps", "pools_active")}}


def bos_choch(df: pd.DataFrame, clean: pd.DataFrame) -> Dict[str, Any]:
    want = {"long": ("bullish", "high"), "short": ("bearish", "low")}
    cons = {"choch_direction_matches_side": int(sum(df["choch_direction"] == df["direction"].map(
                lambda s: want[s][0]))),
            "bos_direction_matches_side": int(sum(df["bos_direction"] == df["direction"].map(lambda s: want[s][0]))),
            "choch_breaks_expected_swing_kind": int(sum(df["choch_swing_kind"] == df["direction"].map(
                lambda s: want[s][1]))),
            "bos_breaks_expected_swing_kind": int(sum(df["bos_swing_kind"] == df["direction"].map(
                lambda s: want[s][1]))),
            "bos_swing_after_choch_swing": int(sum(df["choch_to_bos_swing_gap"] > 0)),
            "indices_within_window": int(sum((df["choch_swing_index"] <= df["decision_index"]) &
                                             (df["bos_swing_index"] <= df["decision_index"]) &
                                             (df["choch_swing_index"] >= 0))),
            "n": len(df)}
    return {"population": "EXECUTED (consistency) / CLEAN (distributions)", "classification": S.RETRO_LABEL,
            "interpretation": {
                "captured": "choch_id / bos_id carry direction and the BROKEN swing (kind, window index); a bullish "
                            "CHoCH and a bullish reversal-confirming BOS both break swing HIGHS (close strictly above)",
                "not_captured": "the CHoCH / BOS event candles, the structure state history, the BOS role (always "
                                "REVERSAL_CONFIRMING by construction of a setup) and sweep penetration depth",
                "window_relative": "indices are positions inside the candidate's own 5-session scanner window; they "
                                   "are comparable only within one candidate (age = decision index - swing index)"},
            "consistency": cons,
            "distributions": {k: quantiles(clean[k]) for k in ("choch_ref_age_bars", "bos_ref_age_bars",
                                                               "choch_to_bos_swing_gap", "minutes_since_sweep",
                                                               "minutes_since_pattern", "window_sessions")},
            "quartile_tables": {k: quartile_table(clean, k) for k in ("choch_ref_age_bars", "bos_ref_age_bars",
                                                                      "choch_to_bos_swing_gap")},
            "by_window_sessions": group_table(clean, "window_sessions")}


def displacement(clean: pd.DataFrame) -> Dict[str, Any]:
    new = ("displacement_atr_6", "decision_body_frac", "compression_12_atr", "efficiency_ratio_24")
    return {"population": "CLEAN executed trades", "classification": S.RETRO_LABEL,
            "scanner_status": "NOT_CAPTURED: scanner_v6 has no displacement rule (taxonomy)",
            "existing_captured_measures": {"sweep_range_bps": quantiles(clean["sweep_range_bps"]),
                                           "pattern_family_counts": clean["pattern_family"].value_counts().to_dict()},
            "retrospective_window_measures": {
                "source": "Phase 3.1 frozen snapshot (decision-time window bars only, window hash verified)",
                "coverage": {k: int(clean[k].notna().sum()) for k in new}, "n_clean": len(clean),
                "distributions": {k: quantiles(clean[k]) for k in new},
                "quartile_tables": {k: quartile_table(clean, k) for k in new}},
            "boundary": "every window ends at the decision bar (decision_ts = confirmation close); no entry-bar or "
                        "later bar is used"}


def liquidity(df: pd.DataFrame, clean: pd.DataFrame, cands: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    obstacles = []
    for cid in df["candidate_id"]:
        c = cands[cid]
        e, tp = float(c["proposed_entry"]), float(c["take_profit"])
        lo, hi = min(e, tp), max(e, tp)
        want = "BSL" if c["side"] == "long" else "SSL"
        obstacles.append(sum(1 for p in c.get("pools_snapshot_active") or []
                             if p["side"] == want and p["status"] == "ACTIVE" and lo < float(p["price"]) < hi
                             and p["pool_id"] != c["feature_snapshot"]["target_pool"]))
    obst = np.array(obstacles)
    sub = clean[["reclaim_atr", "stop_atr"]].dropna()
    return {"population": "EXECUTED (obstacles) / CLEAN (associations)", "classification": S.RETRO_LABEL,
            "scanner_status": "RECLAIM NOT_IMPLEMENTED (stub); the sweep rule itself requires the close back inside "
                              "the pool on the sweep candle",
            "obstacle_pools": {"definition": "ACTIVE same-target-side pools strictly between entry and take-profit, "
                                             "target excluded", "max": int(obst.max()), "nonzero": int((obst > 0).sum()),
                               "explanation": "zero by design: the target IS the nearest ACTIVE opposing pool beyond "
                                              "the entry (targets.select_target_pool)"},
            "reclaim_vs_stop": {"spearman_reclaim_stop": ST.spearman(sub["reclaim_atr"].to_numpy(),
                                                                     sub["stop_atr"].to_numpy()),
                                "n": len(sub),
                                "mechanics": "stop = sweep extreme -/+ 2 ticks and reclaim = decision close - sweep "
                                             "extreme, so reclaim ~ stop distance; cost_r = round-trip cost / risk "
                                             "falls as the stop widens, so any reclaim-net_r link can be mechanical. "
                                             "The statistics separate it: stop_atr vs gross_r / cost_r / net_r and "
                                             "reclaim_resid_stop (reclaim with the stop rank removed) vs gross_r / "
                                             "net_r (statistical_robustness_report F2)"},
            "distributions": {k: quantiles(clean[k]) for k in ("reclaim_atr", "stop_atr", "sweep_range_atr",
                                                               "stop_side_pool_dist_atr", "target_pool_age_bars",
                                                               "pools_active", "reclaim_resid_stop")},
            "quartile_tables": {k: quartile_table(clean, k) for k in ("reclaim_atr", "stop_atr", "reclaim_resid_stop",
                                                                      "target_pool_age_bars")}}


def htf(clean: pd.DataFrame) -> Dict[str, Any]:
    f = ("htf15_ret_atr_signed", "htf1h_ret_atr_signed", "trend_slope_atr_78_signed", "atr_pct_rank_window",
         "vol_ratio_6_78")
    return {"scanner_status": "HIGHER_TIMEFRAME_CONTEXT NOT_CAPTURED (context_15m / context_1h = "
                              "NOT_USED_BY_SCANNER_V6)",
            "boundary": "15m / 1h buckets anchored at 09:30 ET; a bucket counts only when every 5m slot is present "
                        "in the window, i.e. complete at decision time",
            "coverage": {k: int(clean[k].notna().sum()) for k in f},
            "distributions": {k: quantiles(clean[k]) for k in f},
            "quartile_tables": {k: quartile_table(clean, k) for k in f},
            "aligned_vs_counter_1h": group_table(clean.assign(a=np.where(
                clean["htf1h_ret_atr_signed"].isna(), "UNAVAILABLE",
                np.where(clean["htf1h_ret_atr_signed"] > 0, "ALIGNED_1H", "COUNTER_1H"))), "a"),
            "classification": S.RETRO_LABEL}


def risk_geometry(clean: pd.DataFrame) -> Dict[str, Any]:
    tab = group_table(clean, "rr_bucket")
    for name, lo, hi in S.RR_BUCKETS:
        g = clean[clean["rr_bucket"] == name]
        if len(g):
            rr, cost = float(g["rr_at_entry"].mean()), float(g["cost_r"].mean())
            tab[name]["breakeven_win_rate_gross"] = 1 / (1 + rr)
            tab[name]["breakeven_win_rate_net_at_mean_cost"] = (1 + cost) / (1 + rr)
            tab[name]["realised_target_rate"] = float(g["exit_reason"].str.startswith("TARGET").mean())
    return {"population": "CLEAN executed trades", "classification": S.RETRO_LABEL,
            "by_rr_bucket": tab, "by_risk_bps_bucket": group_table(clean, "risk_bps_bucket"),
            "distributions": {k: quantiles(clean[k]) for k in ("rr_at_entry", "signal_rr", "risk_bps", "stop_atr",
                                                               "target_atr", "mfe_r", "mae_r")},
            "signal_vs_entry_rr": {"mean_signal_rr": float(clean["signal_rr"].mean()),
                                   "mean_entry_rr": float(clean["rr_at_entry"].mean()),
                                   "share_entry_rr_below_signal": float((clean["rr_at_entry"] <
                                                                         clean["signal_rr"]).mean())},
            "realised": {"avg_win_net": float(clean.loc[clean.net_r > 0, "net_r"].mean()),
                         "avg_loss_net": float(clean.loc[clean.net_r < 0, "net_r"].mean()),
                         "win_rate_net": float((clean.net_r > 0).mean()),
                         "breakeven_win_rate_at_realised_payoff": float(
                             -clean.loc[clean.net_r < 0, "net_r"].mean() /
                             (clean.loc[clean.net_r > 0, "net_r"].mean() - clean.loc[clean.net_r < 0, "net_r"].mean()))}}


def execution_cost(df: pd.DataFrame, clean: pd.DataFrame) -> Dict[str, Any]:
    rb = group_table(clean, "risk_bps_bucket")
    order = [n for n, _, _ in S.RISK_BPS_BUCKETS if n in rb]
    flipped = clean[(clean.gross_r > 0) & (clean.net_r <= 0)]
    return {"population": "EXECUTED totals / CLEAN breakdowns", "classification": S.RETRO_LABEL,
            "approved_cost": {"cost_profile_sha256": S.COST_SHA256, "model": "spread half 1 bps + slippage 1 bps per "
                              "fill (entry and exit); cost_r = round-trip cost per share / risk per share",
                              "changed": False},
            "totals_executed": econ(df), "totals_clean": econ(clean),
            "cost_share": {"cost_over_abs_gross": float(df.cost_r.sum() / abs(df.gross_r.sum())),
                           "spread_r": float(df.spread_cost_r.sum()), "slippage_r": float(df.slippage_cost_r.sum())},
            "cost_by_risk_bucket": {k: {"n": rb[k]["n"], "cost_mean": rb[k]["cost_mean"],
                                        "gross_mean": rb[k]["gross_mean"], "net_mean": rb[k]["net_mean"]}
                                    for k in order},
            "cost_r_strictly_decreasing_with_risk": all(rb[a]["cost_mean"] > rb[b]["cost_mean"]
                                                        for a, b in zip(order, order[1:])),
            "cost_flipped_trades": {"definition": "gross_r > 0 and net_r <= 0", "n": len(flipped),
                                    "gross_r": float(flipped.gross_r.sum()), "net_r": float(flipped.net_r.sum())},
            "cost_distribution": quantiles(clean["cost_r"])}


def exits(df: pd.DataFrame, clean: pd.DataFrame, summary: Mapping[str, Any]) -> Dict[str, Any]:
    st = Counter(df["outcome_state"])
    stopped = clean[clean.exit_reason.str.startswith("STOP")]
    to = clean[clean.exit_reason == "TIMEOUT"]
    return {"population": "EXECUTED (states) / CLEAN (breakdowns)", "classification": S.RETRO_LABEL,
            "outcome_states": dict(sorted(st.items())), "baseline": S.BASELINE["outcome_states"],
            "states_match_baseline": dict(sorted(st.items())) == dict(sorted(S.BASELINE["outcome_states"].items())),
            "exit_reasons_executed": dict(sorted(Counter(df["exit_reason"]).items())),
            "exit_reasons_reference": summary["development_totals"]["exit_reasons"],
            "by_exit_reason": group_table(clean, "exit_reason"),
            "stop_first_collisions": {"AMBIGUOUS_STOP_FIRST": int((df.exit_reason == "AMBIGUOUS_STOP_FIRST").sum()),
                                      "STOP_GAP": int((df.exit_reason == "STOP_GAP").sum()),
                                      "policy": "ADVERSE_STOP_FIRST (stop assumed first when both touch in one bar)"},
            "timeouts": {"n": len(to), "gross_positive_share": float((to.gross_r > 0).mean()) if len(to) else None,
                         "gross": quantiles(to["gross_r"]), "net": quantiles(to["net_r"]),
                         "holding_minutes": quantiles(to["holding_minutes"])},
            "stopped_trades_mfe": {"n": len(stopped), "mfe": quantiles(stopped["mfe_r"]),
                                   "share_mfe_ge_0_5R": float((stopped.mfe_r >= 0.5).mean()) if len(stopped) else None,
                                   "share_mfe_ge_1R": float((stopped.mfe_r >= 1.0).mean()) if len(stopped) else None,
                                   "note": "descriptive path statistic; no exit rule is evaluated or tuned"},
            "holding": quantiles(clean["holding_minutes"])}


# ============================================================================================== J counterfactuals
def counterfactuals(inp: Mapping[str, Any], clean_net_ci: Sequence[float]) -> Dict[str, Any]:
    cf = inp["cf"]
    led_ids = {t["candidate_id"] for t in inp["ledger"]}
    rows = []
    cmap = {c["candidate_id"]: c for c in inp["cands"]}
    for r in cf:
        c = cmap[r["candidate_id"]]
        risk = _f(r.get("risk_per_share"))
        rows.append({"candidate_id": r["candidate_id"], "of": r["counterfactual_of"], "state": r["outcome_state"],
                     "exit_reason": r.get("exit_reason"), "gross_r": _f(r.get("gross_r")),
                     "cost_r": _f(r.get("cost_r")), "net_r": _f(r.get("net_r")), "rr": _f(r.get("rr_at_entry")),
                     "risk_bps": risk / float(r["entry_price"]) * 1e4 if r.get("entry_price") else float("nan"),
                     "source": r["source"],
                     "trading_date": r["trading_date"], "side": r["side"],
                     "pattern_type": c["feature_snapshot"].get("pattern_type")})
    cdf = pd.DataFrame(rows)
    res = cdf[cdf["state"].isin(EXECUTED_STATES)].copy()
    out: Dict[str, Any] = {
        "classification": "COUNTERFACTUAL — " + S.RETRO_LABEL + " — NEVER an executed trade",
        "separation": {"counterfactual_ids_in_trade_ledger": len(set(cdf.candidate_id) & led_ids),
                       "source_labels": sorted({r["source"] for r in cf}),
                       "holdout_rows": sum(1 for r in cf if r["candidate_id"] in inp["holdout_ids"])},
        "counts": {"total": len(cdf), "by_rule": dict(sorted(Counter(cdf["of"]).items())),
                   "by_state": dict(sorted(Counter(cdf["state"]).items())),
                   "baseline_by_rule": S.BASELINE["counterfactual_of"]},
        "by_rule": {}}
    for rule, g in sorted(res.groupby("of")):
        pop = ST.Population(list(g["trading_date"]))
        out["by_rule"][rule] = {"economics": econ(g),
                                "gross_mean_ci": pop.mean(g["gross_r"].to_numpy()),
                                "net_mean_ci": pop.mean(g["net_r"].to_numpy()),
                                "exit_reasons": dict(sorted(Counter(g["exit_reason"]).items()))}
    rr = res[res["of"] == "RR_BELOW_MIN_AT_ENTRY"].copy()
    rr["rr_cf_bucket"] = pd.cut(rr["rr"], [-1e9, 0.5, 0.75, 1.0], right=False,
                                labels=["RR_LT_0.5", "RR_0.5_0.75", "RR_0.75_1.0"])
    out["rr_below_min_by_rr"] = {str(k): {kk: vv for kk, vv in econ(g).items()
                                          if kk in ("n", "gross_mean", "net_mean", "cost_mean", "win_rate")}
                                 for k, g in rr.groupby("rr_cf_bucket", observed=True)}
    out["rr_below_min_by_risk_bps"] = {str(k): {kk: vv for kk, vv in econ(g).items()
                                                if kk in ("n", "gross_mean", "net_mean", "cost_mean")}
                                       for k, g in rr.assign(b=rr["risk_bps"].map(
                                           lambda v: bucket(v, S.RISK_BPS_BUCKETS))).groupby("b")}
    rr_ci = out["by_rule"].get("RR_BELOW_MIN_AT_ENTRY", {}).get("net_mean_ci", {}).get("ci95")
    out["funnel_rule_D"] = {"rr_counterfactual_net_ci95": rr_ci, "clean_executed_net_ci95": list(clean_net_ci),
                            "rr_cf_entirely_above_executed": bool(rr_ci and rr_ci[0] > clean_net_ci[1])}
    return out


# ============================================================================================== I symbol / year / fold
def symbol_csv(df: pd.DataFrame, cctx: pd.DataFrame, inp: Mapping[str, Any]) -> Tuple[str, Dict[str, Any]]:
    dev = cctx[cctx["partition"] == "DEVELOPMENT"]
    hold = cctx[cctx["partition"] == "FINAL_HOLDOUT_SEALED"]
    cols = ["symbol", "exchange", "dev_candidates", "executed", "clean_executed", "quarantined_executed",
            "gross_r", "cost_r", "net_r", "gross_mean", "net_mean", "win_rate", "profit_factor",
            "holdout_candidates_count_only", "zero_trade_symbol", "inference"]
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(cols)
    zero = []
    for sym, exch in inp["universe"].items():
        g = df[df.symbol == sym]
        e = econ(g) if len(g) else {"n": 0}
        if not len(g):
            zero.append(sym)
        fmt = lambda v: "" if v is None or (isinstance(v, float) and np.isnan(v)) else (  # noqa: E731
            f"{v:.6f}" if isinstance(v, float) else v)
        w.writerow([sym, exch, int((dev.symbol == sym).sum()), len(g), int((~g.quarantined).sum()),
                    int(g.quarantined.sum()), fmt(e.get("gross_r")), fmt(e.get("cost_r")), fmt(e.get("net_r")),
                    fmt(e.get("gross_mean")), fmt(e.get("net_mean")), fmt(e.get("win_rate")),
                    fmt(e.get("profit_factor")), int((hold.symbol == sym).sum()), int(not len(g)),
                    "DESCRIPTIVE_ONLY" if len(g) < S.MIN_N_INFERENCE else "N_GE_30"])
    return buf.getvalue(), {"symbols": len(inp["universe"]), "zero_trade_symbols": zero}


def years(df: pd.DataFrame, clean: pd.DataFrame, cctx: pd.DataFrame) -> Dict[str, Any]:
    out = {}
    for y, g in sorted(clean.groupby("year")):
        pop = ST.Population(list(g["trading_date"]))
        out[y] = {"economics": econ(g), "gross_mean_ci": pop.mean(g["gross_r"].to_numpy()),
                  "net_mean_ci": pop.mean(g["net_r"].to_numpy()),
                  "dev_candidates": int(((cctx.partition == "DEVELOPMENT") & (cctx.year == y)).sum())}
    return {"population": "CLEAN executed trades", "classification": S.RETRO_LABEL, "by_year": out,
            "all_executed_by_year": {y: econ(g) for y, g in sorted(df.groupby("year"))},
            "holdout_2026": {"candidates": int((cctx.partition == "FINAL_HOLDOUT_SEALED").sum()),
                             "policy": S.HOLDOUT_LABEL}}


def folds(df: pd.DataFrame, inp: Mapping[str, Any]) -> Dict[str, Any]:
    out, problems = {}, []
    for f in inp["wf"]["folds"]:
        i = int(f["fold_index"])
        g = df[df.fold == i]
        tm = f["test_metrics"]
        e = econ(g)
        rec = {"executed_ref": tm["executed_trades"], "net_ref": float(tm["net_r"]), "gross_ref": float(tm["gross_r"])}
        if len(g) != tm["executed_trades"] or abs(e["net_r"] - float(tm["net_r"])) > S.TOL["r"]:
            problems.append(f"fold {i} reconciliation")
        out[str(i)] = {"window": {k: f["window"][k] for k in ("test_start", "test_end")}, "economics": e,
                       "reference": rec, "clean_economics": econ(g[~g.quarantined])}
    oos = df[df.fold.notna()]
    u = inp["wf"]["oos_union_metrics"]
    if len(oos) != S.BASELINE["oos_trades"] or abs(float(oos.net_r.sum()) - S.BASELINE["oos_net_r"]) > 0.01:
        problems.append("OOS union reconciliation")
    return {"classification": S.RETRO_LABEL + " (fold test windows were already observed in Phase 2 / 3)",
            "folds": out, "oos_union": {"economics": econ(oos), "reference_net_r": float(u["net_r"]),
                                        "reference_executed": u["executed_trades"],
                                        "reference_gross_r": float(u["gross_r"])},
            "gross_sign_by_fold": {k: ("+" if v["economics"]["gross_r"] > 0 else "-") for k, v in out.items()},
            "problems": problems}


def concentration(df: pd.DataFrame, clean: pd.DataFrame) -> Dict[str, Any]:
    by = clean.groupby("symbol").agg(n=("net_r", "size"), net=("net_r", "sum"), gross=("gross_r", "sum"),
                                     cost=("cost_r", "sum"))
    tot = float(clean.net_r.sum())
    neg = by[by.net < 0].sort_values("net")
    absn = by.net.abs()
    loo = {s: float((tot - by.loc[s, "net"]) / (len(clean) - by.loc[s, "n"])) for s in by.index}
    day = clean.groupby("trading_date").net_r.sum().sort_values()
    month = clean.assign(m=clean.trading_date.str[:7]).groupby("m").net_r.sum()
    return {"population": "CLEAN executed trades", "classification": S.RETRO_LABEL,
            "symbols_traded": len(by), "symbols_net_negative": int((by.net < 0).sum()),
            "symbols_gross_positive": int((by.gross > 0).sum()),
            "top5_loser_share_of_net_loss": float(neg.net.head(5).sum() / neg.net.sum()) if len(neg) else None,
            "top10_loser_share_of_net_loss": float(neg.net.head(10).sum() / neg.net.sum()) if len(neg) else None,
            "worst10_symbols": {s: float(v) for s, v in neg.net.head(10).items()},
            "hhi_abs_net_share": float(((absn / absn.sum()) ** 2).sum()),
            "leave_one_symbol_out_net_mean": {"min": min(loo.values()), "max": max(loo.values()),
                                              "all_negative": all(v < 0 for v in loo.values())},
            "worst10_days_share_of_net": float(day.head(10).sum() / tot) if tot else None,
            "days": len(day), "months": len(month), "months_net_negative": int((month < 0).sum()),
            "cost_r_share_by_symbol_top": {s: float(v) for s, v in by.cost.sort_values(ascending=False).head(5).items()}}


# ============================================================================================== K statistics
def statistics(clean: pd.DataFrame, full: pd.DataFrame) -> Dict[str, Any]:
    pop = ST.Population(list(clean["trading_date"]))
    y = {o: clean[o].to_numpy(float) for o in ("gross_r", "net_r", "cost_r")}
    t0 = {o: pop.mean(y[o]) for o in ("gross_r", "net_r", "cost_r")}
    pf = ST.Population(list(full["trading_date"]))
    sens = {o: pf.mean(full[o].to_numpy(float)) for o in ("gross_r", "net_r")}
    tests, small = [], []
    for dim in S.CATEGORICAL_DIMENSIONS:
        col = clean[dim].astype(str)
        for g in sorted(col.unique()):
            mask = (col == g).to_numpy()
            for o in S.OUTCOMES:
                r = pop.contrast(y[o], mask)
                rec = {"family": "F1", "dimension": dim, "group": g, "outcome": o, **r}
                (small if r.get("inference") == "DESCRIPTIVE_ONLY" else tests).append(rec)
    for name, _, _ in S.CONTINUOUS_DIAGNOSTICS:
        x = clean[name].to_numpy(float)
        for o in S.OUTCOMES:
            r = pop.spearman(x, y[o])
            rec = {"family": "F2", "feature": name, "outcome": o, **r}
            (small if r.get("inference") == "DESCRIPTIVE_ONLY" else tests).append(rec)
    q = ST.bh([t["p"] for t in tests])
    for t, qq in zip(tests, q):
        t["q_bh"] = qq
        t["bh_significant"] = qq <= S.BH_Q
    sig = [t for t in tests if t["bh_significant"]]
    for t in sig:
        t["stability"] = stability(clean, t)
    mech = {o: pop.spearman(clean["stop_atr"].to_numpy(float), y[o]) for o in ("gross_r", "cost_r", "net_r")}
    return {"population": f"CLEAN executed trades (n={len(clean)}); days={pop.n_days}",
            "classification": S.RETRO_LABEL, "T0_overall_clean": t0, "T0_sensitivity_all_executed": sens,
            "family_size": len(tests), "bh_q": S.BH_Q, "tests": tests, "descriptive_only": small,
            "bh_significant": [{k: t[k] for k in ("family", "dimension", "group", "feature", "outcome", "q_bh")
                                if k in t} for t in sig],
            "mechanical_check_stop_atr": mech,
            "notes": ["binary dimensions yield mirrored group pairs with identical p (registered rule kept)",
                      "bootstrap p is a resampling approximation; with %d resamples the minimum p is %.5f"
                      % (S.N_BOOT, 2 / (S.N_BOOT + 1))]}


def stability(clean: pd.DataFrame, t: Mapping[str, Any]) -> Dict[str, Any]:
    o = t["outcome"]

    def stat(g: pd.DataFrame) -> Optional[float]:
        if t["family"] == "F1":
            m = g[t["dimension"]].astype(str) == t["group"]
            if m.sum() < S.MIN_FOLD_N or (~m).sum() < S.MIN_FOLD_N:
                return None
            return float(g.loc[m, o].mean() - g.loc[~m, o].mean())
        sub = g[[t["feature"], o]].dropna()
        return ST.spearman(sub[t["feature"]].to_numpy(), sub[o].to_numpy()) if len(sub) >= S.MIN_FOLD_N else None

    ref = t["delta"] if t["family"] == "F1" else t["rho"]
    per_fold = {str(int(k)): stat(g) for k, g in clean[clean.fold.notna()].groupby("fold")}
    per_year = {k: stat(g) for k, g in clean.groupby("year")}
    agree = lambda d: sum(1 for v in d.values() if v is not None and np.sign(v) == np.sign(ref))  # noqa: E731
    elig = lambda d: sum(1 for v in d.values() if v is not None)  # noqa: E731
    return {"per_fold": per_fold, "per_year": per_year, "fold_sign_agreement": agree(per_fold),
            "folds_eligible": elig(per_fold), "year_sign_agreement": agree(per_year), "years_eligible": elig(per_year)}


# ============================================================================================== L diagnosis
def diagnosis(st: Mapping[str, Any], cost: Mapping[str, Any], cfd: Mapping[str, Any], recon: Mapping[str, Any],
              fold_d: Mapping[str, Any]) -> Dict[str, Any]:
    g, c = st["T0_overall_clean"]["gross_r"], st["T0_overall_clean"]["cost_r"]
    a1 = g["ci95"][1] < c["mean"]
    a2 = [t for t in st["tests"] if t["bh_significant"] and t["outcome"] == "gross_r"
          and t["stability"]["fold_sign_agreement"] >= 4]
    b = c["mean"] > abs(g["mean"]) and cost["cost_r_strictly_decreasing_with_risk"]
    sens_delta = abs(st["T0_sensitivity_all_executed"]["net_r"]["mean"] - st["T0_overall_clean"]["net_r"]["mean"])
    c_flag = (not recon["ok"]) or bool(fold_d["problems"]) or sens_delta > S.TOL["r"]
    d = cfd["funnel_rule_D"]["rr_cf_entirely_above_executed"]
    cats = {
        "A_SIGNAL_QUALITY": {"verdict": "SUPPORTED" if (a1 or a2) else "NOT SUPPORTED",
                             "clause_1_gross_ci_upper_below_mean_cost": a1, "gross_mean": g["mean"],
                             "gross_ci95": g["ci95"], "mean_cost_r": c["mean"],
                             "clause_2_stable_bh_gross_results": [{k: t.get(k) for k in ("family", "dimension",
                                                                                         "group", "feature")}
                                                                  for t in a2]},
        "B_EXECUTION_ECONOMICS": {"verdict": "SUPPORTED" if b else "NOT SUPPORTED", "mean_cost_r": c["mean"],
                                  "abs_gross_mean": abs(g["mean"]),
                                  "cost_monotone_in_risk": cost["cost_r_strictly_decreasing_with_risk"]},
        "C_DATA_MEASUREMENT": {"verdict": "SUPPORTED" if c_flag else "NOT SUPPORTED",
                               "reconciliation_ok": recon["ok"], "fold_problems": fold_d["problems"],
                               "quality_exclusion_net_mean_change": sens_delta, "tolerance_r": S.TOL["r"],
                               "independent_recomputation": "evaluated in the independent audit (finalize)"},
        "D_FUNNEL": {"verdict": "SUPPORTED" if d else "NOT SUPPORTED", **cfd["funnel_rule_D"]},
    }
    cats["E_INCONCLUSIVE"] = {"categories": [k for k, v in cats.items() if v["verdict"] != "SUPPORTED"]}
    return {"rules": "pre-registered (preregistration_body.v1.json diagnosis_rules)", "categories": cats,
            "status_if_audit_pass": S.STATUS_VERIFIED if cats["A_SIGNAL_QUALITY"]["verdict"] == "SUPPORTED"
            else S.STATUS_INCONCLUSIVE, "classification": S.RETRO_LABEL}


def reconciliation(df: pd.DataFrame, funnel_r: Mapping[str, Any], inp: Mapping[str, Any]) -> Dict[str, Any]:
    with localcontext() as ctx:
        ctx.prec = 60
        gross = sum(Decimal(t["gross_r"]) for t in inp["ledger"])
        cost = sum(Decimal(t["cost_r"]) for t in inp["ledger"])
        net = sum(Decimal(t["net_r"]) for t in inp["ledger"])
    e = econ(df)
    B = S.BASELINE
    checks = {
        "candidates_total": len(inp["cands"]) == B["candidates_total"],
        "development": sum(1 for c in inp["cands"] if c["partition"] == "DEVELOPMENT") == B["development"],
        "holdout": len(inp["holdout_ids"]) == B["holdout_sealed"],
        "executed": len(df) == B["executed"],
        "gross_r": abs(float(gross) - B["gross_r"]) < S.TOL["r"], "cost_r": abs(float(cost) - B["cost_r"]) < S.TOL["r"],
        "net_r": abs(float(net) - B["net_r"]) < S.TOL["r"],
        "net_identity": abs(float(gross - cost - net)) < 1e-9,
        "expectancy": abs(e["net_mean"] - B["expectancy_r"]) < S.TOL["ratio"] * 10,
        "profit_factor": abs(e["profit_factor"] - B["profit_factor"]) < S.TOL["ratio"],
        "max_drawdown": abs(e["max_drawdown_r"] - B["max_drawdown_r"]) < S.TOL["r"],
        "win_rate": abs(e["win_rate"] - B["win_rate"]) < S.TOL["ratio"],
        "dispositions": funnel_r["dispositions_match_baseline"],
        "counterfactuals": len(inp["cf"]) == B["counterfactuals"],
        "jnj_quarantined": S.JNJ_QUARANTINED_ID in set(inp["quality"]["quarantined_candidate_ids"]),
    }
    return {"checks": checks, "ok": all(checks.values()),
            "values": {"gross_r": str(gross), "cost_r": str(cost), "net_r": str(net), **{k: e[k] for k in (
                "net_mean", "profit_factor", "max_drawdown_r", "win_rate")}}}


# ============================================================================================== orchestration
def run_all(inp: Mapping[str, Any], pre: Mapping[str, Any]) -> Dict[str, Any]:
    cmap = {c["candidate_id"]: c for c in inp["cands"]}
    cctx = candidate_frame(inp)
    df = trade_frame(inp)
    clean = df[~df["quarantined"]].reset_index(drop=True)
    fun = funnel(inp, cctx)
    recon = reconciliation(df, fun, inp)
    st = statistics(clean, df)
    cost = execution_cost(df, clean)
    cfd = counterfactuals(inp, st["T0_overall_clean"]["net_r"]["ci95"])
    fd = folds(df, inp)
    sym_csv, sym_meta = symbol_csv(df, cctx, inp)
    diag = diagnosis(st, cost, cfd, recon, fd)
    st_out = {**st, "reconciliation": recon, "diagnosis": diag,
              "quality_exclusion": {"executed": len(df), "clean": len(clean),
                                    "quarantined_executed_ids": sorted(df.loc[df.quarantined, "candidate_id"]),
                                    "jnj_in_executed": S.JNJ_QUARANTINED_ID in set(df.candidate_id),
                                    "jnj_in_clean": S.JNJ_QUARANTINED_ID in set(clean.candidate_id)},
              "window_feature_join": {"clean_rows": len(clean),
                                      "with_phase31_features": int(clean["stop_atr"].notna().sum())}}
    J = {
        "candidate_funnel_v1/candidate_funnel_report.json": fun,
        "candidate_funnel_v1/setup_quality_report.json": setup_quality(df, clean),
        "primary_trade_diagnostics_v1/bos_choch_diagnostics.json": bos_choch(df, clean),
        "primary_trade_diagnostics_v1/displacement_diagnostics.json": {**displacement(clean), "htf_regime": htf(clean)},
        "primary_trade_diagnostics_v1/liquidity_reclaim_diagnostics.json": liquidity(df, clean, cmap),
        "primary_trade_diagnostics_v1/risk_geometry_diagnostics.json": risk_geometry(clean),
        "primary_trade_diagnostics_v1/execution_cost_diagnostics.json": cost,
        "primary_trade_diagnostics_v1/exit_outcome_diagnostics.json": exits(df, clean, inp["state_summary"]),
        "counterfactual_diagnostics_v1/counterfactual_diagnostics.json": cfd,
        "symbol_year_fold_analysis_v1/year_performance_diagnostics.json": years(df, clean, cctx),
        "symbol_year_fold_analysis_v1/walk_forward_diagnostics.json": fd,
        "symbol_year_fold_analysis_v1/signal_concentration_report.json": {**concentration(df, clean), **sym_meta},
        "statistical_analysis_v1/statistical_robustness_report.json": st_out,
    }
    summary = {"reconciliation_ok": recon["ok"], "family_size": st["family_size"],
               "bh_significant": st_out["bh_significant"], "diagnosis": {k: v.get("verdict") for k, v in
                                                                        diag["categories"].items()},
               "status_if_audit_pass": diag["status_if_audit_pass"], "T0": st["T0_overall_clean"],
               "fold_problems": fd["problems"]}
    return {"json": J, "text": {"symbol_year_fold_analysis_v1/symbol_performance_diagnostics.csv": sym_csv},
            "summary": summary, "frames": {"trades": df, "clean": clean, "candidates": cctx}}

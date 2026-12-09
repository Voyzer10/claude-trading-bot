"""Phase 3.1 pre-registered feature research contract (written and hashed before any outcome association).

Window W of a candidate = the scanner_v6 decision-time input exactly: REGULAR 5m bars from ``source_5m.window_first``
through the decision bar (bar end == decision_ts), i.e. up to 4 prior regular sessions + the current session (<= 390
bars). The reconstruction is accepted only if its row count equals ``source_5m.window_rows`` and its
``rows_sha256`` equals the candidate's ``input_snapshot_sha256``. Nothing outside W is read for a feature.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

REPO = Path(__file__).resolve().parents[2]
OUT_DIR = Path("local_market_data/phase3_feature_research_v1")
P2_DIR = Path("local_market_data/phase2_simulation_v1/full_universe")
P3_DIR = Path("local_market_data/phase3_offline_v1")
P3_RUN = P3_DIR / "runs/20261204T122713Z"
P3_INVENTORY_SHA256 = "34811fec79689cbf10cd4f79164ee4e693f04266f6a499c4ca159758ce80049f"
P3_DATASET_SHA256 = "0f5826c0fc7b8bd6ea08f7d7c5e350bcf091a0c4c63cb4a74e97c436ae503916"
P3_FEATURES_V1_SCHEMA = "v6-decision-snapshot-numeric-features-1.0.0"

RESEARCH_ID = "v6-decision-time-feature-research-v1"
FEATURE_SCHEMA_VERSION = "v6-decision-time-features-2.0.0-research"
PREREG_VERSION = "phase3.1-feature-research-prereg-v1"
SEED = 20261204
N_BOOT = 1000
N_PERM = 2000
BH_Q = 0.10
MI_BINS = 10
ATR_N = 14
SESSION_BARS = 78
HISTORY_SESSIONS = 4
MAX_VISIBLE_BARS = (HISTORY_SESSIONS + 1) * SESSION_BARS
EXPLORATORY_LABEL = "EXPLORATORY — PREVIOUSLY OBSERVED OOS PERIODS"
HOLDOUT_LABEL = "SEALED — NO OUTCOME ACCESS"

# --------------------------------------------------------------------------------------------- new feature registry
# Notation: W bars b_0..b_k (b_k = decision bar), close c, open o, high h, low l, volume v; TR_i = max(h_i,c_{i-1}) -
# min(l_i,c_{i-1}) using only consecutive bars of the same session (first bar of a session: h_i - l_i); ATR =
# mean(TR over the last 14 bars of W); s = +1 long / -1 short; E/SL/TP = proposed entry / stop / target; current
# session = bars of the decision trading date in W. A feature needing more bars than W holds is NaN (UNAVAILABLE).
NEW_FEATURES: Tuple[Dict[str, Any], ...] = (
    # A. regime
    {"id": "A1", "name": "atr14_bps", "family": "A_regime", "formula": "ATR / c_k x 1e4", "units": "bps", "min_bars": 15,
     "hypothesis": "volatility level changes the cost burden and stop survival", "expected": "ambiguous"},
    {"id": "A2", "name": "atr_pct_rank_window", "family": "A_regime", "units": "fraction [0,1]", "min_bars": 64,
     "formula": "share of the ATR(14) values at every bar j of W with >= 14 prior TRs (j <= k) that are <= ATR at k",
     "hypothesis": "relative volatility expansion/compression vs the visible history", "expected": "ambiguous"},
    {"id": "A3", "name": "vol_ratio_6_78", "family": "A_regime", "formula": "mean(TR last 6) / mean(TR last 78)",
     "units": "ratio", "min_bars": 78, "hypothesis": "short-term volatility expansion", "expected": "ambiguous"},
    {"id": "A4", "name": "efficiency_ratio_24", "family": "A_regime", "units": "fraction [0,1]", "min_bars": 25,
     "formula": "|c_k - c_{k-24}| / sum_{i=k-23..k} |c_i - c_{i-1}| (NaN if denominator 0)",
     "hypothesis": "directional persistence vs chop", "expected": "ambiguous"},
    {"id": "A5", "name": "trend_slope_atr_78_signed", "family": "A_regime", "units": "ATR", "min_bars": 78,
     "formula": "s x OLS slope of c over the last 78 bars x 78 / ATR",
     "hypothesis": "trades with the prevailing trend fare better", "expected": "positive"},
    # B. multi-timeframe (completed buckets only)
    {"id": "B1", "name": "htf15_ret_atr_signed", "family": "B_mtf", "units": "ATR", "min_bars": "5 completed 15m buckets",
     "formula": "s x (C15[-1] - C15[-5]) / ATR; 15m buckets = 3 consecutive 5m bars from 09:30 ET of one session, "
                "complete (3 bars present) and ended at or before decision_ts; C15 = close of the bucket's last bar",
     "hypothesis": "15m direction aligned with the trade helps", "expected": "positive"},
    {"id": "B2", "name": "htf1h_ret_atr_signed", "family": "B_mtf", "units": "ATR", "min_bars": "4 completed 1h buckets",
     "formula": "s x (C60[-1] - C60[-4]) / ATR; 1h buckets = 12 consecutive 5m bars from 09:30 ET (last bucket of the "
                "day 15:30-16:00 = 6 bars counts as complete only if all 6 present), ended at or before decision_ts",
     "hypothesis": "1h direction aligned with the trade helps", "expected": "positive"},
    # C. structure quality
    {"id": "C1", "name": "displacement_atr_6", "family": "C_structure", "units": "ATR", "min_bars": 15,
     "formula": "max_{i=k-5..k} |c_i - o_i| / ATR", "hypothesis": "strong displacement confirms intent",
     "expected": "positive"},
    {"id": "C2", "name": "decision_body_frac", "family": "C_structure", "units": "fraction [0,1]", "min_bars": 1,
     "formula": "|c_k - o_k| / (h_k - l_k) (NaN if h_k == l_k)", "hypothesis": "decisive confirmation bar",
     "expected": "positive"},
    {"id": "C3", "name": "compression_12_atr", "family": "C_structure", "units": "ATR", "min_bars": 15,
     "formula": "(max h - min l over the last 12 bars) / ATR", "hypothesis": "pre-signal compression vs expansion",
     "expected": "ambiguous"},
    # D. liquidity / sweep
    {"id": "D1", "name": "sweep_range_atr", "family": "D_liquidity", "units": "ATR", "min_bars": 15,
     "formula": "(sweep_high - sweep_low) / ATR", "hypothesis": "sweep magnitude in volatility units",
     "expected": "ambiguous"},
    {"id": "D2", "name": "reclaim_atr", "family": "D_liquidity", "units": "ATR", "min_bars": 15,
     "formula": "long: (c_k - sweep_low) / ATR; short: (sweep_high - c_k) / ATR", "hypothesis": "reclaim strength",
     "expected": "ambiguous"},
    {"id": "D3", "name": "session_range_pos_signed", "family": "D_liquidity", "units": "fraction [0,1]", "min_bars": 2,
     "formula": "p = (c_k - min l_session) / (max h_session - min l_session); long p, short 1 - p (NaN if range 0)",
     "hypothesis": "entries stretched in the trade direction have less room", "expected": "negative"},
    {"id": "D4", "name": "stop_side_pool_dist_atr", "family": "D_liquidity", "units": "ATR", "min_bars": 15,
     "formula": "min |E - p| over ACTIVE pools on the stop side (long: SSL below E; short: BSL above E) / ATR; NaN if none",
     "hypothesis": "resting liquidity near the stop attracts stop runs", "expected": "positive"},
    # E. volatility-normalised risk geometry
    {"id": "E1", "name": "stop_atr", "family": "E_geometry", "units": "ATR", "min_bars": 15, "formula": "|E - SL| / ATR",
     "hypothesis": "stops inside noise are hit more often", "expected": "positive"},
    {"id": "E2", "name": "target_atr", "family": "E_geometry", "units": "ATR", "min_bars": 15, "formula": "|TP - E| / ATR",
     "hypothesis": "distant targets are reached less often", "expected": "negative"},
    {"id": "E3", "name": "session_range_over_risk", "family": "E_geometry", "units": "ratio", "min_bars": 2,
     "formula": "(max h_session - min l_session) / |E - SL|", "hypothesis": "path noise relative to risk",
     "expected": "negative"},
    # F. session / temporal
    {"id": "F1", "name": "opening_range_pos_signed", "family": "F_session", "units": "fraction", "min_bars": 7,
     "formula": "OR = first 6 bars of the current session (all 6 present, decision after them); p = (c_k - OR_low) / "
                "(OR_high - OR_low); long p, short 1 - p; NaN if not available or range 0",
     "hypothesis": "location vs opening range", "expected": "ambiguous"},
    {"id": "F2", "name": "intraday_ret_atr_signed", "family": "F_session", "units": "ATR", "min_bars": 15,
     "formula": "s x (c_k - o_first_session_bar) / ATR", "hypothesis": "trading with the day's move",
     "expected": "ambiguous"},
    # G. volume / participation
    {"id": "G1", "name": "rel_volume_decision_bar", "family": "G_volume", "units": "ratio", "min_bars": "2 prior sessions",
     "formula": "v_k / median(v of the same ET bar slot in the prior sessions of W); NaN if < 2 prior slots or median 0",
     "hypothesis": "participation behind the signal", "expected": "positive"},
    {"id": "G2", "name": "rel_volume_6", "family": "G_volume", "units": "ratio", "min_bars": "2 prior sessions",
     "formula": "sum v over the last 6 bars / mean over prior sessions of W of the sum of v over the same 6 ET slots "
                "(a prior session counts only if all 6 slots are present); NaN if < 2 such sessions or denominator 0",
     "hypothesis": "recent relative volume", "expected": "positive"},
    {"id": "G3", "name": "volume_trend_log_6", "family": "G_volume", "units": "log ratio", "min_bars": 12,
     "formula": "ln(sum v last 6 / sum v of the 6 bars before); NaN if either sum is 0",
     "hypothesis": "rising participation into the signal", "expected": "positive"},
    {"id": "G4", "name": "directional_volume_12_signed", "family": "G_volume", "units": "fraction [-1,1]", "min_bars": 12,
     "formula": "s x sum_{last 12} v_i sign(c_i - o_i) / sum_{last 12} v_i; NaN if volume sum 0",
     "hypothesis": "volume agrees with the trade direction", "expected": "positive"},
)
NEW_FEATURE_NAMES: Tuple[str, ...] = tuple(f["name"] for f in NEW_FEATURES)

NOT_IMPLEMENTED = {
    "bars_since_bos / bars_since_choch / structure confirmation count / retest depth":
        "UNAVAILABLE: bos_id / choch_id encode a swing index whose semantics are not part of the documented snapshot "
        "contract; deriving them would require re-running scanner internals (would change the frozen pipeline)",
    "minutes_to_flat_1555": "REDUNDANT BY CONSTRUCTION: 15:55 ET - decision time is a linear function of the existing "
                            "minutes_since_open_et on every regular session",
    "day_of_week": "NOT IMPLEMENTED: no economic justification; risk of calendar memorisation",
    "higher-timeframe structure levels (15m/1h swing BOS)": "UNAVAILABLE: scanner_v6 runs on 5m only; an HTF structure "
                                                            "engine is not part of the verified pipeline",
    "quote spread / live slippage": "UNAVAILABLE: bars only (quote = UNAVAILABLE_BARS_ONLY); the static cost profile is "
                                    "already captured by log_est_cost_in_risk",
}

# --------------------------------------------------------------------------------------------- interactions (<= 5)
INTERACTIONS: Tuple[Dict[str, str], ...] = (
    {"id": "I1", "a": "stop_atr", "b": "atr_pct_rank_window",
     "hypothesis": "tight stops are worse when volatility is expanding (relative to visible history)"},
    {"id": "I2", "a": "htf1h_ret_atr_signed", "b": "efficiency_ratio_24",
     "hypothesis": "1h alignment matters more in persistent (efficient) markets"},
    {"id": "I3", "a": "sweep_range_atr", "b": "displacement_atr_6",
     "hypothesis": "a deep sweep followed by strong displacement marks a genuine reversal"},
    {"id": "I4", "a": "minutes_since_open_et", "b": "vol_ratio_6_78",
     "hypothesis": "late-session signals in expanding volatility have little room to work"},
    {"id": "I5", "a": "stop_atr", "b": "minutes_since_open_et",
     "hypothesis": "tight stops early in the session (opening noise) fail more often"},
)
INTERACTION_METHOD = ("median split of each feature (medians from the frozen feature matrix, label-free) -> 2x2 cells; "
                      "per cell n, TAKE rate, mean net R with day-cluster bootstrap 95% CI; interaction contrast = "
                      "(TAKE rate HH - HL) - (LH - LL) with day-cluster bootstrap CI; plus univariate AUC of the "
                      "product of centred ranks. Exploratory only.")

# --------------------------------------------------------------------------------------------- statistics / rules
STATISTICS = {
    "population": "the 979 labelled rows of v6-meta-label-full-universe-v1 (V1 dataset, hash-verified); no other rows",
    "univariate": "AUC (Mann-Whitney, ties = 0.5) of the raw feature for TAKE; reported with direction; Cliff's delta = "
                  "2 AUC - 1; medians / means by class; Spearman rho with net_R; PR-AUC (average precision) of the feature "
                  "oriented by its observed AUC direction (descriptive only)",
    "uncertainty": f"day-cluster bootstrap (clusters = trading_date, {N_BOOT} resamples, seed {SEED}) percentile 95% CI "
                   "for AUC and Spearman rho; IID intervals are not reported",
    "permutation": f"{N_PERM} day-cluster permutations: trading days are stratified by their row count and the "
                   "day-level label vectors are shuffled among days of the same size (keeps within-day label "
                   "correlation); two-sided p on |AUC - 0.5| with (1 + #extreme) / (1 + N); seed fixed",
    "mutual_information": f"plug-in MI (nats) between the feature quantile-binned into {MI_BINS} bins (bins from the "
                          "feature distribution, label-free) and the label; reported with the permutation null mean",
    "multiple_testing": f"Benjamini-Hochberg over ALL features tested (existing 17 + new 23) at q = {BH_Q}; interactions "
                        "corrected separately (5 tests)",
    "stability": "AUC direction per year 2020-2025 (years with >= 30 rows and both classes), per previously observed OOS "
                 "fold 0-5 (exploratory), per symbol (symbols with >= 15 rows); share agreeing with the pooled direction",
    "redundancy": "pairwise Pearson and Spearman over available pairs; flag |rho_s| >= 0.90; exact/affine equivalence "
                  "(|pearson| > 0.999); binned MI between features; winsorised (1%/99%) vs raw Spearman to check outlier "
                  "sensitivity",
}
CLASSIFICATION_RULES = {
    "D_REJECTED_UNAVAILABLE": "availability < 80% of rows, OR a verification/leakage problem, OR not implementable",
    "C_REDUNDANT_LOW_INFORMATION": "|Spearman| >= 0.90 with an existing V1 feature or an earlier-registered new feature, "
                                   "OR (BH q >= 0.10 AND cluster CI of AUC contains 0.5)",
    "A_RESEARCH_CANDIDATE": "not D/C, BH q < 0.10, cluster CI of AUC excludes 0.5, pooled direction agreed in >= 4 of the "
                            "evaluable years AND >= 4 of 6 previously observed folds",
    "B_CONDITIONAL_RESEARCH_CANDIDATE": "not D/C/A but (BH q < 0.10 OR cluster CI excludes 0.5), OR a supported "
                                        "interaction cell effect whose contrast CI excludes 0",
    "overall": "COMPLETE — FEATURE RESEARCH VERIFIED if at least one A; otherwise COMPLETE — NO ROBUST NEW PREDICTIVE "
               "FEATURE IDENTIFIED (an acceptable outcome)",
    "existing_features": "the 17 V1 features receive the same statistics; they are re-classified only for information",
}
GOVERNANCE = ["no model is fitted (no LR/LightGBM/CatBoost/trees/NN/calibration/threshold search)",
              "2026 holdout: " + HOLDOUT_LABEL, "all fold-level results are " + EXPLORATORY_LABEL,
              "feature matrix frozen and hashed before the label join; this pre-registration hashed before both",
              "no scanner / execution / cost change; no synthetic candle; no forward fill; missing -> NaN (UNAVAILABLE)",
              "amendments only as new numbered versions with a new hash and a documented reason"]


def canonical(o: Any) -> bytes:
    return json.dumps(o, sort_keys=True, separators=(",", ":"), default=str).encode()


def prereg_body() -> Dict[str, Any]:
    return {"version": PREREG_VERSION, "research_id": RESEARCH_ID, "feature_schema_version": FEATURE_SCHEMA_VERSION,
            "window_contract": "scanner_v6 input window (<= 4 prior sessions + current to the decision bar, <= "
                               f"{MAX_VISIBLE_BARS} bars), reconstruction verified by input_snapshot_sha256",
            "new_features": list(NEW_FEATURES), "not_implemented": NOT_IMPLEMENTED, "interactions": list(INTERACTIONS),
            "interaction_method": INTERACTION_METHOD, "statistics": STATISTICS, "classification": CLASSIFICATION_RULES,
            "governance": GOVERNANCE, "seed": SEED, "n_boot": N_BOOT, "n_perm": N_PERM, "bh_q": BH_Q,
            "missing_policy": "NaN = UNAVAILABLE; statistics use available rows only; no imputation in this research",
            "zero_negative_policy": "ratios with a zero denominator -> NaN; logs only of strictly positive ratios",
            "source_inputs": {"label_dataset_sha256": P3_DATASET_SHA256, "phase3_v1_inventory_sha256": P3_INVENTORY_SHA256}}


def prereg_sha256() -> str:
    return hashlib.sha256(canonical(prereg_body())).hexdigest()


def render_prereg_md() -> str:
    b = prereg_body()
    L: List[str] = [f"# Feature Research Pre-registration ({PREREG_VERSION})", "",
                    f"- Research id: `{RESEARCH_ID}`; feature schema `{FEATURE_SCHEMA_VERSION}`",
                    f"- Content SHA-256 (canonical JSON of the registered body): `{prereg_sha256()}`",
                    f"- Window contract: {b['window_contract']}", "", "## Hypotheses and feature definitions", "",
                    "| ID | Name | Family | Formula | Units | Min history | Expected | Hypothesis |",
                    "|---|---|---|---|---|---|---|---|"]
    for f in NEW_FEATURES:
        L.append(f"| {f['id']} | `{f['name']}` | {f['family']} | {f['formula']} | {f['units']} | {f['min_bars']} | "
                 f"{f['expected']} | {f['hypothesis']} |")
    L += ["", "Notation: " + "see ml_data/phase3_research/spec.py (ATR = mean TR over the last 14 bars of W; TR does not "
          "cross a session boundary; s = +1 long / -1 short).", "", "## Not implemented", ""]
    L += [f"- **{k}** — {v}" for k, v in NOT_IMPLEMENTED.items()]
    L += ["", "## Interactions (exactly 5)", ""] + [f"- {i['id']}: `{i['a']}` x `{i['b']}` — {i['hypothesis']}"
                                                    for i in INTERACTIONS]
    L += ["", f"Method: {INTERACTION_METHOD}", "", "## Statistics", ""] + [f"- **{k}**: {v}" for k, v in STATISTICS.items()]
    L += ["", "## Classification rules", ""] + [f"- **{k}**: {v}" for k, v in CLASSIFICATION_RULES.items()]
    L += ["", "## Governance", ""] + [f"- {g}" for g in GOVERNANCE]
    L += ["", f"Missing data: {b['missing_policy']}", f"Zero/negative: {b['zero_negative_policy']}", ""]
    return "\n".join(L)

"""Phase 3.3 constants, accepted baselines and the diagnostics pre-registration (frozen before any outcome association).

Every outcome-derived number produced by this package is RETROSPECTIVE — EXPLORATORY — PREVIOUSLY OBSERVED DATA. No
scanner, execution, cost, label or model code is changed; nothing is trained; the 2026 holdout stays sealed.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

REPO = Path(__file__).resolve().parents[2]
STUDY_ID = "phase3.3-v6-scanner-signal-quality-diagnostics-v1"
PREREG_VERSION = "v1"
OUT_DIR = Path("local_market_data/phase3_scanner_diagnostics_v1")
P2_DIR = Path("local_market_data/phase2_simulation_v1/full_universe")
P31_DIR = Path("local_market_data/phase3_feature_research_v1")
P32_DIR = Path("local_market_data/phase3_prospective_v1")
P31_SNAPSHOT = P31_DIR / "features_v1/feature_snapshot_v2.parquet"

RETRO_LABEL = "RETROSPECTIVE — EXPLORATORY — PREVIOUSLY OBSERVED DATA"
HOLDOUT_LABEL = "SEALED — COUNT ONLY — NO 2026 OUTCOME ACCESS"
STATUS_VERIFIED = "COMPLETE — SCANNER DIAGNOSTICS VERIFIED"
STATUS_INCONCLUSIVE = "COMPLETE — NO CONCLUSIVE SIGNAL-QUALITY DEFECT IDENTIFIED"
P32_CLOSURE_STATUS = "CLOSED BY OWNER — PROSPECTIVE COLLECTION NOT STARTED"

# ---------------------------------------------------------------------------------------------- accepted references
SCANNER_FINGERPRINT = "b1729d469eedf969712f7bc581fc1331902257cc980f83f49563219dc7813496"
SIMULATOR_VERSION = "phase2-candidate-sim-1.0.0"
COST_SHA256 = "f4b61240539580ae09b80a0c3935c10a3c045bb3b1cd8a97416e37591959c199"
EXEC_SPEC_SHA256 = "ec3a4da7c75fd2f5cc7386b990c497a23d590a0483a0baa9e7df7b1e39fa2825"
MLFLOW_PARENT = "3d44b6c048b2477186352b48221697a2"
MLFLOW_EXPERIMENT = "V6_Phase2_FullUniverse_ExecutionSimulation"
MLFLOW_URI = "http://127.0.0.1:5001"
P31_INVENTORY_SHA256 = "670b2879dd58f9c0885364f115ae1770a551cd0f79460d46fe6468fad21f24ba"
P32_INVENTORY_SHA256 = "1a4af41e7a142bef722bbfd0513473398cf58da9a7688499849c6798bf6f3982"
P32_PREREG_CONTENT_SHA256 = "d8c8af757b9f834cad7f709174be70e6663b0a93742cf740d3d0aef269961f7e"
JNJ_QUARANTINED_ID = "3c9b2ffcd080df6658e74b320545e027"
HOLDOUT_START = "2026-01-01"

BASELINE: Dict[str, Any] = {
    "candidates_total": 4276, "development": 3645, "holdout_sealed": 631, "executed": 985,
    "gross_r": -12.4015, "cost_r": 191.8216, "net_r": -204.2231, "expectancy_r": -0.20733, "profit_factor": 0.69964,
    "max_drawdown_r": 215.2659, "win_rate": 0.37665, "oos_net_r": -102.41, "oos_trades": 501,
    "outcome_states": {"POSITIVE": 282, "NEGATIVE": 531, "TIMEOUT": 171, "AMBIGUOUS": 1},
    "counterfactuals": 2551,
    "counterfactual_of": {"RR_BELOW_MIN_AT_ENTRY": 2523, "LEVEL_REVALIDATION_FAILED": 21,
                          "ADVERSE_GAP_EXCEEDS_MAX": 7},
    "dispositions": {"EXECUTABLE_CANDIDATE": 985, "RR_BELOW_MIN_AT_ENTRY": 2523, "FINAL_HOLDOUT_SEALED": 631,
                     "ENTRY_AT_OR_AFTER_FLAT_TIME": 53, "NO_NEXT_BAR_IN_SESSION": 48, "LEVEL_REVALIDATION_FAILED": 21,
                     "ADVERSE_GAP_EXCEEDS_MAX": 7, "INVALID_DATA": 7,
                     "CA_EVENT_COVERAGE_UNVERIFIED_PRE_2020_04_03": 1},
}
TOL = {"r": 1e-3, "ratio": 1e-4}

# ---------------------------------------------------------------------------------------------- statistics
SEED = 20261204
N_BOOT = 2000
BH_Q = 0.10
MIN_N_INFERENCE = 30            # groups / samples below this are DESCRIPTIVE ONLY (no CI, no p, no BH entry)
MIN_FOLD_N = 10                 # per-fold sign agreement computed only for folds with at least this many rows
CI_LEVEL = 0.95

# ---------------------------------------------------------------------------------------------- pre-registered groupings
SESSION_PHASES: Tuple[Tuple[str, int, int], ...] = (   # decision bar END time, minutes after 09:30 ET, [lo, hi)
    ("OPEN_0930_1030", 0, 60), ("MIDDAY_1030_1400", 60, 270), ("LATE_1400_1555", 270, 386))
RR_BUCKETS: Tuple[Tuple[str, float, float], ...] = (
    ("RR_1.0_1.5", 1.0, 1.5), ("RR_1.5_2.0", 1.5, 2.0), ("RR_2.0_3.0", 2.0, 3.0), ("RR_3.0_PLUS", 3.0, 1e9))
RISK_BPS_BUCKETS: Tuple[Tuple[str, float, float], ...] = (   # fixed a priori: cost is 4 bps of price per round trip
    ("RISK_LT_20BPS", 0.0, 20.0), ("RISK_20_40BPS", 20.0, 40.0), ("RISK_40_80BPS", 40.0, 80.0),
    ("RISK_GE_80BPS", 80.0, 1e9))
CATEGORICAL_DIMENSIONS = ("direction", "pattern_family", "session_phase", "year", "exchange", "rr_bucket",
                          "risk_bps_bucket", "setup_sweeps_bucket", "repeat_signal")
CONTINUOUS_DIAGNOSTICS: Tuple[Tuple[str, str, str], ...] = (
    # name, source, meaning
    ("rr_at_entry", "ledger", "R:R at the executable entry (execution rule input)"),
    ("log_risk_bps", "derived", "log1p(risk per share / entry x 1e4)"),
    ("stop_atr", "phase3.1 snapshot", "stop distance / ATR14 at decision (decision-time bars)"),
    ("reclaim_resid_stop", "derived", "rank residual of reclaim_atr after removing its rank-linear dependence on "
                                      "stop_atr (separates reclaim information from the R denominator)"),
    ("sweep_range_atr", "phase3.1 snapshot", "sweep candle range / ATR14"),
    ("displacement_atr_6", "phase3.1 snapshot", "largest |close-open| of the last 6 bars / ATR14"),
    ("decision_body_frac", "phase3.1 snapshot", "decision-bar |close-open| / (high-low)"),
    ("efficiency_ratio_24", "phase3.1 snapshot", "Kaufman efficiency of the last 24 closes"),
    ("htf15_ret_atr_signed", "phase3.1 snapshot", "side-signed return of the last 4 completed 15m buckets / ATR14"),
    ("htf1h_ret_atr_signed", "phase3.1 snapshot", "side-signed return of the last 3 completed 1h buckets / ATR14"),
    ("trend_slope_atr_78_signed", "phase3.1 snapshot", "side-signed OLS slope of the last 78 closes x 78 / ATR14"),
    ("atr_pct_rank_window", "phase3.1 snapshot", "ATR14 percentile rank inside the window"),
    ("choch_ref_age_bars", "derived (snapshot ids)", "decision index - CHoCH-broken swing index (window bars)"),
    ("bos_ref_age_bars", "derived (snapshot ids)", "decision index - BOS-broken swing index (window bars)"),
    ("minutes_since_sweep", "derived (snapshot)", "decision_ts - sweep_at in minutes"),
    ("pools_active", "snapshot", "active pools at decision"),
)
OUTCOMES = ("gross_r", "net_r")        # gross_r = signal quality (cost free); net_r = economics

GOVERNANCE = [
    "no change to scanner_v6, the bridge, BOS/CHoCH, sweep, displacement, entry, SL, TP, min R:R, forced-flat or costs",
    "no new SMC signal is invented and evaluated against old outcomes; no threshold is tuned for profitability",
    "no model trained (no LR retrain, no LightGBM / CatBoost / RF / NN); no online learning; no deployment; no order",
    "counterfactual (rejected) candidates are reported separately and never used as executed trades",
    "the 2026 holdout is count-only: no holdout outcome, ledger row or counterfactual is read",
    "the Phase 3.2 prospective collector is not started; historical Parquet / JSONL sources are read-only",
    "computationally intensive work runs sequentially; outputs are write-once",
]


def preregistration_body() -> Dict[str, Any]:
    return {
        "study_id": STUDY_ID, "preregistration_version": PREREG_VERSION,
        "classification": RETRO_LABEL, "holdout": HOLDOUT_LABEL,
        "question": "Why is V6 TAKE-ALL net negative? Separate signal quality (gross R, cost-free) from execution "
                    "economics (cost in R), data / measurement artefacts and funnel effects, using previously "
                    "observed development data only.",
        "accepted_references": {"scanner_fingerprint": SCANNER_FINGERPRINT, "simulator": SIMULATOR_VERSION,
                                "cost_sha256": COST_SHA256, "execution_spec_sha256": EXEC_SPEC_SHA256,
                                "mlflow_parent_run": MLFLOW_PARENT, "mlflow_experiment": MLFLOW_EXPERIMENT,
                                "phase31_inventory_sha256": P31_INVENTORY_SHA256,
                                "phase32_inventory_sha256": P32_INVENTORY_SHA256},
        "baseline_to_reconcile": BASELINE,
        "populations": {
            "ALL": "all 4,276 candidates; holdout candidates (decision >= 2026-01-01) enter as counts only",
            "DEV": "3,645 DEVELOPMENT candidates: funnel by disposition",
            "EXECUTED": "985 executed primary trades (POSITIVE / NEGATIVE / TIMEOUT / AMBIGUOUS): reconciliation and "
                        "economics totals",
            "CLEAN": "EXECUTED minus quality-quarantined candidate ids (candidate_quality_restrictions.json, includes "
                     "the JNJ quarantine " + JNJ_QUARANTINED_ID + "): the population of every inferential statistic",
            "COUNTERFACTUAL": "2,551 rejected-candidate counterfactuals (min_rr 0 / ignore the rejecting rule); "
                              "reported separately, never pooled with executed trades",
        },
        "outcomes": {"gross_r": "signal quality, cost-free (primary for category A)",
                     "net_r": "economics after the approved costs (category B)",
                     "cost_r": "cost in R = round-trip cost / risk per share (mechanical, depends on risk size)"},
        "window_features": "decision-time features are taken from the frozen Phase 3.1 snapshot (computed only from "
                           "the verified scanner input window; HTF buckets only when complete at decision time). No "
                           "new feature is engineered to search for profit; the snapshot ids not joinable are "
                           "reported as missing, never imputed.",
        "groupings": {"categorical_dimensions": list(CATEGORICAL_DIMENSIONS),
                      "session_phases_minutes_after_0930_et_of_decision_end": [list(x) for x in SESSION_PHASES],
                      "rr_buckets": [list(x) for x in RR_BUCKETS],
                      "risk_bps_buckets": [list(x) for x in RISK_BPS_BUCKETS],
                      "pattern_family": "phase3.spec PATTERN_FAMILIES (ENGULFING / HAMMER / DOJI / STAR)",
                      "setup_sweeps_bucket": "feature_snapshot.raw_counts.setup_sweeps: 1 vs >=2",
                      "repeat_signal": "1 if another DEV candidate of the same symbol and side exists with decision "
                                       "within the previous 60 minutes of the same trading date, else 0"},
        "continuous_diagnostics": [{"name": a, "source": b, "meaning": c} for a, b, c in CONTINUOUS_DIAGNOSTICS],
        "tests": {
            "T0_overall": "mean gross_r and mean net_r of CLEAN with day-cluster bootstrap CI (reported, not in the "
                          "BH family)",
            "F1_group_contrast": "for every group with n >= %d in every categorical dimension and for each outcome in "
                                 "(gross_r, net_r): delta = mean(group) - mean(rest of CLEAN); day-cluster bootstrap "
                                 "CI and two-sided bootstrap p = min(1, 2 x min(P(d*<=0), P(d*>=0)))" % MIN_N_INFERENCE,
            "F2_rank_association": "for every continuous diagnostic with n >= %d non-missing and each outcome: "
                                   "Spearman rho, day-cluster bootstrap CI and p as above" % MIN_N_INFERENCE,
            "multiple_comparison": "F1 and F2 together form ONE Benjamini-Hochberg family at q = %.2f" % BH_Q,
            "stability": "every BH-significant result is re-computed per walk-forward test fold (folds with n >= %d) "
                         "and per year; sign agreement is reported" % MIN_FOLD_N,
            "small_samples": "groups with n < %d: counts and sums only, labelled DESCRIPTIVE_ONLY" % MIN_N_INFERENCE,
            "resampling": "clusters = trading_date; %d resamples; numpy default_rng(%d); percentile %.0f%% CI"
                          % (N_BOOT, SEED, CI_LEVEL * 100),
        },
        "diagnosis_rules": {
            "A_SIGNAL_QUALITY": "SUPPORTED if the CLEAN gross_r mean CI upper bound is below the CLEAN mean cost_r "
                                "(the signal's gross edge cannot pay the approved cost even at its upper bound) OR a "
                                "BH-significant gross_r result agrees in sign in >= 4 of the eligible folds",
            "B_EXECUTION_ECONOMICS": "SUPPORTED if mean cost_r > |mean gross_r| and cost_r rises monotonically "
                                     "across the a-priori risk_bps buckets",
            "C_DATA_MEASUREMENT": "SUPPORTED if reconciliation, independent recomputation or quality exclusion "
                                  "changes a headline number by more than the tolerance; else NOT SUPPORTED",
            "D_FUNNEL": "SUPPORTED if the RR_BELOW_MIN counterfactual net mean CI lies entirely above the executed "
                        "CLEAN net mean CI (the min-R:R filter would be removing better signals); reported as "
                        "a funnel observation otherwise",
            "E_INCONCLUSIVE": "any category with insufficient evidence under the rules above",
            "final_status": STATUS_VERIFIED + " if the independent audit is PASS and A is SUPPORTED; otherwise "
                            + STATUS_INCONCLUSIVE + " (audit PASS still required)",
        },
        "prior_knowledge_disclosure": "Known before this registration (task baseline and earlier phases): pooled "
                                      "gross -12.40R, cost 191.82R, net -204.22R over 985 trades; Phase 3.1 "
                                      "associations (log_signal_rr AUC 0.426; reclaim_atr ~ stop_atr rho 0.992). "
                                      "The first clause of rule A therefore confirms a known aggregate with an "
                                      "uncertainty interval; it is not a new discovery. No group-level, fold-level or "
                                      "counterfactual association of this study has been computed before this freeze.",
        "recommendations_policy": "proposals only; no scanner, execution, cost or threshold change is made or "
                                  "evaluated against these outcomes",
        "governance": GOVERNANCE,
    }


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")


def prereg_sha256(body: Optional[Mapping[str, Any]] = None) -> str:
    return hashlib.sha256(canonical(body if body is not None else preregistration_body())).hexdigest()


def render_prereg_md(body: Mapping[str, Any], sha: str, frozen_utc: str) -> str:
    L: List[str] = ["# SCANNER DIAGNOSTICS PRE-REGISTRATION v1", "",
                    f"- Study `{body['study_id']}`; content SHA-256 `{sha}`; frozen `{frozen_utc}`",
                    f"- Classification of every outcome result: **{RETRO_LABEL}**",
                    f"- Holdout: {HOLDOUT_LABEL}", "", "## Question", "", body["question"], "",
                    "## Populations", ""]
    L += [f"- **{k}**: {v}" for k, v in body["populations"].items()]
    L += ["", "## Outcomes", ""] + [f"- `{k}`: {v}" for k, v in body["outcomes"].items()]
    L += ["", "## Window features", "", body["window_features"], "", "## Groupings", ""]
    L += [f"- `{k}`: {v}" for k, v in body["groupings"].items()]
    L += ["", "## Continuous diagnostics", ""]
    L += [f"- `{d['name']}` ({d['source']}): {d['meaning']}" for d in body["continuous_diagnostics"]]
    L += ["", "## Tests", ""] + [f"- **{k}**: {v}" for k, v in body["tests"].items()]
    L += ["", "## Diagnosis rules (fixed before any association)", ""]
    L += [f"- **{k}**: {v}" for k, v in body["diagnosis_rules"].items()]
    L += ["", "## Prior knowledge disclosure", "", body["prior_knowledge_disclosure"]]
    L += ["", "## Governance", ""] + [f"- {g}" for g in body["governance"]]
    L += ["", f"Recommendations: {body['recommendations_policy']}.", ""]
    return "\n".join(L)

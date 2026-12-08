"""Pre-registered Phase 3 contract: sources, label contract, feature schema, sample / selection / acceptance policy.

Everything a fold decision depends on is fixed here BEFORE any model is fitted and is hashed into every output
(``preregistration_sha256``). Nothing in this module reads data.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Tuple

REPO = Path(__file__).resolve().parents[2]
P2_DIR = Path("local_market_data/phase2_simulation_v1/full_universe")
P2C1_FINAL_AUDIT = Path("local_market_data/phase2_simulation_v1/cohort1/final_audit_v1")
OUT_DIR = Path("local_market_data/phase3_offline_v1")

# ------------------------------------------------------------------------------------------- versions / ids
PHASE3_VERSION = "phase3-offline-metalabel-v1"
LABEL_CONTRACT_VERSION = "v6_binary_meta_label_net_r_v1.0.0"
DATASET_ID = "v6-meta-label-full-universe-v1"
FEATURE_SCHEMA_VERSION = "v6-decision-snapshot-numeric-features-1.0.0"
EXPERIMENT = "V6_Phase3_Offline_MetaLabel_V1"

# ------------------------------------------------------------------------------------------- accepted sources
P2_PARENT_RUN_ID = "3d44b6c048b2477186352b48221697a2"
P2_EXPERIMENT = "V6_Phase2_FullUniverse_ExecutionSimulation"
P2_SIM_MANIFEST_SHA256 = "ab24b192ed91035a67f842b5e4f3e304cf99ed6dd96c2fbea63d2dfbe064605c"
P2_INPUT_CONTENT_SHA256 = "ca66b4c2c57c9d9305356400ec537ad96ca4c0296d898cc53a50f9152bd03c40"
P2_REGISTRY_SHA256 = "10441982a33d6375878e7b39adaf22a870c48819e09e1489fcf0f75f0cca1f25"
P2_INPUT_RELEASE_ID = "phase2-sim-input-full-universe-v1"
COST_PROFILE_SHA256 = "f4b61240539580ae09b80a0c3935c10a3c045bb3b1cd8a97416e37591959c199"
SCANNER_VERSION = "scanner_v6@b1729d469eedf969"
SIMULATOR_VERSION = "phase2-candidate-sim-1.0.0"
EXECUTION_CONTRACT_VERSION = "Phase 0 label/execution 1.0.0 (phase2-continuous-net-r-1.0.0)"
COHORT1_FROZEN = {  # accepted Cohort 1 final audit (must stay byte-identical)
    "PHASE2_COHORT1_FINAL_AUDIT_REPORT.md": "f4ab61723d005af8b70e8116d1bfc759ec24eea66dcefcf52dff3dcfe414b52a",
    "phase2_cohort1_final_audit_manifest.json": "4f213acc857c04371f7e6f39104eb1193f24109ee8d5a74bc96f255f2d6ffa67",
}
JNJ_QUARANTINED_ID = "3c9b2ffcd080df6658e74b320545e027"
HOLDOUT_START_UTC = "2026-01-01T00:00:00+00:00"
HOLDOUT_POLICY = "SEALED_COUNT_ONLY"

# ------------------------------------------------------------------------------------------- label contract
PRIMARY_SOURCE = "SIMULATED_HISTORICAL_SCANNER_CANDIDATE"
RESOLVED_STATES = ("POSITIVE", "NEGATIVE", "TIMEOUT")          # labelled by net_R (TIMEOUT included)
UNLABELED_STATES = ("AMBIGUOUS", "INVALID_DATA", "RIGHT_CENSORED")
COST_RATE_PER_FILL_SIDE_TOTAL = "0.0002"                       # (entry + exit) x 0.0002 per share
R_TOLERANCE = "1e-24"                                          # ledger R fields are rounded to 28 significant digits

# ------------------------------------------------------------------------------------------- feature schema
# Decision-time numerical features derived ONLY from the scanner candidate record (feature_snapshot, proposed levels,
# active pools snapshot, decision timestamp). No symbol identifier, no outcome field, no executable-entry field.
PATTERN_FAMILIES = {  # scanner_v6/entry/candlesticks.py PATTERN_TYPES grouped by candle family; ENGULFING = reference
    "ENGULFING": "ENGULFING",
    "HAMMER_HANGING_MAN": "HAMMER", "INVERTED_HAMMER": "HAMMER", "SHOOTING_STAR": "HAMMER",
    "CLASSIC_DOJI": "DOJI", "GRAVESTONE_DOJI": "DOJI", "LONG_LEGGED_DOJI": "DOJI", "DRAGONFLY_DOJI": "DOJI",
    "MORNING_STAR": "STAR", "EVENING_STAR": "STAR",
}
FEATURES: Tuple[Tuple[str, str], ...] = (
    ("log_signal_rr", "log1p(feature_snapshot.rr): scanner R:R at the signal (proposed entry, stop, target)"),
    ("log_risk_bps", "log1p(|proposed_entry - stop_loss| / proposed_entry x 1e4)"),
    ("log_reward_bps", "log1p(|take_profit - proposed_entry| / proposed_entry x 1e4)"),
    ("log_est_cost_in_risk", "log1p(proposed_entry x 2 x 0.0002 / |proposed_entry - stop_loss|): pre-trade cost "
                             "estimate in R (approved cost formula, both fills at the proposed entry)"),
    ("pools_active", "feature_snapshot.pools_active"),
    ("pools_total", "feature_snapshot.pools_total"),
    ("raw_patterns", "feature_snapshot.raw_counts.raw_patterns"),
    ("raw_sweeps", "feature_snapshot.raw_counts.raw_sweeps"),
    ("setup_sweeps", "feature_snapshot.raw_counts.setup_sweeps"),
    ("log_minutes_since_sweep", "log1p((decision_ts - feature_snapshot.sweep_at) in minutes)"),
    ("log_minutes_since_pattern", "log1p((decision_ts - feature_snapshot.pattern_at) in minutes)"),
    ("log_sweep_range_bps", "log1p((sweep_high - sweep_low) / proposed_entry x 1e4)"),
    ("minutes_since_open_et", "decision time in America/New_York minus 09:30"),
    ("is_long", "1 if side == long else 0"),
    ("pattern_family_hammer", "1 if pattern_type in the HAMMER family"),
    ("pattern_family_doji", "1 if pattern_type in the DOJI family"),
    ("pattern_family_star", "1 if pattern_type in the STAR family"),
)
# Schema decisions taken from feature distributions only (no label or outcome was used), before any model fit:
FEATURE_DESIGN_NOTES = {
    "dropped_obstacle_pools": "active pools strictly between proposed entry and target: constant 0 on all labelled "
                              "development rows (scanner_v6 targets the nearest pool), so it carries no information",
    "log1p_transform": "R:R, risk/reward/sweep-range bps, cost-in-risk and minutes-since features are heavy-tailed "
                       "(e.g. minutes since sweep 15..5400); log1p keeps the linear model well conditioned",
    "not_used": "symbol / instrument identifiers (memorisation), exchange, bos/choch/pool id strings (index semantics "
                "not part of the documented snapshot contract), executable-entry and every ledger/outcome field",
    "higher_timeframes": "scanner_v6 consumes 5m bars only (context_15m/1h = NOT_USED_BY_SCANNER_V6)",
    "visibility": "scanner_v6 window = previous 4 regular sessions + current session up to the decision bar "
                  "(<= 390 bars); the prompt's 200-bar profile is not the scanner_v6 contract",
}
FEATURE_NAMES: Tuple[str, ...] = tuple(n for n, _ in FEATURES)
PROHIBITED_FEATURE_TOKENS = ("net_r", "gross_r", "cost_r", "exit", "outcome", "label", "meta_label", "mae", "mfe",
                             "bars_held", "holding", "executable", "revalidation", "adverse_gap", "rr_at_entry",
                             "entry_price", "symbol", "candidate_id", "instrument")

# ------------------------------------------------------------------------------------------- model + policies
RANDOM_SEED = 0
SOLVER = "lbfgs"
PENALTY = "l2"
MAX_ITER = 5000
C_GRID = (0.01, 0.1, 1.0, 10.0)
CLASS_WEIGHTS = (None, "balanced")
THRESHOLD_GRID = (0.40, 0.45, 0.50, 0.55, 0.60, 0.65, 0.70)
BASELINE_THRESHOLD = 0.50
PREPROCESSING = {"imputer": "SimpleImputer(strategy=median, keep_empty_features=True) fitted on the fold's train rows",
                 "scaler": "StandardScaler fitted on the fold's train rows",
                 "missingness": "missing numeric feature -> train median; no missing-indicator columns"}

SAMPLE_POLICY = {
    "dataset_min_rows": 500, "dataset_min_minority": 150,
    "train_min_rows": 200, "train_min_per_class": 60, "train_min_minority_per_feature": 3,
    "val_min_rows": 50, "val_min_per_class": 15,
    "test_min_rows": 50, "test_min_per_class_for_classification_metrics": 10,
    "rule": "a fold is trained only if train and validation pass; otherwise INSUFFICIENT_SAMPLE (fold kept, no model). "
            "The dataset gate passes only if the dataset minimums hold and at least 4 of 6 folds pass.",
    "min_folds_passing": 4,
}
SELECTION_POLICY = {
    "step1_model": "among the 8 (C x class_weight) configurations that converge, minimise validation log loss; "
                   "ties -> smaller C, then class_weight None before balanced",
    "step2_threshold": "on validation only, over THRESHOLD_GRID: eligible thresholds select >= max(15, 20% of "
                       "validation rows); choose the eligible threshold with the highest validation net R "
                       "(ties -> higher threshold). It is defensible only if its validation net expectancy exceeds "
                       "the validation TAKE-ALL net expectancy; otherwise the fixed 0.50 baseline is kept "
                       "(THRESHOLD_FALLBACK_0_50).",
    "min_selected_abs": 15, "min_selected_frac": 0.20,
    "freeze": "the chosen pipeline and threshold are written (write-once) before the fold's test window is scored",
    "refit": "none: the model fitted on the train partition is the model scored on validation and test",
}
ACCEPTANCE_POLICY = {
    "status_if_pass": "RESEARCH MODEL — PROMISING (NOT PRODUCTION-READY)",
    "status_if_fail": "RESEARCH MODEL — NOT ACCEPTED",
    "proposed_preregistered_criteria_for_owner_review": {
        "oos_net_r_positive": "combined OOS net R of model-selected trades > 0",
        "oos_net_expectancy_positive": "combined OOS net expectancy > 0",
        "oos_profit_factor_gt_1": "combined OOS profit factor > 1",
        "beats_matched_take_all": "combined OOS net R > matched TAKE-ALL net R on the same labelled test rows",
        "fold_consistency": "net R > 0 in at least 4 of the evaluated folds",
        "min_selected_trades": "at least 100 selected OOS trades",
        "not_single_symbol_driven": "no single symbol contributes more than 25% of the positive selected net R",
        "no_integrity_failure": "leakage, data-quality and holdout checks all pass",
    },
}
LIGHTGBM_POLICY = ("not trained unless: sample gate passes, six-fold LR complete, feature/leakage audits pass, and "
                   "there is documented evidence of nonlinear signal not captured by LR; requires a separate decision")


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode()


def preregistration() -> Dict[str, Any]:
    body = {
        "phase3_version": PHASE3_VERSION, "label_contract_version": LABEL_CONTRACT_VERSION, "dataset_id": DATASET_ID,
        "feature_schema_version": FEATURE_SCHEMA_VERSION, "features": [list(f) for f in FEATURES],
        "pattern_families": PATTERN_FAMILIES, "feature_design_notes": FEATURE_DESIGN_NOTES, "random_seed": RANDOM_SEED, "solver": SOLVER, "penalty": PENALTY,
        "max_iter": MAX_ITER, "c_grid": list(C_GRID), "class_weights": [str(c) for c in CLASS_WEIGHTS],
        "threshold_grid": list(THRESHOLD_GRID), "baseline_threshold": BASELINE_THRESHOLD,
        "preprocessing": PREPROCESSING, "sample_policy": SAMPLE_POLICY, "selection_policy": SELECTION_POLICY,
        "acceptance_policy": ACCEPTANCE_POLICY, "lightgbm_policy": LIGHTGBM_POLICY, "holdout_policy": HOLDOUT_POLICY,
        "fold_source": "Phase 2 Full Universe walk_forward_v1 windows (re-derived and compared, never invented)",
    }
    return {**body, "preregistration_sha256": hashlib.sha256(canonical(body)).hexdigest()}

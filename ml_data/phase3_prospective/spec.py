"""Frozen protocol constants for Phase 3.2 (prospective confirmation of three Phase 3.1 conditional features).

Everything that decides a result is a constant here and is copied into the hashed pre-registration body at freeze
time. Runtime facts (freeze timestamp, collection start, source hashes, power analysis) are added at freeze time and
are part of the same hash. After the freeze nothing in this module may change: ``run.verify_frozen`` compares the
code fingerprint recorded in the pre-registration with the current files and refuses to collect or analyse on drift.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Tuple

REPO = Path(__file__).resolve().parents[2]
OUT_DIR = Path("local_market_data/phase3_prospective_v1")
P31_DIR = Path("local_market_data/phase3_feature_research_v1")
P31_INVENTORY_SHA256 = "670b2879dd58f9c0885364f115ae1770a551cd0f79460d46fe6468fad21f24ba"
P31_PREREG_CONTENT_SHA256 = "bf39b3985d5ea915423f535791006df4d1d76342d67b29167ccd05d2157338ab"
P31_SNAPSHOT_SHA256 = "97954aec10d08b81c39c550f99cb4f588782d9dcc2733d5e20828a361108affd"

PREREG_ID = "phase3.2-prospective-feature-confirmation-prereg-v1"
STUDY_ID = "v6-prospective-feature-confirmation-v1"
SNAPSHOT_SCHEMA_VERSION = "v6-prospective-feature-snapshot-1.0.0"
COLLECTOR_VERSION = "phase3.2-prospective-collector-1.0.0"
COHORT_LABEL = "PROSPECTIVE_CONFIRMATION"

# Data categories (only the last one is eligible here)
DATA_CATEGORIES = {
    "HISTORICAL_DEVELOPMENT": "2020-01-01 .. 2025-12-31 decisions used in Phases 2-3.1 (training / validation windows)",
    "PREVIOUSLY_OBSERVED_OOS": "Phase 2/3 walk-forward test folds 0-5: EXPLORATORY — PREVIOUSLY OBSERVED",
    "SEALED_2026_HOLDOUT": "decisions from 2026-01-01 to the Phase 1 data end: SEALED — NO OUTCOME ACCESS",
    "PROSPECTIVE_CONFIRMATION": "decisions strictly after prospective_freeze_timestamp_utc, in sessions on/after the "
                                "first complete regular session after the freeze, captured by this collector",
}
EXPLORATORY_LABEL = "EXPLORATORY — PREVIOUSLY OBSERVED"
HOLDOUT_LABEL = "SEALED — NO OUTCOME ACCESS"

# ------------------------------------------------------------------------------------------------ features (frozen)
# Formulas are the Phase 3.1 registered ones (ml_data/phase3_research/features.py compute_features); the text is
# re-checked against the Phase 3.1 pre-registration body at freeze time.
PRIMARY_FEATURES: Tuple[Dict[str, Any], ...] = (
    {"name": "trend_slope_atr_78_signed", "phase31_id": "A5", "direction": 1,
     "direction_source": "Phase 3.1 pre-registered expectation 'positive' (trades with the prevailing trend fare "
                         "better); Phase 3.1 exploratory AUC 0.547 agrees"},
    {"name": "reclaim_atr", "phase31_id": "D2", "direction": 1,
     "direction_source": "Phase 3.1 pre-registration said 'ambiguous'; the direction is fixed here, before any "
                         "prospective observation, from the Phase 3.1 exploratory estimate (AUC 0.543, higher -> "
                         "TAKE); historical design evidence only"},
    {"name": "htf1h_ret_atr_signed", "phase31_id": "B2", "direction": 1,
     "direction_source": "Phase 3.1 pre-registered expectation 'positive' (1h direction aligned with the trade "
                         "helps); Phase 3.1 exploratory AUC 0.538 agrees"},
)
PRIMARY_NAMES = tuple(f["name"] for f in PRIMARY_FEATURES)
COMPARATOR = {"name": "log_signal_rr", "direction": -1, "role": "previously studied V1 reference; reported separately; "
              "never part of the confirmatory family; V6 minimum R:R gate unchanged",
              "direction_source": "Phase 3.1 exploratory AUC 0.426 (lower R:R -> TAKE)"}
# Reference-only features (redundancy / incremental information, Stage K); never tested for confirmation
REDUNDANCY_REFERENCES = ("stop_atr", "efficiency_ratio_24", "htf15_ret_atr_signed", "intraday_ret_atr_signed",
                         "directional_volume_12_signed", "session_range_pos_signed")

# ------------------------------------------------------------------------------------------------ statistics
SEED = 20261204
N_BOOT = 2000
N_PERM = 5000
FDR_Q = 0.05                      # BH over the 3 primary hypotheses, one-sided p in the registered direction
MIN_EFFECT_AUC = 0.025            # practical relevance: direction-adjusted AUC - 0.5 >= 0.025
POWER_TARGET = 0.80
MI_BINS = 10
MAX_SYMBOL_SHARE = 0.10           # no symbol may contribute > 10 % of the primary rows
MAX_SESSION_SHARE = 0.02          # no session may contribute > 2 % of the primary rows
MIN_CLASS_COUNT = 100
MIN_MINORITY_SHARE = 0.20
MIN_SESSIONS = 100
MIN_CALENDAR_DAYS = 182
MAX_HORIZON_DAYS = 730            # from the collection start session

STATISTICS = {
    "population": "PRIMARY_ELIGIBLE_CANDIDATE rows only (resolved primary executed trades; all three features "
                  "available); one row per candidate",
    "label": "TAKE = 1 iff resolved primary net_R > 0, SKIP = 0 iff net_R <= 0 (contract "
             "v6_binary_meta_label_net_r_v1.0.0); TIMEOUT included by net R; AMBIGUOUS / INVALID_DATA / "
             "RIGHT_CENSORED / NEUTRAL / EXCLUDED / counterfactual never labelled",
    "effect": "AUC (Mann-Whitney, ties 0.5) of the raw feature for TAKE; direction-adjusted effect = "
              "direction x (AUC - 0.5); Cliff's delta = 2 AUC - 1",
    "test": f"one-sided day-block permutation test in the registered direction: day-level label vectors shuffled "
            f"among sessions with equal row count, {N_PERM} permutations, p = (1 + #(perm effect >= observed)) / "
            f"(1 + {N_PERM}), seed {SEED}",
    "ci": f"95 % percentile CI of AUC from a trading-session cluster bootstrap ({N_BOOT} resamples, seed {SEED}); "
          f"two-way (session x symbol) pigeonhole cluster bootstrap reported as sensitivity (seed {SEED + 1})",
    "multiple_testing": f"Benjamini-Hochberg over exactly the 3 primary features at q = {FDR_Q}; the comparator "
                        "and all secondary / subgroup statistics are outside this family",
    "association_continuous": "Spearman rho with resolved net R and its session-cluster bootstrap CI",
    "stability": "AUC by calendar quarter, by exchange, by side, by symbol (>= 15 rows) and leave-one-symbol-out; "
                 "all secondary and labelled exploratory",
    "redundancy": "Pearson / Spearman vs the V1 17 features and the reference features; binned MI (10 quantile "
                  "bins, plug-in, nats) with the label; partial Spearman with net R controlling for the most "
                  "correlated reference feature (no model fitted)",
    "no_interim_analysis": "no association statistic is computed before the analysis gate opens; monitoring is "
                           "limited to counts, quality exclusions, missingness and source integrity",
}
ACCEPTANCE = [
    "1 decision-time availability verified (window hash == scanner input snapshot; completed 1h buckets only)",
    "2 sample: n_primary >= frozen N target",
    f"3 class representation: min(TAKE, SKIP) >= {MIN_CLASS_COUNT} and minority share >= {MIN_MINORITY_SHARE}",
    "4 direction: direction-adjusted AUC - 0.5 > 0",
    "5 session-cluster 95 % CI excludes 0.5 on the registered side",
    f"6 BH q (3-feature family, one-sided p) < {FDR_Q}",
    f"7 practical effect: direction-adjusted AUC - 0.5 >= {MIN_EFFECT_AUC}",
    f"8 robustness: leave-one-symbol-out AUC stays on the registered side for every symbol; max symbol share <= "
    f"{MAX_SYMBOL_SHARE}; max session share <= {MAX_SESSION_SHARE}",
    "9 no data-quality, leakage, cutoff or holdout violation (independent audit PASS)",
]
DECISION_POLICY = {
    "CONFIRMED_RESEARCH_CANDIDATE": "all 9 requirements pass",
    "NOT_CONFIRMED": "gate opened with an adequate sample and any of requirements 4-8 fails",
    "INCONCLUSIVE_INSUFFICIENT_SAMPLE": "maximum horizon expired with n_primary < target or class representation "
                                        "failed: INCOMPLETE — INSUFFICIENT PROSPECTIVE SAMPLE (not a negative result); "
                                        "no association statistic is computed",
    "INVALID": "requirement 1 or 9 fails",
}
STOPPING = {
    "analysis_gate": "opens once, when (n_primary >= N target AND every candidate of every collected session has a "
                     "final disposition AND temporal coverage holds) OR the maximum horizon has expired",
    "early_stopping": "none for efficacy or futility; no interim association analysis",
    "extension": "not permitted; a longer horizon or different target requires a new numbered pre-registration "
                 "written before any prospective association statistic is computed",
    "administrative_stop": "provider / calendar / integrity failure stops collection; reported, never imputed",
}
QUALITY = {
    "universe": "the 93 TRAINING_ELIGIBLE equities of eligibility v3 (Phase 1 Final Release V1); no instrument is "
                "added or removed because of past or prospective performance",
    "bars": "Alpaca SIP 5m RAW bars through the Phase 1 ingestion stack (raw pages archived with SHA-256 -> quality -> "
            "canonical manifests); REGULAR session only; verified exchange calendar; no synthetic bar, no forward fill",
    "missing_bars": "any expected 5m bar missing in the scanner input window -> MISSING_SOURCE_DATA (gap "
                    "classification is not available prospectively, so every gap is treated as unrecovered); a "
                    "missing bar after entry -> the simulator's INVALID_DATA",
    "corporate_actions": "Alpaca corporate actions fetched raw for each batch; split ex-dates reset the scanner "
                         "window (owner decision D4); unsupported event types in the window -> QUALITY_RESTRICTED; "
                         "a batch whose CA fetch is not COMPLETE -> every candidate QUALITY_RESTRICTED",
    "jnj": "the historical JNJ quarantine is candidate-level (3c9b2ffc...); JNJ stays in the universe and its "
           "prospective windows follow the same missing-bar rule",
}
DISPOSITIONS = (  # evaluated in this order; the first matching rule decides (mutually exclusive, exhaustive)
    ("INVALID_SCANNER_STATE", "window reconstruction != scanner input snapshot, decision not after the freeze, or "
                              "the window exceeds the 5-session contract"),
    ("QUALITY_RESTRICTED", "unsupported corporate action in window, incomplete corporate-action coverage, or "
                           "instrument outside the eligibility v3 training universe"),
    ("MISSING_SOURCE_DATA", "any expected 5m bar missing in the scanner input window"),
    ("INCOMPLETE_HTF_BAR", "htf1h_ret_atr_signed unavailable (< 4 completed 1h buckets)"),
    ("INVALID_FEATURE_WINDOW", "trend_slope_atr_78_signed or reclaim_atr unavailable"),
    ("NOT_EXECUTED_PRIMARY", "primary execution rule rejected the candidate (gap, R:R, revalidation, no next bar, "
                             "flat time, unsupported CA period); counterfactuals are never used"),
    ("OUTCOME_AMBIGUOUS", "executed; stop and target in the same bar (AMBIGUOUS)"),
    ("OUTCOME_UNRESOLVED", "executed; INVALID_DATA, RIGHT_CENSORED or NEUTRAL"),
    ("PRIMARY_ELIGIBLE_CANDIDATE", "executed and resolved (POSITIVE / NEGATIVE / TIMEOUT) with all checks passed"),
)
DISPOSITION_CODES = tuple(d for d, _ in DISPOSITIONS)
GOVERNANCE = [
    "statistics only: no model is trained, registered, promoted or deployed; no online learning",
    "read-only with respect to trading: no broker order, no live execution, no portfolio action, no prediction",
    "V6 scanner, execution rules, cost profile and the three feature formulas are frozen by code fingerprint",
    "2026 holdout: " + HOLDOUT_LABEL + " (never read, labelled, simulated or joined)",
    "no synthetic or simulated market data in genuine outputs; test fixtures are marked SYNTHETIC",
    "network retrieval only through the owner-run foreground collect command",
]
FROZEN_CODE = ("ml_data/phase3_research/features.py", "ml_data/phase3_research/spec.py",
               "ml_data/phase3_prospective/spec.py", "ml_data/phase3_prospective/power.py",
               "ml_data/phase3_prospective/collect.py", "ml_data/phase3_prospective/confirm.py",
               "ml_data/phase3_prospective/dataset.py", "ml_data/phase3_prospective/run.py",
               "ml_data/phase3_research/analysis.py",
               "ml_data/phase2/execution.py", "ml_data/phase2/scanner_replay.py", "ml_data/phase2/bars.py",
               "ml_data/phase2/spec.py", "ml_data/phase3/data.py")


def canonical(o: Any) -> bytes:
    return json.dumps(o, sort_keys=True, separators=(",", ":"), default=str).encode()


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def static_protocol() -> Dict[str, Any]:
    return {"prereg_id": PREREG_ID, "study_id": STUDY_ID, "cohort": COHORT_LABEL, "data_categories": DATA_CATEGORIES,
            "primary_features": list(PRIMARY_FEATURES), "comparator": COMPARATOR,
            "redundancy_references": list(REDUNDANCY_REFERENCES), "statistics": STATISTICS, "acceptance": ACCEPTANCE,
            "decision_policy": DECISION_POLICY, "stopping": STOPPING, "quality": QUALITY,
            "dispositions": [{"code": c, "rule": r} for c, r in DISPOSITIONS], "governance": GOVERNANCE,
            "constants": {"seed": SEED, "n_boot": N_BOOT, "n_perm": N_PERM, "fdr_q": FDR_Q,
                          "min_effect_auc": MIN_EFFECT_AUC, "power_target": POWER_TARGET,
                          "max_symbol_share": MAX_SYMBOL_SHARE, "max_session_share": MAX_SESSION_SHARE,
                          "min_class_count": MIN_CLASS_COUNT, "min_minority_share": MIN_MINORITY_SHARE,
                          "min_sessions": MIN_SESSIONS, "min_calendar_days": MIN_CALENDAR_DAYS,
                          "max_horizon_days": MAX_HORIZON_DAYS},
            "missing_policy": "NaN = UNAVAILABLE with a per-feature reason; never imputed; a primary-feature NaN "
                              "decides the disposition (INCOMPLETE_HTF_BAR / INVALID_FEATURE_WINDOW)",
            "unresolved_policy": "unresolved outcomes are reported by state and never labelled",
            "frozen_code": list(FROZEN_CODE)}


def prereg_sha256(body: Mapping[str, Any]) -> str:
    return sha256_bytes(canonical(body))


def render_md(body: Mapping[str, Any], sha: str) -> str:
    pa = body["power_analysis"]
    L: List[str] = [f"# Prospective Feature Confirmation Pre-registration ({PREREG_ID})", "",
                    f"- Content SHA-256 (canonical JSON of `prospective_preregistration.json`): `{sha}`",
                    f"- prospective_freeze_timestamp_utc: `{body['prospective_freeze_timestamp_utc']}`",
                    f"- Collection start (first complete regular session after the freeze): "
                    f"`{body['collection_start']['trading_date']}` (open {body['collection_start']['open_utc']})",
                    f"- Maximum horizon: through `{body['collection_end_limit_date']}` ({MAX_HORIZON_DAYS} days)",
                    f"- Frozen sample target: **{pa['frozen_target_n']} resolved primary trades**", "",
                    "## Feasibility warning (reported before any collection)", "", pa["feasibility"]["statement"], "",
                    "## Primary hypotheses (one BH family, q = %.2f, one-sided)" % FDR_Q, "",
                    "| feature | Phase 3.1 id | direction | formula | source of direction |", "|---|---|---|---|---|"]
    for f in body["primary_features"]:
        L.append(f"| `{f['name']}` | {f['phase31_id']} | {'higher -> TAKE' if f['direction'] > 0 else 'lower -> TAKE'} "
                 f"| {f['formula']} | {f['direction_source']} |")
    L += ["", f"Comparator (not in the family): `{COMPARATOR['name']}` — {COMPARATOR['role']}.", "",
          "## Data boundaries", ""] + [f"- **{k}**: {v}" for k, v in DATA_CATEGORIES.items()]
    L += [f"- Phase 1 data end (holdout end): `{body['boundaries']['phase1_data_end_utc']}`; decisions between it "
          "and the freeze are pre-freeze and never eligible.", "", "## Statistics", ""]
    L += [f"- **{k}**: {v}" for k, v in STATISTICS.items()]
    L += ["", "## Acceptance (all required)", ""] + [f"- {a}" for a in ACCEPTANCE]
    L += ["", "## Decision policy", ""] + [f"- **{k}**: {v}" for k, v in DECISION_POLICY.items()]
    L += ["", "## Stopping", ""] + [f"- **{k}**: {v}" for k, v in STOPPING.items()]
    L += ["", "## Quality", ""] + [f"- **{k}**: {v}" for k, v in QUALITY.items()]
    L += ["", "## Dispositions (ordered, first match wins)", ""] + [f"- `{c}`: {r}" for c, r in DISPOSITIONS]
    L += ["", "## Governance", ""] + [f"- {g}" for g in GOVERNANCE]
    L += ["", "## Sample size and power", "", "```json", json.dumps(pa, indent=1, sort_keys=True), "```", ""]
    return "\n".join(L)

"""Phase 4 constants, frozen strategy specifications, hypothesis registry and the research pre-registration.

The pre-registration body is a pure function of this module; its SHA-256 is recorded at freeze time and re-checked by
every later stage, so no specification can change after outcome-based variant analysis starts.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

REPO = Path(__file__).resolve().parents[2]
STUDY_ID = "phase4-v6-strategy-redesign-research-v1"
PREREG_VERSION = "v1"
OUT_DIR = Path("local_market_data/phase4_strategy_research_v1")
P2_DIR = Path("local_market_data/phase2_simulation_v1/full_universe")
P31_DIR = Path("local_market_data/phase3_feature_research_v1")
P32_DIR = Path("local_market_data/phase3_prospective_v1")
P33_DIR = Path("local_market_data/phase3_scanner_diagnostics_v1")
P3_RUN = Path("local_market_data/phase3_offline_v1/runs/20261204T122713Z")

RETRO_LABEL = "RETROSPECTIVE — EXPLORATORY — PREVIOUSLY OBSERVED PERIODS"
HOLDOUT_LABEL = "SEALED — COUNT ONLY — NO 2026 OUTCOME ACCESS"
OUTCOME_A = "COMPLETE — NO ECONOMICALLY PROMISING STRATEGY HYPOTHESIS IDENTIFIED"
OUTCOME_B = "COMPLETE — STRATEGY HYPOTHESES IDENTIFIED, PROSPECTIVE CONFIRMATION REQUIRED"
OUTCOME_C = "INCOMPLETE — STRATEGY RESEARCH EVIDENCE INSUFFICIENT"

# ---------------------------------------------------------------------------------------------- accepted references
SCANNER_FINGERPRINT = "b1729d469eedf969712f7bc581fc1331902257cc980f83f49563219dc7813496"
SIMULATOR_VERSION = "phase2-candidate-sim-1.0.0"
SIMULATOR_FILES = ("ml_data/phase2/execution.py", "ml_data/phase2/bars.py", "ml_data/phase2/spec.py",
                   "ml_data/phase2/scanner_replay.py")
COST_SHA256 = "f4b61240539580ae09b80a0c3935c10a3c045bb3b1cd8a97416e37591959c199"
EXEC_SPEC_SHA256 = "ec3a4da7c75fd2f5cc7386b990c497a23d590a0483a0baa9e7df7b1e39fa2825"
DATA_RELEASE_ID = "phase2-sim-input-full-universe-v1:ca66b4c2c57c9d93"
INPUT_CONTENT_SHA256 = "ca66b4c2c57c9d9305356400ec537ad96ca4c0296d898cc53a50f9152bd03c40"
MLFLOW_URI = "http://127.0.0.1:5001"
MLFLOW_PARENT_FULL = "3d44b6c048b2477186352b48221697a2"
MLFLOW_EXPERIMENT_FULL = "V6_Phase2_FullUniverse_ExecutionSimulation"
MLFLOW_PARENT_COHORT1 = "ece8f37e30b34dbfb876c67b803044ff"
P31_INVENTORY_SHA256 = "670b2879dd58f9c0885364f115ae1770a551cd0f79460d46fe6468fad21f24ba"
P32_INVENTORY_SHA256 = "1a4af41e7a142bef722bbfd0513473398cf58da9a7688499849c6798bf6f3982"
P32_PREREG_CONTENT_SHA256 = "d8c8af757b9f834cad7f709174be70e6663b0a93742cf740d3d0aef269961f7e"
P32_FREEZE_UTC = "2026-12-04T14:15:59+00:00"
P33_INVENTORY_SHA256 = "311881b937ebc7610304d1102d457bf1e1899d6cd3ee4e855a8721b30d1bcdc0"
P3_INVENTORY_SHA256 = "34811fec79689cbf10cd4f79164ee4e693f04266f6a499c4ca159758ce80049f"
JNJ_QUARANTINED_ID = "3c9b2ffcd080df6658e74b320545e027"
HOLDOUT_START = "2026-01-01"

# approved cost model (unchanged): spread 1 bp + slippage 1 bp per fill, commission 0, other fees 0
COST_RATE_PER_FILL = 0.0002

# ---------------------------------------------------------------------------------------------- statistics
SEED = 20261205
N_BOOT = 2000
BH_Q = 0.10
MIN_N_INFERENCE = 30
MIN_FOLD_N = 10
MIN_VARIANT_N = 100
MAX_SYMBOL_SHARE = 0.25

# ---------------------------------------------------------------------------------------------- frozen variant specs
COMMON_EXECUTION = {
    "candidate_source": "frozen V6 scanner candidates (Phase 2 Full Universe V1 candidate inventory, DEVELOPMENT "
                        "partition only); the V6 setup, entry, stop, target, min R:R 1.0, forced flat 15:55 ET, "
                        "ADVERSE_STOP_FIRST and the approved cost profile are UNCHANGED",
    "gate_timing": "the research condition is evaluated at the V6 decision time (confirmation-bar close) from the "
                   "candidate's verified scanner input window only, BEFORE the unchanged V6 execution rules; a "
                   "candidate that passes is executed exactly as in the frozen V6 simulation (same simulator "
                   "version, same fills), a candidate that fails is GATE_REJECTED, a candidate whose condition "
                   "cannot be evaluated is GATE_UNAVAILABLE (never traded, never imputed)",
    "portfolio": "TAKE-ALL, one unit risk per trade, no position limit (identical to the V6 baseline; the V6 "
                 "baseline has zero overlapping same-symbol trades)",
    "costs": "total_cost_per_share = (entry_price + exit_price) x 0.0002 (spread 1 bp + slippage 1 bp per fill)",
}
VARIANTS: Dict[str, Dict[str, Any]] = {
    "P4-H6-CA": {
        "strategy_id": "v6r-cost-geometry-gate", "version": "1.0.0", "hypothesis": "H6",
        "condition": "ex_ante_cost_r <= 0.10",
        "definition": "ex_ante_cost_r = 2 x proposed_entry x 0.0002 / |proposed_entry - stop_loss| (approved cost "
                      "model with both fills at the decision-time proposed entry; equivalent to risk >= 40 bps)",
        "threshold_rationale": "explicit friction budget fixed from cost arithmetic, not from outcomes: at R:R 1 the "
                               "break-even gross win rate is (1 + c) / 2, so c <= 0.10R caps the cost-induced "
                               "win-rate premium at 5 percentage points; at c = 0.39R (Phase 3.3 sub-20-bps "
                               "mean) the premium is 19.5 points, which no reversal setup has been shown to earn",
        "unavailable_when": "never (decision-time candidate fields only)",
        "parameter_variations": 0},
    "P4-H2-DX": {
        "strategy_id": "v6r-displacement-confirmed", "version": "1.0.0", "hypothesis": "H2",
        "condition": "displacement_ratio >= 1.0",
        "definition": "sweep bar = the window bar whose START equals feature_snapshot.sweep_at; atr_pre = mean "
                      "session-aware true range of the 14 completed bars immediately BEFORE the sweep bar; "
                      "displacement_ratio = max over bars strictly after the sweep bar up to and including the "
                      "decision bar of side x (close - open) / atr_pre (a directional candle BODY, in the trade "
                      "direction)",
        "threshold_rationale": "a displacement candle is one whose body alone covers at least the average full range "
                               "of the pre-sweep bars (body >= 1 x ATR): the conventional impulse definition, fixed "
                               "before any outcome of this definition was computed",
        "unavailable_when": "sweep bar not found in the window, or fewer than 14 bars before the sweep bar in the "
                            "window, or atr_pre == 0",
        "parameter_variations": 0},
    "P4-H3-HTF": {
        "strategy_id": "v6r-htf1h-aligned", "version": "1.0.0", "hypothesis": "H3",
        "condition": "htf1h_alignment > 0",
        "definition": "1h buckets anchored at 09:30 ET; a bucket is COMPLETE only when every expected 5m slot is "
                      "present in the window (all window bars end at or before the decision time, so a complete "
                      "bucket is a completed 1h bar); htf1h_alignment = side x (close of the last complete bucket - "
                      "close of the complete bucket three before it)",
        "threshold_rationale": "sign alignment only (threshold 0): the reversal is taken only when the completed "
                               "1h move over the last three hours already points in the trade direction",
        "unavailable_when": "fewer than 4 complete 1h buckets in the window",
        "parameter_variations": 0},
}
BASELINE_ID = "V6-BASELINE-FROZEN"

HYPOTHESES: List[Dict[str, Any]] = [
    {"id": "H1", "name": "Existing reversal structure reassessment", "classification": "RESEARCH_PROPOSAL_ONLY",
     "economic_rationale": "a reversal confirmed late leaves little of the move and a stop sized by the move",
     "structural_rationale": "CHoCH -> reversal BOS -> sweep -> pattern -> confirmation fires after several bars",
     "decision_time_data": "candidate snapshot ids / timestamps, verified scanner window",
     "definition": "descriptive geometry: bars and minutes from sweep to decision, stop and target in ATR, ex-ante "
                   "cost R, structure-reference ages; the frozen V6 rule is the baseline, not a new variant",
     "entry": "unchanged V6", "stop": "unchanged V6", "exit": "unchanged V6", "variations": 0,
     "leakage_risk": "none (decision-time only)", "verification": "independent recomputation of the geometry",
     "acceptance": "diagnostic only", "failure_modes": "describes, cannot test a redesign"},
    {"id": "H2", "name": "Displacement-confirmed reversal", "classification": "READY_FOR_EXPLORATORY_IMPLEMENTATION",
     "economic_rationale": "an impulsive move after a liquidity sweep signals committed order flow behind the turn",
     "structural_rationale": "V6 has no displacement rule; the confirmation only needs a close beyond the pattern",
     "decision_time_data": "verified window bars up to the decision bar", "variant": "P4-H2-DX", "variations": 0,
     "leakage_risk": "low: only bars ending at or before the decision time; sweep bar located by its own start",
     "verification": "raw-Parquet recomputation of displacement_ratio for a deterministic sample",
     "acceptance": "pre-registered rule (classification_rules)",
     "failure_modes": "displacement also widens the stop (lower cost R) so any net gain may be cost mechanics; "
                      "Phase 3.1 displacement_atr_6 showed no gross association"},
    {"id": "H3", "name": "Higher-timeframe context", "classification": "READY_FOR_EXPLORATORY_IMPLEMENTATION",
     "economic_rationale": "reversals against a still-running higher-timeframe move face the dominant flow",
     "structural_rationale": "V6 is 5m-only (context_15m / context_1h NOT_USED_BY_SCANNER_V6)",
     "decision_time_data": "complete 1h buckets inside the verified window", "variant": "P4-H3-HTF", "variations": 0,
     "leakage_risk": "low: incomplete buckets excluded", "verification": "raw-Parquet recomputation; cross-check "
     "with the Phase 3.1 htf1h_ret_atr_signed sign", "acceptance": "pre-registered rule",
     "failure_modes": "Phase 3.1 htf1h was B-class only (AUC 0.538) and Phase 3.2 could not confirm it"},
    {"id": "H4", "name": "Liquidity sweep and reclaim", "classification": "NOT_CAPTURED",
     "economic_rationale": "a deep sweep followed by a fast reclaim marks trapped liquidity",
     "structural_rationale": "the swept pool id / price and the penetration depth are not in the candidate "
                             "snapshot; reclaim.py is a NOT IMPLEMENTED stub; reclaim_atr ~ stop_atr (rho 0.992)",
     "decision_time_data": "would require an instrumented, separately versioned scanner replay recording the swept "
                           "pool", "variations": 0, "leakage_risk": "n/a", "verification": "n/a",
     "acceptance": "n/a", "failure_modes": "reconstruction without capture would be guesswork"},
    {"id": "H5", "name": "Continuation versus reversal", "classification": "RESEARCH_PROPOSAL_ONLY",
     "economic_rationale": "trend continuation after a pullback may pay more often than counter-trend reversals",
     "structural_rationale": "the scanner emits continuation BOS events but never builds a setup from them; a "
                             "continuation strategy needs a new trigger, invalidation, target and simulator",
     "decision_time_data": "a new candidate generator (not available in the frozen candidate inventory)",
     "variations": 0, "leakage_risk": "n/a", "verification": "n/a", "acceptance": "n/a",
     "failure_modes": "building it because the reversal loses would be outcome-driven"},
    {"id": "H6", "name": "Cost-aware risk geometry", "classification": "READY_FOR_EXPLORATORY_IMPLEMENTATION",
     "economic_rationale": "fixed 4 bps round-trip friction is a large fraction of a narrow structural stop",
     "structural_rationale": "the V6 stop is the sweep extreme +/- 2 ticks, so risk size is set by bar geometry, "
                             "not by cost", "decision_time_data": "proposed entry and stop",
     "variant": "P4-H6-CA", "variations": 0, "leakage_risk": "none",
     "verification": "independent arithmetic", "acceptance": "pre-registered rule",
     "failure_modes": "Phase 3.3 showed gross R does not improve with wider stops (40-80 bps bucket gross "
                      "-0.106R): the gate may only remove cost, not add edge"},
    {"id": "H7", "name": "Entry timing and structural geometry", "classification": "RESEARCH_PROPOSAL_ONLY",
     "economic_rationale": "a retest / retracement entry could shorten the stop for the same invalidation",
     "structural_rationale": "needs a new entry model (resting order, fill model, expiry) and therefore a new "
                             "versioned simulator; out of scope for a three-variant batch that must not fork the "
                             "core execution logic", "decision_time_data": "bars after the decision (live path)",
     "variations": 0, "leakage_risk": "high if prototyped carelessly (best-price hindsight)", "verification": "n/a",
     "acceptance": "n/a", "failure_modes": "fill-model assumptions dominate"},
]

CLASSIFICATION_RULES = {
    "population": "CLEAN = executed development trades minus the quality-quarantined candidate ids (includes JNJ "
                  + JNJ_QUARANTINED_ID + ")",
    "family": "one BH family (q = %.2f) of 9 tests: for each variant (1) mean net R > 0 (one-sided day-cluster "
              "bootstrap p), (2) gross R selected - gross R gate-rejected executed V6 trades (two-sided), (3) net R "
              "selected - net R gate-rejected (two-sided)" % BH_Q,
    "PROMISING": "n >= %d AND test (1) BH-significant AND net-mean 95%% CI lower bound > 0 AND net R > 0 in >= 4 "
                 "of the folds with >= %d trades AND in >= 4 of the 6 years AND leave-one-symbol-out net mean > 0 "
                 "for every symbol AND no symbol > %.0f%% of the positive net" % (MIN_VARIANT_N, MIN_FOLD_N,
                                                                                 MAX_SYMBOL_SHARE * 100),
    "REJECTED": "net mean <= 0 (gross edge does not cover the approved cost)",
    "INCONCLUSIVE": "any other case (including n < %d)" % MIN_VARIANT_N,
    "final_outcome": f"B ({OUTCOME_B}) if >= 1 variant is PROMISING; C ({OUTCOME_C}) if every variant has n < "
                     f"{MIN_VARIANT_N}; otherwise A ({OUTCOME_A}). Completion additionally requires an independent "
                     "audit PASS and passing regression tests.",
    "promising_meaning": "REQUIRES_PROSPECTIVE_CONFIRMATION only: a retrospective result on previously observed "
                         "periods is never an accepted strategy",
}

GOVERNANCE = [
    "frozen V6 benchmark: no scanner, BOS/CHoCH, sweep, entry, stop, target, min R:R, flat-time or cost change",
    "research variants live in ml_data/phase4_strategy_research with their own versioned specification",
    "no threshold search: one pre-registered condition per variant, zero parameter variations, at most 3 variants",
    "no ML model, no probability threshold, no online learning, no registry, no orders, no deployment",
    "2026 holdout: count only; holdout candidates are dropped before any window or outcome is touched",
    "counterfactual records are never read as trades; the Phase 3.2 collector is never started",
    "sources are read-only; outputs are write-once; heavy work runs sequentially",
]

PRIOR_KNOWLEDGE = (
    "Known before this registration: V6 TAKE-ALL development net -204.22R over 985 trades (gross -12.40R, cost "
    "191.82R); Phase 3.3 CLEAN gross mean -0.0099R (CI -0.091..+0.070), cost by risk bucket (<20 bps 0.391R, 20-40 "
    "0.143R, 40-80 0.076R, >=80 0.035R) with gross means +0.020 / +0.052 / -0.106 / -0.107R; stop_atr ~ gross rho "
    "0.089; Phase 3.1 htf1h_ret_atr_signed AUC 0.538 (B-class) and displacement_atr_6 no gross association; Phase 3.3 "
    "htf / displacement quartile tables were written. The three variant conditions are therefore NOT blind to "
    "related evidence; their results are exploratory by construction and can at most motivate prospective "
    "confirmation.")


def preregistration_body() -> Dict[str, Any]:
    return copy.deepcopy(_preregistration_body())


def _preregistration_body() -> Dict[str, Any]:
    return {
        "study_id": STUDY_ID, "preregistration_version": PREREG_VERSION, "classification": RETRO_LABEL,
        "holdout": HOLDOUT_LABEL,
        "research_problem": "V6 TAKE-ALL has no demonstrated gross edge and pays ~0.195R per trade in approved "
                            "cost. Find whether a structurally and economically motivated redesign of the V6 setup "
                            "family shows enough gross edge to pay the unchanged cost.",
        "baseline_limitations": ["one setup family", "no displacement / HTF / volume / premium-discount rule",
                                 "reclaim, FVG and order blocks are stubs", "narrow structural stops make cost "
                                 "large in R", "every year and fold net negative"],
        "prior_knowledge_disclosure": PRIOR_KNOWLEDGE,
        "hypotheses": HYPOTHESES, "variants": VARIANTS, "baseline_id": BASELINE_ID,
        "common_execution": COMMON_EXECUTION,
        "allowed_source_data": {"candidates": str(P2_DIR / "candidate_inventory_v1/candidates.jsonl.gz") +
                                " (DEVELOPMENT only)", "trades": str(P2_DIR / "primary_simulation_v1/"
                                "trade_ledger.jsonl.gz") + " (development by construction)",
                                "bars": "Phase 1 canonical RAW 5m REGULAR bars via the frozen input manifest; each "
                                        "candidate window is accepted only if its rows hash equals the scanner's "
                                        "input_snapshot_sha256", "data_release_id": DATA_RELEASE_ID},
        "sample_and_quality": {"period": "2020-01-01 .. 2025-12-31 development", "quality": "quality-quarantined "
                               "candidate ids are excluded from CLEAN statistics and reported", "corporate_actions":
                               "V6 dispositions (incl. CA_EVENT_COVERAGE_UNVERIFIED) are kept unchanged"},
        "economic_feasibility": "break-even p x avg_win_R + (1 - p) x avg_loss_R - avg_cost_R > 0 evaluated with "
                                "observed payoff classes (target, stop, timeout) and with fixed-geometry R:R; ex-ante "
                                "cost (decision-time) is kept separate from realised cost",
        "statistics": {"clusters": "trading date (primary); symbol (sensitivity)", "n_boot": N_BOOT, "seed": SEED,
                       "ci": "percentile 95%", "bh_q": BH_Q, "min_n_inference": MIN_N_INFERENCE},
        "temporal_policy": "per year 2020-2025 and per previously observed Phase 2 fold; every number labelled "
                           + RETRO_LABEL,
        "symbol_concentration_policy": "per-symbol table for all 93 symbols incl. zero-trade; leave-one-symbol-out; "
                                       "max symbol share of positive net",
        "classification_rules": CLASSIFICATION_RULES,
        "max_variations": {"variants": 3, "parameter_variations_per_variant": 0},
        "no_model_boundary": "no estimator is fitted; no probability or threshold is selected from outcomes",
        "holdout_restrictions": "631 holdout candidates: count and hash only; no window, no simulation, no outcome",
        "future_prospective_requirements": "a PROMISING variant needs a new owner-approved confirmatory "
                                           "pre-registration with a sample size reachable within its horizon "
                                           "(n = ((z_0.95 + z_0.80) x sd / mean_net)^2 from this study's estimates, "
                                           "shrunk by 50 %), a minimum economic effect (net > 0 after unchanged "
                                           "cost) and an independent validation; the Phase 3.2 collector is not "
                                           "reused",
        "governance": GOVERNANCE,
    }


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")


def prereg_sha256(body: Optional[Mapping[str, Any]] = None) -> str:
    return hashlib.sha256(canonical(body if body is not None else preregistration_body())).hexdigest()


def variant_fingerprint(vid: str) -> str:
    """Unique per-variant fingerprint: its frozen spec, the shared execution contract and the gate code bytes."""
    code = (REPO / "ml_data/phase4_strategy_research/gates.py").read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(canonical({"id": vid, "spec": VARIANTS[vid], "common": COMMON_EXECUTION}) + b"|" +
                          hashlib.sha256(code).hexdigest().encode()).hexdigest()


def render_prereg_md(body: Mapping[str, Any], sha: str, frozen_utc: str) -> str:
    L = ["# V6 STRATEGY REDESIGN PRE-REGISTRATION v1", "",
         f"- Study `{body['study_id']}`; content SHA-256 `{sha}`; frozen `{frozen_utc}`",
         f"- Every outcome number: **{RETRO_LABEL}**; holdout: {HOLDOUT_LABEL}", "",
         "## 1. Research problem", "", body["research_problem"], "", "## 2. Baseline limitations", ""]
    L += [f"- {x}" for x in body["baseline_limitations"]]
    L += ["", "## 3. Prior knowledge (disclosed)", "", body["prior_knowledge_disclosure"], "",
          "## 4. Hypothesis registry", "", "| id | name | classification |", "|---|---|---|"]
    L += [f"| {h['id']} | {h['name']} | {h['classification']} |" for h in body["hypotheses"]]
    for h in body["hypotheses"]:
        L += ["", f"### {h['id']} — {h['name']}", ""]
        L += [f"- **{k}**: {v}" for k, v in h.items() if k not in ("id", "name")]
    L += ["", "## 5. Variant specifications (frozen; zero parameter variations)", ""]
    for k, v in body["variants"].items():
        L += [f"### {k} (`{v['strategy_id']}` {v['version']})", ""] + [f"- **{a}**: {b}" for a, b in v.items()
                                                                       if a not in ("strategy_id", "version")] + [""]
    L += ["## 6. Common execution contract", ""] + [f"- **{k}**: {v}" for k, v in body["common_execution"].items()]
    L += ["", "## 7. Data, sample, economics, statistics", ""]
    for k in ("allowed_source_data", "sample_and_quality", "statistics"):
        L += [f"- **{k}**: {json.dumps(body[k], ensure_ascii=False)}"]
    L += [f"- **economic_feasibility**: {body['economic_feasibility']}",
          f"- **temporal_policy**: {body['temporal_policy']}",
          f"- **symbol_concentration_policy**: {body['symbol_concentration_policy']}",
          f"- **max_variations**: {body['max_variations']}", "", "## 8. Classification rules", ""]
    L += [f"- **{k}**: {v}" for k, v in body["classification_rules"].items()]
    L += ["", "## 9. Boundaries", "", f"- No model: {body['no_model_boundary']}",
          f"- Holdout: {body['holdout_restrictions']}",
          f"- Future prospective confirmation: {body['future_prospective_requirements']}", "", "## 10. Governance", ""]
    L += [f"- {g}" for g in body["governance"]] + [""]
    return "\n".join(L)

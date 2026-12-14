# Phase 0 — Step 4: ML Research & Validation Framework

**Contract version:** 1.0.0  
**Implementation checkpoint:** Consolidated Step 4 implementation present in `ml_data/research/`  
**Approval status:** NOT APPROVED — owner-specific values and sign-offs remain pending  
**Decision record:** [`PHASE0_DECISION_REGISTER.md`](PHASE0_DECISION_REGISTER.md)  
**Manual sign-off:** [`PHASE0_MANUAL_ACCEPTANCE_CHECKLIST.md`](PHASE0_MANUAL_ACCEPTANCE_CHECKLIST.md)  
**Baseline results:** [`PHASE0_BASELINE_METRICS_TEMPLATE.md`](PHASE0_BASELINE_METRICS_TEMPLATE.md)

This document describes the implemented Phase 0 contracts. It does not claim that the six ML models have been trained, that historical performance has been measured, or that production execution is authorized.

## 1. Scope and source modules

| Workstream | Canonical source | Responsibility |
|---|---|---|
| Labels and execution assumptions | `ml_data/research/labels_contract.py` plus `ml_data/labels/engine.py` and `ml_data/simulator/` | Deterministic label-generation assumptions and cost provenance |
| Model boundaries | `ml_data/research/model_boundaries.py` | Role-specific inputs/outputs, artifact provenance, lifecycle and update governance |
| Hard safety | `ml_data/research/safety_policy.py` plus `ml_data/predictions/risk_assessment.py` | Deterministic non-overridable safety gate |
| Chronological validation | `ml_data/research/validation.py` plus `ml_data/labels/splits.py` | Walk-forward, leakage audit, sample binding, acceptance metrics and final holdout governance |

The framework reuses Phase 0 Steps 1–3, Phase 2A/2B schemas, the canonical instrument registry and simulator. It must not create a competing prediction or risk-provenance system.

## 2. Labels and execution assumptions

The v1 `ExecutionAssumptionContract` binds `LabelConfig`, `CostProfile`, cost-profile SHA-256, entry assumption, maker/taker schedule, session rule and label assumptions SHA.

- **Decision/cutoff:** feature cutoff is not later than the completed decision candle's end timestamp.
- **Entry:** `EntryAssumption.NEXT_BAR_OPEN` only. The next candle must be contiguous with the decision candle; missing/gapped next bars are not silently filled or labeled as executable.
- **Same-session:** enabled by default in v1. Segment-specific overnight policies require a separately reviewed contract version.
- **Spread:** static spread is modeled by `CostProfile.spread_half_bps`; if static spread is zero, a resolver-backed Step 3 `spread_cost_per_unit` record is mandatory. Static and dynamic spread cannot be combined. Dynamic spread is incorporated once, marked in `LabelRecord.quality_flags`, and checked during dataset admission.
- **Slippage/commission/tax:** the existing transaction cost model applies per-fill bps and fixed/per-contract fees to entry and exit. The cost profile and order quantity are bound to the label assumptions. If a maker/taker schedule is present, the selected role must exactly match `CostProfile.fee_bps`; the schedule carries a source reference and source SHA-256.
- **Fill role:** TAKER is the conservative assumption. MAKER requires evidence of a post-only or maker fill; strategy intent alone is insufficient.
- **Intrabar ambiguity:** when TP and SL are both touched within a candle and order cannot be proven, adverse stop-first handling is applied and the record is marked `AMBIGUOUS_BARRIER`.
- **Stop gaps:** a stop crossed by the bar open is modeled at the worse opening price, aligned with the simulator for the supported triple-barrier case.
- **Timeout:** the final eligible horizon bar close is the timeout exit; label availability cannot precede the exit/label end time.
- **Training admission:** completed records only; `ContractBoundLabel` must match the cost-profile and assumptions hashes, and dynamic evidence must resolve again from the authoritative Step 3 resolver.

Venue fees, fixed/per-contract fees, taxes, slippage calibration and segment-specific assumptions are not universal defaults. Their source schedules and values require owner approval. See the Decision Register.

## 3. Model boundaries

Six role interfaces are defined and typed:

1. `NUMERICAL_MODEL` — price/volume/indicator-derived direction probabilities.
2. `REGIME_MODEL` — trend/range/high-volatility/illiquidity probabilities and a regime label.
3. `VISION_MODEL` — structure/direction logits bound to chart snapshot IDs.
4. `OUTCOME_MODEL` — target-first/stop-first/horizon-exit probabilities and expected horizon move, with calibration provenance.
5. `FUSION_MODEL` — combines component outputs under an immutable decision-policy artifact and binds component output hashes to the final prediction.
6. `ONLINE_LEARNER` — may create a new research candidate from labels available before its update cutoff; cannot mutate an approved artifact or self-promote.

All roles have functional owners, required provenance and forbidden actions in `CANONICAL_MODEL_BOUNDARIES`. Functional labels in code are not named human owners. Each output is constrained by decision-time freshness and feature/chart snapshot identity. Final predictions continue through Step 3 artifact verification and the risk-assessment path.

These are model I/O contracts only. No claim is made that numerical, regime, vision, outcome, fusion or online-learning model weights/training/inference services exist in Phase 0.

## 4. Hard safety boundaries

`evaluate_hard_safety()` is deterministic and independent of ML scores. The safety policy is deep-frozen after construction and requires the prediction, state, risk assessment, market state and configured segment limits. It re-verifies Step 3 risk assessment and execution eligibility.

Non-overridable controls include:

- kill switch and restricted-instrument rejection;
- daily-loss, drawdown, per-trade risk, gross exposure, position and leverage limits;
- verified spread and participation ceilings;
- market-data validity/freshness;
- exchange-session verification;
- mandatory prediction, feature, chart, label, policy and risk provenance.

Missing or invalid mandatory state fails closed. ML confidence cannot weaken any control.

**Important threshold distinction:** the existing 0.25 participation setting is a simulator reference default only. `HardSafetyPolicy` requires its own owner-selected participation cap. The 10-second default and 30-second upper ceiling are inherited from the existing MAX_SPREAD risk-evidence age policy; they are not a universal freshness guarantee for all vendors, feeds or data types. Concrete per-segment values require manual risk-owner approval.

## 5. Chronological validation and acceptance

The validation contract provides:

- strict UTC time integrity and completed-label filtering;
- half-open `[start, end)` chronological partitions;
- expanding or rolling walk-forward windows;
- purging and embargo using the existing label split implementation;
- non-overlapping OOS test windows (`step_size >= test_window`);
- a final holdout isolated by `final_holdout_start_utc`;
- per-fold feature timestamp, preprocessing fit-time and fit-dataset checks;
- complete OOS/holdout sample coverage, exact fold assignment, label SHA, actual direction, label availability timestamp and net-return binding;
- 3-class LONG/SHORT/NO_TRADE confusion matrix and per-class/macro metrics;
- multiclass Brier, ECE, OOS fold consistency, regime metrics, net expectancy, profit factor and event-time-ordered drawdown;
- acceptance rules that forbid accuracy-only acceptance and require positive net expectancy, profit factor at least 1 and approved minimum sample/metric thresholds.

`HoldoutEvaluationLedger` requires a persistent SQLite path and permits one evaluation per split-plan SHA across candidates, protected by a transaction. The project must choose and protect one canonical ledger database path. Replacing/deleting the database is a governance reset, not a normal reset/retry.

### Artifact-provenance limitation

The Phase 0 leakage audit binds caller-supplied feature payload and preprocessing artifact SHA-256 values into a content-addressed report and verifies their shape/coverage alongside time and split checks. The Phase 0 package does not yet contain a trained feature pipeline or an authoritative feature/preprocessing artifact store that can resolve and authenticate every digest against its bytes. Phase 1 must connect those digest fields to immutable feature/preprocessing artifact resolvers and enforce exact dataset/config/fit-record binding. A content hash by itself is not a cryptographic signature or proof of producer identity.

### Metric interpretation limitation

Metrics computed from bound labels evaluate the prediction against label outcomes. They are not a portfolio-level execution backtest. Concurrent positions, capital allocation, queue position, partial fills, funding cashflows and portfolio equity curves require simulator-level execution evaluation before claiming strategy performance.

## 6. Thresholds and decisions not silently defaulted

The code validates ranges and fails closed when mandatory values/evidence are missing. However, the following values are market/strategy/owner-specific and intentionally not approved by this framework:

- maker/taker/fixed/per-contract fees, taxes and source schedule;
- slippage assumptions/calibration;
- position, leverage, per-trade risk, gross exposure, daily loss, drawdown, max spread and participation caps by segment;
- data freshness policy per feed and segment;
- walk-forward window lengths, embargo, final holdout start, minimum records/trades;
- precision/recall/F1, Brier, ECE, positive-fold, expectancy, profit-factor, drawdown and regime acceptance thresholds;
- named owners and the independent online-model promotion approver;
- canonical persistent holdout ledger path and backup/access policy.

All are listed with responsible owner roles in `PHASE0_DECISION_REGISTER.md` and `PHASE0_MANUAL_ACCEPTANCE_CHECKLIST.md`.

## 7. Phase 0 completion and gate

The four Step 4 workstreams have versioned code contracts and documented semantics. The initial provider/feed matrix is also recorded in the Decision Register. This means the checklist definition work is prepared for owner review; it does not mean all owner approvals or baseline results exist.

The Phase 0 exit gate remains **PENDING** until:

1. the project owners approve the execution cost, risk and validation parameters;
2. named owners and approval authority are assigned;
3. provider access/entitlement/data-rights and current costs are confirmed;
4. baseline metrics are recorded from a frozen dataset/config/commit in `PHASE0_BASELINE_METRICS_TEMPLATE.md`;
5. the accepted specifications and code are committed with an explicit commit SHA.

No production deployment, live order placement, or Phase 1 model-training readiness is implied by this document.

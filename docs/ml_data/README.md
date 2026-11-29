# ML Data Foundation — Phase 0 Contract Index

This directory contains the canonical Phase 0 market-data, chart, prediction and research contracts.

## Canonical specifications

| Document | Scope |
|---|---|
| [`PHASE0_CANONICAL_MARKET_DATA_CONTRACT.md`](PHASE0_CANONICAL_MARKET_DATA_CONTRACT.md) | Instrument, feed, venue, currency, timezone, session, timeframe, OHLCV/quotes and provenance |
| [`PHASE0_CHART_CONTRACT.md`](PHASE0_CHART_CONTRACT.md) | Chart dimensions, candle window, overlays, theme, time semantics and chart/data snapshot identity |
| [`PHASE0_PREDICTION_CONTRACT.md`](PHASE0_PREDICTION_CONTRACT.md) | Prediction direction, horizon, outcome probabilities, expected net R, uncertainty, reasons and provenance |
| [`PHASE0_STEP4_RESEARCH_VALIDATION_FRAMEWORK.md`](PHASE0_STEP4_RESEARCH_VALIDATION_FRAMEWORK.md) | Labels/execution, model I/O boundaries, deterministic safety and chronological validation |
| [`PHASE0_DECISION_REGISTER.md`](PHASE0_DECISION_REGISTER.md) | Consolidated choices, assumptions, initial providers/feeds, owners and unresolved values |
| [`PHASE0_MANUAL_ACCEPTANCE_CHECKLIST.md`](PHASE0_MANUAL_ACCEPTANCE_CHECKLIST.md) | Owner approvals and Phase 0 freeze checklist |
| [`PHASE0_BASELINE_METRICS_TEMPLATE.md`](PHASE0_BASELINE_METRICS_TEMPLATE.md) | Frozen-run baseline metrics record; blank values explicitly mean NOT MEASURED |

## Step 4 source package

- `ml_data/research/labels_contract.py`
- `ml_data/research/model_boundaries.py`
- `ml_data/research/safety_policy.py`
- `ml_data/research/validation.py`

## Status interpretation

The contracts and code interfaces are prepared for manual review. They do not assert that model weights have been trained, that baseline predictive/trading metrics have been measured, that provider credentials/data rights are active, or that the Phase 0 exit gate is approved. See the Decision Register and Manual Acceptance Checklist for the remaining human sign-offs.

# Phase 0 — Baseline Metrics Record

**Status:** NOT MEASURED — template only. Do not interpret blank values as zero or as a pass.

This record is filled only after an explicitly scoped evaluation is run against a frozen dataset, label/cost contract, code commit and validation plan. No baseline result is claimed by Phase 0 contract implementation or unit-test counts.

## Run identity

| Field | Value |
|---|---|
| Evaluation ID | TBD |
| Evaluation date/time (UTC) | TBD |
| Git commit SHA | TBD |
| Dataset ID / version | TBD |
| Dataset manifest SHA-256 | TBD |
| Instrument universe / segment | TBD |
| Timeframe(s) | TBD |
| Label contract version | `1.0.0` |
| Label assumptions SHA-256 | TBD |
| Cost profile SHA-256 | TBD |
| Dynamic evidence source/version and SHA(s) | TBD |
| Validation protocol version | `1.0.0` |
| Split plan SHA-256 | TBD |
| Leakage audit SHA-256 | TBD |
| Model ID / version / artifact SHA-256 | TBD (no trained candidate claimed in Phase 0) |

## Dataset and split coverage

| Measure | Train | Validation | OOS folds (aggregate) | Final holdout |
|---|---:|---:|---:|---:|
| Records | TBD | TBD | TBD | TBD |
| Complete eligible labels | TBD | TBD | TBD | TBD |
| LONG support | TBD | TBD | TBD | TBD |
| SHORT support | TBD | TBD | TBD | TBD |
| NO_TRADE support | TBD | TBD | TBD | TBD |
| Distinct instruments | TBD | TBD | TBD | TBD |
| Date range (UTC) | TBD | TBD | TBD | TBD |
| Trades / actionable predictions | TBD | TBD | TBD | TBD |

## Predictive metrics

| Metric | Validation | OOS folds | Final holdout | Threshold / status |
|---|---:|---:|---:|---|
| LONG precision / recall / F1 | TBD | TBD | TBD | NEEDS MANUAL APPROVAL |
| SHORT precision / recall / F1 | TBD | TBD | TBD | NEEDS MANUAL APPROVAL |
| NO_TRADE precision / recall / F1 | TBD | TBD | TBD | NEEDS MANUAL APPROVAL |
| Macro precision / recall / F1 | TBD | TBD | TBD | NEEDS MANUAL APPROVAL |
| Multiclass Brier score | TBD | TBD | TBD | NEEDS MANUAL APPROVAL |
| Expected Calibration Error | TBD | TBD | TBD | NEEDS MANUAL APPROVAL |
| Positive OOS fold ratio | N/A | TBD | N/A | NEEDS MANUAL APPROVAL |

## Cost-adjusted outcome metrics

| Metric | OOS folds | Final holdout | Threshold / status |
|---|---:|---:|---|
| Net expectancy (R) | TBD | TBD | Must be positive; exact minimum NEEDS MANUAL APPROVAL |
| Profit factor | TBD | TBD | Must be >= 1; exact minimum NEEDS MANUAL APPROVAL |
| Maximum drawdown (R) | TBD | TBD | NEEDS MANUAL APPROVAL |
| Regimes profitable / regimes tested | TBD | TBD | NEEDS MANUAL APPROVAL |
| Spread / slippage / commission / tax included | TBD | TBD | All applicable costs must be included |
| Portfolio-level overlapping-position simulation | TBD | TBD | Required before strategy-performance claim |

## Required controls and disposition

- Leakage audit passed and bound to exact dataset + split plan: TBD
- OOS samples exactly bound to actual test labels and fold IDs: TBD
- Final holdout evaluated once using canonical persistent ledger: TBD
- No tuning/threshold changes after final holdout: TBD
- All cost schedules and provider permissions approved: TBD
- Risk limits approved by named risk owner: TBD
- Independent model review signed: TBD

**Disposition:** `NOT MEASURED` until all required result fields are populated from a real run.  
**Acceptance decision:** `NOT EVALUATED`.

# Phase 0 — Architecture & Data Contract Decision Register

**Record version:** 1.0.0  
**Record date:** 2026-11-29  
**Scope:** Phase 0 tasks 4–8 and the Phase 0 exit gate  
**Status:** Decisions recorded; owner approvals and measured baseline results remain explicit gates.

This register is the single decision record for label/execution assumptions, model responsibilities, non-overridable safety, historical validation, provider/feed selection, ownership and unresolved approvals. It separates what is implemented from what is merely selected for initial research and what still requires a human decision.

## 1. Status vocabulary

- **IMPLEMENTED** — a versioned code contract or enforcement path exists in this repository. This does not mean a human approved the policy.
- **SPECIFIED** — the rule and intended interface are documented, but its production caller/model is not yet implemented.
- **INITIAL SELECTION** — the repository has a provisional read-only provider/feed choice for the first research adapter. Entitlement, credentials, data rights and actual price remain to be checked by the account owner.
- **NEEDS MANUAL APPROVAL** — only the project owner or designated authority can supply/approve the value or identity. No value is fabricated in this register.
- **NOT MEASURED** — there is no actual model or strategy result in the uploaded repository snapshot that supports a baseline claim.

## 2. Workstream 1 — Label and execution assumptions

| Decision | Phase 0 rule | Status |
|---|---|---|
| Decision time | Signal decision is the completed decision candle's `timestamp_end_utc`; feature cutoff must not be later than decision time. | IMPLEMENTED |
| Entry | `NEXT_BAR_OPEN`: use the next contiguous candle's open. A gap/missing next bar is not silently filled; the label is incomplete/rejected. | IMPLEMENTED |
| Session boundary | `require_same_session=True` for the v1 contract. Cross-session/overnight entry is excluded unless an explicitly reviewed segment-specific contract changes this. | IMPLEMENTED; segment policy approval pending |
| Spread | Prefer static `CostProfile.spread_half_bps` when a validated static schedule exists. If static spread is zero, an authoritative Step 3 `DynamicCostEvidenceRecord` for `spread_cost_per_unit` is mandatory. Static and dynamic spread cannot both be applied. Dynamic spread is included once and its evidence SHA is persisted in the label quality marker. | IMPLEMENTED |
| Dynamic spread units | Step 3 `value_per_unit` is price-currency per one instrument quantity unit. Return impact is `value_per_unit / expected_entry_price`; contract multiplier must not be applied a second time to this per-unit cost. | IMPLEMENTED; source unit must match instrument/currency |
| Slippage | `CostProfile.slippage_bps` applies to each fill side through the existing transaction-cost model; both entry and exit costs are charged. | IMPLEMENTED |
| Commission | `CostProfile.fee_bps`, `fixed_fee_per_order`, and `per_contract_fee` are charged at entry and exit. When a `MakerTakerSchedule` is used, `fee_bps` must exactly match the selected maker/taker role's rate. The schedule must identify its source reference and source SHA-256. | IMPLEMENTED; venue schedule approval pending |
| Maker/taker selection | TAKER is the conservative default assumption. MAKER may only be selected when the order is post-only or fill records prove maker execution. The rate is not inferred from strategy intent. | SPECIFIED; venue-specific evidence pending |
| Taxes | `CostProfile.tax_bps` is charged as part of each modeled fill cost. Tax treatment is market-, venue-, instrument- and jurisdiction-specific; use a versioned cost schedule and obtain appropriate owner/tax review. | IMPLEMENTED; rates NEED MANUAL APPROVAL |
| Intrabar collision | If both TP and SL are touched in one candle and order is unknown, apply adverse stop-first treatment and label `AMBIGUOUS_BARRIER`. If finer-grained, ordered execution data proves the sequence, the observed sequence may be modeled by a separately versioned execution policy. | IMPLEMENTED |
| Stop gap | A stop crossed by the candle open is filled at the worse executable open, not the more favorable stop level. Label and simulator behavior are aligned for the supported triple-barrier case. | IMPLEMENTED |
| Timeout | At the configured maximum horizon, exit at the final eligible horizon candle close. A label is not available before its exit/label end timestamp. Incomplete horizon records are excluded from training/validation. | IMPLEMENTED |
| Net outcome | `net_return = gross_return - modeled round-trip costs`; direction is recomputed from net return and configured neutral threshold. | IMPLEMENTED |
| Unsupported order types | v1 labels model next-bar-open entry. Limit-at-expected-price and marketable-at-decision assumptions are not supported by this label engine and are rejected. | IMPLEMENTED |

### Cost acceptance rules

1. Every training label must be generated or wrapped by `generate_contract_bound_labels()` and admitted through `validate_training_label_dataset()`.
2. The exact cost-profile SHA and assumptions SHA are retained with each `ContractBoundLabel`.
3. Static and dynamic spread are mutually exclusive. Dynamic spread requires the authoritative Step 3 resolver, exact evidence identity/SHA, instrument, cost field, currency/units, timestamp and freshness.
4. A zero spread is not evidence of zero execution cost. The dynamic spread record must exist when static spread is zero under v1.
5. Venue fee, slippage, tax and maker/taker schedules must be approved from source documents before they are used for a claimed economic baseline. A syntactically valid `CostProfile` is not proof that its values are correct.
6. Fixed and per-contract fee assumptions require a declared order quantity. Variable-order-size studies must generate labels per quantity or extend the contract with an explicit quantity dimension.

## 3. Workstream 2 — Model boundaries and I/O contracts

All six model roles have explicit role definitions, typed output records, provenance requirements and forbidden actions in `ml_data/research/model_boundaries.py`. These are Phase 0 interfaces, not claims that the six models have already been trained or deployed.

| Model role | Permitted responsibility and inputs | Required output / binding | Forbidden actions |
|---|---|---|---|
| Numerical | Point-in-time canonical candles, feature snapshot, data snapshots, instrument specification | `NumericalModelOutput` with LONG/SHORT/NO_TRADE probabilities, artifact and feature provenance | No orders, risk override, future data access or approved-artifact mutation |
| Regime | Point-in-time candles/features and verified session/calendar context | `RegimeStateDistribution` (trend, range, high-volatility, illiquid probabilities) with feature snapshot and as-of time | No entry levels/orders, risk override or approved-artifact mutation |
| Vision | Only hashed chart snapshots and their chart specification/PNG bytes | `VisionModelOutput` bound to snapshot IDs and as-of time | No unhashed images, order intent or risk override |
| Outcome | Entry reference, risk levels, horizon, regime and feature snapshot | `OutcomeModelOutput` with target-first/stop-first/horizon-exit probabilities and expected move; calibration provenance required | Cannot rewrite costs, override risk or emit orders |
| Fusion | Validated outputs of component models plus a versioned decision-policy artifact | `FusionModelOutput` binds prediction identity, policy identity/SHA and component output SHAs; final Prediction goes through Step 3 verification | Cannot place orders, bypass the risk gate or change component provenance |
| Online learner | Closed labels available strictly before update cutoff plus shadow predictions and immutable base model | New `RESEARCH_CANDIDATE` artifact with base lineage, leakage audit, candidate-bound acceptance decision and candidate-bound manual approval before promotion | Cannot mutate/reuse an approved artifact or self-approve/promote |

### Lifecycle and governance

- Model artifacts are immutable and versioned by `(model_id, version, artifact_sha256)`.
- Feature, chart, calibration and decision-policy artifacts are bound by their content identities and verified through the existing provenance interfaces.
- A model output's `as_of_utc` must not exceed the decision timestamp; feature/chart snapshot identities must match the final prediction.
- Fusion is the only component that composes model outputs into a prediction. It does not grant execution authority.
- The online learner may create candidates only. Promotion requires a passing, candidate-bound validation decision and a candidate-bound manual approval record.
- `owner` values in `CANONICAL_MODEL_BOUNDARIES` are functional team labels, not named people. Named owners are still unassigned.
- No six-model training algorithms, model weights or inference services are claimed to exist in Phase 0.

## 4. Workstream 3 — Hard safety boundaries ML cannot override

The hard gate is deterministic and independent of model confidence, class probabilities, outcome probabilities and fusion scores. It re-verifies the prediction/risk eligibility path and rejects missing or unverified mandatory state.

| Hard boundary | v1 enforcement | Required owner-configured value |
|---|---|---|
| Kill switch | Any active kill switch rejects the proposed trade. | Kill-switch state source and operator ownership |
| Restricted instrument | Restricted/blocked instruments reject. | Approved instrument/segment registry |
| Daily loss | Reject at/above configured daily loss cap. | Per-account/per-segment `max_daily_loss_pct` |
| Drawdown | Reject at/above configured max drawdown. | `max_drawdown_pct` and measurement basis |
| Per-trade risk | Reject above configured cap. | `max_per_trade_risk_pct` |
| Position size | Reject if current plus proposed absolute units exceed segment cap. | `max_position_units_by_segment` |
| Gross exposure | Reject above cap. | `max_gross_exposure_pct` and valuation basis |
| Leverage | Reject above segment cap. | `max_leverage_by_segment` |
| Spread | Reject when verified spread exceeds segment cap. | `max_spread_bps_by_segment` |
| Participation/liquidity | Reject if proposed participation exceeds configured cap. | `max_participation_rate`; simulator's `0.25` default is a reference only, not a universal approved value |
| Data freshness | Reject invalid/stale market state. | `max_data_age_seconds`; 10-second default and 30-second evidence ceiling are inherited from the existing MAX_SPREAD risk-evidence policy, not a universal guarantee for every feed |
| Session | Exchange sessions must be explicitly `VERIFIED`; continuous markets must use the appropriate `NOT_REQUIRED` state. | Calendar/session source and segment classification |
| Prediction/risk provenance | Step 3 artifact/risk verification and `is_execution_eligible()` are re-run by the hard safety evaluator. | Authoritative artifact, evidence, policy, state, label and snapshot resolvers |

**Fail-closed rule:** missing policy, segment cap, prediction, state record, risk assessment, market data, evidence, resolver or required session proof rejects. ML cannot weaken or bypass any control. Policy maps are copied and deep-frozen after construction.

The following numeric values are intentionally not guessed or approved in this record: segment position caps, per-trade risk, exposure, leverage, daily loss, max drawdown, max spread, participation, and any segment-specific freshness overrides. These require the project risk owner’s written approval.

## 5. Workstream 4 — Chronological validation protocol

### 5.1 Dataset eligibility and time semantics

- Only completed labels with complete decision, feature-cutoff, executable-entry, label-start, label-end and label-available timestamps are eligible.
- All timestamps are timezone-aware UTC. Feature cutoff must be no later than decision time; entry/label start cannot precede executable time; label availability cannot precede label end.
- Intervals are half-open `[start, end)`. A label is eligible for a fold only if its outcome becomes available before the next split boundary.
- Incomplete, ambiguous-status-not-allowed, duplicate, future-available or temporally inconsistent records are rejected or excluded according to the explicit strictness option; training admission uses strict rejection.

### 5.2 Split design

- Primary protocol: expanding walk-forward; rolling walk-forward is an explicit alternative when a segment needs a bounded training history.
- Each fold is ordered `train -> embargo -> validation -> embargo -> OOS test`.
- Purging removes labels whose outcome window overlaps a later partition; embargo is additionally applied at the boundary.
- OOS test windows cannot overlap: `step_size >= test_window`.
- A final holdout begins at `final_holdout_start_utc`; records at/after that boundary are isolated from all train/validation/OOS folds, and earlier decisions whose labels are not available before the boundary are also excluded from development folds.
- Fold windows and sample counts are part of the split-plan SHA.

### 5.3 Leakage checks

The implemented audit checks timestamp integrity, feature timestamp <= decision time, label-window overlap/purging, preprocessing fit cutoff and fit-dataset identity, fold-key completeness, and holdout isolation. Missing or malformed evidence fails closed.

**Phase 1 artifact integration requirement:** `run_leakage_audit()` receives feature-payload and preprocessing-artifact SHA values from its caller. The current Phase 0 framework validates the SHA format and binds the values into a content-addressed audit report, but it does not itself fetch raw feature/preprocessing artifacts from a feature store or cryptographically authenticate their producer. Phase 1 must supply those hashes from authoritative, immutable artifact resolvers and bind them to exact feature rows, transform configuration, fit dataset and split plan. Until then, the report is a reproducible audit record, not an independently authenticated signature.

### 5.4 Prediction/outcome binding

- Every OOS/holdout sample must exactly cover the corresponding split partition; partial subsets, duplicate keys or extra samples are rejected.
- Sample fold index and split role must match the plan.
- Actual direction, outcome-availability timestamp, label SHA and realized net return must match the bound `LabelRecord`.
- All prediction probabilities, prediction direction, event time, R outcome and regime are included in the sample-set digest.
- Metrics recompute and check the sample-set digest/count against the binding report.

### 5.5 Metrics

Required evaluation includes:

- 3-class confusion matrix and per-class/macro precision, recall and F1 for LONG, SHORT and NO_TRADE.
- Multiclass Brier score (mean of per-row sum of squared class-probability errors divided by 3) and Expected Calibration Error.
- Directional performance, fold-level OOS consistency and regime breakdown.
- Net expectancy in R, profit factor and max drawdown in R, computed in event-time order.
- Accuracy alone can never accept a model.
- Acceptance requires a passing leakage report, sample-binding report, minimum trade/sample counts, positive net expectancy, profit factor >= 1 and every manually approved metric threshold.

**Interpretation limit:** these label-derived metrics are not a portfolio backtest. Concurrent positions, capital allocation, partial fills, funding cashflows, portfolio-level equity curves and execution queue effects require simulator-level evaluation and must not be inferred from label metrics alone.

### 5.6 Final holdout governance

`HoldoutEvaluationLedger` uses SQLite with one evaluation per split-plan SHA, across candidates, and a database transaction. It requires a persistent ledger path. The project must choose one canonical ledger path, back it up, restrict write access and treat moving/deleting/replacing it as a governance reset. The file-based ledger cannot prevent an administrator from intentionally replacing the database; that remains an operational owner control.

## 6. Initial provider/feed decisions (read-only research adapters)

These choices reflect the adapters and provider evaluation already present in this repository. They are not proof of current account entitlement, API-key validity, legal data rights or live trading eligibility.

| Segment / use | Initial provider and feed | Access/cost rationale recorded in repo | Current gate |
|---|---|---|---|
| US listed equities/ETFs | Alpaca Market Data, `iex` Basic feed | Initial lower-cost/basic-feed research path; explicit feed prevents silent substitution. It is not consolidated SIP coverage. | INITIAL SELECTION; account key, coverage and price/terms need owner verification |
| US listed options | Alpaca `indicative` Basic feed for adapter/schema exploration only | Basic-tier indicative data is derived/modified and is not equivalent to OPRA. Do not use it for quote-faithful execution-cost or final options acceptance. | INITIAL SELECTION for schema exploration; OPRA entitlement/licensing is a separate approval gate |
| India cash/index/futures/options | Zerodha Kite Connect | Existing repository adapter and instrument archive; expired option intraday history must be captured before expiry. | INITIAL SELECTION; user account/API access and current subscription charge not verified in this archive |
| Crypto spot | Coinbase Exchange public market-data adapter | Public read-only REST/WebSocket interface in the repository; no API key in the adapter path. | INITIAL SELECTION; rate limits, regional availability and data-use terms still apply |
| Crypto perpetuals | CoinDCX public derivatives adapter | Explicitly selected in `ml_data/crypto/config.py`; Binance USD-M/COIN-M remain deactivated and not allowlisted. | INITIAL SELECTION; terms restrict redistribution/display; internal use must be reviewed; historical funding/OI availability is not established by this code bundle |
| US equity-index futures | Databento `GLBX.MDP3` | Repository provider evaluation selected this dataset and documents usage-based pricing. | SELECTED BUT BLOCKED; API key, actual dataset cost and CME non-display/internal-use licensing must be approved |

**Provider conflict resolution:** Coinbase is the initial spot provider; CoinDCX is the selected crypto derivatives provider. Binance is inactive and blocked by the provider allowlist; Deribit is not selected. This matches `ml_data/crypto/config.py` and `docs/ml_data/CRYPTO_ADAPTER.md`.

**No price numbers are asserted here.** Pricing is usage/plan/account dependent and the uploaded repository snapshot does not contain valid invoices or confirmed account entitlements. The account owner must compare current charges before enabling a provider. All adapters in this Phase 0 scope are for data access/research; this register does not authorize order placement.

## 7. Decision owners and sign-off responsibilities

| Decision | Responsible owner role | Named person | Status |
|---|---|---|---|
| Market-data vendor, feed, credential and data-rights approval | Data/provider owner | UNASSIGNED | NEEDS MANUAL APPROVAL |
| Label definition and execution cost schedule | Execution/market microstructure owner | UNASSIGNED | NEEDS MANUAL APPROVAL |
| Model role contracts and model lifecycle | ML/research owner | UNASSIGNED | NEEDS MANUAL APPROVAL |
| Hard limits and kill-switch policy | Risk owner | UNASSIGNED | NEEDS MANUAL APPROVAL |
| Splits, leakage protocol and acceptance thresholds | Validation/research owner | UNASSIGNED | NEEDS MANUAL APPROVAL |
| Online learner promotion approver | Independent model reviewer | UNASSIGNED | NEEDS MANUAL APPROVAL |
| Phase 0 exit-gate acceptance | Project owner | Project owner (name/identity not supplied in repository) | NEEDS MANUAL APPROVAL |

A functional owner label in source code (for example `quant_tabular_research`) is not a named, authorized human reviewer.

## 8. Unresolved owner decisions (must be filled before Phase 0 acceptance)

1. Venue-specific maker/taker commissions, fixed fees, per-contract fees, taxes and applicable cost source documents/SHA values.
2. Slippage calibration method and segment/order-type assumptions.
3. Per-segment position, per-trade risk, gross exposure, leverage, daily loss, drawdown, spread and participation limits.
4. Per-segment market-data freshness defaults and overrides, including the exact meaning of data age (source timestamp vs receive timestamp).
5. Train/validation/test window durations, expanding vs rolling selection per segment, embargo duration, final holdout start, and minimum records/trades.
6. All `ModelAcceptanceThresholds` values and per-segment minimum regime coverage.
7. Named owners and independent manual promotion approver.
8. Account-level provider access/entitlements, fees, data retention/display rights, and CME/OPRA licensing where relevant.
9. Canonical persistent path, owner and backup/ACL policy for the SQLite final-holdout ledger.
10. Actual baseline performance metrics. These must be measured on a frozen dataset and code/config commit; no performance values are invented in Phase 0.

## 9. Phase 0 exit-gate status

- Architecture and schema definitions: documented and implemented to the extent listed in the canonical contracts.
- Labels/execution, six model I/O boundaries, deterministic safety and chronological-validation definitions: implemented as versioned Phase 0 contracts, with the above owner-specific numerical values and provider entitlements pending.
- Provider/feed initial choices: recorded as provisional read-only research selections.
- Baseline performance metrics: **NOT MEASURED**. A trained/evaluated candidate and frozen evaluation dataset are required; those belong to the next implementation/measurement milestone.
- Manual approval and accepted Git commit: **NOT COMPLETE**.

Therefore, the Phase 0 checklist definitions can be marked complete for design preparation, but the **Phase 0 exit gate is not approved** until Sections 8 and the baseline metrics record are completed by the project owners.

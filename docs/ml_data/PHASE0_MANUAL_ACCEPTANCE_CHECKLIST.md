# Phase 0 — Manual Acceptance Checklist

**Status:** Prepared for review; not approved.  
**Date:** 2026-11-29

This checklist is the owner sign-off record. A code implementation or passing unit tests does not constitute manual approval.

## A. Labels and execution assumptions

- [ ] Confirm `NEXT_BAR_OPEN`, contiguous-bar requirement and same-session policy for each segment.
- [ ] Approve per-venue/per-segment maker and taker fee schedules with source reference and SHA-256.
- [ ] Approve fixed fee and per-contract fee assumptions and modeled order quantity.
- [ ] Approve spread source (static profile or dynamic Step 3 evidence) and maximum evidence age.
- [ ] Approve slippage method/value for order type and instrument segment.
- [ ] Approve tax assumptions with relevant market/jurisdiction review.
- [ ] Confirm adverse stop-first handling for ambiguous same-candle TP/SL collisions and stop-gap execution at worse open.
- [ ] Confirm horizon and timeout exit semantics.

## B. Model I/O boundaries

- [ ] Approve numerical, regime, vision, outcome, fusion and online-learner role responsibilities and allowed inputs.
- [ ] Approve exact output schemas and required provenance for each role.
- [ ] Name role owners (the source currently contains functional labels only).
- [ ] Name an independent online-model promotion approver.
- [ ] Approve model lifecycle transitions and retraining/update cadence.

## C. Hard safety policy

- [ ] Approve max position units by segment.
- [ ] Approve max risk per trade by account/segment.
- [ ] Approve max gross exposure and valuation basis.
- [ ] Approve max leverage by segment.
- [ ] Approve daily loss and max drawdown limits and reset/reference rules.
- [ ] Approve max spread and participation limits by segment.
- [ ] Approve data freshness by provider/feed and definition of age.
- [ ] Approve calendar/session verification source and fail-closed behavior.
- [ ] Name the risk owner and kill-switch operator.

## D. Historical validation

- [ ] Approve expanding or rolling strategy by segment.
- [ ] Approve train, validation and OOS test window lengths.
- [ ] Approve embargo duration and any segment-specific purging policy.
- [ ] Freeze final holdout start timestamp before any candidate selection.
- [ ] Approve minimum train/validation/test records and minimum number of actionable trades.
- [ ] Approve precision/recall/F1, Brier, ECE, positive-fold, expectancy, profit-factor, drawdown and regime thresholds.
- [ ] Approve the authoritative feature/preprocessing artifact resolver required for Phase 1 leakage audits.
- [ ] Approve canonical persistent SQLite holdout-ledger path, ACL and backup policy.

## E. Provider/feed and ownership decisions

- [ ] Confirm Alpaca IEX Basic for US equity research; confirm coverage and current account price/entitlement.
- [ ] Confirm Alpaca indicative options is only for schema exploration; decide whether/when OPRA entitlement is required.
- [ ] Confirm Zerodha Kite account/API access, current subscription fee and archival requirements for expiring options.
- [ ] Confirm Coinbase spot access/data rights.
- [ ] Confirm CoinDCX derivatives access, fee schedule, internal data-use rights and availability of historical funding/OI.
- [ ] Confirm Databento GLBX.MDP3 account, data cost and CME non-display/internal-use license before enabling futures data.
- [ ] Confirm Binance remains inactive and not allowlisted; confirm Deribit is not selected.
- [ ] Assign named data, execution, model, risk, validation and final approval owners.

## F. Baseline metrics and exit gate

- [ ] Fill `PHASE0_BASELINE_METRICS_TEMPLATE.md` using frozen dataset, config, code and split-plan hashes.
- [ ] Record baseline scanner/rule-based strategy metrics separately from ML model metrics.
- [ ] Record ML model metrics only after an actual trained candidate has been evaluated.
- [ ] Confirm OOS and final holdout sample binding and one-use ledger evidence.
- [ ] Review all unresolved items in `PHASE0_DECISION_REGISTER.md`.
- [ ] Accept and commit the Phase 0 contracts with an explicit commit SHA.

**Final decision:** `PENDING`.  
**Project owner:** `UNASSIGNED`.  
**Approval timestamp (UTC):** `TBD`.  
**Accepted commit SHA:** `TBD`.

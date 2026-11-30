# End-to-End ML System Architecture & Acceptance Matrix

## 1. Provider & Data Blockers (`BLOCKED`)
- **Alpaca Consolidated SIP (`feed="sip"`)**: `BLOCKED_BY_PROVIDER_ACCESS` — local credentials (`ALPACA_KEY_ID/ALPACA_SECRET_KEY`, `ALPACA_API_KEY/ALPACA_API_SECRET`, `v6_data_credential`) are `ABSENT`. No live 20–30-symbol pilot or full-universe SIP download could be executed (`DATA_VERIFIED`: **none**).
- **Authoritative Historical NASDAQ/NYSE Listing & Delisting Vendor**: `BLOCKED_BY_PROVIDER_ACCESS` / `NEEDS_OWNER_APPROVAL` — no licensed historical exchange-wide listing/delisting vendor is configured; the persisted `ml_data/universes/security_master/` remains a 93-symbol smoke-test seed (`INCOMPLETE_HISTORICAL_LISTING`).

## 2. Implemented & Verified Architecture
### Feature Engineering (`ml_data/features/`)
- `indicators.py`: 27 strictly causal point-in-time features covering price action, candle anatomy, relative volume, session VWAP deviation, ATR(14), realized volatility, Bollinger Bands, EMA/MACD/RSI, causal SMC (`bos_choch`, `liq_sweep`, `fvg` with 2-bar confirmation lag), and multi-timeframe `15m` / `1h` closed-bar context (`timestamp_end_utc <= 5m.timestamp_end_utc`).
- `builder.py`: `FeatureSnapshot` with SHA-256 content digest and Zstd Parquet persistence (`write_feature_snapshots_parquet`, `read_feature_snapshots_parquet`).

### Six ML Components (`ml_data/models/`)
1. **NumericalModel** (`ModelRole.NUMERICAL_MODEL`): CPU-friendly pure-Python L2-regularized `SoftmaxLinearModel` with in-fold standardization & temperature scaling → `NumericalModelOutput`.
2. **RegimeModel** (`ModelRole.REGIME_MODEL`): 4-class (`TREND`, `RANGE`, `HIGH_VOL`, `ILLIQUID`) classifier → `RegimeStateDistribution`.
3. **VisionModel** (`ModelRole.VISION_MODEL`): Deterministic spatial RGB feature extractor over validated 8-bit RGB sRGB PNG chart bytes → `VisionModelOutput`.
4. **OutcomeModel** (`ModelRole.OUTCOME_MODEL`): 3-class (`target_first`, `stop_first`, `horizon_exit`) + horizon move estimator → `OutcomeModelOutput`.
5. **FusionModel** (`ModelRole.FUSION_MODEL`): Meta-learner combining component outputs bound to `DecisionPolicyArtifact` → `FusionModelOutput`.
6. **ControlledOnlineLearner** (`ModelRole.ONLINE_LEARNER`): Bounded-step candidate update creating an unpromoted `OnlineUpdateProposal` validated by `validate_online_update_guard()` (never mutates approved weights).

### Benchmarks & Validation (`ml_data/models/benchmarks.py`, `ml_data/models/pipeline_e2e.py`)
- Compares `FusionModel` and `NumericalModel` against **Scanner V6 SMC Baseline**, **Momentum EMA**, and **Buy & Hold** on identical `WalkForwardPlan` OOS test folds with purging, embargo, `run_leakage_audit()`, `bind_oos_samples_to_plan()`, `compute_validation_metrics()`, and `evaluate_model_acceptance()`.

## 3. Acceptance Matrix
| Stage | Status | Notes |
|---|---|---|
| Live Consolidated SIP Pilot & Full Universe Acquisition | `BLOCKED` | Alpaca credentials absent (`BLOCKED_BY_PROVIDER_ACCESS`); IEX fallback prohibited. |
| Live Historical NASDAQ/NYSE Security Master | `BLOCKED` | Licensed historical listing/delisting vendor not configured. |
| Phase 0/1 Contracts, Storage, Replay, Charts | `VERIFIED` | Existing Phase 0/1 suite passes in full. |
| Point-in-Time Features & Zero Look-Ahead | `VERIFIED` | Tested for causality, MTF alignment, and Parquet round-trip. |
| Six ML Components, Boundaries & Online Guard | `VERIFIED` | Tested with `ModelArtifact`, `CalibrationRef`, `VisionModel` PNGs, and `validate_online_update_guard()`. |
| Walk-Forward Validation, Leakage Audit & Benchmarks | `VERIFIED` | Tested end-to-end on synthetic data; live `DATA_VERIFIED` awaits SIP access. |

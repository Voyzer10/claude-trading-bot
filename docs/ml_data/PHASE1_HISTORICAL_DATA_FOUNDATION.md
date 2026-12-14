# Phase 1 — Complete Point-in-Time US Equity Historical Data Foundation

**Status**: `IMPLEMENTED` locally; **`BLOCKED BY PROVIDER ACCESS`** for live consolidated SIP bulk download and **`NEEDS OWNER APPROVAL`** for historical listing data source & date range.

---

## 1. Approved Owner Decisions (Authoritative)

- **Instrument Scope**: Common stocks (`COMMON_STOCK`) and ADRs (`ADR`) only. Excluded: `ETF`, `PREFERRED`, `WARRANT`, `RIGHT`, `UNIT`, `BOND`, `MUTUAL_FUND`, `UNKNOWN`.
- **Exchanges**: `XNAS` (NASDAQ) and `XNYS` (NYSE) only. Excluded: `XASE` (NYSE American), `ARCX` (NYSE Arca), `OTCM` (OTC), `BATS`/Cboe, `IEXG`, etc.
- **Historical Membership**: Point-in-time (`[effective_start_utc, effective_end_utc)`), including delisted securities, historical ticker changes, and exchange transfers.
- **Market Data Feed**: Consolidated **SIP** (`feed="sip"` mandatory; silent IEX fallback forbidden; never mix IEX and SIP in one partition).
- **Timeframes**: `5m` canonical, `15m` and `1h` context candles.
- **95-Symbol List**: Retained strictly as a smoke-test subset (`--smoke-test`), never as the complete canonical universe.

---

## 2. Point-in-Time Security Master & Universe Artifacts (`ml_data/universes/security_master.py`)

Persisted under `ml_data/universes/security_master/`:
- `security_master_current.parquet`
- `security_listing_history.parquet`
- `symbol_mapping_history.parquet`
- `point_in_time_universe_snapshots/`
- `universe_version_manifest.json`

**Important Coverage Distinction**: Current-only directory snapshots (`source_verified=False`) are marked `INCOMPLETE_HISTORICAL_LISTING` and are never represented as complete historical membership.

---

## 3. Consolidated SIP Ingestion & Scalability (`ml_data/pipeline/ingestion.py`, `runner.py`)

- `verify_sip_entitlement(client)` probes `feed="sip"` before bulk ingestion and stops with `BLOCKED_BY_PROVIDER_ACCESS` if unavailable.
- `fetch_instrument_5m()` splits `[start_utc, end_utc)` across active `SymbolMappingRecord` intervals to query the historical ticker active during each period.
- `fetch_universe_5m_streaming()` processes multi-thousand-security universes in bounded batches with configurable concurrency, per-instrument checkpointing, and an explicit `failed_retry_queue`.
- Coverage Reports: `ml_data/datasets/reports/us_5m_coverage.json` and `ml_data/datasets/reports/us_5m_coverage.md` separate `historical_universe_coverage_status` from `sip_entitlement`.

---

## 4. Quality, Corporate Actions, Storage & Chart Parity

- `QualityReport` (`ml_data/pipeline/quality.py`): Measures original order, duplicates, missing/invalid/OHLCV/timezone/session violations, `feed_mismatch_count`, and `historical_symbol_mismatch_count` **before** sorting or deduplication.
- `CorporateActionEvent` (`ml_data/pipeline/corporate_actions.py`): Supports `SPLIT`, `REVERSE_SPLIT`, `CASH_DIVIDEND`, `SYMBOL_CHANGE`, `EXCHANGE_TRANSFER`, `DELISTING`, `MERGER` with `announcement_date_utc`, `verification_status`, `content_sha256`, point-in-time filtering, and double-adjustment prevention.
- **3-Layer Immutable Storage** (`ml_data/pipeline/storage_layers.py`): `RAW` (`.json.gz`), `CANONICAL` (`feed=sip/exchange=<MIC>`), `RESEARCH` (`feed=sip/adj=<MODE>/exchange=<MIC>`), plus `compact_parquet_partitions()` and `replay_dataset()`.
- **Chart Snapshots** (`ml_data/charts/renderer.py`): Renders deterministic 8-bit RGB sRGB PNGs from persisted canonical Parquet partitions with `ChartDataParityReport`.

---

## 5. Manual Acceptance Checklist & Remaining Blockers

- [ ] **`BLOCKED BY PROVIDER ACCESS`**: Provide Alpaca credentials with **Consolidated SIP** entitlement and historical delisted-ticker access.
- [ ] **`BLOCKED BY DATA SOURCE`**: Supply an authoritative historical NASDAQ/NYSE listing & delisting master (since current-only directories are `INCOMPLETE_HISTORICAL_LISTING`).
- [ ] **`NEEDS OWNER APPROVAL`**: Confirm approved historical date range, commercial redistribution/licensing terms, default `AdjustmentMode`, and `partial_policy`.
- [ ] Review all automated test results before committing or starting Phase 2.


## Independent Audit Remediation Summary
- **Full / Snapshot CLI**: Loads and SHA-256-verifies the persisted security master (`ml_data/universes/security_master/universe_version_manifest.json`), validates historical membership completeness, constructs `AlpacaDataClient` from configured credentials, verifies explicit SIP entitlement (`verify_sip_entitlement`), and refuses live ingestion if SIP or credentials are unavailable. `--smoke-test` is strictly explicit opt-in.
- **Ingestion Coverage Classification**: Validates retrieved bars against `USEquityCalendarAdapter` expected-bar schedules, distinguishing `RETRIEVED`, `PARTIALLY_RETRIEVED`, `NO_DATA_AVAILABLE`, `INACTIVE_DURING_PERIOD`, `DELISTED_BEFORE_PERIOD`, `HISTORICAL_SYMBOL_UNRESOLVED`, `ACCESS_UNAVAILABLE`, `INVALID_RESPONSE`, and `FEED_MISMATCH`.
- **Corporate Actions**: Enforces explicit `as_of_utc` point-in-time filtering, `VERIFIED`-only events, deterministic ex-dividend reference-price adjustment factors, and anti-double-adjustment guards.
- **Compaction & Replay**: `compact_parquet_partitions_detailed` deduplicates by canonical candle key `(instrument_id, timeframe, timestamp_start_utc, adjustment_mode, provider_feed)` and fails closed (or quarantines) conflicting duplicates; `replay_dataset` verifies the full RAW → Quality → Canonical 5m → Corporate Actions → 15m/1h → Manifest → Chart chain.
- **Chart Renderer**: Renders candlesticks, volume panel, EMA/SMA/Bollinger/VWAP overlays, and session markers from persisted candle snapshots with strict `timestamp_end_utc <= decision_timestamp_utc` enforcement.

## Phase 1 Acceptance & Coverage Classification

### 1. Security Master Source & Coverage Status
- **Exchange Scope**: `XNAS` (NASDAQ) and `XNYS` (NYSE) only.
- **Eligible Security Types**: `COMMON_STOCK` and `ADR` (via authoritative classification, never ticker-name heuristics).
- **Current Persisted Artifact (`ml_data/universes/security_master/`)**: Contains `93` common stocks seeded from the 95-symbol smoke-test fixture (`source_verified=False`, `coverage_status=INCOMPLETE_HISTORICAL_LISTING`, `0` ADRs). It is **not** an exchange-wide historical security master.
- **Historical Listing / Delisting, Symbol Changes & Exchange Transfers**: Supported in schema and logic (`PointInTimeSecurityMaster`, `ListingPeriodRecord`, `SymbolMappingRecord`, `AuthoritativeSecurityMasterProvider`, half-open `[start, end)` intervals, `INACTIVE_UNVERIFIED` without fabricated delisting dates); live exchange-wide historical vendor ingestion is `BLOCKED_BY_PROVIDER_ACCESS` / `NEEDS_OWNER_APPROVAL`.

### 2. Status Classification Matrix
| Component | Status | Notes |
|---|---|---|
| Point-in-Time Security Master & Identity Separation | `INTEGRATION_VERIFIED` | Verified locally with mocked historical delistings, ticker changes, transfers, ADRs, and SHA-256 manifest verification. |
| Authoritative Exchange-Wide Historical Listing/Delisting Data | `BLOCKED_BY_PROVIDER_ACCESS` | No live NASDAQ/NYSE historical listing/delisting vendor feed configured; 93-symbol seed remains `INCOMPLETE_HISTORICAL_LISTING`. |
| Normal CLI (`--universe full\|snapshot`, `--verify-only`, `--dry-run`, `--smoke-test`) | `INTEGRATION_VERIFIED` | Loads & verifies persisted security master, initializes `AlpacaDataClient` from configured credentials, fails closed on empty/incomplete/unauthenticated state. |
| Consolidated SIP Entitlement & Historical Retrieval | `INTEGRATION_VERIFIED` (mocked) / `BLOCKED_BY_PROVIDER_ACCESS` (live) | Strict `feed="sip"` enforcement, no IEX fallback, calendar expected-bar coverage classification (`RETRIEVED` vs `PARTIALLY_RETRIEVED`). Live Alpaca credentials absent. |
| Corporate Actions (Splits, Ex-Dividend Reference, PIT, Anti-Double-Adjustment) | `INTEGRATION_VERIFIED` | Deterministic ex-dividend reference price factor, explicit `as_of_utc`, `VERIFIED`-only enforcement. |
| 3-Layer Storage, Deduplicating Compaction & Raw Provenance | `INTEGRATION_VERIFIED` | Canonical-key deduplication, conflict failure/quarantine, secret-stripped raw request/pagination metadata. |
| Full-Pipeline Replay & Chart Rendering/Parity | `INTEGRATION_VERIFIED` | Replays RAW → Quality → Canonical 5m → CA → 15m/1h → Manifest → Chart PNG/Overlays/Parity. |
| Live Provider Data Reconciliation | `DATA_VERIFIED` (**NONE**) | Zero live SIP bars retrieved; all verification is local/mocked. |
| Historical Security-Master & Corporate-Action Vendor Selection | `NEEDS_OWNER_APPROVAL` | Owner sign-off required on licensed historical NASDAQ/NYSE listing/delisting and corporate-action data sources. |

### 3. Final One-Pass Remediation Controls
- **Security Master**: Rejects overlapping `SymbolMappingRecord` intervals, contradictory `ACTIVE` + `delisting_effective_utc` records, `INACTIVE_UNVERIFIED` members in `reconstruct_universe_at()`, and ambiguous ticker/instrument resolution. Includes `parse_nasdaq_symbol_directory()` for current NASDAQ/NYSE directory parsing (never inferring historical completeness).
- **Pipeline & CLI**: Both `--universe full` and `--universe snapshot` fail closed on incomplete historical membership unless `--allow-incomplete-universe` is explicitly passed; `--universe snapshot` filters `PointInTimeSecurityMaster` via `filter_to_snapshot()`.
- **Corporate Actions**: `CorporateActionCoverageEvidence` provides verifiable, SHA-256-bound event-coverage attestation alongside mandatory `as_of_utc`.
- **Data Quality**: Verified no-trade (`VALID_NO_TRADE`) requires explicit `volume == 0`, flat OHLC, and explicit `trade_count == 0` (or `no_trade_verified=True`); never inferred when `trade_count` is absent.
- **Raw Provenance & Replay**: `raw_pages` archives `request_params`, `ticker_window`, `page_token`, `next_page_token`, `request_id`, `status_code`, and `response_body` (`*.pages.json.gz`), and `replay_dataset()` reconciles `raw_pages` against `raw_bars` and canonical 5m/15m/1h outputs.

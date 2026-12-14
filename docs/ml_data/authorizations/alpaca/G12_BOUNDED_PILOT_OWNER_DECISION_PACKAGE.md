# G12 Bounded Historical SIP Pilot — Owner Decision Package (PROPOSED — NOT AUTHORIZED)

**Status:** `NOT AUTHORIZED / OWNER SIGN-OFF REQUIRED`  
**Worktree / Branch / Base Commit:** `E:\trading-bot\claude-trading-bot-o2-cli-v1` (`feat/o2-foreground-pilot-cli-v1` @ `564067d6617069cd97976e184436ca8be57c4e78`)  
**CLI Module:** `ml_data/pipeline/pilot_o2_cli.py`

---

## 1. Exact Cryptographic Plan & Roster Bindings

| Artifact | Version / Spec | Verified SHA-256 | Source |
|---|---|---|---|
| **Pilot Request Plan** | `alpaca-pilot-request-plan-1.0.0` | `7eaf6f5ce4b7e2da7d81330304c2815d57650aa2b4cabd41e6a8362504ce05ab` | `ml_data/providers/request_plan.py`, `12_FINAL_BOUNDED_PILOT_SPECIFICATION.md` |
| **Pilot Roster / Identity Table** | `phase2_4_pilot_roster_v1` | `936c703af579ffb57c3a6fbc576b934ada7617d0845003a1eb599a55c711147b` | `ml_data/providers/pilot_roster.py` |

---

## 2. Pilot Scope, Symbols, Windows & Hard Caps

- **Endpoint & Credentials:** `GET /v2/stocks/bars` (`data.alpaca.markets`); Paper Trading key (`PK...`) strictly enforced; zero live brokerage / order / trading endpoints.
- **Feed / Timeframe / Adjustment:** `feed=sip`, `timeframe=5Min` (`5m`), `adjustment=raw`, `asof=MANDATORY`, holdout cutoff `< 2026-01-01` enforced fail-closed (`HoldoutAccessError`).
- **Frozen Roster (4 symbols, 0 ADRs, 0 delisted):**
  - `AAPL` (`positive`)
  - `ABBV` (`positive`)
  - `FB` (`positive_asof_sensitive`, tests `asof` before 2022 Meta rename)
  - `LIN` (`negative_control` — deliberately absent from `pilot_resolver()`, fails DQ as `FAILED_DQ` with `0` bars committed; empirical mapping finding only)
  - Unfilled slots: `ADR`, `DELISTED` (must **never** be inferred from pilot success).
- **Windows (2 windows x 4 symbols = 8 chunks):**
  - `W1_2016Q1`: `[2016-01-01T05:00:00+00:00, 2016-04-01T04:00:00+00:00)`, `asof=2016-03-31`, `61` XNYS sessions, `4,758` regular slots/symbol, `page_cap=3`.
  - `W2_2017NOV`: `[2017-11-20T05:00:00+00:00, 2017-12-02T05:00:00+00:00)`, `asof=2017-12-01`, `9` XNYS sessions (incl. 2017-11-23 holiday & 2017-11-24 early close), `666` regular slots/symbol, `page_cap=2`.
- **Rate Limits & Request Budget:**
  - Expected HTTP requests: `12` (`8` chunks); worst-case planned ceiling: `60` (`max_retries=2`); hard persistent ledger cap: `150` (`_pilot_budget`, hash-chained ledger bound to `plan.sha256`).
  - Account-wide cross-process rate gate (`AlpacaAccountRateGate`): `<= 100 RPM` ceiling (`min(100, plan 200, server header)`), consecutive-429 circuit breaker, shared via `$ALPACA_ACCOUNT_LIMITER_DIR` or `~/.trading-bot/alpaca_account_limiter`.
- **Destination, Memory & Storage Assumptions:**
  - Isolated output root: `E:\trading-bot\pilot_storage_o2_pending` (strictly outside all git worktrees, `local_market_data/`, frozen `2020–2025` archives, and `2026+` holdout; currently does not exist).
  - Pre-launch size estimate from `12_FINAL_BOUNDED_PILOT_SPECIFICATION.md`: `<= ~15 MB`; hard CLI stop cap: **`25 MiB`** checked pre-chunk and post-chunk (`DownloadSizeLimitError`).
  - **Retention Notice:** Active-subscription storage only unless `O2_PROVIDER_PERMISSION_REQUIRED.md` resolves indefinite retention (`MSA §20(d)` 5-business-day post-termination delete rule applies if MSA governs).

---

## 3. Stop Conditions, Rollback & Required Checks

- **Fail-Closed Refusal Before Disk/Network Writes:** Missing/unapproved O-2 bundle, missing non-TEMP `--owner-storage-ref` (`OWNER-AUTH-YYYY-MM-DD-...`), missing `--g6-ref`, missing `--g12-ref`, non-`PK` key, or unsafe destination refuses cleanly before directory creation.
- **Runtime Stop Conditions:** Any HTTP `4xx`/`5xx`, `RateLimitedError` / breaker trip, `PaginationIncompleteError`, `RequestBudgetExhaustedError` (`150` hard cap), `DownloadSizeLimitError` (`25 MiB` cap), SQLite conflict quarantine (`CONFLICT_QUARANTINED`), or unexpected commit of negative-control `LIN` (`exit_code=1`).
- **Rollback:** Isolated output directory `E:\trading-bot\pilot_storage_o2_pending` can be removed without touching code, repo, frozen `2020–2025` archive, or `2026+` holdout (preserving audited ledger if launched per AC-20).
- **Completion Verification:** Operator verifies `AC-01`..`AC-20` locally from `run_manifests/`, `normalized/ingestion.sqlite3`, `quality/`, and `_pilot_budget/` (AI coding agents inspect metadata/counts/hashes/DQ statuses only — never raw OHLCV bar rows).

---

## 4. Exact Prerequisites Before G12 Sign-Off Can Be Granted

1. Resolve `O2_OWNER_APPROVAL_REQUIRED.md` (`OD-AGREEMENT` `R3-01`, `R3-13` subscriber eligibility, approved `O2_ALPACA_STORAGE_RETENTION_AUTHORIZATION.*` + `.sha256`, and non-TEMP `OWNER-AUTH-YYYY-MM-DD-...`).
2. Issue explicit bounded-pilot `--g6-ref` (e.g., `A1-2026-12-12-SIP-2016-2017-2025`).
3. Verify free space on `E:` on pilot launch day (`G11`).
4. Issue signed written G12 authorization explicitly naming `plan.sha256 = 7eaf6f5ce4b7e2da7d81330304c2815d57650aa2b4cabd41e6a8362504ce05ab`, `pilot_roster` SHA-256 `936c703af579ffb57c3a6fbc576b934ada7617d0845003a1eb599a55c711147b`, reviewed base commit `564067d6617069cd97976e184436ca8be57c4e78`, and `--g12-ref`.

# Phase 1 Remediation — Pilot Cohorts 1 & 2

Status: **Stage A (code correctness) implemented. Stages B, C, D not started. Phase 1 exit: BLOCKED.**

Original pilot datasets (`pilot_sip_desktop_v1`, `pilot_sip_cohort2_v1`, `pilot_sip_repairs_v1`,
`pilot_sip_corporate_actions_v1`, `pilot_sip_calendar_provenance_v1`, `pilot_sip_gap_recovery_v1`) are immutable.
Nothing here writes to them; regenerated data goes to new versioned, gitignored directories.

## 1. Finding → source → fix checklist

| # | Audit finding | Source (root cause) | Change | Tests | Evidence | Remaining manual / external action |
|---|---|---|---|---|---|---|
| A1 | Chunk-boundary duplicate bars (C1: 23, C2: 7; e.g. CRM 2025-01-01 00:00 UTC) | `pilot_sip.YEAR_CHUNKS` windows share their boundary; Alpaca's `end` is inclusive; `quality.measure_and_normalize_raw_bars` never clipped bars to the requested window | Normalization semantics **v2** (`norm-v2-half-open-window`): bars outside `[start, end)` rejected as `OUT_OF_REQUESTED_WINDOW`, counted, never stored. Raw payload still archived exactly as returned. New `storage_layers.merge_chunk_candles`: unique key = (instrument_id, timeframe, UTC start, adjustment, feed); identical duplicates kept once and recorded; conflicts raise `ChunkBoundaryConflictError` (or are quarantined, both sides, no winner). Pilot uses v2. | `test_crm_2025_01_01_*`, `test_conflicting_boundary_records_*`, `test_downstream_15m_and_1h_must_be_derived_after_dedup`, `test_merge_and_persist_are_deterministic`, `test_year_chunks_are_contiguous_half_open_and_bucket_aligned` | 20/20 Stage A tests pass | Regenerate both cohorts under v2 into versioned dirs (Stage B/D) |
| A1b | (new) Legacy boundary duplicates in 15m/1h are **conflicting**, not identical: the earlier chunk derived a partial bucket from the lone boundary bar | Same root cause | Derived bars must be re-derived from de-duplicated 5m; `merge_chunk_candles` refuses them; `replay_all` cross-check compares stored 15m/1h with the de-duplicated derivation | `test_downstream_15m_and_1h_must_be_derived_after_dedup` | — | Same regeneration |
| A2 | `replay_verified_symbols=20` with replay of only 40/140 chunks; `manifest_verified_symbols` = "has bars" | `pilot_sip.run_pilot` replayed only years 2020/2026; resumed chunks never replayed; manifest count incremented on `bar_count > 0` | Per-chunk records (manifest + replay, VERIFIED / FAILED / NOT_VERIFIED); every chunk replayed, resumed chunks too (`RawProviderArchive.load_record`); pure `summarize_chunk_verification`; summary fields `expected_chunks`, `{manifest,replay}_{verified,failed,unverified}_chunks`, per-symbol COMPLETE / PARTIALLY_VERIFIED / FAILED / NOT_VERIFIED; symbol counts = COMPLETE symbols only; `evaluate_pilot_cli_exit` requires chunk evidence (`CHUNK_LEVEL_EVIDENCE_MISSING` otherwise) | `test_one_verified_chunk_of_seven_*`, `test_forty_of_140_*`, `test_missing_replay_evidence_is_never_success`, `test_manifest_and_replay_verification_are_separate_*`, end-to-end `test_run_pilot_end_to_end_chunk_evidence_then_resume` | e2e: 4/4 chunks verified fresh and on resume | — |
| A3 | No replay-all command | — | `python -m ml_data.pipeline.replay_all` (read-only, resumable, per-chunk evidence fingerprinted over every input byte; cross-chunk uniqueness, derived-vs-5m, chart provenance) | e2e test incl. tamper cases (corrupt partition → FAILED, missing raw → NOT_VERIFIED, output inside data root refused) | Smoke on real data, see §4 | Full 280-chunk run is Stage D |
| A4 | Calendar rule change (post-market 17:00 ET on early-close days, commit 1b6ba89) hidden behind unchanged calendar versions; rejected bars not reported | `us/config.USCalendar.postmarket_close_early` added without a version; quality report / manifest named only the calendar *source* version | Session-rules version + fingerprint separate from calendar source version (`us/config.py`: `SESSION_RULES_V1_LEGACY`, `SESSION_RULES_V2`, `session_rules_version`, `session_rules_fingerprint`, `with_session_rules`); v2 quality reports and manifests record semantics, rules version, fingerprint, calendar version, `rejected_by_reason`; coverage report shows rejected bars by reason and chunk verification | `test_session_rules_v2_and_legacy_v1_on_the_audit_cases`, `test_dst_transitions_*`, `test_early_close_days_*`, `test_v2_normalization_rejects_and_counts_*`, `test_v2_manifest_records_*`, `test_legacy_semantics_report_is_unchanged_by_v2_fields` | Smoke: C1 HD 2020 reproduces quality/canonical under legacy-v1, fails under current | Regenerate C1 (§4) |
| A5 | Storage `total` vs components unclear | `pilot_sip.run_pilot` summed separate directory walks without definitions | `pilot_sip.storage_accounting`: one walk, each file attributed once by top-level dir; definitions in the summary; `storage_bytes` keys and meaning unchanged | `test_storage_accounting_components_are_subsets_never_double_counted` | — | — |
| A6 | Re-running the pilot into an original dataset would mix semantics and rewrite its reports | `check_output_isolation` allowed cohort1 to RESUME `pilot_sip_desktop_v1` | `check_normalization_semantics`: refuses any dataset whose chunks are not v2 | `test_legacy_semantics_dataset_is_refused_v2_dataset_is_accepted` | — | Use a new `--output-dir` |
| B1 | C2: missing regular bars without evidence (audit said 9,251; recomputed **9,258**, see B1 report) | No gap-recovery / trade-evidence run for C2; classifier treated absent trade evidence as zero trades; gap-recovery CLI / run hard-wired to Cohort 1 symbols and evidence dir | **B1 done (offline):** inventory via `build_missing_candle_inventory` (reused unchanged) + `gap_evidence_plan.py` (pre-evidence plan, all bars UNRESOLVED); classifier guard (no / incomplete evidence → UNRESOLVED); `run_recovery_and_audit(symbols=, log=)`, `check_gap_recovery_output_dir`, CLI `--cohort/--symbols` | `test_phase1_stage_b1_gap_plan.py` (4); C1 re-classification from archived evidence 1,759/1,759 identical | `local_market_data/phase1_stageB_v1/cohort2_gap_evidence_plan_v1/B1_REPORT.md` | Decision D1 (probe coverage), approval, then user-run B2 command in the B1 report |
| B1-D1 | 3-slice trade probes applied one summary to unprobed bars (238 BKNG/ISRG intervals, 1,223 bars) | `gap_recovery._interval_probe_windows` | **Approved & implemented:** `ml_data/pipeline/trade_evidence.py` (`trade-evidence-v2-full-window`): one padded full-window query per interval <= 15 bars, exact-ns half-open filtering, pagination to exhaustion (repeated token / malformed / page cap -> incomplete), page-level SHA-256 archive, cross-page dedup + conflict detection, per-bar summaries, eligibility rules validated on present context bars (else no VERIFIED_NO_TRADE), fingerprinted resume with tamper/stale rejection. Cohort 1 keeps the legacy path; other sources default to D1 | `test_phase1_stage_b_d1_trade_evidence.py` (22) | C1 1,759/1,759 unchanged | User-run B2 command (B1 report §10) |
| B2.1 | Post-retrieval reports: Cohort 1 narrative in the C2 Markdown, UNRESOLVED row missing, "no regulatory halt" asserted on registry misses, 1,408 whole-session bars classified from interval-level slices | `gap_recovery._write_all_reports`, `classify_missing_timestamp` reason text, registry windows in `DEFAULT_OFFICIAL_HALT_EVENTS` | **Audit only:** `ml_data/pipeline/b2_1_audit.py` (read-only, new files only, refuses overwrite / pilot dirs): re-verifies every archived hash, recomputes no-trade totals from raw pages, MWCB edge review vs archived WG report, long-interval split, request accounting, packaging, replay scope. No classification changed; generator not changed | `test_phase1_stage_b2_1_audit.py` (9) | `local_market_data/phase1_stageB_v1/cohort2_trade_evidence_v2/reports/B2_1_INDEPENDENT_AUDIT.md` | Decisions in audit §9 |
| B2.2 | Approved B2.1 decisions D1-D6 | registry edges, rule-validation context, long intervals, report text, p1_2 clock | **Implemented offline:** D1 `mwcb_reopening.py` (exact trigger/resume, half-open overlap, condition-5 primary-exchange reopening extension within the WG 15-min bound, identity checks, every decision logged); D2 approved correction table in `b2_2_reclassify.py`; D3 `trade_evidence.analyze_evidence(session_of=)` REGULAR-only context (excluded bars recorded, `NO_REGULAR_CONTEXT`); D4 `FULL_SESSION` window + `full_session_evidence.py` CLI (not run); D5 `gap_reports.py` used by `gap_recovery`; D6 injectable registry clock. Derived C2 classification in a new dir; originals untouched | `test_phase1_stage_b2_2_remediation.py` (22), prediction wall-clock regression (5) | `local_market_data/phase1_stageB_v1/cohort2_classification_b2_2_v1/` | User-run D4 command, then offline re-merge |
| B2 | C2 corporate actions absent (BKNG 25:1, ISRG 3:1, NFLX 10:1, T/WBD spin-off) | CA pipeline run only for C1 symbols | Stage B | | | CA retrieval (network, user-run) |
| B3 | C2 DCG not run; C1 eligibility 2,394 discrepancy | — | Stage B | | | — |
| C1 | 40 identities `source_verified=False`, placeholder listing dates | Seed-derived security master | Stage C | | | Authoritative listing evidence |
| C2 | XOM CUSIP change 2026-07-02 under same instrument id; labelled as split act | CA normalization / adjustment report | Stage C | | | Evidence |
| C3 | QQQ / SPY are ETFs without master records | Security master models common stock only | Stage C | | | — |
| D | 280-chunk replay, coverage, chart, DCG re-verification | — | Stage D | | | — |

## 2. Session-boundary decisions (documented)

* Sessions are half-open in America/New_York local time and a bar is classified by its **start**:
  PRE `[04:00, open)`, REGULAR `[open, close)`, POST `[close, post_close)`; anything else is CLOSED and the bar is
  rejected as `SESSION_VIOLATION_CLOSED` (counted in the quality report, the manifest and the coverage report).
* **Early-close days (17:00 ET): accepted rule = post-market ends 17:00 ET** (Nasdaq Equity Trader Alert 2024-84:
  extended session closes 17:00 ET on early-close days; same convention applied to XNYS). A bar starting at 17:00 ET
  (e.g. HD 2020-12-24 17:00 ET) is outside the session and rejected. Cohort 1 was classified under the legacy rule
  (`us-equity-sessions-v1-post20-always`), which kept that bar as POST_MARKET; it reproduces only under legacy rules.
* **20:00 ET bars**: a bar starting at 20:00 ET covers 20:00–20:05, after the 20:00 close, under both rule sets; it is
  rejected (CRM 2021-09-09, KO 2021-01-06 in Cohort 2). Rejection is correct; it is now reported.
* DST is handled by converting through `America/New_York`; UTC session bounds move by one hour across transitions.

## 3. Storage accounting definitions

`storage_bytes.{raw,canonical,research,charts}` are disjoint subsets of `storage_bytes.total`; `total` is one walk of
the whole data root and also includes `checkpoints/`, `download_tracker/`, `reports/` and the cohort marker
(`storage_accounting.additional_artifacts`). The summary JSON is written after the walk, so a later disk walk exceeds
`total` by exactly the summary file's size (C1: 1,074 B, C2: 1,472 B). Audit reconciliation:
C1 1,000,226,754 + 1,068,309,084 (checkpoints) + 24,030 (reports) = 2,068,559,868;
C2 828,176,095 + 887,845,906 + 90,224,910 (tracker) + 24,146 + 361 = 1,806,271,418.

Capacity planning (95 symbols, same layout, from the two pilots' per-symbol averages, not a promise):
≈ 8.6–9.8 GB per full download, of which checkpoints (full raw payload copies) ≈ 4.2–5.1 GB and tracker pages
≈ 0.43 GB; the raw payload is stored three times (raw archive, checkpoint, tracker pages).

## 4. Replay-all

    # Cohort 1 was classified under legacy rules; Cohort 2 under current rules
    .venv\Scripts\python -m ml_data.pipeline.replay_all --data-root pilot_sip_desktop_v1 --session-rules legacy-v1 --workers 4
    .venv\Scripts\python -m ml_data.pipeline.replay_all --data-root pilot_sip_cohort2_v1 --session-rules current --workers 4

Local, no network; read-only on the data root; evidence in
`local_market_data\phase1_replay_v1\<dataset>__<rules>\` (`replay_summary.json/.md`, `chunks\*.json`).
Resumable: re-run the same command. Exit code 0 only when every expected chunk is manifest- and replay-verified.

Smoke results on real data (Stage A, subset only — not a verification of the cohorts):

| Dataset | Chunks | Rules | Result |
|---|---|---|---|
| C2 CRM, KO | 2021, 2024, 2025 | current | 6/6 replay VERIFIED |
| C1 HD | 2020, 2021 | legacy-v1 | raw, quality, canonical 5m, 15m reproduce; **1h FAILS** (the original defective 1h, superseded by `pilot_sip_repairs_v1`) |
| C1 HD | 2020 | current | **FAILS** at the quality hash (the 17:00 ET bar) |
| C1 AAPL (XNAS) | 2020, 2021 | legacy-v1 | **FAILS** at the quality hash: C1 recorded calendar `XNAS:2020.0-unverified` (XNAS was verified only later), current code stamps the verified version |

Consequence: Cohort 1 cannot be fully replay-verified as stored; it must be regenerated from its (hash-verified) raw
archive into a new versioned directory under v2 semantics and current rules, and the regenerated dataset verified.
| B2.3 | Audit of the 19 full-session queries | — | **Read-only:** `ml_data/pipeline/b2_3_audit.py`; 19/19 archives verified, 1,465/1,465 bars independently recomputed, 0 mismatches | `test_phase1_stage_b2_3_audit.py` (10) | `local_market_data/phase1_stageB_v1/cohort2_full_session_evidence_v1/reports/B2_3_FULL_SESSION_INDEPENDENT_AUDIT.md` | Merge approved |
| B2.4 | Audit of the user-run full-session merge (`cohort2_classification_b2_2_v2`) | — | **Read-only:** `ml_data/pipeline/b2_4_audit.py`; 10 of 11 checks PASS; FAIL: CAT/KO lack the code `PRIMARY_EXCHANGE_OPENING_PRINT_MISSING` (never implemented; evidence supports it) | `test_phase1_stage_b2_4_audit.py` (3) | `local_market_data/phase1_stageB_v1/cohort2_merge_audit_b2_4_v1/B2_4_MERGE_AUDIT.md` | Approve reason-code change → `_v3` |

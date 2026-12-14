# MLflow integration report

- **Branch:** `dev/ml-v1`
- **Reviewed commit:** `3b2a282` ("feat: integrate MLflow tracking, lineage, and pipeline enhancements", 2026-12-03),
  parent `c4cc9d2`.
- **Remediation:** the follow-up (V6 hygiene remediation and walk-forward integration) sits in the working tree and is
  **not committed**. Git history was not rewritten.

| Stage | Status |
|---|---|
| Integration | **MLFLOW INTEGRATION: COMPLETE — LOCAL TRACKING VERIFIED** (tracking infrastructure, smoke-verified) |
| Remediation | See [V6 remediation](#v6-remediation-2026-12-03-working-tree) |

## Corrections to the first version of this report

The first version said "HEAD `c4cc9d2` (nothing committed by this task)" and "Trading, safety and data-ingestion code
paths are unchanged". Both statements were wrong for the commit that landed.

**What the commit is.** The work was committed as **one mixed-scope commit, `3b2a282`**. It contains two unrelated
groups of changes.

**A. MLflow infrastructure** (new files only):
- `ml_data/experiments/{__init__,lineage,mlflow_tracking}.py`
- `ml_data/tests/experiments/*`
- `ml_data/requirements-mlflow.lock.txt`
- `scripts/mlflow/*.ps1`
- the two MLflow docs
- `mlflow==3.18.0` added to `ml_data/requirements.txt`. The remediation has since moved it out.

**B. Phase 1 data-pipeline changes** (corporate actions):

1. **`ml_data/pipeline/corporate_actions.py`: the `no_prior_bar_action_ids` fix.**
   - A cash dividend whose ex-date is at or before an instrument's first bar no longer aborts the build. When a cutoff
     index is 0 and the instrument has no other adjusting events, the action id is recorded in the new
     `CorporateActionResult.no_prior_bar_action_ids`, excluded from eligibility, and nothing is adjusted.
   - The semantic change is +12/−2 lines. The commit also rewrote the file's line endings (LF→CRLF), so `git show --stat`
     shows 1144 changed lines.
2. **`ml_data/pipeline/corporate_actions_ingestion.py`:** reports `no_prior_bar_action_ids` in the build output.
3. **The `per_symbol` key correction** in two places:
   - `ml_data/pipeline/adjusted_benchmark_v2.py` read `per_symbol_summary` with silent fallbacks and now reads
     `built["per_symbol"]`;
   - `ml_data/pipeline/phase1_release.py` reads `ca_build["per_symbol"]` instead of `per_symbol_summary`.

   The CA build report's actual key is `per_symbol`.
4. **Tests:**
   - `test_corporate_actions_engine.py::test_cash_dividend_at_or_before_first_bar_adjusts_nothing_and_is_reported`;
   - `test_phase1_post_batch_closure.py::test_phase1_release_pins_datasets_and_counts`.

**What group B did not change:** historical data, raw bars, and any frozen prediction or safety contract. It changes how
a future CA rebuild handles one edge case, and which report key the release builder and benchmark planner read.

## Original integration (in `3b2a282`)

| File | Change |
|---|---|
| `ml_data/experiments/__init__.py` | New package; does not import MLflow |
| `ml_data/experiments/mlflow_tracking.py` | Tracking adapter: settings, health check, runs, validation, redaction, completeness check, server launcher, CLI |
| `ml_data/experiments/lineage.py` | Lineage contract: dataset, execution and code/environment identity |
| `ml_data/tests/experiments/test_mlflow_tracking.py` | 44 unit tests with a fake MLflow client |
| `ml_data/tests/experiments/test_mlflow_integration.py` | 1 real local server test (temporary store, free port) |
| `ml_data/requirements-mlflow.lock.txt` | 73 resolved packages for Windows / CPython 3.11 (constraints file) |
| `scripts/mlflow/start_mlflow.ps1`, `check_mlflow.ps1`, `mlflow_env.example.ps1` | Start, diagnose, environment |

**Dependency.**
- MLflow 3.18.0 on Python 3.11.9, resolved with `pip install --dry-run --report`; `pip check` passed.
- No package already in `.venv` changed version.
- LightGBM is not installed.

**Storage and server.**

| Item | Value |
|---|---|
| Tracking URI | `http://127.0.0.1:5001`, bound to `127.0.0.1` only, 1 uvicorn worker |
| Metadata | SQLite `local_market_data/mlflow_tracking/mlflow.db` |
| Artifacts | `local_market_data/mlflow_tracking/artifacts/`, proxied through `--serve-artifacts` |
| Telemetry | Off |
| Git | `local_market_data/` is git-ignored |

**Smoke test** (project store, port 5001). Report: `local_market_data/mlflow_tracking/reports/smoke_report_20261203T052415Z.json`.

| | |
|---|---|
| Experiment | `V6_MetaLabel_Cohort1` (id 1) |
| Parent run ID | `990459122baf4320b0d5032f976098f3` |
| Child (fold f0) run ID | `b8befa5853af4925a071b23866bf9eb4` |
| Tags | `run_purpose=integration_smoke_test`, `dataset_type=synthetic_smoke_only`, `result_validity=NOT_A_MODEL_RESULT` |

All 16 smoke steps passed:
- start and health;
- experiment, parent and child creation;
- params, metrics, tags and artifacts logged and read back equal;
- artifact SHA-256 equal after download;
- graceful stop and restart, with the same runs, metrics and hashes after the restart.

Binding was loopback only and the UI returned HTTP 200. The store held 2 artifacts and 0 parquet files. The UI was not
opened in a browser.

## V6 remediation (2026-12-03, working tree)

### Step 1: hygiene

| Item | Result |
|---|---|
| **1A** gitignore test | `test_29_30_..._gitignore` failed on a clean checkout (the known Linux CI failure). Root cause: `local_market_data/` does not exist there, and a directory-only rule does not match a missing path without a trailing slash. Fixed: targets now use a trailing `/` and run from the repo root. Two regression tests added: a temporary git repo with the real `.gitignore` in clean and populated states, plus "no local data or MLflow store is tracked". Proven in a fresh clone of `3b2a282`: the old test fails there and the new tests pass. |
| **1B** line endings | `.gitattributes` gets `*.py text eol=lf`. Only `corporate_actions.py` was normalized, and only in the working tree. Checks: `git check-attr` reports `text: set` and `eol: lf`; `git ls-files --eol` reports `i/crlf w/lf`; `git diff --ignore-space-at-eol HEAD` is empty; 0 CR bytes; the diff against `c4cc9d2` is exactly the +12/−2 fix. Nothing was staged and there was no `--renormalize`. |
| **1C** MLflow is optional | Core `ml_data/requirements.txt` is restored, byte-identical to `c4cc9d2`. New `requirements-mlflow.txt` (`mlflow==3.18.0`) and `requirements-mlflow.lock.linux-py312.txt` (95 pins, uv `--python-platform x86_64-manylinux_2_28 --python-version 3.12 --only-binary :all:`). The Windows lock is unchanged. MLflow tests skip without the extra. Real-server tests need the marker `mlflow_server` and `V6_MLFLOW_SERVER_TESTS=1`. New CI job `ml_data_mlflow`; the core job asserts MLflow is absent. |
| **1D** fail-closed tracking | `required` has no default. `ExperimentTracker.official()` exists. Official runs need logged lineage, otherwise the run is incomplete. A caught child failure still fails the parent. An artifact upload failure fails the run. Each case has a test. |
| **1E** this report | Corrected (see above) |

**The 22 legacy CRLF Python files** were committed with CRLF in `c4cc9d2`: 21 CRLF and 1 mixed. The guard's allowlist
in `ml_data/tests/test_repo_hygiene.py` lists every path.
- They were **not** normalized. That needs a dedicated, reviewed commit, which this task was not allowed to make.
- With `eol=lf` in place, Git reports them as modified (EOL-only) as soon as their stat information changes: for
  example, a fresh clone of the working tree shows all 22 as `M`, with no content change.
- A path-limited renormalization commit would clear this:
  `git add --renormalize -- <the 22 paths>`, followed by its own commit.
- `test_no_new_crlf_python_files` blocks any additional CRLF file.

### Step 2: walk-forward integration

See `docs/MLFLOW_WALK_FORWARD_INTEGRATION.md`.

- The existing entry point `run_end_to_end_ml_research_pipeline` takes `tracking=` and `official_evaluation=`.
- The pipeline body is unchanged except for observation-only hooks. With `tracking=None` it behaves exactly as before.
- Official runs: one parent in `V6_MetaLabel_Cohort1`, one child per actual fold, compact artifacts only, autologging
  off.

**Verified runs** (synthetic, `NOT_A_MODEL_RESULT`). Report:
`local_market_data/mlflow_tracking/reports/wf_smoke_report_20261203T064253Z.json`.

| Run | ID |
|---|---|
| Parent | `f820cc1f9ebc492abe735d36fe6ca0d4` |
| Child, fold_index 0 | `9c55d2910f21455bbdd26288d5971b92` |
| Child, fold_index 1 | `d699c972fa9144c4b0b2593eab5a9d16` |
| Child, fold_index 2 | `61c494ccbf3d4db682f3ad0c9686f83c` |
| Child, fold_index 3 | `f6129007bf284145a27d25ee108a1414` |

- Persistence was re-verified through an independent second server process on the same store.
- The earlier smoke run still verifies `complete`.
- The store holds 15 files and 29,180 bytes, with 0 parquet files.

### Other fixes found while verifying

| File | Fix |
|---|---|
| `mlflow_tracking.py` | On POSIX, the server now runs in its own session, and stop signals its process group. Before this, `terminate()` reached only the `mlflow` CLI, and the uvicorn child could keep the port open on Linux. Windows behaviour is unchanged. Two unused imports were removed. |
| `walk_forward_tracking.py` | A disabled optional tracker reported `COMPLETE`; it now reports `DISABLED` and its hooks do nothing. `metrics_of` now rejects non-finite values itself. |
| `ml_data/tests/charts/test_chart_remediation.py` | Pre-existing defect. Under the pinned pytest 9.1.1, raw PNG bytes became test ids of up to about 44,000 characters. That exceeds Windows' 32,767-character environment limit (`PYTEST_CURRENT_TEST`), so 40 setup and teardown errors appeared in a clean core environment. `.venv` has pytest 9.2.0, which hid it. Fixed with short `ids`; test behaviour is unchanged. |

### Tests (2026-12-03)

| Scope | Environment | Result |
|---|---|---|
| `ml_data/tests/experiments` + hygiene, real servers on | `.venv` (Win, py3.11, MLflow 3.18.0) | 67 passed |
| Same, with `V6_MLFLOW_SERVER_TESTS` unset | `.venv` | 58 passed, 2 skipped (the real-server tests) |
| Core `ml_data/tests` as CI runs it (ignoring simulator and labels) | Isolated venv, core requirements only, **no MLflow** | 772 passed, 25 skipped (all MLflow-extra), 0 failed |
| Clean checkout (fresh clone of `3b2a282` plus this change set), core CI steps | Same no-MLflow venv | Compile 266 files; 4 calendar audits exit 0; **765 passed, 32 skipped**, exit 0. The 7 extra skips are existing Phase 1 tests that need local data. |
| Clean checkout, MLflow CI steps | `.venv` | 67 passed; walk-forward pipeline tests 13 passed |
| Whole repository (`pytest` at repo root) | `.venv`, real servers on | **1470 passed, 3 failed, 2 skipped** |

**The 3 failures** are in `tests/v6_runtime`:
- `test_credential_rules` needs chmod 600, which NTFS does not provide;
- `test_install_script_never_enables_or_starts` and `test_uninstall_keeps_data_unless_purge` call `wsl wslpath`, which
  fails on this machine.

**Baseline evidence:** the same 3 tests also fail on the unmodified commit `3b2a282` in a fresh clone (163 passed, 3
failed). Neither `3b2a282` nor this change set touches `v6_runtime/`, `deploy/` or `tests/v6_runtime/`. Their result on
Linux has not been checked here.

**Static analysis:**
- `ruff` (F, E9, B) passes on the experiments package, its tests, the hygiene test and `pipeline_e2e.py`.
- `pyrefly` 1.5.2 was diffed against HEAD. The remaining new reports are type-narrowing items (Optional run ids in
  tests), deliberate negative tests (`required="yes"`, missing `required`), and the POSIX-only `os.killpg` / `getpgid`
  seen through Windows stubs. None is a runtime defect.

### Not verified on this machine

- No Linux, WSL, Docker or Python 3.12 install is available here.
- The Linux lock was **resolved**, with a binary wheel for every pin, but it was not installed. The POSIX server-stop
  path has not been executed either.
- Both are first exercised by the `ml_data_mlflow` CI job.

## Known limitations

- No authentication on the server. Isolation comes from the loopback-only binding and the Windows account.
- MLflow job execution (GenAI jobs) is unsupported on Windows. This is a startup warning only.
- MLflow URL printing is suppressed because of a cp1252 emoji crash.
- Autologging is prepared but off.
- Secret redaction is pattern-based.
- The 22 legacy CRLF files are pending a renormalization commit (see Step 1).

## Phase 1 state (paused, not resumed)

Phase 1 is still paused at the final55 CA rebuild. Batch 2 has **not** been handed out. No Phase 1 data was modified
by this work.

The order for resuming is unchanged, one heavy job at a time:
1. `replay_all` for `local_market_data/phase1_final55_v2` into a **new** output directory;
2. the Cohort 1 DCG recompute;
3. the final55 `cohort_corporate_actions` build;
4. the CA audit of all three CA dirs;
5. `adjusted_benchmark_v2 plan`.

Only then hand out `network_batch_final_v2/run_batch2.ps1`.

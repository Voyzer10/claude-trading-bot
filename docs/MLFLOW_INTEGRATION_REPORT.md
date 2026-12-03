# MLflow integration report

Date: 2026-12-03 · Branch: `dev/ml-v1` · HEAD `c4cc9d2` (nothing committed by this task)

Status: **MLFLOW INTEGRATION: COMPLETE — LOCAL TRACKING VERIFIED**

No model was trained and nothing in scanner, labels, execution rules, safety policies or historical datasets was
changed.

## Changes made

| File | Change |
|---|---|
| `ml_data/requirements.txt` | Added `mlflow==3.18.0` |
| `ml_data/requirements-mlflow.lock.txt` | New: the 73 resolved packages, as a constraints file |
| `ml_data/experiments/__init__.py` | New package; does not import MLflow |
| `ml_data/experiments/mlflow_tracking.py` | New tracking adapter (settings, health check, runs, validation, redaction, completeness check, server launcher, CLI) |
| `ml_data/experiments/lineage.py` | New lineage contract (dataset, execution and code/environment identity) |
| `ml_data/tests/experiments/test_mlflow_tracking.py` | 44 unit tests using a fake MLflow client |
| `ml_data/tests/experiments/test_mlflow_integration.py` | 1 test against a real local server (temporary store, free port) |
| `scripts/mlflow/start_mlflow.ps1`, `check_mlflow.ps1`, `mlflow_env.example.ps1` | Start, diagnose, environment |
| `docs/MLFLOW_SETUP.md`, `docs/MLFLOW_INTEGRATION_REPORT.md` | Documentation |

No existing module imports the adapter. Trading, safety and data-ingestion code paths are unchanged.

## Dependency

- MLflow **3.18.0**, the latest release, on Python 3.11.9.
- It was resolved with `pip install --dry-run --report` before installation, and `pip check` passed afterwards.
- **No package already in `.venv` changed version.** pyarrow 26.0.1 satisfies `pyarrow<27`, and fastapi, starlette,
  pydantic, requests and packaging are all within MLflow's ranges.
- New libraries that matter for research: numpy 2.4.6, pandas 3.1.2, scipy 1.17.1, scikit-learn 1.9.1.
- LightGBM is not installed; it is to be pinned in its own phase.

## Storage and server configuration

| Item | Value |
|---|---|
| Tracking URI | `http://127.0.0.1:5001` |
| Bind | `127.0.0.1` only, 1 uvicorn worker |
| Metadata | `sqlite:///E:/trading-bot/claude-trading-bot/local_market_data/mlflow_tracking/mlflow.db` |
| Artifacts | `file:///E:/trading-bot/claude-trading-bot/local_market_data/mlflow_tracking/artifacts`, proxied through `--serve-artifacts` |
| Logs / reports | `local_market_data/mlflow_tracking/logs/`, `local_market_data/mlflow_tracking/reports/` |
| Telemetry | Off (`MLFLOW_DISABLE_TELEMETRY`, `DO_NOT_TRACK`) |

- No MLflow store existed before this task, so nothing had to be preserved or migrated.
- No stray `mlruns/`, `mlflow.db` or `mlartifacts/` was created in the repository root or in the working directory.

## Smoke test (project store, port 5001)

Command: `.venv\Scripts\python.exe -m ml_data.experiments.mlflow_tracking smoke --port 5001`

Report: `local_market_data/mlflow_tracking/reports/smoke_report_20261203T052415Z.json`

| | |
|---|---|
| Experiment | `V6_MetaLabel_Cohort1` (id 1) |
| Parent run ID | `990459122baf4320b0d5032f976098f3` |
| Child (fold f0) run ID | `b8befa5853af4925a071b23866bf9eb4` |
| Tags | `run_purpose=integration_smoke_test`, `dataset_type=synthetic_smoke_only`, `result_validity=NOT_A_MODEL_RESULT` |
| Fixture | 12 deterministic synthetic rows, kept in `reports/smoke_fixtures/`. Not market data. |

Every check returned true. In order:

1. The server was started, and `/health` reported version 3.18.0.
2. The experiment was created.
3. The parent run was created.
4. The params were logged, and read back equal.
5. The metrics were logged, and read back equal.
6. The tags were logged.
7. The JSON artifact `smoke/smoke_payload.json` was uploaded. The lineage artifact `lineage/run_lineage.json` was also
   uploaded.
8. The nested child run was created and linked through `mlflow.parentRunId`.
9. The fold metric was logged.
10. Both runs ended `FINISHED`, with `tracking_status=COMPLETE`.
11. The experiment and the runs were retrieved with `MlflowClient`.
12. The params and metrics were retrieved.
13. The artifacts were listed and downloaded.
14. The artifact SHA-256 matched after download.
15. The server was stopped gracefully (CTRL_BREAK) and started again.
16. After the restart, the same run IDs, child, metrics and artifact hash were found, and the completeness check passed
    again.

Additional checks:

- **Localhost binding.** The server listened only on `127.0.0.1`. The port did not accept connections on the machine's
  LAN addresses.
- **UI.** `GET /` returned HTTP 200 with HTML. The UI's own API (`/ajax-api/2.0/mlflow/experiments/search`) listed
  `V6_MetaLabel_Cohort1`.
- **No historical data copied.** The artifact store holds 2 files and 1,761 bytes, with 0 parquet files. The MLflow
  dataset input is only a reference: name, a 32-character digest and the manifest URI.
- **Startup script.** `start_mlflow.ps1` was also run separately. It started the server on the project store,
  `check_mlflow.ps1` reported it healthy and bound to `127.0.0.1` only, and both smoke runs were visible.
- **Stopping the startup-script server.** That server was stopped from the harness, which force-stops the process.
  After the stop, port 5001 was free, no MLflow or Python process remained, and SQLite `integrity_check` returned `ok`
  with 2 runs.
- **Ctrl+C.** The interactive Ctrl+C stop in a user terminal could not be exercised from this non-interactive session.
  The graceful stop path itself was verified twice by the managed smoke test.

The UI was verified over HTTP; it was **not** opened in a browser by this session.

## Tests

| Scope | Result |
|---|---|
| New tests (`ml_data/tests/experiments`) | **45 passed**: 44 unit tests and 1 real-server integration test |
| `ml_data/tests` (previous baseline 742) | **789 collected**: 742 baseline + 45 new + 2 added on 2026-12-03 for the Phase 1 CA fix (no-prior-bar dividend, release builder). All 789 passed. |
| Whole repository (`pytest` at repo root, also `tests/`, 661 tests) | 1445 passed, **3 failed**, 2 skipped, 1450 total |

**The 3 failures** are in `tests/v6_runtime`:
- `test_data_and_config.py::test_credential_rules` expects chmod-600 semantics that NTFS does not provide.
- `test_deploy_scripts.py::test_install_script_never_enables_or_starts` and `::test_uninstall_keeps_data_unless_purge`
  call `wsl wslpath`, and WSL is not usable on this machine (`wsl --status` exits with code 50).

These tests do not import any file this task changed, and `v6_runtime/`, `deploy/` and `tests/` have no changes. They
look like pre-existing environment failures. That was not proven by a run before MLflow was installed, because the
earlier 742 baseline covered `ml_data/tests` only.

**The 2 skips** are pre-existing environment skips: research assets are not in the checkout, and `systemd-analyze` is
absent.

**Static checks:**
- All new and changed Python files compile (in-memory `compile()`, no bytecode written).
- The VS Code Problems panel reports 0 diagnostics for the new modules and tests. These diagnostics may not cover files
  that are not open in the editor.
- The Pyrefly CLI is **not installed**, and the project has no other static checker configured.

## Known limitations

- The server has no authentication. Isolation comes from the loopback-only binding and the Windows account.
- MLflow's job-execution backend (GenAI jobs) is unsupported on Windows. This is a startup warning only; tracking is
  unaffected.
- MLflow prints emoji run URLs that crash a cp1252 console. The adapter therefore suppresses URL printing; anyone calling
  MLflow directly must do the same.
- Autologging for scikit-learn and LightGBM is prepared but off. It needs an isolated compatibility test before first
  use, and LightGBM is not installed yet.
- Secret redaction is a pattern-based safety net, not a guarantee.

## Phase 1 state at the time of this task (paused, not resumed)

- Phase 1 was paused at its last step. The final55 corporate-action rebuild had not run.
- Before the pause:
  - the AXP no-prior-bar dividend fix was made in `ml_data/pipeline/corporate_actions.py`, with a regression test;
  - the failed output was preserved as `final55_ca_v2__failed_no_prior_bar_dividend_20261203`;
  - the queued final55 replay, the Cohort 1 DCG recompute, the CA rebuild and the CA audit were all stopped when the
    previous session ended;
  - Cohort 1 and Cohort 2 CA v2 builds had completed but are not yet audited;
  - Phase 1 batch 2 has **not** been handed out or run.

## Exact next step for Phase 1 continuation

Re-queue the serialized heavy jobs, one at a time, in this order:

1. `replay_all` for `local_market_data/phase1_final55_v2`, into a **new** output directory, because
   `phase1_replay_v2/final55_v2__current` may hold a partial run from the stopped job.
2. The independent Cohort 1 DCG recompute.
3. The `cohort_corporate_actions` final55 build into `local_market_data/phase1_ca_v2/final55_ca_v2`.
4. The independent CA audit of all three CA dirs.
5. `adjusted_benchmark_v2 plan`.

Then hand out `network_batch_final_v2/run_batch2.ps1` for the user to run manually.

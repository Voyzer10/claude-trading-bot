# MLflow setup (V6 experiment tracking)

Local, private experiment tracking for V6 ML research. It records parameters, metrics, tags, artifacts and lineage for
future model runs. It does not train models, does not register models, and does not affect trading or safety code.

## Architecture

```
research code ──► ml_data.experiments.mlflow_tracking (adapter, lazy MLflow import)
                        │  HTTP, loopback only
                        ▼
        mlflow server  127.0.0.1:5001  (uvicorn, 1 worker)
            │ metadata                         │ artifacts (proxied: --serve-artifacts)
            ▼                                  ▼
  local_market_data/mlflow_tracking/mlflow.db  local_market_data/mlflow_tracking/artifacts/
```

- Metadata backend: SQLite, absolute URI
  `sqlite:///E:/trading-bot/claude-trading-bot/local_market_data/mlflow_tracking/mlflow.db`.
- Artifact store: local filesystem `local_market_data/mlflow_tracking/artifacts/`. Clients upload through the server
  (`mlflow-artifacts:/`), so they never write files directly.
- `local_market_data/` is git-ignored, so the store is never committed.
- No Docker, no cloud storage, no model registry promotion.

| Module | Purpose |
|---|---|
| `ml_data/experiments/mlflow_tracking.py` | Settings, health check, runs, logging, verification, server launcher, CLI |
| `ml_data/experiments/lineage.py` | Dataset, execution and code/environment lineage contract (no MLflow import) |
| `scripts/mlflow/start_mlflow.ps1` | Start the server in the foreground |
| `scripts/mlflow/check_mlflow.ps1` | Read-only health and binding diagnostic |
| `scripts/mlflow/mlflow_env.example.ps1` | Environment variables to dot-source |

## Installation: MLflow is an optional extra

MLflow is **not** part of the core `ml_data` dependencies.

| File | Contents |
|---|---|
| `ml_data/requirements.txt` | Core only (pyarrow, pytest, requests, msgpack, tzdata). Phase 1 ingestion, safety and the pipeline need nothing else. |
| `ml_data/requirements-mlflow.txt` | The optional extra: `mlflow==3.18.0` |
| `ml_data/requirements-mlflow.lock.txt` | Constraints for **Windows / CPython 3.11** (the local `.venv`): 73 packages, unchanged |
| `ml_data/requirements-mlflow.lock.linux-py312.txt` | Constraints for **Linux x86_64 / CPython 3.12** (CI): 95 pins, resolved with `uv pip compile --python-platform x86_64-manylinux_2_28 --python-version 3.12 --only-binary :all:`. Every pin has a binary wheel. No pywin32. |

```powershell
# Windows (local .venv)
cd E:\trading-bot\claude-trading-bot
.venv\Scripts\python.exe -m pip install -r ml_data\requirements.txt -r ml_data\requirements-mlflow.txt -c ml_data\requirements-mlflow.lock.txt
```
```bash
# Linux / Python 3.12 (what the ml_data_mlflow CI job runs)
pip install -r ml_data/requirements.txt -r ml_data/requirements-mlflow.txt -c ml_data/requirements-mlflow.lock.linux-py312.txt
```

- Do not cross-resolve the Linux lock with `pip --platform`. It evaluates environment markers for the host, so it pulls
  in pywin32 and fails. Use uv's `--python-platform`.
- MLflow brings in numpy, pandas, scipy and scikit-learn. LightGBM is **not** installed; pin it in its own phase, after a
  compatibility check.
- Only the project `.venv` is used. Never install MLflow globally.

**Without the extra:**
- core imports work, and nothing outside `ml_data/experiments` imports MLflow (enforced by
  `ml_data/tests/test_repo_hygiene.py`);
- `ml_data/experiments/*` itself imports MLflow lazily;
- MLflow tests skip.

## Required vs optional tracking

`ExperimentTracker(settings, required=...)` has **no default**. Every caller states which kind of tracker it is.

| | `required=False` (optional) | `required=True` (official: `ExperimentTracker.official()`) |
|---|---|---|
| `MLFLOW_ENABLED` off | Every call does nothing; nothing touches the network | `TrackingConfigError` at construction |
| Server down | Raises when a run is opened | Raises before the body runs; there is no fallback store |
| Lineage | Optional | Required: `lineage.contract_version` and `lineage/run_lineage.json` must be logged, or the run is incomplete |

Official walk-forward evaluations go through
`run_end_to_end_ml_research_pipeline(..., tracking=WalkForwardTracking(...), official_evaluation=True)`. See
`docs/MLFLOW_WALK_FORWARD_INTEGRATION.md`.

## Tests and CI

| Job | Install | MLflow tests |
|---|---|---|
| `ml_data_phase1` (core) | `requirements.txt` only, and asserts MLflow is absent | Skip cleanly |
| `ml_data_mlflow` | Core plus extra, with the Linux lock | All run, including real-server tests (`V6_MLFLOW_SERVER_TESTS=1`) |

- Real-server tests carry the marker `mlflow_server`. They start their own server on a free port with a temporary store.
- Locally:
  `$env:V6_MLFLOW_SERVER_TESTS="1"; .venv\Scripts\python.exe -m pytest -p no:cacheprovider ml_data/tests/experiments`.

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `MLFLOW_TRACKING_URI` | `http://127.0.0.1:5001` | Must be a loopback host (`127.0.0.1`, `localhost` or `::1`), with no credentials and no path |
| `MLFLOW_EXPERIMENT_NAME` | `V6_MetaLabel_Cohort1` | Must match `V6_[A-Za-z0-9_]+` |
| `MLFLOW_ENABLED` | `false` | `true` turns tracking on; when off, tracking calls do nothing |
| `MLFLOW_STORAGE_ROOT` | `local_market_data/mlflow_tracking` | Server storage root |
| `MLFLOW_HEALTH_RETRIES` / `MLFLOW_HEALTH_TIMEOUT_S` | `3` / `5` | Health check retries (0.5 s, 1 s, 2 s backoff) |
| `MLFLOW_DISABLE_TELEMETRY`, `DO_NOT_TRACK` | set to `true` by the adapter and scripts | No usage telemetry leaves the machine |
| `MLFLOW_SUPPRESS_PRINTING_URL_TO_STDOUT` | set to `true` by the adapter | Stops a crash (see Troubleshooting) |
| `V6_MLFLOW_SERVER_TESTS` | unset | `1` lets the `mlflow_server` tests start real local servers |

```powershell
. .\scripts\mlflow\mlflow_env.example.ps1
```

## Start the server and open the UI

```powershell
cd E:\trading-bot\claude-trading-bot
powershell -ExecutionPolicy Bypass -File scripts\mlflow\start_mlflow.ps1
```

UI: **http://127.0.0.1:5001**

The script does the following:
1. Checks the `.venv` and the pinned MLflow version.
2. Creates `artifacts/`, `logs/` and `reports/` if they are missing.
3. Checks port 5001:
   - if another program holds the port, it reports that program and exits with code 2, and stops nothing;
   - if an MLflow server already runs there, it reports that and exits with code 0.
4. Starts the server on `127.0.0.1` and shows its output, which is also appended to
   `local_market_data/mlflow_tracking/logs/mlflow_server_<UTC>.log`.

To use another port, add `-Port 5002` and set `$env:MLFLOW_TRACKING_URI = "http://127.0.0.1:5002"`.

## Health check, stop and restart

- **Health:** run `powershell -ExecutionPolicy Bypass -File scripts\mlflow\check_mlflow.ps1`. It prints `/health`, the
  server version, the listening addresses (must be only `127.0.0.1`) and the LAN addresses where the port answers (must
  be none). It exits with code 1 if the server is down.
- **Stop:** press **Ctrl+C** in the server terminal. The launcher then stops the server's own process tree and waits until
  the port is free. Closing the terminal window also stops it.
- **Restart:** stop the server, then run `start_mlflow.ps1` again. Experiments, runs and artifacts persist in `mlflow.db`
  and `artifacts/`.

## Experiment naming

`V6_MetaLabel_Cohort1` exists. It holds the integration smoke runs (tagged `result_validity=NOT_A_MODEL_RESULT`) and is
the experiment of official walk-forward evaluations. The reserved names below are **not** created until a
real run needs them:

- `V6_MetaLabel_Cohort2`
- `V6_Regime_Model`
- `V6_Vision_Model`
- `V6_Outcome_Model`
- `V6_Fusion_Model`

Each experiment configuration gets one parent run. Each walk-forward fold is a nested child run named
`<parent>__fold_<id>`. The child copies the parent's tags and adds the `mlflow.parentRunId` and `fold_id` tags.

Run names follow `{model_type}_{dataset_version}_{fold_id}_{UTC timestamp}`. `build_run_name()` produces this format,
for example `LightGBM_phase1-final-release-v1_parent_20261203T050607Z`.

## Run metadata contract

**Required parent tags:**
- `project=V6`
- `phase` (for example `Phase3_Baseline`)
- `experiment_type` (for example `MetaLabeling`)
- `model_type` (`LogisticRegression` or `LightGBM`)
- `dataset_id`
- `validation_type=WalkForward`
- `run_purpose`, which is `research` or `integration_smoke_test`

Smoke runs must carry `dataset_type=synthetic_smoke_only`. The adapter adds `result_validity=NOT_A_MODEL_RESULT` to them
and to their children. A `research` run cannot use the synthetic smoke dataset.

**Completeness.** A run counts as a result only if it has the tag `tracking_status=COMPLETE`. The adapter writes that tag
last, and only after verification passes:
- the required params, metrics and artifacts are present;
- every artifact is downloaded and its SHA-256 re-checked;
- every child run is FINISHED and COMPLETE.

If anything fails, the run is tagged `FAILED` with a redacted `failure_reason`, or stays `RUNNING` if the server itself
is gone. `incomplete_runs()` lists every run that must not be counted.

**Lineage** (`ml_data/experiments/lineage.py`, contract `v6-run-lineage-v1`):

| Part | Fields |
|---|---|
| Dataset | release id, manifest SHA-256, symbol universe, eligible count, start/end dates, timeframes, total rows, feature schema version, label contract version, corporate-action mode, calendar/eligibility version |
| Execution | scanner strategy version, candidate generation version, simulator version, execution-cost config SHA-256 (`config_sha256`), entry/exit policy, prediction horizon |
| Environment (`capture_code_environment`) | git HEAD, dirty flag, code fingerprint, Python / MLflow / scikit-learn / LightGBM versions, dependency-lock SHA-256, random seed |

- The code fingerprint is the SHA-256 of HEAD, plus `git diff HEAD --binary`, plus the untracked, non-ignored files.
- The dependency-lock SHA-256 covers the installed distributions and the pin files.
- `log_lineage()` records lineage in four places:
  - flat `data.*`, `exec.*` and `env.*` params;
  - tags;
  - the artifact `lineage/run_lineage.json`;
  - an MLflow `MetaDataset` input.
- The `MetaDataset` input holds only the name, a 32-character digest and the file URI of the release manifest. The
  dataset is never read or uploaded. Historical Parquet data is never copied into MLflow.
- `dataset_identity_from_release()` builds the dataset identity from a Phase 1 release directory. It verifies the
  release's own file hashes first.

## Logging examples

```python
from ml_data.experiments.mlflow_tracking import ExperimentTracker, build_run_name
from ml_data.experiments.lineage import RunLineage, capture_code_environment

tracker = ExperimentTracker.from_env(required=True)      # official run: tracking must be on and reachable
tags = {"project": "V6", "phase": "Phase3_Baseline", "experiment_type": "MetaLabeling",
        "model_type": "LogisticRegression", "dataset_id": "phase1_final_release_v1",
        "validation_type": "WalkForward", "run_purpose": "research"}
with tracker.parent_run(build_run_name("LogisticRegression", "phase1_final_release_v1", "parent"), tags,
                        required_metrics=["net_expectancy_r"], required_artifacts=["config/train.json"]) as run:
    run.log_lineage(lineage)                             # RunLineage(dataset=..., execution=..., environment=capture_code_environment(seed))
    run.log_params({"model": {"C": 1.0}, "split": {"train_end": "2024-12-31"}, "seed": 7})
    run.log_dict(train_config, "config/train.json")
    for fold in folds:
        with tracker.child_run(run, fold.id, required_metrics=["net_r"]) as f:
            f.log_metrics({"net_r": ..., "trade_count": ..., "log_loss": ...})
            f.log_artifact(fold.predictions_csv, "predictions")
    run.log_metric("net_expectancy_r", ...)
```

Metric names for future use:
- **Trading:** `TRADING_METRICS` (`gross_r`, `net_r`, `net_expectancy_r`, `profit_factor`, `max_drawdown_r`,
  `win_rate`, `avg_win_r`, `avg_loss_r`, `trade_count`, `selection_rate`, `spread_cost_r`, `slippage_cost_r`).
- **ML quality:** `ML_QUALITY_METRICS` (`log_loss`, `brier_score`, `precision`, `recall`, `f1`, `ece`, calibration
  slope and intercept, confusion-matrix counts).

The adapter calculates none of these values.

Validation rules:
- Metric values must be finite real numbers; numpy scalars are accepted. NaN, ±inf, bool and str are rejected, never
  coerced.
- Steps must be integers ≥ 0.
- Parameters are immutable. Re-logging a key with a different value raises `ParamConflictError`; re-logging the same
  value is accepted.
- Re-uploading an artifact path with different content also raises `ParamConflictError`.

Ordinary pipelines leave `MLFLOW_ENABLED` unset, so tracking does nothing and never touches the network. With
`required=True`, a disabled or unreachable tracking server raises an error before the body runs. There is no fallback
store.

## Autologging (prepared, off)

- `autolog_compatibility("sklearn" | "lightgbm")` reports versions and always returns `enabled=False`.
- `enable_autolog(fw, compatibility_test_passed=True)` is the only switch. It passes `log_models=False` and
  `log_datasets=False` and never registers a model.

Before enabling either framework:
1. Confirm the pinned MLflow and framework versions.
2. Check the documented autolog compatibility.
3. Run a small isolated test, confirming that nested fold runs and the custom trading metrics still work.

Manual logging always stays available.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `PORT CONFLICT` | Another program holds the port. Nothing was stopped. Use `-Port` and `MLFLOW_TRACKING_URI`. |
| `TrackingUnavailableError` | The server is not running. Start it with `start_mlflow.ps1`, then run `check_mlflow.ps1`. |
| `TrackingConfigError: ... MLFLOW_ENABLED` | An official run needs `MLFLOW_ENABLED=true`. |
| `TrackingConfigError: required must be an explicit bool` | Construct the tracker with `required=` (or use `ExperimentTracker.official()`). |
| `ModuleNotFoundError: mlflow` | The optional extra is not installed. Core code never needs it; install `requirements-mlflow.txt` for tracking. |
| MLflow tests "skipped" | Expected without the extra. `mlflow_server` tests also need `V6_MLFLOW_SERVER_TESTS=1`. |
| `port ... still in use after stopping the server tree` | A server process outlived the stop. It is the server's own process tree (Windows) or process group (POSIX). Check the port's owner; nothing else is ever killed. |
| `UnicodeEncodeError ... '\U0001f3c3'` | MLflow prints emoji run URLs, which a cp1252 console cannot encode. The adapter sets `MLFLOW_SUPPRESS_PRINTING_URL_TO_STDOUT=true`; set it yourself if you call MLflow directly. |
| Warning "MLflow job execution requirements not met" | Expected on Windows. Job execution (GenAI jobs) is unsupported there; tracking is unaffected. |
| A stray `mlruns/` or `mlflow.db` in some folder | Something called MLflow without the tracking URI. The adapter always passes the URI explicitly. Inspect the folder before removing it. |

## Backup and preservation

- Stop the server first, then copy the whole `local_market_data/mlflow_tracking/` folder, which holds `mlflow.db`,
  `artifacts/`, `logs/` and `reports/`.
- Never delete `mlflow.db` or `artifacts/` to "reset". Deleted runs stay in the database (soft delete) and can be
  restored in the UI.
- The smoke fixture used by the integration smoke run is kept in `reports/smoke_fixtures/` so its lineage reference
  stays valid.

## Security limitations

- The server binds only to `127.0.0.1`. `check_mlflow.ps1` verifies that the port is not reachable from LAN addresses.
- There is **no authentication**. Anyone with local access to this Windows account can read and write runs.
- `--allowed-hosts` keeps MLflow's default, which protects against DNS rebinding.
- The adapter redacts secret-looking keys and values before sending them:
  - keys containing words such as `password`, `secret`, `token`, `api_key`, `credential`, `authorization`, `cookie`,
    `user_agent`;
  - values that look like Alpaca-style keys, `sk-` or GitHub tokens, JWTs, URL credentials or e-mail addresses.
- It refuses text artifacts that contain secrets.
- Redaction is a safety net. Never pass credentials to tracking calls.
- Usage telemetry is disabled through `MLFLOW_DISABLE_TELEMETRY` and `DO_NOT_TRACK`.

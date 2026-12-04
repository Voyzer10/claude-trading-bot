# MLflow in the official walk-forward evaluation

How the existing walk-forward entry point, `run_end_to_end_ml_research_pipeline`, records an official evaluation in
MLflow. It is the same pipeline with optional hooks, not a second pipeline. Setup and the server are covered in
`docs/MLFLOW_SETUP.md`.

## Where the hooks are

| Piece | File |
|---|---|
| Public entry point, the official-run checks, and `start` / `fail` / `finish` | `ml_data/models/pipeline_e2e.py`: `run_end_to_end_ml_research_pipeline(..., tracking=None, official_evaluation=False)` |
| Unchanged pipeline body | `_run_end_to_end_ml_research_pipeline_core(..., _wf_hooks=None)` (the former function, renamed) |
| Hook implementation | `ml_data/experiments/walk_forward_tracking.py`: `WalkForwardTracking` |
| Tracker and lineage | `ml_data/experiments/mlflow_tracking.py`, `ml_data/experiments/lineage.py` |

The hooks only observe. They never change samples, splits, labels, thresholds or the holdout ledger.

- With `tracking=None`, which is the default, the core function is called directly. MLflow is never imported.
- With optional tracking that is disabled (`MLFLOW_ENABLED=false`, `required=False`), every hook does nothing. The
  report matches an untracked run; a test compares the two.

## Official run: what blocks it

```python
from ml_data.experiments.mlflow_tracking import ExperimentTracker
from ml_data.experiments.walk_forward_tracking import WalkForwardTracking

wf = WalkForwardTracking(ExperimentTracker.official(), tags=parent_tags, lineage=run_lineage)
report = run_end_to_end_ml_research_pipeline(..., tracking=wf, official_evaluation=True)
```

`ExperimentTracker.official()` always uses `required=True` and the experiment `V6_MetaLabel_Cohort1` (from
`MLFLOW_EXPERIMENT_NAME`). `required` has no default anywhere, so every tracker must state it.

With `official_evaluation=True`, the run raises **before anything is computed**: no candles are read and `output_dir`
is not created. It raises when:

| Condition | Error |
|---|---|
| `tracking` is missing | `ValidationProtocolError` |
| `unsafe_diagnostic_mode=True` | `ValidationProtocolError` (diagnostic runs are never official) |
| The tracker has `required=False` | `ValidationProtocolError` |
| `MLFLOW_ENABLED` is not true | `TrackingConfigError` |
| No `RunLineage` is given | `LineageError` |
| The lineage does not verify: manifest missing or its SHA-256 differs; git HEAD, dirty flag or code fingerprint differ from the checkout; dependency-lock fingerprint differs | `LineageError` |
| The server is unreachable after the health-check retries | `TrackingUnavailableError` |
| The experiment or parent run cannot be created | `TrackingUnavailableError` |

**During the run:**
- Any pipeline error or tracking error marks the open fold run `FAILED` and the parent `FAILED`, and the original
  exception propagates.
- A tracking failure is never swallowed into an untracked success.
- If the server disappears completely, runs stay `RUNNING`, and `incomplete_runs()` lists them.

## Run structure

```
V6_MetaLabel_Cohort1
└── parent   {model_type}_{dataset_id}_parent_{UTC}        one per evaluation call
    ├── child  <parent>__fold_01   (tag fold_index=0)       one per fold in the WalkForwardPlan
    ├── child  <parent>__fold_02
    └── ...
```

- The number of children comes from the plan, never a constant.
- `finish` checks three counts against each other:
  - the tracked fold indices;
  - `plan.folds`;
  - `report.fold_count`.
- A fold run still open at `finish` makes the parent `FAILED`.
- The parent is tagged `tracking_status=COMPLETE` only after `verify_run` succeeds. That check requires:
  - every required param, metric and artifact;
  - re-hashed artifacts;
  - every child `FINISHED` and `COMPLETE`.

## What is logged

Every metric comes from a value the pipeline already computed. Decimals are converted with `float()` and must be
finite: NaN or ±inf raises `MetricValidationError`. Missing values are never filled in. There is no autologging.

### Parent run

**Tags:**
- the required parent tags (`project`, `phase`, `experiment_type`, `model_type`, `dataset_id`, `validation_type`,
  `run_purpose`);
- `wf_tracking_version=v6-walk-forward-tracking-v1`;
- `official_evaluation`;
- the smoke markers, when relevant: `dataset_type=synthetic_smoke_only`, `result_validity=NOT_A_MODEL_RESULT`.

**Params:**
- `lineage.contract_version`, `data.*`, `exec.*`, `env.*`.
- `wf.*`, the evaluation configuration:
  - dataset and run ids, model versions, `risk_unit`, gate type;
  - input counts;
  - protocol, label config, execution contract version and cost SHA-256, thresholds, decision policy.
  - Local paths (`output_dir`, ledger paths) are excluded.
- `plan.*`: plan SHA-256, fold count, fold indices, holdout start, holdout records.
- `result.*`:
  - diagnostic flag, validation-artifact SHA-256, horizons;
  - outcome-labelling mode, calibration status;
  - acceptance-decision SHA-256, model-artifact SHA-256 values.

**Metrics:**
- `fold_count`, `label_count`, `feature_count`, `oof_fusion_samples_count`, `ambiguous_outcome_skipped_count`,
  `holdout_excluded_count`, `leakage_audit_passed`, `acceptance_accepted`.
- `oos.{fusion_model,numerical_model,scanner_v6_proxy,momentum_ema,buy_and_hold}.{precision, recall, f1,
  directional_accuracy, brier_score, ece, oos_positive_folds_ratio, net_expectancy_r, profit_factor, max_drawdown_r,
  trade_count}`.
- `oos.h{h}.{role}.*`, one set per horizon.
- `holdout.fusion_model.*` and `holdout_accepted`, only if the holdout was evaluated.
- No training-set metrics.

**Artifacts:**

| Path | Contents |
|---|---|
| `config/evaluation_config.json` | The evaluation configuration (the `wf.*` values) |
| `lineage/run_lineage.json` | The lineage record |
| `report/ml_evaluation_report.json`, `report/ml_evaluation_report.md` | The pipeline's own report |
| `folds/fold_runs.json` | Fold index → child run id |

The validation manifest is recorded as an MLflow dataset input: name, digest and URI only.

### Child (fold) run

**Params:**
- `fold.index`;
- the train, val and OOS start/end in UTC;
- `fold.embargo_seconds`, `fold.purged_count`, `fold.embargoed_count`.

**Metrics:**
- `train_samples`, `val_samples`, `oos_samples`, `candidate_count`, `purged_count`, `embargoed_count`;
- `oos_predictions`, `selected_trade_count`, `numerical_oos_predictions`, `oof_samples`, `ambiguous_skipped`.

**Artifacts:**
- `fold/fold_summary.json`: windows, counts, and OOF provenance without the block lists.
- `fold/oos_predictions.csv`: this fold's OOS samples only, about 1.6 KB each in the smoke run.
  - Columns: `fold_index`, `instrument_id`, `decision_ts_utc`, `horizon_bars`, `predicted_direction`,
    `predicted_prob`, `actual_direction`, `net_r`, `regime`.

**Fold isolation.**
- `fold_end` refuses a sample from another fold.
- Across all children, the OOS rows equal the fusion `SampleBindingReport.bound_sample_count`, so every OOS sample is
  logged exactly once.

**Never logged:**
- parquet or candle data;
- trained model objects;
- credentials. Secret-looking keys and values are redacted, and secret-bearing text artifacts are refused.

## Tests

| File | What it covers |
|---|---|
| `ml_data/tests/experiments/test_walk_forward_tracking.py` (fake client, real pipeline in production mode with a verified `DatasetValidationArtifact`, 4 folds) | Parent plus one child per fold, metrics equal to the report, artifacts and sample coverage. Disabled tracking gives the same results. Failure cases: official run without tracking, with optional tracking, or in diagnostic mode; server unavailable (no runs, no output dir); missing, tampered or stale lineage; parent-run creation failure; child fold artifact failure (fold 01 `COMPLETE`, fold 02 `FAILED`, parent `FAILED`); report artifact failure; pipeline error inside a fold; invalid (NaN/inf) metric; child run left open. |
| same file, `test_real_server_official_walk_forward_restart_persistence` (marker `mlflow_server`) | On a temporary store and free port: start server, official run, stop, official run refused while down, restart, then re-verify parent, children, metrics and artifact hashes. No parquet. |
| `ml_data/tests/experiments/test_mlflow_tracking.py` | Adapter unit tests, including explicit `required`, lineage needed for official runs, a caught child failure still failing the parent, and an artifact upload failure. |
| `ml_data/tests/test_repo_hygiene.py` | `*.py eol=lf`, no new CRLF files; nothing outside `ml_data/experiments` imports MLflow; importing core packages does not load MLflow; core requirements contain no MLflow. |

**Gating** (`ml_data/tests/experiments/conftest.py`):
- Tests that need the extra skip when `mlflow` is not installed.
- `mlflow_server` tests also need `V6_MLFLOW_SERVER_TESTS=1`.

## CI

| Job | Environment | Runs |
|---|---|---|
| `ml_data_phase1` (core) | Ubuntu, Python 3.12, `ml_data/requirements.txt` only | Asserts MLflow is **not** installed; compiles; calendar audits; `pytest ml_data/tests` (MLflow tests skip) |
| `ml_data_mlflow` | Ubuntu, Python 3.12, core plus `requirements-mlflow.txt` with `-c requirements-mlflow.lock.linux-py312.txt`, `V6_MLFLOW_SERVER_TESTS=1` | Asserts MLflow is 3.18.0; runs `ml_data/tests/experiments` (real servers included), the hygiene tests, and the walk-forward pipeline tests (`models`, `research`, `pipeline/test_p1f_p1g_p1h_remediation.py`) |

## Verified runs (synthetic smoke only: NOT model results)

Project store, server on 127.0.0.1:5001, experiment `V6_MetaLabel_Cohort1`. Report:
`local_market_data/mlflow_tracking/reports/wf_smoke_report_20261203T064253Z.json`.

| Run | ID |
|---|---|
| Parent `V6FusionStack_multi-p0c-pilot_parent_20261203T064254Z` | `f820cc1f9ebc492abe735d36fe6ca0d4` |
| fold_01 (fold_index 0) | `9c55d2910f21455bbdd26288d5971b92` |
| fold_02 (fold_index 1) | `d699c972fa9144c4b0b2593eab5a9d16` |
| fold_03 (fold_index 2) | `61c494ccbf3d4db682f3ad0c9686f83c` |
| fold_04 (fold_index 3) | `f6129007bf284145a27d25ee108a1414` |

**What was logged.** The parent has 97 metrics, 108 params and 17 tags, ended `FINISHED`, and is tagged `COMPLETE`. Each
child has 11 metrics and 10 params.

**Persistence.** It was re-verified through a second, independent server process. That process ran on a free port
(60945) against the same SQLite and artifact store and was stopped gracefully afterwards. All of the following matched:
- parent `complete`;
- the set of 4 children;
- parent and child metrics;
- the report and lineage SHA-256 values.

The earlier smoke run `990459122baf4320b0d5032f976098f3` (child `b8befa5853af4925a071b23866bf9eb4`) still verifies
`complete`.

The server on 5001 was **not** restarted for this run, because this session did not start it. The stop → restart cycle
is covered by the real-server pytest on a temporary store.

**Artifact store.** It grew from 2 files (1,813 bytes) to 15 files (29,180 bytes), with 0 parquet files.

**Input data.** It is the deterministic synthetic 2-instrument fixture from the existing test suite (AAPL and MSFT, 72
five-minute bars each, 2024-01-02), kept in `reports/smoke_fixtures/wf_20261203T064253Z/`.

**What ran.** The pipeline fitted its built-in pure-Python fold components (Numerical, Regime, Outcome, Fusion), exactly
as the existing test suite already does. No Logistic Regression or LightGBM baseline was trained, no real or Cohort 1
data was used, and nothing was registered.

## Troubleshooting

| Symptom | Meaning |
|---|---|
| `ValidationProtocolError: official evaluations need ...` | Pass `tracking=WalkForwardTracking(ExperimentTracker.official(), ...)`. Do not combine with `unsafe_diagnostic_mode`. |
| `LineageError: ... sha256` / `... current checkout` | The manifest changed, or the code or environment changed after the lineage was captured. Capture it again just before the run. |
| `TrackingIncompleteError: tracked folds [...] != plan folds [...]` | A fold run is missing or duplicated. The parent is `FAILED`; do not use the run. |
| A parent shows `RUNNING` forever | The server died during the run. `incomplete_runs()` lists it; rerun the evaluation. |

## Known limitations

- **Windows only so far.** The real-server tests and the smoke ran on Windows, Python 3.11.9. Linux and Python 3.12
  run only in the `ml_data_mlflow` CI job, including the POSIX process-group server stop added for it. That has not
  been run yet.
- **Fold detail is limited to what the pipeline already reports.** Per-fold metrics are counts only.
  - The pipeline's per-fold expectancy exists only as an internal intermediate of `oos_positive_folds_ratio`
    (`research/validation.py`). It is not exposed.
  - Fold-level precision and similar metrics are not produced at all.
  - The integration does not recompute either, because "only metrics the pipeline computes" is the contract. Each
    fold's predictions CSV keeps the raw OOS rows.
  - The aggregate OOS metrics are on the parent.
- **Smoke runs share the experiment.** Smoke runs live in `V6_MetaLabel_Cohort1` next to future research runs. Filter
  with `tags.run_purpose = 'research'` and `tags.tracking_status = 'COMPLETE'`.

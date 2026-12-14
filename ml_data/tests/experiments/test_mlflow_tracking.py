"""Unit tests for the V6 MLflow tracking adapter (fake MLflow client: no server, no network)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from ml_data.experiments import lineage as L  # noqa: E402
from ml_data.experiments import mlflow_tracking as T  # noqa: E402

# Contract tests (settings, validation, redaction rules, lineage, disabled/required semantics) run WITHOUT MLflow.
# Tests that drive the active-run code path need MLflow's entity classes (optional extra ml_data/requirements-mlflow.txt).
HAS_MLFLOW = importlib.util.find_spec("mlflow") is not None
needs_mlflow = pytest.mark.skipif(not HAS_MLFLOW, reason="optional MLflow extra not installed (ml_data/requirements-mlflow.txt)")

SHA = "a" * 64
HEAD = "b" * 40


# ------------------------------------------------------------------------------------------------ fakes
class FakeClient:
    def __init__(self) -> None:
        self.experiments: Dict[str, SimpleNamespace] = {}
        self.runs: Dict[str, Dict[str, Any]] = {}
        self.artifacts: Dict[str, Dict[str, bytes]] = {}
        self.inputs: Dict[str, List[Any]] = {}
        self.fail: set = set()
        self.calls: List[str] = []

    def _f(self, name: str) -> None:
        self.calls.append(name)
        if name in self.fail:
            raise ConnectionError(f"simulated server failure in {name}")

    def get_experiment_by_name(self, name):
        self._f("get_experiment_by_name")
        return self.experiments.get(name)

    def create_experiment(self, name, tags=None):
        self._f("create_experiment")
        eid = str(len(self.experiments) + 1)
        self.experiments[name] = SimpleNamespace(experiment_id=eid, lifecycle_stage="active", tags=tags)
        return eid

    def create_run(self, experiment_id, tags=None, run_name=None):
        self._f("create_run")
        rid = f"run{len(self.runs) + 1:03d}"
        self.runs[rid] = {"exp": experiment_id, "name": run_name, "status": "RUNNING", "params": {}, "metrics": {},
                          "tags": dict(tags or {})}
        return SimpleNamespace(info=SimpleNamespace(run_id=rid))

    def get_run(self, rid):
        self._f("get_run")
        r = self.runs[rid]
        return SimpleNamespace(info=SimpleNamespace(run_id=rid, experiment_id=r["exp"], status=r["status"], run_name=r["name"]),
                               data=SimpleNamespace(params=dict(r["params"]), metrics=dict(r["metrics"]), tags=dict(r["tags"])),
                               inputs=SimpleNamespace(dataset_inputs=self.inputs.get(rid, [])))

    def log_batch(self, rid, metrics=(), params=(), tags=()):
        self._f("log_batch")
        r = self.runs[rid]
        for m in metrics:
            r["metrics"][m.key] = m.value
        for p in params:
            r["params"][p.key] = p.value
        for t in tags:
            r["tags"][t.key] = t.value

    def set_tag(self, rid, k, v):
        self._f("set_tag")
        self.runs[rid]["tags"][k] = v

    def set_terminated(self, rid, status=None):
        self._f("set_terminated")
        self.runs[rid]["status"] = status

    def log_artifact(self, rid, local, artifact_path=None):
        self._f("log_artifact")
        rel = f"{artifact_path}/{Path(local).name}" if artifact_path else Path(local).name
        self.artifacts.setdefault(rid, {})[rel] = Path(local).read_bytes()

    def list_artifacts(self, rid, path=None):
        self._f("list_artifacts")
        files = self.artifacts.get(rid, {})
        pre = (path + "/") if path else ""
        out, dirs = [], set()
        for rel, b in files.items():
            if not rel.startswith(pre):
                continue
            rest = rel[len(pre):]
            if "/" in rest:
                dirs.add(pre + rest.split("/")[0])
            else:
                out.append(SimpleNamespace(path=rel, is_dir=False, file_size=len(b)))
        return out + [SimpleNamespace(path=d, is_dir=True, file_size=None) for d in sorted(dirs)]

    def search_runs(self, eids, filter_string="", max_results=1000):
        self._f("search_runs")
        parent = filter_string.split("'")[1] if "parentRunId" in filter_string else None
        return [self.get_run(rid) for rid, r in self.runs.items()
                if r["exp"] in eids and (parent is None or r["tags"].get("mlflow.parentRunId") == parent)]

    def log_inputs(self, rid, datasets=None, models=None):
        self._f("log_inputs")
        self.inputs.setdefault(rid, []).extend(datasets or [])


class FakeTracker(T.ExperimentTracker):
    def download_artifact(self, run_id, artifact_path, dst_dir):
        p = Path(dst_dir) / artifact_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(self.client().artifacts[run_id][artifact_path])
        return p


def _ok_health(uri, **kw):
    return {"ok": True, "uri": uri}


def settings(**kw) -> T.TrackingSettings:
    base = dict(tracking_uri="http://127.0.0.1:5001", experiment_name="V6_MetaLabel_Cohort1", enabled=True)
    base.update(kw)
    return T.TrackingSettings(**base)


def tracker(client: Optional[FakeClient] = None, **kw) -> FakeTracker:
    required = kw.pop("required", False)
    return FakeTracker(settings(**kw), required=required, client=client or FakeClient(), health=_ok_health)


TAGS = {"project": "V6", "phase": "Phase3_Baseline", "experiment_type": "MetaLabeling", "model_type": "LogisticRegression",
        "dataset_id": "phase1_final_release_v1", "validation_type": "WalkForward", "run_purpose": "research"}


def lineage(manifest: Optional[Path] = None) -> L.RunLineage:
    return L.RunLineage(
        dataset=L.DatasetIdentity("rel_v1", SHA, ("AAPL", "MSFT"), 2, "2020-01-02", "2026-11-30", ("5m",), 100,
                                  "feat-v1", "label-v1", "RAW", "elig-v3",
                                  dataset_manifest_path=manifest.as_posix() if manifest else None),
        execution=L.ExecutionIdentity("scan-v6", "cand-v1", "sim-v1", SHA, "entry-next-open/exit-tp-sl", "12x5m"),
        environment=L.CodeEnvironment(HEAD, False, SHA, "3.11.9", "3.18.0", "1.9.1", None, SHA, 7))


# ------------------------------------------------------------------------------------------------ configuration
def test_settings_from_env_defaults_and_parsing() -> None:
    s = T.TrackingSettings.from_env({})
    assert (s.tracking_uri, s.experiment_name, s.enabled, s.port) == ("http://127.0.0.1:5001", "V6_MetaLabel_Cohort1", False, 5001)
    s = T.TrackingSettings.from_env({"MLFLOW_TRACKING_URI": "http://localhost:5050", "MLFLOW_EXPERIMENT_NAME": "V6_Regime_Model",
                                     "MLFLOW_ENABLED": "TRUE", "MLFLOW_HEALTH_RETRIES": "1"})
    assert (s.port, s.experiment_name, s.enabled, s.retries) == (5050, "V6_Regime_Model", True, 1)
    for v in ("0", "false", "", "no"):
        assert T.TrackingSettings.from_env({"MLFLOW_ENABLED": v}).enabled is False


@pytest.mark.parametrize("uri", ["http://0.0.0.0:5001", "http://192.168.1.10:5001", "http://user:pw@127.0.0.1:5001",
                                 "file:///E:/mlruns", "sqlite:///x.db", "http://127.0.0.1:5001/path", "https://example.com"])
def test_tracking_uri_must_be_loopback_without_credentials(uri: str) -> None:
    with pytest.raises(T.TrackingConfigError):
        T.validate_tracking_uri(uri)


def test_experiment_names() -> None:
    for n in T.EXPERIMENT_NAMES:
        assert T.validate_experiment_name(n) == n
    for bad in ("Default", "v6_x", "V6_bad name", ""):
        with pytest.raises(T.TrackingConfigError):
            T.validate_experiment_name(bad)


def test_run_name_format() -> None:
    from datetime import datetime, timezone

    n = T.build_run_name("LightGBM", "phase1_final_release_v1", "fold 3", datetime(2026, 12, 3, 5, 6, 7, tzinfo=timezone.utc))
    assert n == "LightGBM_phase1-final-release-v1_fold-3_20261203T050607Z"


# ------------------------------------------------------------------------------------------------ disabled / required
def test_disabled_tracking_is_a_no_op_and_never_touches_the_client() -> None:
    class Boom:
        def __getattr__(self, name):
            raise AssertionError(f"client used while disabled: {name}")

    t = T.ExperimentTracker(settings(enabled=False), required=False, client=Boom(),
                            health=lambda *a, **k: pytest.fail("health called"))
    with t.parent_run("x", TAGS) as run:
        assert not run.active
        run.log_params({"a": 1})
        run.log_metric("net_r", 1.5)
        assert run.log_dict({"a": 1}, "x.json") is None
        with t.child_run(run, "f0") as ch:
            ch.log_metric("net_r", 0.1)
    assert t.ensure_available()["status"] == "DISABLED"
    with pytest.raises(T.MetricValidationError):  # validation still applies while disabled
        with t.parent_run("x", TAGS) as run:
            run.log_metric("net_r", float("nan"))


def test_required_tracking_refuses_disabled_configuration() -> None:
    with pytest.raises(T.TrackingConfigError, match="MLFLOW_ENABLED"):
        T.ExperimentTracker(settings(enabled=False), required=True)


def test_required_tracking_with_server_down_creates_no_run() -> None:
    c = FakeClient()

    def down(uri, **kw):
        raise T.TrackingUnavailableError("down")

    t = FakeTracker(settings(), required=True, client=c, health=down)
    with pytest.raises(T.TrackingUnavailableError):
        with t.parent_run("x", TAGS):
            pytest.fail("body must not run untracked")
    assert c.runs == {}


def test_check_server_retries_with_backoff_then_raises() -> None:
    calls, sleeps = [], []

    def flaky(url, timeout):
        calls.append(url)
        if len([u for u in calls if u.endswith("/health")]) < 3:
            raise ConnectionError("refused")
        return SimpleNamespace(status_code=200, text="3.18.0")

    r = T.check_server("http://127.0.0.1:5001", retries=3, sleep=sleeps.append, get=flaky)
    assert r["ok"] and r["attempts"] == 3 and r["server_version"] == "3.18.0" and sleeps == [0.5, 1.0]
    sleeps.clear()
    with pytest.raises(T.TrackingUnavailableError, match="after 3 attempts"):
        T.check_server("http://127.0.0.1:5001", retries=2, sleep=sleeps.append,
                       get=lambda url, timeout: SimpleNamespace(status_code=503))
    assert sleeps == [0.5, 1.0]
    with pytest.raises(T.TrackingConfigError):
        T.check_server("http://10.0.0.1:5001", get=flaky)


# ------------------------------------------------------------------------------------------------ experiments / runs
def test_experiment_created_once_and_deleted_experiment_refused() -> None:
    c = FakeClient()
    t = tracker(c)
    e1 = t.experiment_id()
    e2 = tracker(c).experiment_id()
    assert e1 == e2 and len(c.experiments) == 1 and c.experiments["V6_MetaLabel_Cohort1"].tags["project"] == "V6"
    c.experiments["V6_Regime_Model"] = SimpleNamespace(experiment_id="9", lifecycle_stage="deleted")
    with pytest.raises(T.TrackingConfigError, match="deleted"):
        t.experiment_id("V6_Regime_Model")


@needs_mlflow
def test_parent_and_nested_runs_complete_and_verified() -> None:
    c = FakeClient()
    t = tracker(c)
    with t.parent_run("LR_rel_parent_ts", TAGS, required_params=["model.C"], required_metrics=["net_r"],
                      required_artifacts=["cfg/config.json"]) as run:
        run.log_params({"model": {"C": 0.5, "penalty": "l2"}, "seed": 7})
        run.log_metrics({"net_r": 1.25, "trade_count": 10})
        sha = run.log_dict({"a": 1}, "cfg/config.json")
        for k in ("f0", "f1"):
            with t.child_run(run, k, required_metrics=["fold_net_r"]) as ch:
                ch.log_metric("fold_net_r", 0.5, step=1)
    p = c.runs[run.run_id]
    assert p["status"] == "FINISHED" and p["tags"][T.TAG_STATUS] == "COMPLETE"
    assert p["params"] == {"model.C": "0.5", "model.penalty": "l2", "seed": "7"}
    kids = [r for r in c.runs.values() if r["tags"].get("mlflow.parentRunId") == run.run_id]
    assert len(kids) == 2 and all(k["status"] == "FINISHED" and k["tags"][T.TAG_STATUS] == "COMPLETE" for k in kids)
    assert {k["tags"]["fold_id"] for k in kids} == {"f0", "f1"} and all(k["tags"]["model_type"] == "LogisticRegression" for k in kids)
    assert sha == hashlib.sha256(c.artifacts[run.run_id]["cfg/config.json"]).hexdigest()
    v = t.verify_run(run.run_id, required_params=["seed"], required_metrics=["net_r"], required_tags=list(T.REQUIRED_PARENT_TAGS),
                     expected_artifact_sha256={"cfg/config.json": sha})
    assert v["complete"] and len(v["children"]) == 2
    assert t.incomplete_runs() == []


@needs_mlflow
def test_params_are_immutable() -> None:
    c = FakeClient()
    t = tracker(c)
    with pytest.raises(T.ParamConflictError):
        with t.parent_run("x", TAGS) as run:
            run.log_params({"seed": 7, "split": {"train_end": "2024-12-31"}})
            run.log_params({"seed": 7})  # identical value: idempotent
            run.log_params({"seed": 8})
    r = c.runs[run.run_id]
    assert r["params"]["seed"] == "7" and r["status"] == "FAILED" and r["tags"][T.TAG_STATUS] == "FAILED"
    assert "ParamConflictError" in r["tags"]["failure_reason"]
    with pytest.raises(T.TrackingError, match="non-finite"):
        T.flatten_params({"x": float("inf")})


@pytest.mark.parametrize("name,value,step", [("net_r", float("nan"), 0), ("net_r", float("inf"), 0), ("net_r", -math.inf, 0),
                                             ("net_r", True, 0), ("net_r", "1.0", 0), ("net_r", None, 0),
                                             ("bad|name", 1.0, 0), ("../x", 1.0, 0), ("/abs", 1.0, 0), ("", 1.0, 0),
                                             ("net_r", 1.0, -1), ("net_r", 1.0, 1.5)])
def test_metric_validation_rejects(name, value, step) -> None:
    with pytest.raises(T.MetricValidationError):
        T.validate_metric(name, value, step)


def test_metric_validation_accepts_reals_including_numpy() -> None:
    np = pytest.importorskip("numpy")

    assert T.validate_metric("profit_factor", np.float64(1.5)) == 1.5
    assert T.validate_metric("trade_count", np.int64(3), step=2) == 3.0
    assert T.validate_metric("fold 1/net_r", 0) == 0.0
    assert set(T.TRADING_METRICS) >= {"gross_r", "net_r", "profit_factor", "max_drawdown_r", "win_rate", "trade_count"}
    assert set(T.ML_QUALITY_METRICS) >= {"log_loss", "brier_score", "precision", "recall", "f1", "ece"}


@needs_mlflow
def test_failure_inside_run_is_recorded_and_propagates() -> None:
    c = FakeClient()
    t = tracker(c)
    with pytest.raises(ZeroDivisionError):
        with t.parent_run("x", TAGS) as run:
            run.log_metric("net_r", 1.0)
            raise ZeroDivisionError("simulated failure inside the run")
    r = c.runs[run.run_id]
    assert r["status"] == "FAILED" and r["tags"][T.TAG_STATUS] == "FAILED"
    assert [x["run_id"] for x in t.incomplete_runs()] == [run.run_id]


@needs_mlflow
def test_missing_required_artifact_fails_completeness() -> None:
    c = FakeClient()
    t = tracker(c)
    with pytest.raises(T.TrackingIncompleteError, match="missing artifact predictions/fold0.csv"):
        with t.parent_run("x", TAGS, required_artifacts=["predictions/fold0.csv"]) as run:
            run.log_metric("net_r", 1.0)
    assert c.runs[run.run_id]["tags"][T.TAG_STATUS] == "FAILED"


@needs_mlflow
def test_server_failure_during_logging_never_yields_complete_run() -> None:
    c = FakeClient()
    t = tracker(c)
    with pytest.raises(T.TrackingIncompleteError, match="log_metrics failed"):
        with t.parent_run("x", TAGS) as run:
            c.fail.add("log_batch")
            run.log_metric("net_r", 1.0)
    assert c.runs[run.run_id]["tags"][T.TAG_STATUS] == "FAILED"
    # server gone entirely: run cannot even be marked FAILED, stays RUNNING, never COMPLETE
    c2 = FakeClient()
    t2 = tracker(c2)
    with pytest.raises(T.TrackingIncompleteError):
        with t2.parent_run("y", TAGS) as run2:
            c2.fail.update({"log_batch", "set_tag", "set_terminated", "get_run"})
            run2.log_metric("net_r", 1.0)
    assert c2.runs[run2.run_id]["tags"][T.TAG_STATUS] == "RUNNING" and c2.runs[run2.run_id]["status"] == "RUNNING"
    # finalization failure (server dies after the body) is also an incomplete run
    c3 = FakeClient()
    t3 = tracker(c3)
    with pytest.raises(T.TrackingIncompleteError, match="could not be finalized"):
        with t3.parent_run("z", TAGS) as run3:
            run3.log_metric("net_r", 1.0)
            c3.fail.add("list_artifacts")
    assert c3.runs[run3.run_id]["tags"][T.TAG_STATUS] == "FAILED"


@needs_mlflow
def test_tampered_artifact_detected_by_verification() -> None:
    c = FakeClient()
    t = tracker(c)
    with t.parent_run("x", TAGS) as run:
        sha = run.log_dict({"rows": 1}, "report.json")
    c.artifacts[run.run_id]["report.json"] = b'{"rows": 2}\n'
    v = t.verify_run(run.run_id, expected_artifact_sha256={"report.json": sha})
    assert not v["complete"] and any("report.json sha256" in p for p in v["problems"])
    with pytest.raises(T.ParamConflictError):
        with t.parent_run("y", TAGS) as run2:
            run2.log_dict({"a": 1}, "same.json")
            run2.log_dict({"a": 2}, "same.json")


# ------------------------------------------------------------------------------------------------ tags / smoke rules
@needs_mlflow
def test_parent_tag_contract_and_smoke_labelling() -> None:
    for drop in T.REQUIRED_PARENT_TAGS:
        with pytest.raises(T.TrackingConfigError):
            T.validate_parent_tags({k: v for k, v in TAGS.items() if k != drop})
    with pytest.raises(T.TrackingConfigError):
        T.validate_parent_tags({**TAGS, "run_purpose": "integration_smoke_test"})  # no synthetic dataset_type
    with pytest.raises(T.TrackingConfigError):
        T.validate_parent_tags({**TAGS, "dataset_type": "synthetic_smoke_only"})  # research on smoke data
    with pytest.raises(T.TrackingConfigError):
        T.validate_parent_tags({**TAGS, "run_purpose": "benchmark"})
    sim = {**TAGS, "run_purpose": "cohort1_execution_simulation", "experiment_type": "HistoricalScannerSimulation",
           "model_training": "false", "result_validity": "SIMULATION_RESULT_NOT_MODEL_RESULT",
           "dataset_type": "historical_cohort1"}
    T.validate_parent_tags(sim)
    for k, bad in (("model_training", "true"), ("result_validity", "MODEL_RESULT"), ("experiment_type", "MetaLabeling"),
                   ("dataset_type", "synthetic_smoke_only"), ("run_purpose", "Cohort1_execution_simulation"),
                   ("run_purpose", "_execution_simulation")):
        with pytest.raises(T.TrackingConfigError):
            T.validate_parent_tags({**sim, k: bad})
    with pytest.raises(T.TrackingConfigError):
        T.validate_parent_tags({k: v for k, v in sim.items() if k != "model_training"})
    c = FakeClient()
    t = tracker(c)
    with t.parent_run("s", {**TAGS, "run_purpose": "integration_smoke_test", "dataset_type": "synthetic_smoke_only"}) as run:
        with t.child_run(run, "f0") as ch:
            ch.log_metric("fold_smoke_check", 1.0)
    for rid in (run.run_id, ch.run_id):
        assert c.runs[rid]["tags"]["result_validity"] == "NOT_A_MODEL_RESULT"
        assert c.runs[rid]["tags"]["dataset_type"] == "synthetic_smoke_only"
    with pytest.raises(T.TrackingError, match="managed by the adapter"):
        with tracker().parent_run("x", TAGS) as r:
            r.set_tags({T.TAG_STATUS: "COMPLETE"})


# ------------------------------------------------------------------------------------------------ secrets
@needs_mlflow
def test_secret_redaction(tmp_path: Path) -> None:
    c = FakeClient()
    t = tracker(c)
    with t.parent_run("x", TAGS) as run:
        run.log_params({"alpaca_api_key": "PKABCDEFGHIJKLMNOPQRST", "note": "contact someone@example.com",
                        "url": "https://user:hunter2@host/x", "C": 1})
        run.set_tags({"auth_token": "abc", "info": "key PKABCDEFGHIJKLMNOPQRST used"})
        run.log_dict({"cfg": {"secret_key": "s", "nested": ["Bearer eyJabcdefghijk.abcdefghijkl.abcdefg"]}}, "cfg.json")
    r = c.runs[run.run_id]
    assert r["params"]["alpaca_api_key"] == T.REDACTED and r["params"]["C"] == "1"
    assert "example.com" not in r["params"]["note"] and "hunter2" not in r["params"]["url"]
    assert r["tags"]["auth_token"] == T.REDACTED and "PKABCDEFGH" not in r["tags"]["info"]
    body = c.artifacts[run.run_id]["cfg.json"].decode()
    assert '"secret_key": "[REDACTED]"' in body and "eyJ" not in body
    f = tmp_path / "leak.json"
    f.write_text('{"k": "PKABCDEFGHIJKLMNOPQRST"}', encoding="utf-8")
    with pytest.raises(T.SecretInTrackingDataError):
        with tracker().parent_run("y", TAGS) as r2:
            r2.log_artifact(f)


# ------------------------------------------------------------------------------------------------ lineage
def test_lineage_validation_and_params(tmp_path: Path) -> None:
    lin = lineage().validate()
    p = lin.as_params()
    assert p["data.symbol_universe_count"] == "2" and "data.symbol_universe" not in p
    assert p["data.symbol_universe_sha256"] == hashlib.sha256(b"AAPL,MSFT").hexdigest()
    assert p["env.lightgbm_version"] == "" and p["data.timeframes"] == "5m" and p["lineage.contract_version"] == L.LINEAGE_CONTRACT_VERSION
    bad = [
        L.DatasetIdentity("r", "XYZ", ("A",), 1, "2020-01-02", "2020-01-03", ("5m",), 1, "f", "l", "RAW", "e"),
        L.DatasetIdentity("r", SHA, ("A",), 2, "2020-01-02", "2020-01-03", ("5m",), 1, "f", "l", "RAW", "e"),
        L.DatasetIdentity("r", SHA, ("A",), 1, "2020-01-05", "2020-01-03", ("5m",), 1, "f", "l", "RAW", "e"),
        L.DatasetIdentity("r", SHA, ("A", "A"), 1, "2020-01-02", "2020-01-03", ("5m",), 1, "f", "l", "RAW", "e"),
        L.DatasetIdentity("r", SHA, ("A",), 1, "2020-01-02", "2020-01-03", (), 1, "f", "l", "RAW", "e"),
        L.DatasetIdentity("", SHA, ("A",), 1, "2020-01-02", "2020-01-03", ("5m",), 1, "f", "l", "RAW", "e"),
    ]
    for d in bad:
        with pytest.raises(L.LineageError):
            d.validate()
    with pytest.raises(L.LineageError):
        L.CodeEnvironment("short", False, SHA, "3.11", "3.18.0", None, None, SHA, 1).validate()
    with pytest.raises(L.LineageError):
        L.CodeEnvironment(HEAD, False, SHA, "3.11", "3.18.0", None, None, SHA, True).validate()


@needs_mlflow
def test_log_lineage_records_reference_not_data(tmp_path: Path) -> None:
    man = tmp_path / "release_manifest.json"
    man.write_text("{}", encoding="utf-8")
    c = FakeClient()
    t = tracker(c)
    with t.parent_run("x", TAGS) as run:
        run.log_lineage(lineage(man))
    r = c.runs[run.run_id]
    assert r["params"]["data.dataset_manifest_sha256"] == SHA and r["tags"]["dataset_manifest_sha256"] == SHA
    assert set(c.artifacts[run.run_id]) == {"lineage/run_lineage.json"}
    (di,) = c.inputs[run.run_id]
    assert di.dataset.digest == SHA[:32] and di.dataset.profile in (None, "", "{}") and di.dataset.schema in (None, "")
    assert json.loads(di.dataset.source)["uri"] == man.resolve().as_uri()
    with t.parent_run("y", TAGS) as run2:  # no local manifest path: reference skipped explicitly, lineage still logged
        run2.log_lineage(lineage(None))
    assert c.runs[run2.run_id]["tags"]["dataset_input"] == "NOT_LOGGED_NO_LOCAL_MANIFEST_PATH"


def test_dataset_identity_from_release_verifies_hashes(tmp_path: Path) -> None:
    rel = tmp_path / "rel"
    rel.mkdir()
    counts = {"rows_eligible": {"canonical_5m": 100, "research_15m": 40, "research_1h": 10}}
    (rel / "counts.json").write_text(json.dumps(counts), encoding="utf-8")
    man = {"release_id": "phase1_final_release_v1", "training_universe": ["AAPL", "MSFT", "SPY"],
           "files_sha256": {"counts.json": L.sha256_file(rel / "counts.json")}}
    (rel / "release_manifest.json").write_text(json.dumps(man), encoding="utf-8")
    d = L.dataset_identity_from_release(rel, start_date="2020-01-02", end_date="2026-11-30", timeframes=("5m", "1h"),
                                        feature_schema_version="f1", label_contract_version="l1", corporate_action_mode="RAW",
                                        calendar_eligibility_version="e3")
    d.validate()
    assert d.total_row_count == 110 and d.eligible_instrument_count == 3
    assert d.dataset_manifest_sha256 == L.sha256_file(rel / "release_manifest.json")
    (rel / "counts.json").write_text(json.dumps({"rows_eligible": {"canonical_5m": 1}}), encoding="utf-8")
    with pytest.raises(L.LineageError, match="does not match"):
        L.dataset_identity_from_release(rel, start_date="2020-01-02", end_date="2026-11-30", timeframes=("5m",),
                                        feature_schema_version="f1", label_contract_version="l1",
                                        corporate_action_mode="RAW", calendar_eligibility_version="e3")


@needs_mlflow
def test_capture_code_environment_is_real_and_deterministic() -> None:
    e = L.capture_code_environment(random_seed=1)
    e.validate()
    assert e.mlflow_version == T.PINNED_MLFLOW_VERSION and e.sklearn_version
    assert L.dependency_lock_fingerprint() == e.dependency_lock_sha256
    assert L.config_sha256({"b": 1, "a": 2}) == L.config_sha256({"a": 2, "b": 1})


# ------------------------------------------------------------------------------------------------ autolog / isolation
def test_autolog_prepared_but_off() -> None:
    r = T.autolog_compatibility("sklearn")
    assert r["enabled"] is False and r["status"].startswith("NOT_ENABLED")
    assert bool(r["installed_version"]) is (importlib.util.find_spec("sklearn") is not None)
    lg = T.autolog_compatibility("lightgbm")
    assert lg["enabled"] is False and "installed_version" in lg  # LightGBM is not installed yet: reported, not required
    with pytest.raises(T.TrackingConfigError, match="compatibility test"):
        T.enable_autolog("sklearn", compatibility_test_passed=False)
    with pytest.raises(T.TrackingConfigError):
        T.autolog_compatibility("xgboost")


def test_importing_adapter_does_not_import_mlflow() -> None:
    code = ("import sys; import ml_data.experiments.mlflow_tracking, ml_data.experiments.lineage; "
            "print('mlflow' in sys.modules)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                         cwd=str(L.REPO_ROOT)).stdout.strip()
    assert out == "False"


# ------------------------------------------------------------------------------------------------ server plumbing
def test_server_args_loopback_absolute_sqlite(tmp_path: Path) -> None:
    a = T.server_args(tmp_path / "store", 5001)
    uri = a[a.index("--backend-store-uri") + 1]
    assert uri.startswith("sqlite:///") and Path(uri[len("sqlite:///"):]).is_absolute() and uri.endswith("/mlflow.db")
    assert a[a.index("--host") + 1] == "127.0.0.1" and a[a.index("--port") + 1] == "5001" and "--serve-artifacts" in a
    assert a[a.index("--artifacts-destination") + 1].startswith("file:///")
    with pytest.raises(T.TrackingConfigError):
        T.server_args(tmp_path, 5001, host="0.0.0.0")


def test_start_server_refuses_occupied_port_and_never_kills(tmp_path: Path) -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen(16)  # backlog > number of probe connections (unaccepted probes fill the queue)
        port = s.getsockname()[1]
        with pytest.raises(T.TrackingConfigError, match="already in use"):
            T.start_server_process(tmp_path, port, tmp_path / "x.log")
        assert T.port_in_use(port)  # the foreign listener is untouched


# ------------------------------------------------------------------------------------------------ fail-closed (1D)
def test_tracking_requirement_must_be_explicit() -> None:
    with pytest.raises(TypeError):
        T.ExperimentTracker(settings())  # no implicit default: callers must state required=True/False
    with pytest.raises(T.TrackingConfigError):
        T.ExperimentTracker(settings(), required="yes")
    with pytest.raises(TypeError):
        T.ExperimentTracker.from_env()
    assert T.ExperimentTracker.official(settings()).required is True
    with pytest.raises(T.TrackingConfigError, match="MLFLOW_ENABLED"):
        T.ExperimentTracker.official(settings(enabled=False))


@needs_mlflow
def test_official_run_without_lineage_is_incomplete() -> None:
    c = FakeClient()
    t = tracker(c, required=True)
    with pytest.raises(T.TrackingIncompleteError, match="lineage"):
        with t.parent_run("x", TAGS) as run:
            run.log_metric("net_r", 1.0)
    assert c.runs[run.run_id]["tags"][T.TAG_STATUS] == "FAILED"
    with t.parent_run("y", TAGS) as run2:  # the same run WITH lineage completes
        run2.log_lineage(lineage())
    assert c.runs[run2.run_id]["tags"][T.TAG_STATUS] == "COMPLETE"


@needs_mlflow
def test_caught_child_failure_still_fails_the_parent() -> None:
    c = FakeClient()
    t = tracker(c)
    with pytest.raises(T.TrackingIncompleteError, match="child"):
        with t.parent_run("x", TAGS) as run:
            try:
                with t.child_run(run, "f0") as ch:
                    raise RuntimeError("fold crashed")
            except RuntimeError:
                pass  # a caller that swallows the fold error cannot produce a COMPLETE parent
            run.log_metric("net_r", 1.0)
    assert c.runs[ch.run_id]["tags"][T.TAG_STATUS] == "FAILED"
    assert c.runs[run.run_id]["tags"][T.TAG_STATUS] == "FAILED" and c.runs[run.run_id]["status"] == "FAILED"


@needs_mlflow
def test_artifact_upload_failure_fails_the_run(tmp_path: Path) -> None:
    c = FakeClient()
    t = tracker(c)
    f = tmp_path / "ok.json"
    f.write_text("{}", encoding="utf-8")
    with pytest.raises(T.TrackingIncompleteError, match="log_artifact"):
        with t.parent_run("x", TAGS) as run:
            c.fail.add("log_artifact")
            run.log_artifact(f)
    assert c.runs[run.run_id]["tags"][T.TAG_STATUS] == "FAILED"

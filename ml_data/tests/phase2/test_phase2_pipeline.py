"""Phase 2 aggregation, folds, checkpoints/resume and MLflow tracking (synthetic outcomes, fake MLflow client)."""
from __future__ import annotations

import gzip
import hashlib
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ml_data.phase2 import folds as F
from ml_data.phase2 import metrics as M
from ml_data.phase2 import run as R
from ml_data.phase2.bars import InputIntegrityError
from ml_data.phase2.scanner_replay import window_start_index
from ml_data.phase2.spec import ExecutionSpec
from ml_data.tests.phase2.helpers import UTC, fake_doc, synthetic_checkpoints

SPEC = ExecutionSpec()
D = Decimal


# ------------------------------------------------------------------------------------------------ folds
def test_fold_windows_equal_the_research_walk_forward_builder() -> None:
    from ml_data.labels import LabelRecord
    from ml_data.research.validation import (VALIDATION_PROTOCOL_VERSION, SplitStrategy, ValidationProtocolConfig,
                                             build_walk_forward_folds)

    p = SPEC.folds
    t0 = datetime(2020, 3, 2, 15, 0, tzinfo=UTC)
    recs = [LabelRecord(instrument_id="INST_T", market="US", exchange="NASDAQ", asset_class="EQUITY", timeframe="5m",
                        horizon_bars=1, label_method="FIXED_HORIZON", config_version="1.0.0",
                        decision_ts_utc=t0 + timedelta(days=k), feature_cutoff_utc=t0 + timedelta(days=k),
                        earliest_executable_utc=t0 + timedelta(days=k), label_start_ts_utc=t0 + timedelta(days=k),
                        label_end_ts_utc=t0 + timedelta(days=k, minutes=30),
                        label_available_ts_utc=t0 + timedelta(days=k, minutes=30), gross_return=D("0.01"),
                        net_return=D("0.008"), direction=1, mfe=D("0.01"), mae=D("-0.01"), bars_to_exit=1,
                        completion_status="COMPLETE") for k in range(0, 2200, 3)]
    cfg = ValidationProtocolConfig(protocol_version=VALIDATION_PROTOCOL_VERSION,
                                   split_strategy=SplitStrategy.WALK_FORWARD_EXPANDING, train_window=p.train_window,
                                   val_window=p.val_window, test_window=p.test_window, step_size=p.step_size,
                                   embargo_delta=p.embargo, min_train_samples=1, min_val_samples=1, min_test_samples=1,
                                   min_trades_for_eval=1, final_holdout_start_utc=p.final_holdout_start_utc)
    plan = build_walk_forward_folds(recs, cfg)
    mine = F.fold_windows(t0, p)
    theirs = [(f.fold_index, f.train_start_utc, f.train_end_utc, f.val_start_utc, f.val_end_utc, f.test_start_utc,
               f.test_end_utc) for f in plan.folds]
    assert [(w.fold_index, w.train_start, w.train_end, w.val_start, w.val_end, w.test_start, w.test_end)
            for w in mine] == theirs
    assert len(mine) >= 5 and all(mine[i].test_end == mine[i + 1].test_start for i in range(len(mine) - 1))
    # the builder's own role assignment matches ours
    outs = [{"candidate_id": str(k), "decision_ts_utc": r.decision_ts_utc.isoformat(),
             "label_available_ts_utc": (r.label_available_ts_utc or r.decision_ts_utc).isoformat()}
            for k, r in enumerate(recs)]
    asg = F.assign([o for o in outs if datetime.fromisoformat(o["decision_ts_utc"]) < p.final_holdout_start_utc], mine, p)
    for f, g in zip(asg["folds"], plan.folds):
        assert len(f["roles"]["train"]) == len(g.train_records) and len(f["roles"]["test"]) == len(g.test_records)
        assert len(f["roles"]["val"]) == len(g.val_records) and f["embargoed"] == g.embargoed_count


def test_purge_and_embargo() -> None:
    p = SPEC.folds
    t0 = datetime(2020, 1, 6, 15, 0, tzinfo=UTC)
    w = F.fold_windows(t0, p)[0]
    rec = lambda cid, d, la=None: {"candidate_id": cid, "decision_ts_utc": d.isoformat(),  # noqa: E731
                                   "label_available_ts_utc": (la or d + timedelta(minutes=30)).isoformat()}
    outs = [rec("tr_ok", w.train_end - timedelta(days=2)),
            rec("tr_purged", w.train_end - timedelta(hours=1), w.val_start + timedelta(minutes=5)),
            rec("embargo", w.train_end + timedelta(hours=2)),
            rec("val_ok", w.val_start + timedelta(days=3)),
            rec("val_purged", w.val_end - timedelta(hours=1), w.test_start),
            rec("test_ok", w.test_start + timedelta(days=1))]
    f = F.assign(outs, [w], p)["folds"][0]
    assert f["roles"] == {"train": ["tr_ok"], "val": ["val_ok"], "test": ["test_ok"]}
    assert f["purged"] == {"train": 1, "val": 1, "test": 0} and f["embargoed"] == 1
    assert F.check_no_leakage(f, {o["candidate_id"]: o for o in outs}, p.embargo) == []
    bad = {**f, "roles": {**f["roles"], "train": ["tr_ok", "tr_purged"]}}
    assert F.check_no_leakage(bad, {o["candidate_id"]: o for o in outs}, p.embargo)


def test_fold_reconciliation_and_counterfactual_separation() -> None:
    ck = synthetic_checkpoints()
    agg = R.aggregate(ck, SPEC)
    assert R.lookahead_checks(agg, SPEC) == []
    fr = R.folds_and_reconcile(agg, SPEC)
    rec = fr["reconciliation"]
    assert rec["problems"] == [] and rec["tests_contiguous"] and len(fr["folds"]) >= 5
    assert rec["fold_test_candidates_sum"] + rec["fold_test_purged_sum"] == rec["oos_union_candidates"]
    assert D(rec["fold_test_net_r_sum"]) == D(rec["oos_union_net_r"])
    dev_ids = {o["candidate_id"] for o in agg["dev"] if o["outcome_state"] in R.EXECUTED_STATES}
    assert not dev_ids & {c["candidate_id"] for c in agg["counterfactuals"]}
    assert all(c["source"] == "COUNTERFACTUAL_REJECTED_BY_EXECUTION_RULE" for c in agg["counterfactuals"])
    # counterfactuals never enter the baseline
    m = M.compute(agg["dev"])
    assert m["executed_trades"] == len(dev_ids)
    # a counterfactual that shadows an executed trade is refused
    sym = next(iter(ck))
    ex = next(o for o in ck[sym]["outcomes"] if o["outcome_state"] == "POSITIVE")
    ck[sym]["counterfactuals"].append({**ex, "source": "COUNTERFACTUAL_REJECTED_BY_EXECUTION_RULE"})
    with pytest.raises(R.ReconciliationError):
        R.aggregate(ck, SPEC)


def test_holdout_is_sealed_and_duplicates_are_refused() -> None:
    ck = synthetic_checkpoints()
    agg = R.aggregate(ck, SPEC)
    assert agg["holdout"] and all(o["outcome_state"] == "SEALED_HOLDOUT" for o in agg["holdout"])
    assert all("net_r" not in o for o in agg["holdout"])
    sym = next(iter(ck))
    dup = synthetic_checkpoints()
    dup[sym]["candidates"].append(dict(dup[sym]["candidates"][0]))
    dup[sym]["outcomes"].append(dict(dup[sym]["outcomes"][0]))
    with pytest.raises(R.ReconciliationError):
        R.aggregate(dup, SPEC)
    leak = synthetic_checkpoints()
    h = next(o for o in leak[sym]["outcomes"] if o["outcome_state"] == "SEALED_HOLDOUT")
    h.update({"outcome_state": "POSITIVE"})
    with pytest.raises(R.ReconciliationError):
        R.aggregate(leak, SPEC)


def test_metrics_have_no_nan_or_inf_and_no_trade_baseline() -> None:
    assert M.compute([])["executed_trades"] == 0 and M.compute([])["profit_factor"] is None
    m = M.compute(R.aggregate(synthetic_checkpoints(), SPEC)["dev"])
    vals = M.mlflow_metrics(m)
    assert vals and all(v == v and abs(v) != float("inf") for v in vals.values())
    assert m["max_drawdown_r"] >= 0 and M.max_drawdown([D("1"), D("-2"), D("0.5"), D("-1")]) == D("2.5")


def test_split_reset_window_never_crosses_ex_date() -> None:
    dates = [date(2020, 8, 25) + timedelta(days=i) for i in range(10)]
    ws, reset = window_start_index(dates, 7, 4, [date(2020, 8, 31)])
    assert dates[ws] == date(2020, 8, 31) and reset
    ws, reset = window_start_index(dates, 9, 4, [date(2020, 8, 31)])
    assert dates[ws] == date(2020, 8, 31) and reset
    ws, reset = window_start_index(dates, 9, 4, [date(2020, 8, 30)])     # ex-date = first window day: no cut needed
    assert ws == 5 and not reset
    ws, reset = window_start_index(dates, 2, 4, [])
    assert ws == 0 and not reset


# ------------------------------------------------------------------------------------------------ checkpoints / resume
def _content(tmp_syms=("AAA", "BBB")):
    return {"symbols": {s: {"segments": []} for s in tmp_syms}}


def test_resume_reuses_verified_checkpoints_and_supersedes_stale(tmp_path, monkeypatch) -> None:
    ck = synthetic_checkpoints()
    calls = []

    def fake_sim(sym, inputs, spec):
        calls.append(sym)
        return json.loads(json.dumps(ck[sym]))

    monkeypatch.setattr(R, "simulate_symbol", fake_sim)
    monkeypatch.setattr(R, "symbol_fingerprint", lambda s, c: "fp1-" + s)
    got = R.run_symbols(_content(), tmp_path, 1, lambda s: None)
    assert calls == ["AAA", "BBB"] and set(got) == {"AAA", "BBB"}
    first = (tmp_path / "checkpoints" / "AAA.json.gz").read_bytes()
    got2 = R.run_symbols(_content(), tmp_path, 1, lambda s: None)          # resume: nothing recomputed
    assert calls == ["AAA", "BBB"] and got2 == got
    monkeypatch.setattr(R, "symbol_fingerprint", lambda s, c: ("fp2-" if s == "AAA" else "fp1-") + s)
    R.run_symbols(_content(), tmp_path, 1, lambda s: None)                 # stale AAA moved aside, recomputed
    assert calls == ["AAA", "BBB", "AAA"]
    moved = list((tmp_path / "checkpoints" / "superseded").rglob("AAA.json.gz"))
    assert len(moved) == 1 and moved[0].read_bytes() == first             # never deleted


def test_tampered_checkpoint_fails_closed(tmp_path, monkeypatch) -> None:
    ck = synthetic_checkpoints(("AAA",))
    monkeypatch.setattr(R, "simulate_symbol", lambda sym, i, s: json.loads(json.dumps(ck[sym])))
    monkeypatch.setattr(R, "symbol_fingerprint", lambda s, c: "fp1-" + s)
    R.run_symbols(_content(("AAA",)), tmp_path, 1, lambda s: None)
    p = tmp_path / "checkpoints" / "AAA.json.gz"
    p.write_bytes(gzip.compress(b"{}"))
    with pytest.raises(InputIntegrityError):
        R.run_symbols(_content(("AAA",)), tmp_path, 1, lambda s: None)


def test_write_once_never_overwrites(tmp_path) -> None:
    p = tmp_path / "x" / "a.json"
    assert R.write_once(p, b"one") == hashlib.sha256(b"one").hexdigest()
    R.write_once(p, b"one")
    with pytest.raises(FileExistsError):
        R.write_once(p, b"two")
    assert p.read_bytes() == b"one"
    assert R.gz_bytes(b"abc") == R.gz_bytes(b"abc")                      # deterministic gzip (mtime=0)


# ------------------------------------------------------------------------------------------------ MLflow (fake client)
mlflow_tests = pytest.importorskip("ml_data.tests.experiments.test_mlflow_tracking")


def _official(tmp_path, monkeypatch, client=None, health=None):
    from ml_data.experiments import lineage as L
    from ml_data.experiments import mlflow_tracking as T

    T_ = mlflow_tests
    man = tmp_path / "manifests" / "simulation_input_manifest.json"
    man.parent.mkdir(parents=True)
    man.write_text('{"synthetic": true}\n', encoding="utf-8")
    (man.parent / "PHASE2_OWNER_DECISIONS.v1.json").write_text('{"record": "test"}\n', encoding="utf-8")
    monkeypatch.setattr(R, "INPUT_MANIFEST", man)
    monkeypatch.setattr(R, "OWNER_RECORD", man.parent / "PHASE2_OWNER_DECISIONS.v1.json")
    monkeypatch.setattr(R, "load_frozen", lambda spec: fake_doc())
    monkeypatch.setattr(R, "run_symbols", lambda content, out_dir, workers, log: synthetic_checkpoints())
    monkeypatch.setattr(R, "build_lineage", lambda doc: T_.lineage(man))
    monkeypatch.setattr(L, "verify_lineage", lambda *a, **k: None)
    monkeypatch.chdir(R.REPO)
    c = client or T_.FakeClient()
    tr = T_.FakeTracker(T.TrackingSettings(tracking_uri="http://127.0.0.1:5001", experiment_name=R.EXPERIMENT,
                                           enabled=True), required=True, client=c, health=health or T_._ok_health)
    return c, tr


@pytest.mark.skipif(not mlflow_tests.HAS_MLFLOW, reason="optional MLflow extra not installed")
def test_official_run_parent_and_fold_children_complete_with_verified_hashes(tmp_path, monkeypatch) -> None:
    c, tr = _official(tmp_path, monkeypatch)
    res = R.official_run(workers=1, log=lambda s: None, tracker=tr, out_dir=tmp_path / "out")
    assert res["mlflow_verification"]["complete"], res["mlflow_verification"]
    pid = res["parent_run_id"]
    tags = c.runs[pid]["tags"]
    for k, v in R.PARENT_TAGS.items():
        assert tags[k] == v
    assert tags["tracking_status"] == "COMPLETE" and c.runs[pid]["status"] == "FINISHED"
    kids = [rid for rid, r in c.runs.items() if r["tags"].get("mlflow.parentRunId") == pid]
    assert sorted(kids) == sorted(res["child_run_ids"]) and len(kids) == len(res["folds"]) >= 5
    for rid in kids:
        kt = c.runs[rid]["tags"]
        assert kt["tracking_status"] == "COMPLETE" and kt["model_training"] == "false"
        assert kt["result_validity"] == "SIMULATION_RESULT_NOT_MODEL_RESULT" and kt["run_purpose"] == R.PARENT_TAGS["run_purpose"]
        assert "test.net_r" in c.runs[rid]["metrics"]
    for rel, sha in res["mlflow_artifacts"].items():                     # uploaded bytes == recorded hashes
        assert hashlib.sha256(c.artifacts[pid][rel]).hexdigest() == sha
    assert not any(rel.endswith(".parquet") for rel in c.artifacts[pid])  # no historical data uploaded
    for v in c.runs[pid]["metrics"].values():
        assert v == v and abs(v) != float("inf")
    rdir = R.REPO / res["report_dir"] if not Path(res["report_dir"]).is_absolute() else Path(res["report_dir"])
    md = (rdir / "PHASE2_COHORT1_SIMULATION_REPORT.final.md").read_text(encoding="utf-8")
    assert "V6_Phase2_Cohort1_ExecutionSimulation → Parent Run → Fold Child Runs" in md and pid in md
    assert (rdir / "phase2_cohort1_simulation_manifest.attempt.json").exists() and (rdir / "run_result.json").exists()
    # tampering with a stored artifact is detected by the verification
    any_rel = next(iter(res["mlflow_artifacts"]))
    c.artifacts[pid][any_rel] = b"tampered"
    rep = tr.verify_run(pid, expected_artifact_sha256=res["mlflow_artifacts"])
    assert not rep["complete"] and any("sha256" in p for p in rep["problems"])


@pytest.mark.skipif(not mlflow_tests.HAS_MLFLOW, reason="optional MLflow extra not installed")
def test_required_tracking_fails_closed_before_simulation(tmp_path, monkeypatch) -> None:
    from ml_data.experiments import mlflow_tracking as T

    def down(uri, **kw):
        raise T.TrackingUnavailableError("server down")

    c, tr = _official(tmp_path, monkeypatch, health=down)
    called = []
    monkeypatch.setattr(R, "run_symbols", lambda *a, **k: called.append(1))
    with pytest.raises(T.TrackingUnavailableError):
        R.official_run(workers=1, log=lambda s: None, tracker=tr, out_dir=tmp_path / "out")
    assert called == [] and c.runs == {}
    with pytest.raises(T.TrackingConfigError):
        T.ExperimentTracker.official(T.TrackingSettings(experiment_name=R.EXPERIMENT, enabled=False))


@pytest.mark.skipif(not mlflow_tests.HAS_MLFLOW, reason="optional MLflow extra not installed")
def test_failure_inside_run_marks_parent_failed_never_complete(tmp_path, monkeypatch) -> None:
    c, tr = _official(tmp_path, monkeypatch)

    def boom(*a, **k):
        raise R.ReconciliationError("synthetic reconciliation failure")

    monkeypatch.setattr(R, "folds_and_reconcile", boom)
    with pytest.raises(R.ReconciliationError):
        R.official_run(workers=1, log=lambda s: None, tracker=tr, out_dir=tmp_path / "out")
    (pid,) = [rid for rid, r in c.runs.items() if "mlflow.parentRunId" not in r["tags"]]
    assert c.runs[pid]["tags"]["tracking_status"] == "FAILED" and c.runs[pid]["status"] == "FAILED"


def test_r_totals_are_exact_and_independent_of_summation_order() -> None:
    import random

    rng = random.Random(7)
    vals = [D(1) / D(3 + k % 17) * (1 if k % 2 else -1) * D(rng.randint(1, 900)) / D(7) for k in range(400)]
    ordered = M.exact_sum(vals)
    for _ in range(5):
        rng.shuffle(vals)
        assert M.exact_sum(vals) == ordered
    agg = R.aggregate(synthetic_checkpoints(), SPEC)
    trades = [o for o in agg["dev"] if o["outcome_state"] in R.EXECUTED_STATES]
    a = M.compute(trades)
    rng.shuffle(trades)
    b = M.compute(trades)
    assert (a["net_r"], a["gross_r"], a["total_cost_r"], a["max_drawdown_r"]) == \
        (b["net_r"], b["gross_r"], b["total_cost_r"], b["max_drawdown_r"])
    assert F.dsum(o["net_r"] for o in trades) == a["net_r"]

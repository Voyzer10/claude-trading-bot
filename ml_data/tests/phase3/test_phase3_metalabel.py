"""Regression tests for the Phase 3 offline meta-label model V1 (synthetic fixtures; no market data needed).

Numbered comments map to the 30 required Stage M items.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal as Dd
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from ml_data.experiments.mlflow_tracking import validate_parent_tags
from ml_data.phase2 import quality_restrictions as QR
from ml_data.phase3 import data as D
from ml_data.phase3 import independent_check as IC
from ml_data.phase3 import model as MD
from ml_data.phase3 import run as R
from ml_data.phase3 import spec as S

UTC = timezone.utc
T0 = datetime(2020, 1, 6, 15, 0, tzinfo=UTC)
WINDOW = {"fold_index": 0, "train_start": "2020-01-06T15:00:00+00:00", "train_end": "2021-01-05T15:00:00+00:00",
          "val_start": "2021-01-06T15:00:00+00:00", "val_end": "2021-07-07T15:00:00+00:00",
          "test_start": "2021-07-08T15:00:00+00:00", "test_end": "2022-01-06T15:00:00+00:00"}


# ============================================================================================== fixtures
def candidate(cid, when, side="long", entry="100.00", stop="99.00", tp="102.00", rr=2.0, sweep_min=30, pattern_min=10,
              ptype="ENGULFING", pools=5, missing=None, ca=None, partition="DEVELOPMENT"):
    dec = when.isoformat()
    fs = {"rr": rr, "tick": "0.01", "sweep_at": (when - timedelta(minutes=sweep_min)).isoformat(),
          "sweep_low": str(Dd(entry) - Dd("0.50")), "sweep_high": str(Dd(entry) + Dd("0.10")), "choch_id": "c", "bos_id": "b",
          "pattern_id": f"pattern:X:300s:1:{ptype}", "pattern_type": ptype,
          "pattern_at": (when - timedelta(minutes=pattern_min)).isoformat(), "target_pool": "p", "target_pool_price": tp,
          "raw_counts": {"raw_patterns": 50, "raw_sweeps": 10, "setup_sweeps": 2}, "pools_total": 40, "pools_active": pools}
    bar = (when - timedelta(minutes=5)).isoformat()
    return {"candidate_id": cid, "symbol": "AAA", "exchange": "XNYS", "side": side, "decision_ts_utc": dec,
            "decision_bar_start_utc": bar, "trading_date": dec[:10], "proposed_entry": entry, "stop_loss": stop,
            "take_profit": tp, "feature_snapshot": fs, "feature_snapshot_sha256": D.sha256_json(fs),
            "input_snapshot_sha256": "0" * 64, "partition": partition, "unsupported_ca_in_window": ca or [],
            "input_window_missing_bars": missing or {},
            "pools_snapshot_active": [{"formed_index": 3, "pool_id": "p", "price": tp, "side": "BSL", "status": "ACTIVE"}],
            "source_5m": {"decision_bar": f"alpaca:AAA:{bar}", "window_rows": 100, "window_sessions": 2,
                          "window_start_date": dec[:10], "split_reset": False}}


def trade(c, exit_price, state=None, reason=None, minutes=30):
    """Test-side ledger record built with independent Decimal arithmetic (1 bp spread + 1 bp slippage per fill)."""
    e, x, sl = Dd(c["proposed_entry"]), Dd(exit_price), Dd(c["stop_loss"])
    sign = 1 if c["side"] == "long" else -1
    risk = abs(e - sl)
    g = (x - e) * sign
    comp = (e + x) / Dd(10000)
    tot = comp + comp
    net_r = (g - tot) / risk
    st = state or ("POSITIVE" if x == Dd(c["take_profit"]) else "NEGATIVE" if x == sl else "TIMEOUT")
    when = datetime.fromisoformat(c["decision_ts_utc"])
    ex = (when + timedelta(minutes=minutes)).isoformat()
    return {"candidate_id": c["candidate_id"], "symbol": c["symbol"], "side": c["side"], "trading_date": c["trading_date"],
            "decision_ts_utc": c["decision_ts_utc"], "entry_ts_utc": c["decision_ts_utc"], "exit_ts_utc": ex,
            "label_available_ts_utc": ex, "label_end_ts_utc": ex, "entry_price": str(e), "exit_price": str(x),
            "stop_loss": str(sl), "take_profit": c["take_profit"], "risk_per_share": str(risk),
            "gross_pnl_per_share": str(g), "total_cost_per_share": str(tot), "spread_cost_per_share": str(comp),
            "slippage_cost_per_share": str(comp), "commission_per_share": "0.0000", "other_fees_per_share": "0.0000",
            "gross_r": str(g / risk), "cost_r": str(tot / risk), "net_r": str(net_r), "spread_cost_r": str(comp / risk),
            "slippage_cost_r": str(comp / risk), "commission_r": "0", "other_fees_r": "0", "outcome_state": st,
            "exit_reason": reason or {"POSITIVE": "TARGET", "NEGATIVE": "STOP"}.get(st, st), "holding_minutes": minutes,
            "bars_held": minutes // 5, "source": S.PRIMARY_SOURCE, "simulator_version": S.SIMULATOR_VERSION,
            "entry_bar": f"alpaca:AAA:{c['decision_ts_utc']}", "exit_bar": f"alpaca:AAA:{ex}"}


def registry(cands):
    return QR.build_registry(cands, source={"test": True})


def src_of(cands, trades, cf=()):
    return {"dev_candidates": {c["candidate_id"]: c for c in cands if c["partition"] == "DEVELOPMENT"},
            "dev_outcomes": {t["candidate_id"]: {"outcome_state": t["outcome_state"]} for t in trades},
            "trades": trades, "counterfactual_ids": list(cf), "training_universe": ["AAA"]}


def labels(cands, trades, cf=()):
    return D.build_label_dataset(src_of(cands, trades, cf), registry(cands), [WINDOW], "f" * 64)


@pytest.fixture(scope="module")
def synth():
    """~420 synthetic trades with a learnable signal (long setups win more often), one walk-forward fold."""
    rng = np.random.RandomState(0)
    cands, trades = [], []
    for k in range(420):
        when = T0 + timedelta(days=int(k * 1.7), minutes=int(rng.randint(0, 300)))
        side = "long" if rng.rand() < 0.5 else "short"
        entry = Dd("100.00")
        stop, tp = (Dd("99.00"), Dd("102.00")) if side == "long" else (Dd("101.00"), Dd("98.00"))
        c = candidate(f"c{k:04d}", when, side, str(entry), str(stop), str(tp), sweep_min=int(rng.randint(10, 600)),
                      pattern_min=int(rng.randint(5, 60)), pools=int(rng.randint(3, 20)))
        win = rng.rand() < (0.65 if side == "long" else 0.2)
        cands.append(c)
        trades.append(trade(c, str(tp if win else stop)))
    lab = labels(cands, trades)
    rows = lab["rows"]
    feats = {r["candidate_id"]: D.extract_features({c["candidate_id"]: c for c in cands}[r["candidate_id"]]) for r in rows}
    roles = MD.assign_roles(rows, [WINDOW])
    tm = {"executed_trades": 0, "gross_r": "0", "total_cost_r": "0", "net_r": "0", "net_expectancy_r": None,
          "profit_factor": None, "max_drawdown_r": "0"}
    fnd = {"labels": lab, "features": feats, "trades": {t["candidate_id"]: t for t in trades}, "roles": roles,
           "windows": [WINDOW], "wf": {"folds": [{"test_metrics": tm}], "oos_union_metrics": tm}}
    lab_by = {r["candidate_id"]: r["meta_label"] for r in rows}
    cc = {k: MD.class_counts([lab_by[c] for c in roles[0]["roles"][k]]) for k in ("train", "val", "test")}
    gate = {"folds": [{"status": "SUFFICIENT", "failures": [], "counts": cc,
                       **MD.fold_sample_gate(cc["train"], cc["val"], cc["test"], len(S.FEATURE_NAMES))}]}
    return {"cands": cands, "trades": trades, "fnd": fnd, "gate": gate}


@pytest.fixture(scope="module")
def trained(synth, tmp_path_factory):
    rd = tmp_path_factory.mktemp("p3run")
    tr = R.train_folds(synth["fnd"], synth["gate"], rd, log=lambda s: None)
    return {"rd": rd, "tr": tr, "agg": R.aggregate(synth["fnd"], tr)}


# ============================================================================================== 1-11 labels
def test_01_label_contract_rows_and_identity(synth):
    lab = synth["fnd"]["labels"]
    rec = lab["reconciliation"]
    assert rec["identity_holds"] and rec["labelled_rows"] == len(synth["trades"])
    r = lab["rows"][0]
    for k in ("candidate_id", "trade_id", "decision_timestamp", "entry_timestamp", "exit_timestamp",
              "label_available_timestamp", "source_dataset_release_id", "source_manifest_sha256", "scanner_version",
              "simulator_version", "execution_contract_version", "quality_eligibility_status", "fold_id",
              "label_contract_version", "meta_label", "gross_R", "total_cost_R", "net_R", "exit_reason", "outcome_state"):
        assert k in r
    assert r["label_contract_version"] == "v6_binary_meta_label_net_r_v1.0.0"


def test_02_03_positive_iff_net_r_gt_zero():
    assert D.binary_label("0.0000001") == 1
    assert D.binary_label("0") == 0 and D.binary_label("-0.5") == 0
    c = candidate("a", T0)
    pos, neg = trade(c, "102.00"), trade(candidate("b", T0 + timedelta(hours=1)), "99.00")
    rows = {r["candidate_id"]: r for r in labels([c, candidate("b", T0 + timedelta(hours=1))], [pos, neg])["rows"]}
    assert rows["a"]["meta_label"] == 1 and rows["b"]["meta_label"] == 0


def test_02b_gross_winner_net_loser_is_skip():
    c = candidate("g", T0, entry="100.00", stop="99.00", tp="102.00")
    t = trade(c, "100.03", state="TIMEOUT", reason="TIMEOUT")          # gross +0.03 < cost 0.040006
    assert Dd(t["gross_r"]) > 0 and Dd(t["net_r"]) < 0
    assert labels([c], [t])["rows"][0]["meta_label"] == 0


def test_04_timeout_labelled_by_net_r():
    c1, c2 = candidate("t1", T0), candidate("t2", T0 + timedelta(hours=1))
    rows = {r["candidate_id"]: r for r in labels([c1, c2], [trade(c1, "101.00", "TIMEOUT", "TIMEOUT"),
                                                            trade(c2, "99.50", "TIMEOUT", "TIMEOUT")])["rows"]}
    assert rows["t1"]["meta_label"] == 1 and rows["t2"]["meta_label"] == 0


@pytest.mark.parametrize("state", ["AMBIGUOUS", "INVALID_DATA", "RIGHT_CENSORED"])
def test_05_06_unresolved_states_unlabelled(state):
    c = candidate("u", T0)
    lab = labels([c], [trade(c, "99.00", state=state)])
    assert not lab["rows"] and lab["excluded"][0]["primary_reason"] == f"UNLABELED_OUTCOME_{state}"


def test_07_counterfactual_overlap_excluded():
    c = candidate("cf", T0)
    lab = labels([c], [trade(c, "102.00")], cf=["cf"])
    assert not lab["rows"] and "COUNTERFACTUAL_OVERLAP" in lab["excluded"][0]["reasons"]


def test_08_jnj_style_quarantine_enforced():
    c = candidate(S.JNJ_QUARANTINED_ID, T0, missing={"PROVIDER_DATA_GAP": 77})
    lab = labels([c], [trade(c, "102.00")])
    assert not lab["rows"] and lab["excluded"][0]["primary_reason"] == "QUALITY_RESTRICTED_QUARANTINED_INPUT_WINDOW"
    with pytest.raises(QR.QualityRestrictionError):
        QR.assert_training_eligible([S.JNJ_QUARANTINED_ID], registry([c]))


def test_08b_verified_halt_window_stays_eligible():
    c = candidate("h", T0, missing={"VERIFIED_MARKET_WIDE_HALT": 2})
    rows = labels([c], [trade(c, "102.00")])["rows"]
    assert rows and rows[0]["quality_eligibility_status"] == QR.VERIFIED_MARKET_EVENT


def test_09_corporate_action_restricted_window_excluded():
    c = candidate("ca", T0, ca=["2020-01-06"])
    lab = labels([c], [trade(c, "102.00")])
    assert not lab["rows"] and "CORPORATE_ACTION_RESTRICTED_WINDOW" in lab["excluded"][0]["reasons"]


def test_10_holdout_sealed():
    c = candidate("ho", datetime(2026, 2, 2, 15, tzinfo=UTC))
    lab = labels([c], [trade(c, "102.00")])
    assert not lab["rows"] and "HOLDOUT_SEALED" in lab["excluded"][0]["reasons"]


def test_11_unique_ids_and_duplicate_trade_rejected():
    c = candidate("d", T0)
    t = trade(c, "102.00")
    lab = labels([c], [t, dict(t)])
    assert len(lab["rows"]) == 1 and lab["excluded"][0]["primary_reason"] == "DUPLICATE_TRADE"
    assert D.trade_id(t) == D.trade_id(dict(t)) and len(D.trade_id(t)) == 32


# ============================================================================================== 12-14 features
def test_12_feature_timestamp_boundaries():
    c = candidate("f", T0, sweep_min=-5)            # sweep after the decision
    c["feature_snapshot_sha256"] = D.sha256_json(c["feature_snapshot"])
    assert any("sweep_at after decision" in p for p in D.leakage_audit_candidate(c))
    assert D.leakage_audit_candidate(candidate("ok", T0)) == []
    big = candidate("w", T0)
    big["source_5m"]["window_sessions"] = 6
    assert D.leakage_audit_candidate(big)


def test_13_prohibited_feature_names():
    assert D.feature_name_audit(S.FEATURE_NAMES) == []
    assert D.feature_name_audit(["net_r_lag", "exit_price", "symbol_code"])


def test_14_decision_time_snapshot_only():
    c = candidate("s", T0)
    base = D.extract_features(c)
    polluted = dict(c, net_r="5", exit_price="1", outcome_state="POSITIVE", executable_entry_price="1")
    assert D.extract_features(polluted) == base
    c2 = candidate("s2", T0)
    c2["feature_snapshot"]["rr"] = 9.0                # snapshot edited without its hash
    assert any("sha256" in p for p in D.leakage_audit_candidate(c2))
    assert list(base) == list(S.FEATURE_NAMES)


# ============================================================================================== 15-23 folds / model
def test_15_preprocessing_fitted_on_train_only():
    rng = np.random.RandomState(1)
    Xtr = rng.normal(size=(200, 3))
    Xtr[::7, 0] = np.nan
    ytr = (rng.rand(200) < 0.4).astype(int)
    pipe = MD.fit(Xtr, ytr, 1.0, None)
    assert np.allclose(pipe.named_steps["impute"].statistics_, np.nanmedian(Xtr, axis=0))
    MD.predict_proba(pipe, rng.normal(loc=50, size=(30, 3)))          # scoring never refits
    assert np.allclose(pipe.named_steps["impute"].statistics_, np.nanmedian(Xtr, axis=0))


def _row(cid, dec, avail):
    return {"candidate_id": cid, "decision_timestamp": dec, "label_available_timestamp": avail}


def test_16_17_18_fold_roles_purge_embargo():
    rows = [_row("tr", "2020-06-01T15:00:00+00:00", "2020-06-01T16:00:00+00:00"),
            _row("purged", "2021-01-05T14:00:00+00:00", "2021-01-06T16:00:00+00:00"),   # label after val_start
            _row("embargo", "2021-01-05T20:00:00+00:00", "2021-01-05T21:00:00+00:00"),  # in train/val gap
            _row("va", "2021-03-01T15:00:00+00:00", "2021-03-01T16:00:00+00:00"),
            _row("te", "2021-08-01T15:00:00+00:00", "2021-08-01T16:00:00+00:00")]
    f = MD.assign_roles(rows, [WINDOW])[0]
    assert f["roles"] == {"train": ["tr"], "val": ["va"], "test": ["te"]}
    assert f["purged"]["train"] == 1 and f["embargoed"] == 1 and f["leakage_problems"] == []


def test_16b_windows_must_equal_phase2():
    with pytest.raises(ValueError):
        MD.verify_windows([dict(WINDOW)], "2020-01-06T15:00:00+00:00")


def test_19_23_logistic_regression_fit_and_bounds(synth, trained):
    f = trained["tr"]["folds"][0]
    assert f["status"] == "TRAINED" and f["chosen"]["C"] in S.C_GRID
    p = np.array([x["p_take"] for x in trained["tr"]["predictions"]])
    assert ((p >= 0) & (p <= 1)).all()
    assert f["test_classification"]["roc_auc"] > 0.6                # learnable synthetic signal


def test_20_convergence_required(monkeypatch):
    monkeypatch.setattr(S, "MAX_ITER", 1)
    rng = np.random.RandomState(2)
    X = rng.normal(size=(300, 5)) * 1000
    y = (X[:, 0] + rng.normal(size=300) > 0).astype(int)
    with pytest.raises(MD.ModelFitError):
        MD.fit(X, y, 10.0, None)


def test_21_threshold_uses_validation_only_and_fallback():
    c = [candidate(f"v{i}", T0 + timedelta(hours=i)) for i in range(40)]
    val = [trade(x, "99.00") for x in c]                                  # every validation trade loses
    thr = MD.select_threshold(np.linspace(0.3, 0.8, 40), val)
    assert thr["chosen_threshold"] == 0.5 and thr["basis"] == "THRESHOLD_FALLBACK_0_50"
    val2 = [trade(x, "102.00" if i >= 20 else "99.00") for i, x in enumerate(c)]
    thr2 = MD.select_threshold(np.linspace(0.3, 0.8, 40), val2)
    assert thr2["basis"] == "VALIDATION_SELECTED" and thr2["chosen_threshold"] > 0.5


def test_22_selection_frozen_before_test(trained):
    vsel = json.loads((trained["rd"] / "folds/fold_0/validation_selection.json").read_text("utf-8"))
    assert vsel["frozen_before_test"] and vsel["test_rows_seen"] == 0
    assert "test" not in json.dumps(vsel["threshold_selection"]).lower().replace("test_rows_seen", "")
    with pytest.raises(FileExistsError):                                  # write-once: cannot be revised afterwards
        R.write_once(trained["rd"] / "folds/fold_0/validation_selection.json", b"{}")


# ============================================================================================== 24-26 economics
def test_24_take_skip_accounting(trained):
    test = [p for p in trained["tr"]["predictions"] if p["role"] == "test"]
    sel = [p for p in test if p["model_take"]]
    assert trained["agg"]["oos_selected"] == len(sel) and trained["agg"]["oos_rows_scored"] == len(test)
    assert all((p["model_selected_net_R"] is None) != (p["model_skipped_outcome_net_R"] is None) for p in test)


def test_25_execution_costs_unchanged():
    c = candidate("k", T0)
    t = trade(c, "102.00")
    assert D.verify_trade_arithmetic(t) == []
    bad = dict(t, total_cost_per_share="0.01")
    assert "total_cost_per_share" in D.verify_trade_arithmetic(bad)
    assert D.verify_trade_arithmetic(dict(t, commission_per_share="0.01"))


def test_26_filtered_outcome_arithmetic(synth, trained):
    test = [p for p in trained["tr"]["predictions"] if p["role"] == "test" and p["model_take"]]
    tr = synth["fnd"]["trades"]
    want = sum((Fraction(tr[p["candidate_id"]]["net_r"]) for p in test), Fraction(0))
    assert Fraction(str(trained["agg"]["oos_model_selected"]["net_r"])) == want


# ============================================================================================== 27-30 lineage / audit
class FakeTracker:
    def __init__(self):
        self.calls = []

    def child_run(self, parent, fold_id, tags=None, required_metrics=()):
        tracker = self

        class Ctx:
            run_id = f"child{fold_id}"
            artifacts = {}

            def __enter__(self):
                tracker.calls.append(("child", parent, fold_id, dict(tags or {})))
                return self

            def __exit__(self, *a):
                return False
        return Ctx()

    def log_params(self, h, p):
        self.calls.append(("params", p))

    def log_metrics(self, h, m):
        self.calls.append(("metrics", m))

    def log_dict(self, h, o, n):
        self.calls.append(("dict", n))

    def log_artifact(self, h, p, d=None):
        self.calls.append(("artifact", Path(p).name, d))


def test_27_mlflow_parent_child_lineage(synth, tmp_path):
    validate_parent_tags({**R.PARENT_TAGS, "dataset_id": "x"})
    ft = FakeTracker()
    tr = R.train_folds(synth["fnd"], synth["gate"], tmp_path, tracker=ft, parent="PARENT", log=lambda s: None)
    assert tr["child_run_ids"] == ["child0"]
    child = [c for c in ft.calls if c[0] == "child"][0]
    assert child[1] == "PARENT" and child[3]["model_training"] == "true"
    mets = [c[1] for c in ft.calls if c[0] == "metrics"][0]
    assert all(m in mets for m in R.CHILD_METRICS)
    assert ("artifact", "model_artifact.joblib", "model") in ft.calls


def test_28_model_artifact_hashes(trained):
    f = trained["tr"]["folds"][0]
    p = trained["rd"] / "folds/fold_0/model_artifact.joblib"
    assert hashlib.sha256(p.read_bytes()).hexdigest() == f["model_artifact_sha256"]


def test_29_independent_paths_agree(synth, trained):
    import joblib

    c = synth["cands"][5]
    assert np.allclose(IC.feats(c), list(D.extract_features(c).values()))
    trades = synth["trades"][:50]
    mine, theirs = IC.econ(trades), MD.economics(trades)
    assert mine["net_r"] == Fraction(str(theirs["net_r"])) and mine["max_drawdown_r"] == Fraction(str(theirs["max_drawdown_r"]))
    mdl = joblib.load(trained["rd"] / "folds/fold_0/model_artifact.joblib")
    X = np.array([IC.feats(x) for x in synth["cands"][:30]])
    assert np.allclose(IC._sigmoid_probs(mdl, X), mdl.predict_proba(X)[:, 1], atol=1e-12)


def test_28b_deterministic_rerun(synth, tmp_path):
    a = R.train_folds(synth["fnd"], synth["gate"], tmp_path / "a", log=lambda s: None)
    b = R.train_folds(synth["fnd"], synth["gate"], tmp_path / "b", log=lambda s: None)
    assert [p["p_take"] for p in a["predictions"]] == [p["p_take"] for p in b["predictions"]]


def _gzw(p: Path, rows):
    p.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(p, "wt", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def test_30_holdout_never_read(tmp_path):
    p2 = tmp_path / S.P2_DIR
    dev = candidate("dev1", T0)
    ho = candidate("ho1", datetime(2026, 3, 2, 15, tzinfo=UTC), partition="FINAL_HOLDOUT_SEALED")
    _gzw(p2 / "candidate_inventory_v1/candidates.jsonl.gz", [dev, ho])
    _gzw(p2 / "primary_simulation_v1/outcomes.jsonl.gz",
         [{"candidate_id": "dev1", "outcome_state": "POSITIVE"},
          {"candidate_id": "ho1", "outcome_state": "SEALED_HOLDOUT", "outcome_reason": "FINAL_HOLDOUT_NOT_SIMULATED"}])
    _gzw(p2 / "primary_simulation_v1/trade_ledger.jsonl.gz", [trade(dev, "102.00")])
    _gzw(p2 / "counterfactual_v1/counterfactual_outcomes.jsonl.gz", [])
    (tmp_path / "local_market_data/phase1_closure_v1/universe_eligibility_v3").mkdir(parents=True)
    (tmp_path / "local_market_data/phase1_closure_v1/universe_eligibility_v3/instrument_eligibility_v3.json").write_text(
        json.dumps({"training_universe": ["AAA"]}))
    (p2 / "input_release_v1").mkdir(parents=True)
    (p2 / "input_release_v1/data_quality_restrictions.json").write_text(json.dumps({}))
    src = D.load_sources(tmp_path)
    assert set(src["dev_candidates"]) == {"dev1"} and "ho1" not in src["dev_outcomes"]
    assert src["holdout"]["candidates"] == 1 and src["holdout"]["outcome_value_fields_present"] == 0
    _gzw(p2 / "primary_simulation_v1/outcomes.jsonl.gz",
         [{"candidate_id": "dev1", "outcome_state": "POSITIVE"},
          {"candidate_id": "ho1", "outcome_state": "POSITIVE", "net_r": "1.0"}])
    assert D.load_sources(tmp_path)["holdout"]["outcome_value_fields_present"] == 1   # build_foundation refuses this


def test_30b_no_official_binary_target_without_contract():
    pre = S.preregistration()
    assert pre["label_contract_version"] == "v6_binary_meta_label_net_r_v1.0.0"
    assert len(pre["preregistration_sha256"]) == 64
    assert S.preregistration()["preregistration_sha256"] == pre["preregistration_sha256"]


def test_sample_gate_marks_insufficient_folds():
    tiny = MD.class_counts([1] * 10 + [0] * 40)
    g = MD.fold_sample_gate(tiny, tiny, tiny, len(S.FEATURE_NAMES))
    assert g["status"] == "INSUFFICIENT_SAMPLE" and g["failures"]
    d = MD.dataset_sample_gate([0, 1] * 10, [g] * 6)
    assert d["verdict"].startswith("BLOCKED")

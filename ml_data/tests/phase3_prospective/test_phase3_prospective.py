"""Phase 3.2 regression tests. All fixtures are SYNTHETIC (marked) or historical DEVELOPMENT data used only to check
reproduction; nothing here is prospective evidence and nothing is written to the genuine study directory."""
from __future__ import annotations

import ast
import gzip
import json
import math
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest
from scipy.stats import false_discovery_control
from sklearn.metrics import roc_auc_score

from ml_data.phase2.bars import Bar, SessionBook
from ml_data.phase3_prospective import collect as C
from ml_data.phase3_prospective import confirm as CF
from ml_data.phase3_prospective import dataset as D
from ml_data.phase3_prospective import power as P
from ml_data.phase3_prospective import spec as S

UTC = timezone.utc
PKG = Path(__file__).resolve().parents[2] / "phase3_prospective"
REPO = Path(__file__).resolve().parents[3]
SYN = {"synthetic": True, "fixture": "SYNTHETIC — test only"}
FREEZE = datetime(2026, 12, 4, 14, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------------------------- synthetic fixtures
def _bars(days, sessions, drop=(), seed=0):
    rng = np.random.default_rng(seed)
    out, px = [], 100.0
    for d in days:
        for t in sessions.expected_starts("XNYS", d):
            o = px
            px = o + float(rng.normal(0, 0.1))
            if t in drop:
                continue
            out.append(Bar(t, t + timedelta(minutes=5), Decimal(f"{o:.2f}"), Decimal(f"{max(o, px) + 0.05:.2f}"),
                           Decimal(f"{min(o, px) - 0.05:.2f}"), Decimal(f"{px:.2f}"), Decimal("1000"), d, "XNYS",
                           "SYN:EQUITY:TEST", f"SYN:5m:{t.isoformat()}", "SYN"))
    return out


def _cand(bars, k, first_idx, d, ws, sessions_n=5):
    from ml_data.phase2.scanner_replay import rows_sha256

    w = bars[first_idx:k + 1]
    b = bars[k]
    return {"candidate_id": f"syn{k:06d}", "symbol": "SYN", "instrument_id": b.instrument_id, "exchange": "XNYS",
            "side": "long", "setup": "syn", "trading_date": d.isoformat(), "decision_ts_utc": b.end.isoformat(),
            "decision_bar_start_utc": b.start.isoformat(), "proposed_entry": str(b.close),
            "stop_loss": str(b.close - Decimal("0.5")), "take_profit": str(b.close + Decimal("1.0")),
            "feature_snapshot": {"rr": 2.0, "sweep_low": str(b.close - Decimal("0.4")),
                                 "sweep_high": str(b.close + Decimal("0.3")), "raw_counts": {}, "pools_active": 1,
                                 "pools_total": 1, "pattern_type": None, "sweep_at": None, "pattern_at": None},
            "pools_snapshot_active": [], "unsupported_ca_in_window": [],
            "source_5m": {"decision_bar": b.source_record_id, "window_first": w[0].source_record_id,
                          "window_rows": len(w), "window_start_date": ws.isoformat(), "window_sessions": sessions_n,
                          "split_reset": False},
            "input_snapshot_sha256": rows_sha256([x.scanner_row() for x in w])}


@pytest.fixture(scope="module")
def sb():
    return SessionBook()


def _run(monkeypatch, sb, outcome_state="POSITIVE", net_r="0.8", drop=(), freeze=FREEZE, n_targets=1):
    ctx = C.prior_sessions(sb, "XNYS", date(2026, 12, 7), 4)
    targets = C.session_dates(sb, "XNYS", date(2026, 12, 7), date(2026, 12, 7 + n_targets - 1))
    days = ctx + targets
    bars = _bars(days, sb, drop=drop)
    first = 0
    k = next(i for i, b in enumerate(bars) if b.trading_date == targets[0] and b.start.hour == 17)
    cand = _cand(bars, k, first, targets[0], ctx[0])
    import ml_data.phase2.execution as EX
    import ml_data.phase2.scanner_replay as SR

    monkeypatch.setattr(SR, "replay_symbol", lambda *a, **kw: ([cand], {"candidates": 1}))
    monkeypatch.setattr(EX, "simulate", lambda c, day, idx, **kw: (
        {"candidate_id": c["candidate_id"], "outcome_state": outcome_state, "outcome_reason": "X", "net_r": net_r,
         "gross_r": net_r, "cost_r": "0"}, None))
    from ml_data.phase2.spec import ExecutionSpec

    return C.process_symbol_batch("SYN", "XNYS", bars, target_dates=targets, context_dates=days, freeze_ts=freeze,
                                  split_dates=[], unsupported_dates=[], ca_complete=True, eligible=True,
                                  spec=ExecutionSpec(), sessions=sb, source=SYN), cand


# ---------------------------------------------------------------------------------------------- 1-4 cutoff / ids
def test_01_cutoff_enforced(monkeypatch, sb):
    recs, _ = _run(monkeypatch, sb, freeze=datetime(2026, 12, 8, tzinfo=UTC))
    c = recs["2026-12-07"]["candidates"][0]
    assert c["disposition"] == "INVALID_SCANNER_STATE" and "freeze" in c["disposition_detail"]


def test_02_first_complete_session_after_freeze(sb):
    s = C.first_complete_session_after(sb, datetime(2026, 12, 4, 15, 0, tzinfo=UTC))   # after Friday's open
    assert s["trading_date"] == "2026-12-07"
    s2 = C.first_complete_session_after(sb, datetime(2026, 12, 4, 14, 0, tzinfo=UTC))  # before the 14:30Z open
    assert s2["trading_date"] == "2026-12-04"


def test_03_holdout_and_historical_rows_cannot_enter(monkeypatch, sb):
    recs, _ = _run(monkeypatch, sb, freeze=datetime(2027, 1, 1, tzinfo=UTC))
    assert all(c["disposition"] != "PRIMARY_ELIGIBLE_CANDIDATE" for r in recs.values() for c in r["candidates"])
    src = (PKG / "run.py").read_text("utf-8")
    assert src.count("meta_label_dataset.parquet") == 1 and 'columns=["year"]' in src


def test_04_stable_candidate_ids():
    assert C.prospective_candidate_id("abc") == C.prospective_candidate_id("abc") != C.prospective_candidate_id("abd")
    assert len(C.prospective_candidate_id("abc")) == 32


# ---------------------------------------------------------------------------------------------- 5-8 features / window
def test_05_feature_formulas_are_phase31(monkeypatch, sb):
    from ml_data.phase3_research import features as FT

    recs, cand = _run(monkeypatch, sb)
    c = recs["2026-12-07"]["candidates"][0]
    ctx = C.prior_sessions(sb, "XNYS", date(2026, 12, 7), 4)
    bars = _bars(ctx + [date(2026, 12, 7)], sb)
    w = FT.window_from_bars(bars, [b.start for b in bars], cand)
    ref = FT.compute_features(FT.to_wbars(w), cand)
    for f in S.PRIMARY_NAMES:
        assert c["features"][f] == pytest.approx(ref[f], nan_ok=True)


def test_06_decision_timestamps_recorded(monkeypatch, sb):
    recs, cand = _run(monkeypatch, sb)
    c = recs["2026-12-07"]["candidates"][0]
    assert c["decision_timestamp_utc"] == cand["decision_ts_utc"]
    assert c["decision_timestamp_exchange_local"].endswith("-05:00")
    assert c["window"]["last_bar_end_utc"] == cand["decision_ts_utc"]


def test_07_five_session_window(monkeypatch, sb):
    recs, _ = _run(monkeypatch, sb)
    c = recs["2026-12-07"]["candidates"][0]
    assert c["window"]["verified"] and len(c["window"]["sessions"]) == 5 and c["window"]["rows"] <= 390


def test_08_completed_htf_buckets_only(monkeypatch, sb):
    recs, cand = _run(monkeypatch, sb)
    c = recs["2026-12-07"]["candidates"][0]
    assert c["window"]["htf1h_last_completed_bucket_end_utc"] <= cand["decision_ts_utc"]


# ---------------------------------------------------------------------------------------------- 9-11 quality
def test_09_quality_restrictions(monkeypatch, sb):
    def disp(**kw):
        base = dict(window_problems=[], after_freeze=True, eligible=True, ca_complete=True, unsupported_in_window=[],
                    missing={"missing_bars": 0, "absent_sessions": [], "window_short_of_history": False},
                    feats={f: 1.0 for f in S.PRIMARY_NAMES}, outcome={"outcome_state": "POSITIVE"})
        base.update(kw)
        return C.disposition(**base)[0]
    assert disp(eligible=False) == "QUALITY_RESTRICTED"
    assert disp(ca_complete=False) == "QUALITY_RESTRICTED"
    assert disp(unsupported_in_window=["2026-12-03"]) == "QUALITY_RESTRICTED"
    assert disp() == "PRIMARY_ELIGIBLE_CANDIDATE"


def test_10_provider_gap_is_missing_source_data(monkeypatch, sb):
    ctx = C.prior_sessions(sb, "XNYS", date(2026, 12, 7), 4)
    gap = sb.expected_starts("XNYS", ctx[1])[10]
    recs, _ = _run(monkeypatch, sb, drop=(gap,))
    c = recs["2026-12-07"]["candidates"][0]
    assert c["disposition"] in ("MISSING_SOURCE_DATA", "INVALID_SCANNER_STATE")
    assert c["window"]["missing_bars"] == 1 or c["window"]["problems"]


def test_11_no_synthetic_candles_and_no_fill():
    src = (PKG / "collect.py").read_text("utf-8")
    for bad in ("ffill", "fillna", "interpolate", "forward_fill"):
        assert bad not in src
    store_src = (PKG / "dataset.py").read_text("utf-8")
    assert "synthetic partition in genuine assembly" in store_src


# ---------------------------------------------------------------------------------------------- 12-16 outcomes
def test_12_outcome_resolution_and_label(monkeypatch, sb):
    recs, _ = _run(monkeypatch, sb, outcome_state="NEGATIVE", net_r="-1.02")
    c = recs["2026-12-07"]["candidates"][0]
    assert c["disposition"] == "PRIMARY_ELIGIBLE_CANDIDATE"
    _s, ledger, _a = D.tables([{**recs["2026-12-07"], "synthetic": False}])
    assert ledger[0]["label"] == 0


def test_13_timeout_labelled_by_net_r(monkeypatch, sb):
    for nr, lab in (("0.31", 1), ("-0.2", 0)):
        recs, _ = _run(monkeypatch, sb, outcome_state="TIMEOUT", net_r=nr)
        _s, ledger, _a = D.tables([{**recs["2026-12-07"], "synthetic": False}])
        assert ledger[0]["label"] == lab


def test_14_ambiguous_excluded(monkeypatch, sb):
    recs, _ = _run(monkeypatch, sb, outcome_state="AMBIGUOUS", net_r="-1.0")
    c = recs["2026-12-07"]["candidates"][0]
    assert c["disposition"] == "OUTCOME_AMBIGUOUS"
    _s, ledger, _a = D.tables([{**recs["2026-12-07"], "synthetic": False}])
    assert ledger[0]["label"] is None


def test_15_counterfactual_and_rejected_excluded(monkeypatch, sb):
    recs, _ = _run(monkeypatch, sb, outcome_state="EXCLUDED", net_r=None)
    c = recs["2026-12-07"]["candidates"][0]
    assert c["disposition"] == "NOT_EXECUTED_PRIMARY" and c["counterfactual_recorded"] is False


def test_16_duplicate_candidates_rejected(monkeypatch, sb, tmp_path):
    recs, _ = _run(monkeypatch, sb)
    rec = recs["2026-12-07"]
    with pytest.raises(RuntimeError, match="duplicate"):
        D.tables([{**rec, "synthetic": False}, {**rec, "synthetic": False, "symbol": "SYN2"}])


# ---------------------------------------------------------------------------------------------- 17-20 freeze / peeking
def test_17_partitions_immutable(monkeypatch, sb, tmp_path):
    recs, _ = _run(monkeypatch, sb)
    st = C.PartitionStore(tmp_path)
    st.put(recs["2026-12-07"])
    p = st.path("SYN", "2026-12-07")
    p.write_text(p.read_text("utf-8").replace("SYN", "XXX"), "utf-8")
    with pytest.raises(RuntimeError, match="changed"):
        st.is_done("SYN", "2026-12-07")


def test_18_preregistration_hash_validation():
    body = {**S.static_protocol(), "x": 1}
    h = S.prereg_sha256(body)
    assert h == S.prereg_sha256(json.loads(json.dumps(body)))
    assert h != S.prereg_sha256({**body, "x": 2})


def test_19_frozen_sample_target_from_design_evidence():
    assoc = {f: {"auc": 0.54, "auc_ci95_day_cluster": [0.50, 0.58], "n_take": 370, "n_skip": 609}
             for f in S.PRIMARY_NAMES}
    pa = P.analyse(assoc, {"2021": 170, "2022": 170}, ["2021", "2022"])
    pa2 = P.analyse(assoc, {"2021": 170, "2022": 170}, ["2021", "2022"])
    assert pa["frozen_target_n"] == pa2["frozen_target_n"] > 1000
    assert pa["feasibility"]["practical"] is False and "NOT lowered" in pa["feasibility"]["statement"]


def test_20_no_repeated_significance_testing():
    pre = {"power_analysis": {"frozen_target_n": 2000}, "collection_end_limit_date": "2028-12-06"}
    sm = {"n_primary": 150, "n_take": 60, "n_skip": 90, "sessions": 120, "first_date": "2026-12-07",
          "last_date": "2027-06-30", "all_partitions_final": True}
    g = CF.analysis_gate(sm, pre, date(2027, 7, 1))
    assert g["open"] is False and g["mode"] == "CLOSED"
    g2 = CF.analysis_gate(sm, pre, date(2028, 12, 7))
    assert g2["mode"] == "HORIZON_EXPIRED_INSUFFICIENT"
    tree = ast.parse((PKG / "collect.py").read_text("utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "status")
    called = {getattr(n.func, "attr", getattr(n.func, "id", "")) for n in ast.walk(fn) if isinstance(n, ast.Call)}
    assert not {c for c in called if "auc" in c.lower() or "perm" in c.lower() or "spearman" in c.lower()}
    mods = {(n.module or "") for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert "confirm" not in mods


# ---------------------------------------------------------------------------------------------- 21-23 statistics
def test_21_bh_family_of_three():
    p = [0.004, 0.03, 0.2]
    assert CF.bh(p) == pytest.approx(false_discovery_control(np.array(p)))
    assert len(S.PRIMARY_NAMES) == 3 and S.COMPARATOR["name"] not in S.PRIMARY_NAMES


def test_22_cluster_bootstrap_and_auc():
    rng = np.random.default_rng(0)
    x, y = rng.normal(size=400), (rng.random(400) < 0.4).astype(int)
    days = [f"d{i // 3}" for i in range(400)]
    assert CF.auc(x, y) == pytest.approx(roc_auc_score(y, x))
    lo, hi = CF.session_boot(CF.auc, x, y, days, n_boot=300)
    lo2, hi2 = CF.twoway_boot(x, y, days, [f"s{i % 9}" for i in range(400)], n_boot=200)
    assert lo < CF.auc(x, y) < hi and lo2 < hi2


def test_23_deterministic_confirmation():
    rng = np.random.default_rng(1)
    rows = []
    for i in range(300):
        y = int(rng.random() < 0.4)
        rows.append({"label": y, "net_r": 0.5 if y else -1.0, "trading_date": f"2027-01-{1 + i % 28:02d}",
                     "symbol": f"S{i % 12}", "exchange": "XNYS", "side": "long", "outcome_state": "POSITIVE",
                     "features": {f: float(rng.normal() + 0.3 * y) for f in S.PRIMARY_NAMES},
                     "comparator": {"log_signal_rr": float(rng.normal())},
                     "v1_features": {"log_risk_bps": float(rng.normal())},
                     "reference_features": {"stop_atr": float(rng.normal())}})
    import ml_data.phase3_prospective.confirm as M

    old = (M.S.N_BOOT, M.S.N_PERM)
    try:
        M.S.N_BOOT, M.S.N_PERM = 200, 300
        a = CF.confirm(rows, integrity_ok=True)
        b = CF.confirm(rows, integrity_ok=True)
    finally:
        M.S.N_BOOT, M.S.N_PERM = old
    assert json.dumps(a, sort_keys=True, default=str) == json.dumps(b, sort_keys=True, default=str)
    assert set(a["decisions"]) == set(S.PRIMARY_NAMES)


# ---------------------------------------------------------------------------------------------- 24-26 governance
def test_24_no_model_training_or_artifacts():
    for p in PKG.glob("*.py"):
        t = ast.parse(p.read_text("utf-8"))
        mods = {a.name.split(".")[0] for n in ast.walk(t) if isinstance(n, ast.Import) for a in n.names}
        mods |= {(n.module or "").split(".")[0] for n in ast.walk(t) if isinstance(n, ast.ImportFrom) and n.level == 0}
        assert not mods & {"mlflow", "lightgbm", "catboost", "xgboost", "torch", "joblib"}, p.name
        calls = {n.func.attr for n in ast.walk(t) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        assert not calls & {"fit", "partial_fit", "log_model", "save_model"}, p.name


def test_25_no_live_orders():
    for p in PKG.glob("*.py"):
        t = ast.parse(p.read_text("utf-8"))
        calls = {getattr(n.func, "attr", getattr(n.func, "id", "")) for n in ast.walk(t) if isinstance(n, ast.Call)}
        assert not calls & {"submit_order", "place_order", "cancel_order", "close_position"}, p.name
        mods = {a.name for n in ast.walk(t) if isinstance(n, ast.Import) for a in n.names}
        mods |= {(n.module or "") for n in ast.walk(t) if isinstance(n, ast.ImportFrom)}
        assert not {m for m in mods if m.split(".")[0] in ("paper", "live", "auto_us", "alpaca_trade_api")}, p.name
        consts = {n.value for n in ast.walk(t) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        assert not {c for c in consts if "/v2/orders" in c or "/v2/positions" in c}, p.name


def test_26_original_datasets_untouched_by_design():
    for p in PKG.glob("*.py"):
        src = p.read_text("utf-8")
        assert "phase3_offline_v1/dataset_v1" not in src or p.name == "run.py"
        assert ".unlink(" not in src and "rmtree" not in src
    assert S.OUT_DIR.as_posix() == "local_market_data/phase3_prospective_v1"


# ---------------------------------------------------------------------------------------------- 27-28 resumption
def test_27_collection_resumes_skipping_completed(monkeypatch, sb, tmp_path):
    recs, _ = _run(monkeypatch, sb, n_targets=2)
    st = C.PartitionStore(tmp_path)
    first = sorted(recs)[0]
    st.put(recs[first])
    assert st.is_done("SYN", first)
    pending = [d for d in sorted(recs) if not st.is_done("SYN", d)]
    assert pending == sorted(recs)[1:]


def test_28_completed_partition_never_reprocessed(monkeypatch, sb, tmp_path):
    recs, _ = _run(monkeypatch, sb)
    st = C.PartitionStore(tmp_path)
    st.put(recs["2026-12-07"])
    with pytest.raises(RuntimeError, match="already completed"):
        st.put(recs["2026-12-07"])


# ---------------------------------------------------------------------------------------------- integration (historical)
_P3P_LOCAL_INPUTS = (
    "local_market_data/phase3_feature_research_v1/features_v1/feature_snapshot_v2.parquet",
    "local_market_data/phase2_simulation_v1/full_universe/primary_simulation_v1/outcomes.jsonl.gz",
    "local_market_data/phase2_simulation_v1/full_universe/input_release_v1/full_universe_input_manifest.json",
)


@pytest.mark.skipif(not all((REPO / p).is_file() for p in _P3P_LOCAL_INPUTS),
                    reason="needs the git-ignored local Phase 2 / Phase 3.1 research data (not present in this checkout)")
def test_29_integration_on_development_bars_reproduces_phase31_and_phase2():
    """TEST ONLY: real scanner + frozen features + frozen simulator on 2025 DEVELOPMENT bars (never prospective,
    never holdout) must reproduce the Phase 3.1 frozen feature values and the Phase 2 primary outcome."""
    import pandas as pd

    from ml_data.phase2.bars import load_regular_bars
    from ml_data.phase2.spec import ExecutionSpec
    from ml_data.phase3_research import features as FT

    cid = "26242565975e4c8a7379b7604063653c"                    # AAPL 2025-07-14 (Phase 3.1 row)
    snap = pd.read_parquet(REPO / "local_market_data/phase3_feature_research_v1/features_v1/"
                                  "feature_snapshot_v2.parquet", columns=["candidate_id"] + list(S.PRIMARY_NAMES))
    want = snap[snap.candidate_id == cid].iloc[0]
    out2 = None
    with gzip.open(REPO / "local_market_data/phase2_simulation_v1/full_universe/primary_simulation_v1/"
                          "outcomes.jsonl.gz", "rt", encoding="utf-8") as fh:
        for line in fh:
            if cid in line:
                out2 = json.loads(line)
                break
    sb = SessionBook()
    d = date(2025, 7, 14)
    ctx = C.prior_sessions(sb, "XNAS", d, 4)
    inp = json.loads((REPO / "local_market_data/phase2_simulation_v1/full_universe/input_release_v1/"
                             "full_universe_input_manifest.json").read_text("utf-8"))["content"]["symbols"]["AAPL"]
    lo = datetime(2025, 7, 1, tzinfo=UTC)
    segs = FT.segments_for(inp["segments"], lo, datetime(2025, 7, 15, tzinfo=UTC))
    bars, _ = load_regular_bars(segs)
    bars = [b for b in bars if ctx[0] <= b.trading_date <= d]
    recs = C.process_symbol_batch("AAPL", "XNAS", bars, target_dates=[d], context_dates=ctx + [d],
                                  freeze_ts=datetime(2025, 7, 1, tzinfo=UTC), split_dates=[], unsupported_dates=[],
                                  ca_complete=True, eligible=True, spec=ExecutionSpec(), sessions=sb, source=SYN)
    got = {c["scanner_candidate_id"]: c for c in recs[d.isoformat()]["candidates"]}
    assert cid in got
    c = got[cid]
    for f in S.PRIMARY_NAMES:
        assert c["features"][f] == pytest.approx(float(want[f]), rel=1e-12, nan_ok=True)
    assert c["outcome"]["outcome_state"] == out2["outcome_state"]
    assert Decimal(c["outcome"]["net_r"]) == Decimal(out2["net_r"])
    assert recs[d.isoformat()]["synthetic"] is True


def test_30_collect_refuses_without_provider_and_before_close(monkeypatch, tmp_path):
    """No credentials / no client -> nothing fetched, nothing fabricated; an unclosed session is refused."""
    import ml_data.pipeline.runner as RN

    pre = {"collection_start": {"trading_date": "2026-12-07"}, "collection_end_limit_date": "2028-12-06",
           "universe": {"SYN": {"instrument_id": "x", "exchange": "XNYS", "eligible": True}}, "_sha256": "0" * 64}
    with pytest.raises(RuntimeError, match="not closed"):
        C.fetch_batch(prereg=pre, through=date(2026, 12, 7), root=tmp_path,
                      now=datetime(2026, 12, 7, 20, 0, tzinfo=UTC), dotenv=str(tmp_path / "none.env"))
    monkeypatch.setattr(RN, "build_default_alpaca_client", lambda: None)
    with pytest.raises(RuntimeError, match="client unavailable"):
        C.fetch_batch(prereg=pre, through=date(2026, 12, 7), root=tmp_path,
                      now=datetime(2026, 12, 8, 12, 0, tzinfo=UTC), dotenv=str(tmp_path / "none.env"))
    with pytest.raises(RuntimeError, match="horizon"):
        C.fetch_batch(prereg=pre, through=date(2028, 12, 7), root=tmp_path, dotenv=str(tmp_path / "none.env"))
    assert not any(tmp_path.rglob("*.json"))

"""Phase 4 strategy research: the 26 required regression tests (fixture-based; data checks skip without artifacts)."""
from __future__ import annotations

import ast
import copy
import json
import subprocess
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest
from scipy.stats import false_discovery_control

from ml_data.phase4_strategy_research import analysis as A
from ml_data.phase4_strategy_research import data as DA
from ml_data.phase4_strategy_research import gates as G
from ml_data.phase4_strategy_research import run as R
from ml_data.phase4_strategy_research import spec as S

UTC = timezone.utc
PKG = S.REPO / "ml_data/phase4_strategy_research"
OUT = S.REPO / S.OUT_DIR
HAVE_DATA = (S.REPO / S.P2_DIR / "primary_simulation_v1/trade_ledger.jsonl.gz").exists()
HAVE_OUT = (OUT / "comparison_v1/strategy_variant_results.json").exists()
needs_data = pytest.mark.skipif(not HAVE_DATA, reason="accepted Phase 2 artifacts not present")
needs_out = pytest.mark.skipif(not HAVE_OUT, reason="Phase 4 outputs not generated yet")


@dataclass(frozen=True)
class B:
    start: datetime
    o: float
    h: float
    l: float  # noqa: E741
    c: float
    trading_date: date


T0 = datetime(2024, 3, 5, 14, 30, tzinfo=UTC)          # 09:30 ET (EST)


def bar(i, o, c, rng=0.1, d=date(2024, 3, 5), t0=T0):
    return B(t0 + timedelta(minutes=5 * i), o, max(o, c) + rng, min(o, c) - rng, c, d)


def cand(side="long", sweep_i=20, e=100.0, sl=99.0, tp=102.0):
    return {"side": side, "proposed_entry": str(e), "stop_loss": str(sl), "take_profit": str(tp),
            "feature_snapshot": {"sweep_at": (T0 + timedelta(minutes=5 * sweep_i)).isoformat(), "sweep_low": "99.02",
                                 "sweep_high": "100.5", "rr": 2.0}}


# ---------------------------------------------------------------------------------------------- 1-5
def test_01_strategy_specification_immutability():
    assert len(S.VARIANTS) == 3 and all(v["parameter_variations"] == 0 for v in S.VARIANTS.values())
    man = OUT / "preregistration/preregistration_manifest.v1.json"
    if man.exists():
        m = json.loads(man.read_text("utf-8"))
        assert m["content_sha256"] == S.prereg_sha256()
        assert m["variant_fingerprints"] == {k: S.variant_fingerprint(k) for k in S.VARIANTS}
    assert G.CA_MAX_COST_R == 0.10 and G.DX_MIN_RATIO == 1.0 and G.DX_ATR_N == 14


def test_02_baseline_scanner_fingerprint():
    from ml_data.phase2.scanner_replay import scanner_code_fingerprint
    assert scanner_code_fingerprint(S.REPO) == S.SCANNER_FINGERPRINT


def test_03_execution_cost_preserved():
    from ml_data.phase2.spec import ExecutionSpec
    sp = ExecutionSpec()
    assert sp.cost_profile_sha256 == S.COST_SHA256 and sp.sha256() == S.EXEC_SPEC_SHA256
    assert G.COST_RATE_PER_FILL == S.COST_RATE_PER_FILL == 0.0002


def test_04_no_changes_to_original_scanner_code():
    out = subprocess.run(["git", "status", "--porcelain", "--", "scanner_v6", "scanner_v6_bridge.py",
                          *S.SIMULATOR_FILES], cwd=S.REPO, capture_output=True, text=True, check=False).stdout
    assert out.strip() == ""


def test_05_isolated_strategy_configuration():
    a = S.preregistration_body()
    a["variants"]["P4-H6-CA"]["condition"] = "mutated"
    assert S.preregistration_body()["variants"]["P4-H6-CA"]["condition"] == "ex_ante_cost_r <= 0.10"
    assert set(G.GATES) == set(S.VARIANTS) == set(A.GATE_COL)
    fps = {k: S.variant_fingerprint(k) for k in S.VARIANTS}
    assert len(set(fps.values())) == 3


# ---------------------------------------------------------------------------------------------- 6-13
def test_06_candidate_id_uniqueness():
    ids = {A.strategy_candidate_id(v, "abc") for v in S.VARIANTS} | {A.strategy_candidate_id("X", "abc")}
    assert len(ids) == 4 and A.strategy_candidate_id("P4-H2-DX", "abc") == A.strategy_candidate_id("P4-H2-DX", "abc")
    assert A.strategy_candidate_id("P4-H2-DX", "abc") != A.strategy_candidate_id("P4-H2-DX", "abd")


def test_07_decision_time_feature_boundaries():
    w = [bar(i, 100, 100.02) for i in range(25)]
    w[22] = bar(22, 100, 100.6)                               # displacement bar after the sweep (index 20)
    c = cand(sweep_i=20)
    full = G.gate_dx(w, c)
    assert full["status"] == G.PASS and full["sweep_index"] == 20
    assert G.gate_dx(w[:22], c)["status"] == G.REJECT        # a window ending before the bar cannot see it
    assert G.gate_dx(w, cand(sweep_i=10))["status"] == G.UNAVAILABLE   # < 14 bars before the sweep
    assert G.gate_dx(w, cand(sweep_i=40))["status"] == G.UNAVAILABLE   # sweep bar not in window


def test_08_entry_and_exit_calculations():
    t = {"side": "short", "entry_price": "50.00", "exit_price": "49.00", "risk_per_share": "0.50"}
    sd = -1.0
    gross = sd * (float(t["exit_price"]) - float(t["entry_price"])) / float(t["risk_per_share"])
    cost = (50.0 + 49.0) * 0.0002 / 0.5
    assert gross == pytest.approx(2.0) and cost == pytest.approx(0.0396)
    if HAVE_DATA:
        led = DA.gz_rows(S.REPO / S.P2_DIR / "primary_simulation_v1/trade_ledger.jsonl.gz")
        for r in led:
            e, x, risk = float(r["entry_price"]), float(r["exit_price"]), float(r["risk_per_share"])
            s = 1.0 if r["side"] == "long" else -1.0
            assert float(r["gross_r"]) == pytest.approx(s * (x - e) / risk, abs=1e-9)
            assert float(r["net_r"]) == pytest.approx(float(r["gross_r"]) - float(r["cost_r"]), abs=1e-12)


def test_09_stop_invalidation_logic():
    assert G.gate_ca({"proposed_entry": "100", "stop_loss": "100"})["status"] == G.UNAVAILABLE
    long_ = G.gate_ca({"proposed_entry": "100", "stop_loss": "99.6"})
    short = G.gate_ca({"proposed_entry": "100", "stop_loss": "100.4"})
    assert long_["value"] == pytest.approx(short["value"]) == pytest.approx(0.1)


def test_10_forced_flat_handling():
    if not HAVE_DATA:
        pytest.skip("no data")
    from ml_data.phase2.bars import SessionBook
    from ml_data.phase2.execution import flat_time_utc
    from ml_data.phase2.spec import ExecutionSpec
    sp, book = ExecutionSpec(), SessionBook()
    n_timeout = 0
    for r in DA.gz_rows(S.REPO / S.P2_DIR / "primary_simulation_v1/trade_ledger.jsonl.gz"):
        flat, _close = flat_time_utc(sp, book, "XNYS", date.fromisoformat(r["trading_date"]))  # min(15:55 NY, close)
        assert datetime.fromisoformat(r["entry_ts_utc"]) < flat
        assert datetime.fromisoformat(r["exit_ts_utc"]) <= flat
        if r["exit_reason"] == "TIMEOUT":
            n_timeout += 1
            assert datetime.fromisoformat(r["exit_ts_utc"]) == flat          # forced flat incl. early-close days
    assert n_timeout > 0


def test_11_execution_cost_arithmetic():
    assert G.ex_ante_cost_r(100.0, 99.0) == pytest.approx(0.04)
    assert G.gate_ca({"proposed_entry": "100", "stop_loss": "99.6"})["status"] == G.PASS     # == 0.10 inclusive
    assert G.gate_ca({"proposed_entry": "100", "stop_loss": "99.61"})["status"] == G.REJECT


@needs_data
def test_12_counterfactual_primary_disjointness():
    dev_ids = {c["candidate_id"] for c in DA.development_candidates()}
    led = {r["candidate_id"] for r in DA.development_ledger(dev_ids)}
    assert not led & DA.counterfactual_ids()
    if HAVE_OUT:
        for v in S.VARIANTS:
            L = pd.read_parquet(OUT / f"simulation_runs_v1/{v}/strategy_trade_ledger.parquet")
            assert not set(L.candidate_id) & DA.counterfactual_ids()


def test_13_no_synthetic_bars():
    c = {"candidate_id": "x", "symbol": "A", "side": "long", "trading_date": "2024-03-05",
         "decision_ts_utc": "2024-03-05T15:00:00+00:00", "proposed_entry": "100", "stop_loss": "99",
         "take_profit": "102", "feature_snapshot": {"rr": 2.0, "sweep_at": T0.isoformat(), "sweep_low": "99",
                                                    "sweep_high": "100"}}
    row = R.decision_time_row(c, None, ["window rows 10 != 11"])
    assert row["dx_status"] == row["htf_status"] == G.UNAVAILABLE and row["window_verified"] is False
    assert row["ca_status"] in (G.PASS, G.REJECT)          # needs no bars
    if (OUT / "simulation_runs_v1/decision_time_conditions.parquet").exists():
        g = pd.read_parquet(OUT / "simulation_runs_v1/decision_time_conditions.parquet")
        assert (g.loc[~g.window_verified, "dx_status"] == G.UNAVAILABLE).all()


# ---------------------------------------------------------------------------------------------- 14-20
@needs_out
def test_14_quality_restriction_enforcement():
    q = DA.quarantine()["ids"]
    res = json.loads((OUT / "comparison_v1/strategy_variant_results.json").read_text("utf-8"))["results"]
    for v in S.VARIANTS:
        L = pd.read_parquet(OUT / f"simulation_runs_v1/{v}/strategy_trade_ledger.parquet")
        assert res[v]["economics_clean"]["n"] == int((~L.candidate_id.isin(q)).sum())
        assert (L.quarantined == L.candidate_id.isin(q)).all()


@needs_data
def test_15_jnj_quarantine():
    j = S.JNJ_QUARANTINED_ID
    q = DA.quarantine()["ids"]
    assert j in q
    dev = {c["candidate_id"] for c in DA.development_candidates()}
    assert j in dev
    # the quarantined JNJ candidate never executed (EXCLUDED before entry) -> it can never be a strategy trade
    assert DA.development_outcomes(dev)[j]["outcome_state"] == "EXCLUDED"
    assert j not in {r["candidate_id"] for r in DA.development_ledger(dev)}
    bm_p = OUT / "preregistration/existing_v6_baseline_manifest.json"
    if bm_p.exists():
        cp = json.loads(bm_p.read_text("utf-8"))["clean_population"]
        ex = {r["candidate_id"] for r in cp["excluded_records"]}
        assert cp["jnj_excluded"] is False and j not in ex            # not executed, so not among the 5
        assert len(ex) == cp["excluded"] == 5 and cp["clean"] == 980 and ex <= q
        assert all(r["reason"] for r in cp["excluded_records"])
    if HAVE_OUT:
        for v in S.VARIANTS:
            L = pd.read_parquet(OUT / f"simulation_runs_v1/{v}/strategy_trade_ledger.parquet")
            assert j not in set(L.candidate_id)


def test_16_calendar_and_session_eligibility():
    assert A.minutes_after_open("2024-01-05T14:35:00+00:00") == 5
    assert A.minutes_after_open("2024-07-05T13:35:00+00:00") == 5
    half = [bar(i, 100, 100 + i * 0.01) for i in range(42)]         # 09:30-13:00 half day: 12:00-13:00 bucket
    assert len(G.complete_hour_closes(half)) == 3                     # 09:30, 10:30, 11:30 complete; 12:30 partial
    assert G.gate_htf(half, cand())["status"] == G.UNAVAILABLE


@needs_out
def test_17_corporate_action_restrictions():
    acc = json.loads((OUT / "simulation_runs_v1/strategy_candidate_accounting.json").read_text("utf-8"))
    base = acc["strategies"][S.BASELINE_ID]["dispositions"]
    assert base.get("CA_EVENT_COVERAGE_UNVERIFIED_PRE_2020_04_03") == 1
    for v in S.VARIANTS:
        d = acc["strategies"][v]["dispositions"]
        assert d.get("CA_EVENT_COVERAGE_UNVERIFIED_PRE_2020_04_03", 0) <= 1
        assert "EXECUTABLE_CANDIDATE" in d and sum(d.values()) == 3645


def test_18_holdout_sealing(monkeypatch):
    if not HAVE_DATA:
        pytest.skip("no data")
    dev = DA.development_candidates()
    assert len(dev) == 3645 and all(c["decision_ts_utc"] < S.HOLDOUT_START for c in dev)
    orig = DA.gz_rows

    def leak(p):
        rows = orig(p)
        if p.name == "outcomes.jsonl.gz":
            for o in rows:
                if o["outcome_state"] == "SEALED_HOLDOUT":
                    o["net_r"] = "1"
                    break
        return rows
    monkeypatch.setattr(DA, "gz_rows", leak)
    with pytest.raises(DA.HoldoutAccessError):
        DA.development_outcomes({c["candidate_id"] for c in dev})


@needs_out
def test_19_matched_baseline_comparisons():
    mt = json.loads((OUT / "comparison_v1/matched_baseline_comparison.json").read_text("utf-8"))["comparisons"]
    for v, m in mt.items():
        assert m["variant"]["n"] <= m["matched_v6_evaluable"]["n"] <= m["original_v6_full"]["n"]
        assert m["variant"]["n"] + m["gate_rejected_v6_trades"]["n"] == m["matched_v6_evaluable"]["n"]
        assert m["no_trade_baseline"]["net_r"] == 0.0


def _syn(n_days=40, per=4, seed=3):
    rng = np.random.default_rng(seed)
    days = [f"d{i:03d}" for i in range(n_days) for _ in range(per)]
    return days, rng.normal(size=len(days))


def test_20_date_clustered_statistics():
    days, y = _syn()
    b = A.Boot(days, seed=11, n_boot=150)
    m = np.arange(len(y)) % 3 == 0
    got = b.mean_dist(y, m)
    uniq = sorted(set(days))
    rows = {d: [i for i, x in enumerate(days) if x == d] for d in uniq}
    dr = np.random.default_rng(11).integers(0, len(uniq), size=(150, len(uniq)))
    ref = []
    for r in dr:
        idx = [i for j in r for i in rows[uniq[j]] if m[i]]
        ref.append(np.mean(y[idx]) if idx else np.nan)
    assert np.allclose(got, ref, equal_nan=True)


def test_21_multiple_testing_correction():
    p = [0.001, 0.01, 0.04, 0.2, 0.03, 0.5, 0.9, 0.049, 0.002]
    assert np.allclose(A.bh(p), false_discovery_control(p, method="bh"))


def test_22_reproducible_economic_calculations():
    df = pd.DataFrame({"gross_r": [2.0, -1.0, -1.0, 0.5], "cost_r": [0.1, 0.1, 0.1, 0.1], "net_r": [1.9, -1.1, -1.1, 0.4],
                       "exit_reason": ["TARGET", "STOP", "STOP", "TIMEOUT"]})
    be = A.payoff_break_even(df)
    W, L, c = 1.25, -1.0, 0.1
    assert be["break_even_gross_win_rate"] == pytest.approx((-L + c) / (W - L))
    assert be["payoff_classes"]["TIMEOUT"]["share"] == 0.25
    assert A.payoff_break_even(df) == be


def test_23_no_model_training_execution():
    banned = ("sklearn", "lightgbm", "catboost", "xgboost", "torch", "tensorflow", "mlflow", "statsmodels")
    for p in PKG.glob("*.py"):
        tree = ast.parse(p.read_text("utf-8"))
        mods = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names] + \
               [n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module]
        assert not [m for m in mods if m.split(".")[0] in banned], p.name
        calls = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        assert not calls & {"fit", "partial_fit", "fit_transform", "train"}, p.name


def test_24_no_broker_order_execution():
    for p in PKG.glob("*.py"):
        if p.name == "independent_check.py":
            continue
        tree = ast.parse(p.read_text("utf-8"))
        mods = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names] + \
               [n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module]
        assert not [m for m in mods if m.split(".")[0] in ("alpaca", "kiteconnect", "ccxt", "requests", "paper")]
        names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)} | \
                {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        assert not names & {"submit_order", "place_order", "TradingClient"}, p.name


def test_25_artifact_provenance():
    pv = R.provenance("abc", "test")
    for k in ("preregistration_sha256", "data_release_id", "source_manifest_sha256", "scanner_fingerprint",
              "simulator_fingerprint", "cost_profile_sha256", "generated_utc", "code_fingerprint"):
        assert pv[k]
    if HAVE_OUT:
        r = json.loads((OUT / "comparison_v1/strategy_variant_results.json").read_text("utf-8"))
        assert r["provenance"]["preregistration_sha256"] == S.prereg_sha256()


def test_26_strategy_run_isolation():
    w = [bar(i, 100, 100.02) for i in range(25)]
    c = cand(sweep_i=20)
    before = copy.deepcopy(c)
    a = [G.GATES[k](w, c) for k in S.VARIANTS]
    b = [G.GATES[k](w, c) for k in reversed(list(S.VARIANTS))][::-1]
    assert a == b and c == before                           # pure, order-independent, no shared mutable state
    if HAVE_OUT:
        sids = set()
        for v in S.VARIANTS:
            L = pd.read_parquet(OUT / f"simulation_runs_v1/{v}/strategy_trade_ledger.parquet")
            assert set(L.variant) == {v} and set(L.strategy_id) == {S.VARIANTS[v]["strategy_id"]}
            assert not sids & set(L.strategy_candidate_id)
            sids |= set(L.strategy_candidate_id)

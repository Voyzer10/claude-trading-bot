"""Phase 3.3 scanner diagnostics: the 28 required tests (synthetic fixtures + read-only checks on accepted artifacts)."""
from __future__ import annotations

import ast
import json
import subprocess
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from scipy.stats import false_discovery_control

from ml_data.phase3_diagnostics import diagnostics as D
from ml_data.phase3_diagnostics import run as R
from ml_data.phase3_diagnostics import spec as S
from ml_data.phase3_diagnostics import stats as ST
from ml_data.phase3_diagnostics import taxonomy as T

PKG = S.REPO / "ml_data/phase3_diagnostics"
UTC = timezone.utc
HAVE_DATA = (S.REPO / S.P2_DIR / "primary_simulation_v1/trade_ledger.jsonl.gz").exists()
needs_data = pytest.mark.skipif(not HAVE_DATA, reason="accepted Phase 2 artifacts not present")


@pytest.fixture(scope="module")
def real():
    if not HAVE_DATA:
        pytest.skip("no data")
    inp = D.load_inputs()
    res = D.run_all(inp, {"_sha256": S.prereg_sha256()})
    return inp, res


def _synthetic(n_days=60, per_day=5, seed=1):
    rng = np.random.default_rng(seed)
    days = [f"2024-01-{(i % 28) + 1:02d}-{i}" for i in range(n_days) for _ in range(per_day)]
    y = rng.normal(0, 1, len(days))
    return days, y


# ---------------------------------------------------------------------------------------------- 1-5
@needs_data
def test_01_baseline_hash_preservation():
    man = json.loads((S.REPO / S.P2_DIR / "manifests_v1/full_universe_simulation_manifest.json").read_text("utf-8"))
    bad = [k for k, v in man["outputs"].items() if R.sha256_file(S.REPO / v["path"]) != v["sha256"]]
    assert not bad
    assert R.sha256_file(S.REPO / S.P31_DIR / "artifact_hash_inventory.json") == S.P31_INVENTORY_SHA256
    assert R.sha256_file(S.REPO / S.P32_DIR / "artifact_hash_inventory.json") == S.P32_INVENTORY_SHA256
    assert man["mlflow"]["parent_run_id"] == S.MLFLOW_PARENT


@needs_data
def test_02_candidate_accounting(real):
    _, res = real
    fun = res["json"]["candidate_funnel_v1/candidate_funnel_report.json"]
    assert fun["dispositions_total"] == S.BASELINE["dispositions"]
    assert sum(fun["dispositions_total"].values()) == S.BASELINE["candidates_total"]
    assert fun["partition_counts"] == {"DEVELOPMENT": 3645, "FINAL_HOLDOUT_SEALED": 631}


@needs_data
def test_03_executed_counterfactual_separation(real):
    inp, res = real
    cf_ids = {r["candidate_id"] for r in inp["cf"]}
    assert not cf_ids & set(res["frames"]["trades"]["candidate_id"])
    cfd = res["json"]["counterfactual_diagnostics_v1/counterfactual_diagnostics.json"]
    assert cfd["separation"]["counterfactual_ids_in_trade_ledger"] == 0
    assert cfd["separation"]["source_labels"] == ["COUNTERFACTUAL_REJECTED_BY_EXECUTION_RULE"]
    assert "NEVER an executed trade" in cfd["classification"]


@needs_data
def test_04_holdout_isolation(real):
    inp, res = real
    for o in inp["outcomes"]:
        if o["candidate_id"] in inp["holdout_ids"]:
            assert set(o) <= set(D.HOLDOUT_KEEP)
    assert res["frames"]["trades"]["year"].max() <= "2025"
    hold = res["frames"]["candidates"]
    hold = hold[hold["partition"] == "FINAL_HOLDOUT_SEALED"]
    assert len(hold) == 631 and hold["pattern_type"].isna().all()


@needs_data
def test_05_primary_reconciliation(real):
    _, res = real
    rec = res["json"]["statistical_analysis_v1/statistical_robustness_report.json"]["reconciliation"]
    assert rec["ok"], rec["checks"]
    assert abs(float(rec["values"]["net_r"]) - S.BASELINE["net_r"]) < 1e-3


# ---------------------------------------------------------------------------------------------- 6-13
def test_06_taxonomy(monkeypatch):
    t = T.build()
    by = {c["concept"]: c["status"] for c in t["concepts"]}
    assert by["RECLAIM"] == by["FAIR_VALUE_GAP"] == by["ORDER_BLOCK"] == T.NOT_IMPLEMENTED
    assert by["DISPLACEMENT"] == by["HIGHER_TIMEFRAME_CONTEXT"] == T.NOT_CAPTURED
    assert by["BOS"] == by["CHOCH"] == by["LIQUIDITY_SWEEP"] == T.IMPLEMENTED
    assert all(not v["code_hits"] for v in t["absence_scan"].values())
    bad = list(T.CONCEPTS) + [{"concept": "X", "status": T.IMPLEMENTED, "file": "scanner_v6/structure/bos.py",
                               "markers": ["THIS MARKER DOES NOT EXIST"], "definition": "", "snapshot_fields": [],
                               "retrospective": None}]
    monkeypatch.setattr(T, "CONCEPTS", bad)
    with pytest.raises(RuntimeError, match="marker missing"):
        T.build()


def _cand(**kw):
    c = {"candidate_id": "c1", "symbol": "AAA", "exchange": "XNAS", "side": "long", "trading_date": "2024-03-05",
         "decision_ts_utc": "2024-03-05T15:00:00+00:00", "proposed_entry": "100", "stop_loss": "99",
         "take_profit": "103",
         "source_5m": {"window_rows": 120, "window_sessions": 2},
         "feature_snapshot": {"choch_id": "choch:bullish:swing:high:40:fixed-window-strict:L2R2",
                              "bos_id": "bos:bullish:swing:high:90:fixed-window-strict:L2R2",
                              "target_pool": "pool:swing:high:100:fixed-window-strict:L2R2",
                              "pattern_id": "pattern:AAA:300s:115:ENGULFING", "pattern_type": "ENGULFING",
                              "rr": 3.0, "raw_counts": {"setup_sweeps": 2, "raw_sweeps": 5, "raw_patterns": 9},
                              "pools_active": 4, "pools_total": 9, "sweep_at": "2024-03-05T14:40:00+00:00",
                              "pattern_at": "2024-03-05T14:50:00+00:00", "sweep_low": "99.02",
                              "sweep_high": "99.80"},
         "pools_snapshot_active": []}
    c.update(kw)
    return c


def test_07_bos_choch_interpretation():
    ctx = D.candidate_context(_cand())
    assert ctx["choch_direction"] == ctx["bos_direction"] == "bullish"
    assert ctx["choch_swing_kind"] == ctx["bos_swing_kind"] == "high"
    assert ctx["decision_index"] == 119
    assert ctx["choch_ref_age_bars"] == 79 and ctx["bos_ref_age_bars"] == 29 and ctx["choch_to_bos_swing_gap"] == 50
    assert ctx["target_pool_age_bars"] == 19 and ctx["pattern_start_index"] == 115
    assert ctx["minutes_since_sweep"] == 20.0
    assert D.swing_index(None, 4) is None and D.swing_index("bad:id", 4) is None


def test_08_displacement_boundaries():
    from ml_data.phase3_research import features as F

    class B:
        def __init__(self, start):
            self.start = start

    t0 = datetime(2024, 3, 5, 14, 30, tzinfo=UTC)
    bars = [B(t0 + timedelta(minutes=5 * i)) for i in range(30)]
    starts = [b.start for b in bars]
    cand = {"source_5m": {"window_first": "SYN:5m:" + bars[3].start.isoformat()},
            "decision_bar_start_utc": bars[20].start.isoformat()}
    w = F.window_from_bars(bars, starts, cand)
    assert w[0] is bars[3] and w[-1] is bars[20] and len(w) == 18       # nothing after the decision bar

    def wb(i, o, c):
        s = t0 + timedelta(minutes=5 * i)
        return F.WBar(s, s + timedelta(minutes=5), o, max(o, c) + 0.1, min(o, c) - 0.1, c, 100.0, date(2024, 3, 5))
    base = [wb(i, 100.0, 100.0 + (0.05 if i % 2 else -0.05)) for i in range(20)]
    c = {"side": "long", "proposed_entry": "100", "stop_loss": "99.5", "take_profit": "101",
         "feature_snapshot": {"sweep_high": "100.2", "sweep_low": "99.6"}, "pools_snapshot_active": []}
    f1 = F.compute_features(base, c)
    early = list(base)
    early[3] = wb(3, 100.0, 103.0)                     # big body outside the last 6 bars and the ATR span
    assert F.compute_features(early, c)["displacement_atr_6"] == f1["displacement_atr_6"]   # bar 3 is outside
    late = list(base)
    late[-2] = wb(18, 100.0, 101.0)                    # inside the last 6 bars
    assert F.compute_features(late, c)["displacement_atr_6"] > f1["displacement_atr_6"]


def test_09_liquidity_pool_classification():
    from scanner_v6.liquidity.liquidity_pools import BSL, SSL, pool_side
    from scanner_v6.models import PoolSide

    class P:
        side = PoolSide.ABOVE
    assert pool_side(P()) == BSL
    P.side = PoolSide.BELOW
    assert pool_side(P()) == SSL
    pools = [{"pool_id": "pool:a", "side": "BSL", "status": "ACTIVE", "price": "101.5"},
             {"pool_id": "pool:swing:high:100:fixed-window-strict:L2R2", "side": "BSL", "status": "ACTIVE",
              "price": "103.01"},
             {"pool_id": "pool:c", "side": "SSL", "status": "ACTIVE", "price": "101.0"}]
    c = _cand(pools_snapshot_active=pools)
    df = pd.DataFrame({"candidate_id": ["c1"], "reclaim_atr": [1.0], "stop_atr": [1.0]})
    clean = df.assign(**{k: 1.0 for k in ("sweep_range_atr", "stop_side_pool_dist_atr", "target_pool_age_bars",
                                          "pools_active", "reclaim_resid_stop")})
    out = D.liquidity(df, clean, {"c1": c})
    assert out["obstacle_pools"]["max"] == 1 and out["obstacle_pools"]["nonzero"] == 1   # only the BSL in between


def test_10_reclaim():
    rng = np.random.default_rng(3)
    z = rng.normal(size=500)
    x = z * 2 + rng.normal(scale=0.1, size=500)
    r = ST.rank_residual(x, z)
    assert abs(np.corrcoef(r, pd.Series(z).rank())[0, 1]) < 1e-9
    xn = x.copy()
    xn[0] = np.nan
    assert np.isnan(ST.rank_residual(xn, z)[0])


def test_11_htf_completed_bar_boundaries():
    from ml_data.phase3_research import features as F

    t0 = datetime(2024, 3, 5, 14, 30, tzinfo=UTC)                      # 09:30 ET
    bars = [F.WBar(t0 + timedelta(minutes=5 * i), t0 + timedelta(minutes=5 * i + 5), 1, 2, 0.5, float(i), 1,
                   date(2024, 3, 5)) for i in range(18)]               # 1.5 hours: hour 2 incomplete
    assert F._buckets(bars, 12) == [11.0]                              # only the complete 09:30-10:30 bucket
    assert F._buckets(bars, 3) == [2.0, 5.0, 8.0, 11.0, 14.0, 17.0]


def test_12_atr_geometry():
    assert D.bucket(1.0, S.RR_BUCKETS) == "RR_1.0_1.5" and D.bucket(1.5, S.RR_BUCKETS) == "RR_1.5_2.0"
    assert D.bucket(9.9, S.RR_BUCKETS) == "RR_3.0_PLUS" and D.bucket(0.9, S.RR_BUCKETS) is None
    assert D.bucket(19.99, S.RISK_BPS_BUCKETS) == "RISK_LT_20BPS" and D.bucket(80, S.RISK_BPS_BUCKETS) == "RISK_GE_80BPS"
    df = pd.DataFrame({"rr_bucket": ["RR_2.0_3.0"] * 4, "rr_at_entry": [2.0] * 4, "cost_r": [0.1] * 4,
                       "exit_reason": ["TARGET", "STOP", "STOP", "STOP"], "gross_r": [2, -1, -1, -1],
                       "net_r": [1.9, -1.1, -1.1, -1.1], "risk_bps_bucket": ["RISK_20_40BPS"] * 4,
                       **{k: [1.0] * 4 for k in ("signal_rr", "risk_bps", "stop_atr", "target_atr", "mfe_r",
                                                 "mae_r")}})
    g = D.risk_geometry(df)["by_rr_bucket"]["RR_2.0_3.0"]
    assert abs(g["breakeven_win_rate_gross"] - 1 / 3) < 1e-12
    assert abs(g["breakeven_win_rate_net_at_mean_cost"] - 1.1 / 3) < 1e-12
    assert g["realised_target_rate"] == 0.25


def test_13_session_time_context():
    assert D.minutes_after_open("2024-01-05T14:35:00+00:00") == 5          # EST: 09:35
    assert D.minutes_after_open("2024-07-05T13:35:00+00:00") == 5          # EDT: 09:35
    assert D.bucket(5, S.SESSION_PHASES) == "OPEN_0930_1030"
    assert D.bucket(60, S.SESSION_PHASES) == "MIDDAY_1030_1400"
    assert D.bucket(385, S.SESSION_PHASES) == "LATE_1400_1555"
    assert D.bucket(386, S.SESSION_PHASES) is None


# ---------------------------------------------------------------------------------------------- 14-20
@needs_data
def test_14_quality_restricted_exclusion(real):
    inp, res = real
    q = set(inp["quality"]["quarantined_candidate_ids"])
    tr, cl = res["frames"]["trades"], res["frames"]["clean"]
    assert not (set(cl["candidate_id"]) & q)
    assert len(cl) == len(tr) - int(tr["candidate_id"].isin(q).sum())


@needs_data
def test_15_jnj_quarantine(real):
    inp, res = real
    assert S.JNJ_QUARANTINED_ID in inp["quality"]["quarantined_candidate_ids"]
    assert S.JNJ_QUARANTINED_ID not in set(res["frames"]["clean"]["candidate_id"])
    qe = res["json"]["statistical_analysis_v1/statistical_robustness_report.json"]["quality_exclusion"]
    assert qe["jnj_in_clean"] is False


def test_16_duplicate_prevention():
    base = {"partition": "DEVELOPMENT", "symbol": "A", "side": "long", "trading_date": "2024-01-02"}
    cs = [dict(base, candidate_id="a", decision_ts_utc="2024-01-02T15:00:00+00:00"),
          dict(base, candidate_id="b", decision_ts_utc="2024-01-02T15:45:00+00:00"),
          dict(base, candidate_id="c", decision_ts_utc="2024-01-02T17:00:00+00:00"),
          dict(base, candidate_id="d", side="short", decision_ts_utc="2024-01-02T15:05:00+00:00")]
    assert D.repeat_flags(cs) == {"a": 0, "b": 1, "c": 0, "d": 0}
    if HAVE_DATA:
        led = R.gz_rows(S.REPO / S.P2_DIR / "primary_simulation_v1/trade_ledger.jsonl.gz")
        ids = [t["candidate_id"] for t in led]
        assert len(ids) == len(set(ids))


@needs_data
def test_17_per_symbol_aggregates(real):
    inp, res = real
    rows = pd.read_csv(pd.io.common.StringIO(
        res["text"]["symbol_year_fold_analysis_v1/symbol_performance_diagnostics.csv"]))
    assert len(rows) == 93 and rows["executed"].sum() == 985
    led = pd.DataFrame(inp["ledger"]).assign(net=lambda d: d.net_r.astype(float)).groupby("symbol").net.sum()
    for r in rows.itertuples():
        if r.executed:
            assert abs(r.net_r - led[r.symbol]) < 1e-5
        else:
            assert r.zero_trade_symbol == 1


@needs_data
def test_18_per_year_aggregates(real):
    _, res = real
    yr = res["json"]["symbol_year_fold_analysis_v1/year_performance_diagnostics.json"]
    cl = res["frames"]["clean"]
    assert sorted(yr["by_year"]) == ["2020", "2021", "2022", "2023", "2024", "2025"]
    assert abs(sum(v["economics"]["net_r"] for v in yr["by_year"].values()) - cl.net_r.sum()) < 1e-9
    assert yr["holdout_2026"]["candidates"] == 631 and "net_r" not in yr["holdout_2026"]


@needs_data
def test_19_fold_aggregates(real):
    _, res = real
    fd = res["json"]["symbol_year_fold_analysis_v1/walk_forward_diagnostics.json"]
    assert not fd["problems"]
    assert fd["oos_union"]["economics"]["n"] == 501
    assert abs(fd["oos_union"]["economics"]["net_r"] - S.BASELINE["oos_net_r"]) < 0.01


@needs_data
def test_20_counterfactual_accounting(real):
    _, res = real
    cfd = res["json"]["counterfactual_diagnostics_v1/counterfactual_diagnostics.json"]
    assert cfd["counts"]["total"] == 2551
    assert cfd["counts"]["by_rule"] == S.BASELINE["counterfactual_of"]
    assert set(cfd["by_rule"]) <= set(S.BASELINE["counterfactual_of"])


# ---------------------------------------------------------------------------------------------- 21-28
def test_21_clustered_statistics():
    days, y = _synthetic()
    pop = ST.Population(days, seed=7, n_boot=200)
    m = pop.mean(y)
    uniq = sorted(set(days))
    rows = {d: [i for i, x in enumerate(days) if x == d] for d in uniq}
    dr = np.random.default_rng(7).integers(0, len(uniq), size=(200, len(uniq)))
    vals = [np.mean([y[i] for j in r for i in rows[uniq[j]]]) for r in dr]
    assert np.allclose(m["ci95"], [np.percentile(vals, 2.5), np.percentile(vals, 97.5)], atol=1e-12)
    g = np.array([i % 2 == 0 for i in range(len(y))])
    c = pop.contrast(y, g)
    assert abs(c["delta"] - (y[g].mean() - y[~g].mean())) < 1e-12 and 0 < c["p"] <= 1
    x = y + np.random.default_rng(2).normal(size=len(y))
    s = pop.spearman(x, y)
    assert s["rho"] > 0.3 and s["ci95"][0] > 0 and s["p"] < 0.05


def test_22_multiple_comparison():
    p = [0.001, 0.02, 0.03, 0.2, 0.5, 0.04, 0.9]
    assert np.allclose(ST.bh(p), false_discovery_control(p, method="bh"), atol=1e-12)


def test_23_small_sample_reporting():
    days, y = _synthetic(n_days=10, per_day=2)
    pop = ST.Population(days, n_boot=50)
    assert pop.mean(y)["inference"] == "DESCRIPTIVE_ONLY" and "ci95" not in pop.mean(y)
    g = np.zeros(len(y), bool)
    g[:3] = True
    c = pop.contrast(y, g)
    assert c["inference"] == "DESCRIPTIVE_ONLY" and "p" not in c


def test_24_no_scanner_modification():
    from ml_data.phase2.scanner_replay import scanner_code_fingerprint

    assert scanner_code_fingerprint(S.REPO) == S.SCANNER_FINGERPRINT
    out = subprocess.run(["git", "status", "--porcelain", "--", "scanner_v6", "scanner_v6_bridge.py",
                          "ml_data/phase2/execution.py", "ml_data/phase2/spec.py"], cwd=S.REPO,
                         capture_output=True, text=True, check=False).stdout
    assert out.strip() == ""


def _imports(path: Path):
    tree = ast.parse(path.read_text("utf-8"))
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            yield from (a.name for a in n.names)
        elif isinstance(n, ast.ImportFrom) and n.module:
            yield n.module


def test_25_no_model_training():
    banned = ("sklearn", "lightgbm", "catboost", "xgboost", "torch", "tensorflow", "mlflow", "statsmodels")
    for p in PKG.glob("*.py"):
        mods = list(_imports(p))
        assert not [m for m in mods if m.split(".")[0] in banned], p.name
        tree = ast.parse(p.read_text("utf-8"))
        calls = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        assert not calls & {"fit", "fit_transform", "train", "partial_fit"}, p.name


def test_26_no_threshold_tuning():
    body = S.preregistration_body()
    assert body["groupings"]["rr_buckets"] == [list(x) for x in S.RR_BUCKETS]
    assert body["groupings"]["risk_bps_buckets"] == [list(x) for x in S.RISK_BPS_BUCKETS]
    assert [d["name"] for d in body["continuous_diagnostics"]] == [x[0] for x in S.CONTINUOUS_DIAGNOSTICS]
    man = S.REPO / S.OUT_DIR / "preregistration/preregistration_manifest.v1.json"
    if man.exists():
        assert json.loads(man.read_text("utf-8"))["content_sha256"] == S.prereg_sha256()
    src = (PKG / "diagnostics.py").read_text("utf-8") + (PKG / "stats.py").read_text("utf-8")
    assert not any(w in src for w in ("argmax(", "minimize(", "optimize", "grid_search"))


def test_27_no_2026_outcome_access(monkeypatch):
    if not HAVE_DATA:
        pytest.skip("no data")
    orig = R.gz_rows

    def leak(p):
        rows = orig(p)
        if p.name == "outcomes.jsonl.gz":
            for o in rows:
                if o["outcome_state"] == "SEALED_HOLDOUT":
                    o["net_r"] = "1.0"
                    break
        return rows
    monkeypatch.setattr(R, "gz_rows", leak)
    with pytest.raises(RuntimeError, match="holdout outcome row carries a result"):
        D.load_inputs()


def test_28_deterministic_report_generation():
    days, y = _synthetic()
    df = pd.DataFrame({"trading_date": days, "gross_r": y, "net_r": y - 0.1, "cost_r": 0.1,
                       "fold": [i % 3 for i in range(len(y))], "year": ["2024"] * len(y),
                       **{d: ["A" if i % 2 else "B" for i in range(len(y))] for d in S.CATEGORICAL_DIMENSIONS},
                       **{n: np.random.default_rng(5).normal(size=len(y)) for n, _, _ in S.CONTINUOUS_DIAGNOSTICS}})
    a = R.pretty(D.statistics(df, df))
    b = R.pretty(D.statistics(df.copy(), df.copy()))
    assert a == b
    rel = "statistical_analysis_v1/statistical_robustness_report.json"
    written = S.REPO / S.OUT_DIR / rel
    if written.exists() and HAVE_DATA:
        inp = D.load_inputs()
        res = D.run_all(inp, {"_sha256": S.prereg_sha256()})
        prov = json.loads(written.read_text("utf-8"))["provenance"]
        assert R.pretty({**res["json"][rel], "provenance": prov}) == written.read_bytes()

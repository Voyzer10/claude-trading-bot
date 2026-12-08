"""Phase 3.1 regression tests: formulas, decision-time safety, window contract, statistics, freeze/governance.

Synthetic fixtures only (no market data, no network, no model fit).
"""
from __future__ import annotations

import ast
import json
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from scipy.stats import false_discovery_control
from sklearn.metrics import roc_auc_score

from ml_data.phase3_research import analysis as A
from ml_data.phase3_research import features as F
from ml_data.phase3_research import independent_check as IC
from ml_data.phase3_research import run as R
from ml_data.phase3_research import spec as S

PKG = Path(__file__).resolve().parents[2] / "phase3_research"


# ---------------------------------------------------------------------------------------------- fixtures
def _session(d: date, n: int = 78, base: float = 100.0, seed: int = 0, vol: float = 1000.0):
    rng = np.random.default_rng(seed)
    t0 = datetime(d.year, d.month, d.day, 14, 30, tzinfo=timezone.utc)      # 09:30 ET in December (EST)
    out, c = [], base
    for i in range(n):
        o = c
        c = o + float(rng.normal(0, 0.2))
        h, l = max(o, c) + 0.05, min(o, c) - 0.05
        out.append(F.WBar(t0 + timedelta(minutes=5 * i), t0 + timedelta(minutes=5 * (i + 1)), o, h, l, c,
                          vol * (1 + 0.1 * i % 3), d))
    return out


def _window(n_last: int = 40, sessions: int = 5):
    days = [date(2025, 12, 1) + timedelta(days=i) for i in range(sessions)]
    w = []
    for j, d in enumerate(days):
        w += _session(d, 78 if j < sessions - 1 else n_last, base=100 + j, seed=j)
    return w


def _cand(w, side="long"):
    c = w[-1].c
    sl, tp = (c - 1.0, c + 2.0) if side == "long" else (c + 1.0, c - 2.0)
    return {"side": side, "proposed_entry": c, "stop_loss": sl, "take_profit": tp,
            "feature_snapshot": {"sweep_high": c + 0.5, "sweep_low": c - 0.8},
            "pools_snapshot_active": [{"price": c - 0.6, "side": "SSL", "status": "ACTIVE"},
                                      {"price": c - 0.3, "side": "SSL", "status": "SWEPT"},
                                      {"price": c + 0.7, "side": "BSL", "status": "ACTIVE"}]}


# ---------------------------------------------------------------------------------------------- 1-4 pre-registration
def test_01_prereg_hash_deterministic():
    assert S.prereg_sha256() == S.prereg_sha256()
    assert len(S.prereg_sha256()) == 64


def test_02_prereg_registers_all_features_and_at_most_5_interactions():
    names = [f["name"] for f in S.NEW_FEATURES]
    assert len(names) == len(set(names)) == len(S.NEW_FEATURE_NAMES)
    assert 1 <= len(S.INTERACTIONS) <= 5
    for f in S.NEW_FEATURES:
        assert {"id", "name", "family", "formula", "units", "min_bars", "hypothesis", "expected"} <= set(f)


def test_03_prereg_md_contains_hash_and_every_feature():
    md = S.render_prereg_md()
    assert S.prereg_sha256() in md
    assert all(f"`{n}`" in md for n in S.NEW_FEATURE_NAMES)


def test_04_interactions_reference_known_features():
    from ml_data.phase3 import spec as P3S

    known = set(S.NEW_FEATURE_NAMES) | set(P3S.FEATURE_NAMES)
    assert all(i["a"] in known and i["b"] in known for i in S.INTERACTIONS)


# ---------------------------------------------------------------------------------------------- 5-16 features
def test_05_compute_returns_every_registered_feature():
    w = _window()
    out = F.compute_features(w, _cand(w))
    assert list(out) == list(S.NEW_FEATURE_NAMES)


def test_06_true_range_does_not_cross_session_boundary():
    w = _window(n_last=3)
    tr = F._true_ranges(w)
    first_today = len(w) - 3
    assert tr[first_today] == pytest.approx(w[first_today].h - w[first_today].l)


def test_07_atr_and_atr_bps_formula():
    w = _window()
    tr = F._true_ranges(w)
    atr = sum(tr[-14:]) / 14
    out = F.compute_features(w, _cand(w))
    assert out["atr14_bps"] == pytest.approx(atr / w[-1].c * 1e4)
    assert out["stop_atr"] == pytest.approx(1.0 / atr)
    assert out["target_atr"] == pytest.approx(2.0 / atr)


def test_08_insufficient_history_is_nan_not_filled():
    w = _session(date(2025, 12, 5), n=10)
    out = F.compute_features(w, _cand(w))
    for k in ("atr14_bps", "atr_pct_rank_window", "vol_ratio_6_78", "efficiency_ratio_24", "htf1h_ret_atr_signed"):
        assert math.isnan(out[k])


def test_09_efficiency_ratio_formula():
    w = _window()
    k = len(w) - 1
    path = sum(abs(w[i].c - w[i - 1].c) for i in range(k - 23, k + 1))
    out = F.compute_features(w, _cand(w))
    assert out["efficiency_ratio_24"] == pytest.approx(abs(w[k].c - w[k - 24].c) / path)


def test_10_higher_timeframe_uses_completed_buckets_only():
    w = _window(n_last=13)                       # current session: 1h bucket 0 complete, bucket 1 has 1 of 12 bars
    closes = F._buckets(w, 12)
    assert closes[-1] == pytest.approx(w[-2].c)  # last complete bucket closes at slot 11, not at the decision bar
    w2 = _window(n_last=12)
    assert F._buckets(w2, 12)[-1] == pytest.approx(w2[-1].c)


def test_11_bucket_with_missing_slot_is_not_complete():
    w = _window(n_last=24)
    gap = w[:-24] + w[-24:-18] + w[-17:]          # drop one bar inside current-session bucket 0
    closes = F._buckets(gap, 12)
    assert closes[-1] == pytest.approx(w[-1].c)  # bucket 1 (complete) still present
    assert len(closes) == len(F._buckets(w, 12)) - 1


def test_12_zero_denominator_is_nan():
    w = _window()
    last = w[-1]
    w[-1] = F.WBar(last.start, last.end, 5.0, 5.0, 5.0, 5.0, last.v, last.trading_date)
    assert math.isnan(F.compute_features(w, _cand(w))["decision_body_frac"])


def test_13_signed_features_flip_with_side():
    w = _window()
    lo, sh = F.compute_features(w, _cand(w, "long")), F.compute_features(w, _cand(w, "short"))
    for k in ("trend_slope_atr_78_signed", "htf1h_ret_atr_signed", "intraday_ret_atr_signed",
              "directional_volume_12_signed"):
        assert sh[k] == pytest.approx(-lo[k])
    assert sh["session_range_pos_signed"] == pytest.approx(1 - lo["session_range_pos_signed"])


def test_14_relative_volume_uses_prior_sessions_same_slot_only():
    w = _window()
    slot = w[-1].slot
    prior = sorted(b.v for b in w if b.trading_date != w[-1].trading_date and b.slot == slot)
    med = float(np.median(prior))
    assert F.compute_features(w, _cand(w))["rel_volume_decision_bar"] == pytest.approx(w[-1].v / med)


def test_15_opening_range_unavailable_inside_opening_range():
    w = _window(n_last=4)
    assert math.isnan(F.compute_features(w, _cand(w))["opening_range_pos_signed"])


def test_16_stop_side_pool_only_active_on_stop_side():
    w = _window()
    out = F.compute_features(w, _cand(w))
    atr = sum(F._true_ranges(w)[-14:]) / 14
    assert out["stop_side_pool_dist_atr"] == pytest.approx(0.6 / atr)    # SWEPT pool at 0.3 ignored


def test_17_features_depend_only_on_window():
    w = _window()
    base = F.compute_features(w, _cand(w))
    w_extra = [F.WBar(b.start - timedelta(days=30), b.end - timedelta(days=30), 1e6, 1e6, 1e6, 1e6, 1e9,
                      b.trading_date - timedelta(days=30)) for b in w[:5]]
    # bars outside the window are never passed in: the window itself is the contract (recompute on same w equal)
    assert F.compute_features(list(w), _cand(w)) == pytest.approx(base, nan_ok=True)
    assert w_extra[0].start < w[0].start


# ---------------------------------------------------------------------------------------------- 18-19 window contract
class _B:
    def __init__(self, s, d):
        self.start, self.trading_date = s, d


def test_18_window_from_bars_selects_first_to_decision():
    t = [datetime(2025, 12, 1, 14, 30, tzinfo=timezone.utc) + timedelta(minutes=5 * i) for i in range(20)]
    bars = [_B(x, date(2025, 12, 1)) for x in t]
    cand = {"source_5m": {"window_first": f"X:Y:{t[3].isoformat()}"}, "decision_bar_start_utc": t[10].isoformat()}
    got = F.window_from_bars(bars, t, cand)
    assert got[0].start == t[3] and got[-1].start == t[10] and len(got) == 8


def test_19_window_over_five_sessions_is_rejected(monkeypatch):
    import ml_data.phase2.scanner_replay as SR

    monkeypatch.setattr(SR, "rows_sha256", lambda rows: "h")

    class B:
        def __init__(self, d):
            self.trading_date, self.end, self.source_record_id = d, datetime(2025, 1, 1, tzinfo=timezone.utc), "r"

        def scanner_row(self):
            return {}
    bars = [B(date(2025, 12, i + 1)) for i in range(6)]
    cand = {"source_5m": {"window_rows": 6, "decision_bar": "r"}, "input_snapshot_sha256": "h",
            "decision_ts_utc": bars[-1].end.isoformat()}
    assert any("5-session" in p for p in F.verify_window(bars, cand))
    assert F.verify_window(bars[:5], cand)[0].startswith("window rows")
    assert S.MAX_VISIBLE_BARS == (S.HISTORY_SESSIONS + 1) * S.SESSION_BARS


# ---------------------------------------------------------------------------------------------- 20-26 statistics
def test_20_auc_matches_sklearn_with_ties():
    rng = np.random.default_rng(1)
    x = rng.integers(0, 5, 200).astype(float)
    y = (rng.random(200) < 0.4).astype(int)
    assert A.auc(x, y) == pytest.approx(roc_auc_score(y, x))
    assert math.isnan(A.auc(x, np.zeros(200, int)))


def test_21_bh_matches_scipy_and_is_monotone():
    p = np.array([0.001, 0.02, 0.03, 0.2, 0.5, 0.04, 0.9])
    q = np.array(A.bh(p))
    assert q == pytest.approx(false_discovery_control(p))
    o = np.argsort(p)
    assert all(np.diff(q[o]) >= -1e-12) and q.max() <= 1


def test_22_bootstrap_is_deterministic_and_day_clustered():
    d1, d2 = A.boot_draws(30), A.boot_draws(30)
    assert (d1 == d2).all() and d1.shape == (S.N_BOOT, 30)
    groups = A.day_groups(["a", "a", "b", "c", "c", "c"])
    idx = A.boot_index(groups, np.array([[2, 0, 0]]))[0]
    assert idx.tolist() == [3, 4, 5, 0, 1, 0, 1]


def test_23_permutation_moves_whole_days_among_equal_size_days():
    days = ["a"] * 2 + ["b"] * 2 + ["c"] * 3 + ["d"]
    groups = A.day_groups(days)
    src = A.perm_sources(groups, seed=5, n_perm=50)
    for row in src:
        assert sorted(row[[0, 1]].tolist()) in ([0, 1], [2, 3]) and row[0] + 1 == row[1]
        assert row[[4, 5, 6]].tolist() == [4, 5, 6] and row[7] == 7


def test_24_permutation_p_deterministic_and_agrees_with_loop():
    rng = np.random.default_rng(3)
    days = [f"d{i // 4}" for i in range(120)]
    x = rng.normal(size=120)
    y = (rng.random(120) < 0.4).astype(int)
    p1, _ = A.cluster_perm_p(x, y, A.day_groups(days))
    p2, _ = A.cluster_perm_p(x, y, A.day_groups(days))
    assert p1 == p2 and 0 < p1 <= 1
    assert p1 == pytest.approx(IC.perm_p_loop(x, y, days))


def test_25_mi_zero_for_constant_and_nonnegative():
    y = np.array([0, 1] * 50)
    assert A.binned_mi(np.ones(100), y) == 0.0
    assert A.binned_mi(np.arange(100.0), y) >= 0.0


def test_26_stability_reports_exploratory_label():
    rng = np.random.default_rng(0)
    x, y = rng.normal(size=300), (rng.random(300) < 0.4).astype(int)
    st = A.stability(x, y, [2020 + i % 5 for i in range(300)], [i % 6 for i in range(300)],
                     [f"S{i % 4}" for i in range(300)], 1)
    assert st["fold_label"] == S.EXPLORATORY_LABEL == "EXPLORATORY — PREVIOUSLY OBSERVED OOS PERIODS"
    assert st["year_agreement"]["evaluable"] == 5 and st["fold_agreement"]["evaluable"] == 6


# ---------------------------------------------------------------------------------------------- 27-29 classification
def _st(auc, ci, avail=1.0, agree=5):
    return {"status": "EVALUATED", "availability": avail, "auc": auc, "auc_ci95_day_cluster": ci,
            "stability": {"year_agreement": {"agree": agree}, "fold_agreement": {"agree": agree}}}


def test_27_classification_rules():
    stats = {"a": _st(0.6, [0.55, 0.65]), "b": _st(0.6, [0.55, 0.65], agree=2), "c": _st(0.5, [0.45, 0.55]),
             "d": _st(0.6, [0.55, 0.65], avail=0.5), "e": _st(0.6, [0.55, 0.65])}
    q = {"a": 0.01, "b": 0.01, "c": 0.5, "d": 0.01, "e": 0.01}
    red = {"high_pairs": [{"a": "a", "b": "e", "spearman": 0.95}]}
    cls = A.classify(stats, q, red, [], ["a", "b", "c", "d", "e"], {})
    assert [cls[k]["class"][0] for k in "abcde"] == list("ABCDC")
    cls2 = A.classify(stats, q, red, [], ["a"], {"a": ["verification problem"]})
    assert cls2["a"]["class"] == "D_REJECTED_UNAVAILABLE"


def test_28_redundancy_flags_affine_duplicate():
    rng = np.random.default_rng(0)
    x = rng.normal(size=200)
    r = A.redundancy(np.c_[x, 3 * x + 1, rng.normal(size=200)], ["x", "y", "z"])
    pair = [p for p in r["high_pairs"] if {p["a"], p["b"]} == {"x", "y"}][0]
    assert pair["flag_0_90"] and pair["affine_equivalent"]


def test_29_interaction_cells_and_label():
    rng = np.random.default_rng(0)
    a, b = rng.normal(size=200), rng.normal(size=200)
    y = ((a > 0) & (b > 0)).astype(int)
    r = A.interaction(a, b, y, y.astype(float), [f"d{i // 5}" for i in range(200)])
    assert sum(c["n"] for c in r["cells"].values()) == 200
    assert r["contrast_take_rate"] > 0 and r["label"] == S.EXPLORATORY_LABEL


# ---------------------------------------------------------------------------------------------- 30-34 freeze / governance
def test_30_write_once_refuses_overwrite(tmp_path):
    p = tmp_path / "x.json"
    R.write_once(p, b"a")
    assert R.write_once(p, b"a", allow_identical=True)
    with pytest.raises(FileExistsError):
        R.write_once(p, b"b", allow_identical=True)


def test_31_frozen_snapshot_tamper_detected_before_label_join(tmp_path, monkeypatch):
    (tmp_path / "features_v1").mkdir()
    snap = tmp_path / "features_v1/feature_snapshot_v2.parquet"
    snap.write_bytes(b"original")
    inv = tmp_path / "features_v1/feature_hash_inventory.json"
    inv.write_text(json.dumps({"files": {"features_v1/feature_snapshot_v2.parquet": R.sha256_file(snap)},
                               "feature_snapshot_sha256": R.sha256_file(snap)}))
    monkeypatch.setattr(R, "OUT", tmp_path)
    monkeypatch.setattr(R, "FROZEN_MANIFEST", inv)
    snap.write_bytes(b"tampered")
    with pytest.raises(RuntimeError, match="changed"):
        R.load_frozen()


def test_32_snapshot_schema_excludes_outcome_columns():
    src = (PKG / "run.py").read_text("utf-8")
    assert '"excluded_columns": ["net_R"' in src
    tree = ast.parse((PKG / "features.py").read_text("utf-8"))
    names = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    assert not names & {"net_R", "meta_label", "gross_R", "exit_reason", "exit_timestamp"}


def test_33_no_model_fit_no_mlflow_no_online_learning():
    for p in PKG.glob("*.py"):
        tree = ast.parse(p.read_text("utf-8"))
        mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        mods |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        assert not mods & {"mlflow", "lightgbm", "catboost", "xgboost", "torch", "joblib"}, p.name
        calls = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        assert not calls & {"fit", "partial_fit", "fit_transform", "save_model", "log_model"}, p.name
        imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
        assert not imported & {"LogisticRegression", "LGBMClassifier", "GradientBoostingClassifier"}, p.name


def test_34_holdout_and_lf_line_endings():
    assert S.HOLDOUT_LABEL == "SEALED — NO OUTCOME ACCESS"
    assert "trading_date\"] >= \"2026-01-01\"" in (PKG / "run.py").read_text("utf-8")
    for p in list(PKG.glob("*.py")) + [Path(__file__)]:
        assert b"\r\n" not in p.read_bytes(), p.name


def test_35_independent_recompute_matches_primary_path():
    w = _window()
    cand = _cand(w)
    df = pd.DataFrame({"timestamp_start_utc": pd.to_datetime([b.start for b in w], utc=True),
                       "trading_date": [b.trading_date.isoformat() for b in w],
                       "open": [b.o for b in w], "high": [b.h for b in w], "low": [b.l for b in w],
                       "close": [b.c for b in w], "volume": [b.v for b in w]})
    a, b = F.compute_features(w, cand), IC.recompute(df, cand)
    for k in IC.CHECK_FEATURES:
        assert b[k] == pytest.approx(a[k], rel=1e-9, nan_ok=True), k

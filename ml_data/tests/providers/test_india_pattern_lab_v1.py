"""Offline tests for ml_data.research.india_pattern_lab_v1: concept definitions, catalogue rule, model + confidence table."""
from __future__ import annotations

import io

import numpy as np
import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")
pytest.importorskip("sklearn")

from ml_data.research import india_index_v1 as V1  # noqa: E402
from ml_data.research import india_pattern_lab_v1 as P  # noqa: E402
from ml_data.research import india_smc_ob_v1 as S  # noqa: E402


def _bars(rows):
    o, h, l, c = (list(x) for x in zip(*rows))
    n = len(rows)
    return S.Bars(o, h, l, c, [np.datetime64("2020-01-02")] * n, [15 * i for i in range(n)])


def test_candle_definitions():
    rows = [
        (100, 101, 99, 100.05),      # 0 doji, long-legged
        (100, 100.05, 98, 100.0),    # 1 dragonfly doji
        (100, 102, 99.95, 100.0),    # 2 gravestone doji
        (100, 100.6, 97, 99.4),      # 3 long lower wick (hammer / hanging man by context)
        (101, 101.05, 98, 98.05),    # 4 bearish marubozu-ish (body 2.95 of 3.05)
        (98.0, 102, 97.9, 101.9),    # 5 bullish engulfing of bar 4
        (101.9, 102, 99, 99.5),      # 6 bearish
        (100, 101, 99.8, 100.6),     # 7 bullish harami inside bar 6's body (6 body 99.5..101.9)
    ]
    b = _bars(rows)
    f = P.candles(b, np.full(b.n, 1000.0))          # everything in down-context (close below EMA)
    assert f["doji"][0] == f["doji_long_legged"][0] == 1
    assert f["doji_dragonfly"][1] == 1 and f["doji_gravestone"][2] == 1
    assert f["hammer"][3] == 1 and f["hanging_man"][3] == 0
    assert f["marubozu_bear"][4] == 1
    assert f["engulf_bull"][5] == 1 and f["engulf_bear"][5] == 0
    assert f["harami_bull"][7] == 1 and f["inside_bar"][7] == 1
    up = P.candles(b, np.full(b.n, 1.0))            # same shapes in up-context
    assert up["hanging_man"][3] == 1 and up["hammer"][3] == 0


def _D(n=4000, seed=0):
    rng = np.random.default_rng(seed)
    yr = np.repeat(np.arange(2016, 2024), n // 8)
    good = (rng.random(len(yr)) < 0.1).astype(float)
    noise = (rng.random(len(yr)) < 0.1).astype(float)
    rl = np.where(good > 0, 1.0, rng.choice([-1.0, 1.0], len(yr)))
    F = {k: np.zeros(len(yr)) for k in P.BULL + P.BEAR + P.NEUTRAL}
    F["engulf_bull"], F["hammer"] = good, noise
    return {"F": F, "year": yr, "valid": np.ones(len(yr), bool), "y": (rl > 0).astype(float), "r_long": rl,
            "r_short": -rl, "cost": np.full(len(yr), 0.1)}


def test_catalogue_finds_a_planted_pattern_and_not_noise():
    cat = P.catalogue(_D(40000))
    assert P.found(cat["single"]["engulf_bull"], P.T_SINGLE)
    assert not P.found(cat["single"]["hammer"], P.T_SINGLE)
    assert cat["single"]["engulf_bull"]["2016-2019"]["p_up"] == 1.0


def test_model_and_confidence_table_on_a_learnable_signal():
    rng = np.random.default_rng(1)
    rows = []
    for y in range(2015, 2024):
        for d in pd.bdate_range(f"{y}-01-01", f"{y}-03-31"):
            for k in range(12):
                x = rng.normal()
                up = (x + 0.3 * rng.normal()) > 0
                rows.append({"x": x, "z": rng.normal(), "_year": y, "_day": d.date(), "_y": float(up),
                             "_rl": 1.0 if up else -1.0, "_rs": -1.0 if up else 1.0, "_cost": 0.05,
                             "_valid": True, "_sym": "NIFTY" if k % 2 else "BANKNIFTY"})
    df = pd.DataFrame(rows)
    mo = P.model_oos(df)
    assert min(mo["auc"].values()) > 0.85
    assert mo["importance_last_year"]["top"][0][0] == "x"
    conf = P.conf_tables(mo["df"])
    hi = conf["at_least"][">=70%"]
    assert hi["hit_rate"] > 0.85 and hi["net_r"] > 0.5 and hi["worth_taking_forward"]
    assert conf["buckets"]["50-55%"]["hit_rate"] < hi["hit_rate"]


def test_end_to_end_on_noise(tmp_path):
    rng = np.random.default_rng(3)
    for sym, px0 in (("NIFTY", 10000.0), ("BANKNIFTY", 25000.0)):
        px = px0
        for y in range(2015, 2024):
            rows = []
            for d in pd.bdate_range(f"{y}-01-01", f"{y}-12-31"):
                px *= 1 + rng.normal(0, 0.004)
                for s in range(V1.SLOTS):
                    o = px
                    px *= 1 + rng.normal(0, 0.0012)
                    ts = (pd.Timestamp(d) + pd.Timedelta(minutes=555 + 5 * s)).tz_localize("Asia/Kolkata")
                    rows.append((ts, o, max(o, px) * 1.0003, min(o, px) * 0.9997, px, 0))
            p = tmp_path / "india" / "bars" / "5m" / sym / f"{y}.parquet"
            p.parent.mkdir(parents=True, exist_ok=True)
            pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"]).to_parquet(p, index=False)
    out = io.StringIO()
    rep = P.run(tmp_path, out=out)
    assert rep["found_single"] == [] and rep["found_pairs"] == [] and rep["worth"] == []
    assert len(rep["catalogue"]["single"]) == len(P.BULL) + len(P.BEAR) + 2 * len(P.NEUTRAL)
    assert set(rep["model"]["auc"]) == set(P.OOS_YEARS) and all(0.4 < a < 0.6 for a in rep["model"]["auc"].values())
    d = rep["discovery"]
    assert d["found_rules"] == [] and d["found_clusters"] == []
    assert len(d["clusters"]) == P.K_CLUSTERS and 2 <= len(d["rules"]) <= 8
    assert all(r["what"] and "t-0" in r["what"] for r in d["clusters"])
    assert "config " + P.config_hash() in out.getvalue()


def test_discovery_finds_a_planted_rule():
    rng = np.random.default_rng(5)
    Ds = []
    for sym in ("NIFTY", "BANKNIFTY"):
        n = 40000
        yr = np.repeat(np.arange(2016, 2024), n // 8)
        F = {k: np.zeros(n) for k in P.BULL + P.BEAR + P.NEUTRAL}
        F["rsi14"] = rng.uniform(0, 100, n)
        up = np.where(F["rsi14"] > 80, rng.random(n) < 0.9, rng.random(n) < 0.5)
        rl = np.where(up, 1.0, -1.0)
        Ds.append({"F": F, "shape": rng.normal(size=(n, 3 * P.SHAPE_BARS)), "year": yr, "valid": np.ones(n, bool),
                   "y": up.astype(float), "r_long": rl, "r_short": -rl, "cost": np.full(n, 0.1)})
    d = P.discovery(Ds)
    assert any("rsi14 > " in r for r in d["found_rules"])
    assert d["found_clusters"] == []

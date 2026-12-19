"""Offline tests for ml_data.research.india_gex_v1 (Black-Scholes, GEX sign, regimes, planted end-to-end)."""
from __future__ import annotations

import io

import numpy as np
import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")
pytest.importorskip("scipy")

from ml_data.research import india_gex_v1 as G  # noqa: E402
from ml_data.research import india_index_v1 as V1  # noqa: E402


def test_implied_vol_round_trip_and_bounds():
    S, K, T = np.array([100.0, 100, 100]), np.array([95.0, 100, 110]), np.array([0.05, 0.1, 0.2])
    for call in (np.array([True, True, True]), np.array([False, False, False])):
        P = G.bs_price(S, K, T, np.array([0.12, 0.2, 0.35]), call)
        iv = G.implied_vol(P, S, K, T, call)
        assert np.allclose(iv, [0.12, 0.2, 0.35], atol=1e-4)
    bad = G.implied_vol(np.array([0.0, 200.0]), np.array([100.0, 100]), np.array([100.0, 100]),
                        np.array([0.1, 0.1]), np.array([True, True]))
    assert np.isnan(bad).all()
    g = G.bs_gamma(np.array([100.0]), np.array([100.0]), np.array([0.1]), np.array([0.2]))
    assert g[0] > 0


def _opts(date, S, call_w, put_w, sym="NIFTY", step=50):
    rows = []
    for dte in (7, 30):
        exp = (pd.Timestamp(date) + pd.Timedelta(days=dte)).date().isoformat()
        for k in np.arange(round(S / step) * step - 10 * step, round(S / step) * step + 11 * step, step):
            for inst, w in (("CE", call_w), ("PE", put_w)):
                p = float(G.bs_price(np.array([S]), np.array([float(k)]), np.array([dte / 365]), np.array([0.15]),
                                     np.array([inst == "CE"]))[0])
                rows.append({"date": pd.Timestamp(date).date().isoformat(), "symbol": sym, "inst": inst,
                             "expiry": exp, "strike": float(k), "close": p, "settle": p, "oi": 1000.0 * w})
    return rows


def test_gex_sign_follows_call_put_oi():
    df = pd.DataFrame(_opts("2020-01-02", 12000.0, 3, 1) + _opts("2020-01-03", 12000.0, 1, 3))
    closes = {"NIFTY": pd.Series([12000.0, 12000.0], index=pd.DatetimeIndex(["2020-01-02", "2020-01-03"]))}
    g = G.gex_series(df, closes)["NIFTY"]
    assert g["gex_norm"].iloc[0] == pytest.approx(0.5, abs=0.02) and g["gex_norm"].iloc[1] == pytest.approx(-0.5, abs=0.02)


def test_regime_is_from_the_previous_bhav_date_only():
    idx = pd.bdate_range("2019-01-01", periods=260)
    vals = np.linspace(-1, 1, 260)
    reg = G.regimes({"NIFTY": pd.DataFrame({"gex_norm": vals, "n": 10}, index=idx)})["NIFTY"]
    assert np.isnan(reg["regime"].iloc[0]) and reg["regime"].iloc[-1] == 1       # rising series: top third
    sess = G.regime_for_sessions(reg, [idx[-1], idx[-1] + pd.Timedelta(days=3)])
    assert np.isnan(sess.iloc[0]) or sess.iloc[0] == reg["regime"].iloc[-2]
    assert sess.iloc[1] == reg["regime"].iloc[-1]


def test_planted_short_gamma_trend_passes_and_confirm_is_gated(tmp_path):
    rng = np.random.default_rng(11)
    bhav = {y: [] for y in range(2015, 2024)}
    for sym, px0, step in (("NIFTY", 10000.0, 50), ("BANKNIFTY", 25000.0, 100)):
        px = px0
        short_next = False
        for y in range(2015, 2024):
            rows = []
            for d in pd.bdate_range(f"{y}-01-01", f"{y}-12-31"):
                drift = rng.choice([-1, 1]) * 0.0008 if short_next else 0.0
                px *= 1 + rng.normal(0, 0.003)
                for s in range(V1.SLOTS):
                    o = px
                    px *= 1 + drift + rng.normal(0, 0.0008)
                    ts = (pd.Timestamp(d) + pd.Timedelta(minutes=555 + 5 * s)).tz_localize("Asia/Kolkata")
                    rows.append((ts, o, max(o, px) * 1.0002, min(o, px) * 0.9998, px, 0))
                cw = rng.uniform(0.2, 3.0)
                short_next = cw < 0.8                                   # put-heavy today -> trend tomorrow
                bhav[y] += _opts(d, px, cw, 1.0, sym, step)
            p = tmp_path / "india" / "bars" / "5m" / sym / f"{y}.parquet"
            p.parent.mkdir(parents=True, exist_ok=True)
            pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"]).to_parquet(p, index=False)
    for y, rows in bhav.items():
        p = tmp_path / "india" / "fo_bhav" / f"{y}.parquet"
        p.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(rows).to_parquet(p, index=False)
    out = io.StringIO()
    rep = G.run(tmp_path, mode="dev", out=out)
    assert rep["tests"]["trend_short_gamma"]["verdict"]["pass"], out.getvalue()
    assert not rep["tests"]["fade_long_gamma"]["verdict"]["pass"]
    d = rep["descriptive"]["NIFTY"]
    assert d["abs_move"]["all_years_ratio"] > 1.2
    assert "config " + G.config_hash() in out.getvalue()
    with pytest.raises(SystemExit, match="confirm refused"):
        G.run(tmp_path / "x", mode="confirm", out=io.StringIO())

"""Offline tests for ml_data.research.quantpedia_daily_v1 (synthetic daily panel)."""
from __future__ import annotations

import io

import numpy as np
import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")

from ml_data.research import quantpedia_daily_v1 as Q  # noqa: E402


def _panel(tmp_path, drift_sd=0.0, n_sym=200, seed=0, end="2023-12-29"):
    rng = np.random.default_rng(seed)
    days = pd.bdate_range("2017-01-02", end)
    mu = rng.normal(0, drift_sd, n_sym)                     # persistent drift -> momentum works
    rows = []
    for k in range(n_sym):
        r = mu[k] + rng.normal(0, 0.015, len(days))
        close = 50 * np.cumprod(1 + r)
        intra = rng.normal(0, 0.005, len(days))
        opn = close / (1 + intra)
        rows.append(pd.DataFrame({"symbol": f"S{k:03d}", "date": days.date, "open": opn, "close": close,
                                  "ret_1d": np.r_[np.nan, close[1:] / close[:-1] - 1], "tradable_v1": True,
                                  "dollar_vol_20d_prev": 1e6 * (1 + k), "instrument_hint": "common_or_fund",
                                  "etf_hint": False}))
    df = pd.concat(rows, ignore_index=True)
    d = tmp_path / "derived"
    d.mkdir(parents=True)
    df.to_parquet(d / "us_daily_panel_v1.parquet")
    return tmp_path


def test_signal_dates_month_and_week_ends():
    idx = pd.bdate_range("2021-01-01", "2021-03-31")
    m = Q.signal_dates(idx, "M")
    assert [d.strftime("%m-%d") for d in m] == ["01-29", "02-26", "03-31"]
    w = Q.signal_dates(idx, "W")
    assert all(d.weekday() == 4 for d in w[:-1])


def test_simulate_buy_and_hold_with_overnight_switch_and_cost():
    idx = pd.DatetimeIndex(["2021-01-04", "2021-01-05", "2021-01-06"])
    r = pd.DataFrame({"A": [0.0, 0.10, 0.02], "B": [0.0, -0.10, 0.0]}, index=idx, dtype="float32")
    ri = pd.DataFrame({"A": [0.0, 0.05, 0.01], "B": [0.0, 0.0, 0.0]}, index=idx, dtype="float32")
    w = {"r": r, "ri": ri}
    out = Q.simulate(w, {idx[0]: ["A", "B"], idx[2]: ["B"]}, list(idx), cost_side=0.001)
    assert out[idx[0]] == pytest.approx(-0.001)                     # bought at the open: cost on weight 1
    assert out[idx[1]] == pytest.approx(0.0, abs=1e-6)              # +10% and -10%, equal weight
    # day 3: old book (A 0.55, B 0.45 after drift) earns overnight A (1.02/1.01-1), sells; new book = B intraday 0
    wa = 0.5 * 1.1 / (0.5 * 1.1 + 0.5 * 0.9)
    on = wa * (1.02 / 1.01 - 1)
    wa2 = wa * (1.02 / 1.01) / (wa * (1.02 / 1.01) + (1 - wa))
    turnover = wa2 + abs(1 - (1 - wa2))
    assert out[idx[2]] == pytest.approx(on - turnover * 0.001, rel=1e-4)


def test_picks_take_the_liquid_universe_and_deciles():
    idx = pd.DatetimeIndex(["2021-01-29"])
    syms = [f"S{k}" for k in range(1200)]
    w = {"trad": pd.DataFrame([[1.0] * 1199 + [0.0]], index=idx, columns=syms),
         "dv": pd.DataFrame([np.arange(1200, dtype=float)], index=idx, columns=syms)}
    sig = pd.DataFrame([np.arange(1200, dtype=float)], index=idx, columns=syms)
    lo, hi, uni = Q.picks(w, sig, idx[0], "high")
    assert len(uni) == 1000 and "S1199" not in uni and "S0" not in uni       # not tradable / not liquid enough
    assert len(lo) == 100 and min(int(s[1:]) for s in lo) == 1099            # long the highest signals


def test_planted_momentum_passes_and_noise_fails(tmp_path):
    rep = Q.run(_panel(tmp_path / "a", drift_sd=0.0015), mode="dev", out=io.StringIO())
    m = rep["strategies"]["momentum_12_1"]
    assert m["verdict"]["pass"] and m["long_short"]["ann_return"] > 0.2
    rep = Q.run(_panel(tmp_path / "b", drift_sd=0.0, seed=1), mode="dev", out=io.StringIO())
    assert not any(r["verdict"]["pass"] for r in rep["strategies"].values())


def test_holdout_and_confirm_are_refused(tmp_path):
    root = _panel(tmp_path, n_sym=60, end="2019-03-29")
    with pytest.raises(SystemExit, match="holdout"):
        Q.load_wide(root, "2024-01-01", "2026-06-30")
    with pytest.raises(SystemExit, match="confirm refused"):
        Q.run(root, mode="confirm", out=io.StringIO())

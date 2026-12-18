"""Offline tests for ml_data.research.quantpedia_futures_v1 (synthetic futures data)."""
from __future__ import annotations

import io

import numpy as np
import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")

from ml_data.research import futures_v2 as F2  # noqa: E402
from ml_data.research import quantpedia_futures_v1 as Q  # noqa: E402


def _ns(day, hhmm):
    return pd.Timestamp(f"{day} {hhmm}", tz="America/New_York").tz_convert("UTC").value


def _tom_bars(days, tom_edge, seed=0, roll=None):
    """Sparse bars at 09:30 and 15:59 ET; returns between 16:00 closes, +tom_edge per session inside the TOM window."""
    rng = np.random.default_rng(seed)
    s = pd.Series(days, index=days)
    groups = [g for _, g in s.groupby(s.dt.to_period("M"))]
    tom = set()
    for prev, nxt in zip(groups[:-1], groups[1:]):
        tom |= {prev.iloc[-1], *nxt.iloc[:3]}
    out = {}
    for r in Q.TOM_ROOTS:
        px = {"ES": 4000.0, "NQ": 13000.0, "RTY": 2000.0, "YM": 33000.0}[r]
        st, o, c, iid = [], [], [], []
        for d in days:
            px *= 1 + rng.normal(0, 0.008) + (tom_edge if d in tom else 0.0)
            ds = d.strftime("%Y-%m-%d")
            for hhmm in ("09:30", "15:59"):
                st.append(_ns(ds, hhmm))
                o.append(px)
                c.append(px)
                iid.append(2 if roll is not None and d >= roll else 1)
        out[r] = F2.Bars(np.array(st), np.array(o), np.array(c), np.array(iid))
    return out


def test_tom_window_is_session_before_last_to_third_session():
    days = pd.bdate_range("2021-01-25", "2021-02-10")
    bars = _tom_bars(days, 0.0)
    t = Q.tom_trades(bars, days)
    es = t[t["root"] == "ES"].iloc[0]
    assert es["entry_date"] == pd.Timestamp("2021-01-28") and es["exit_date"] == pd.Timestamp("2021-02-03")
    rolled = _tom_bars(days, 0.0, roll=pd.Timestamp("2021-02-01"))
    assert Q.tom_trades(rolled, days).empty                     # a roll inside the window drops the trade


def test_tom_planted_edge_passes_noise_fails(tmp_path, monkeypatch):
    days = pd.bdate_range("2017-01-02", "2023-12-29")
    monkeypatch.setattr(Q.F2, "load_bars", lambda root, roots, years: _tom_bars(days, 0.004))
    r = Q.run_tom(tmp_path, Q.DEV_YEARS)
    assert r["verdict"]["pass"] and r["per_trade_bps"]["gross"] > 100
    assert all(v < r["per_trade_bps"]["gross"] for v in r["any_4_sessions_long_bps"].values())
    monkeypatch.setattr(Q.F2, "load_bars", lambda root, roots, years: _tom_bars(days, 0.0, seed=1))
    assert not Q.run_tom(tmp_path, Q.DEV_YEARS)["verdict"]["pass"]


def _daily(trend: float, seed=0):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2016-01-04", "2023-12-29")
    cols = {}
    for k, r in enumerate(Q.DAILY_ROOTS[:12]):
        regime = np.sign(np.sin(np.arange(len(idx)) / 180 + k))         # slow up/down trends
        cols[r] = trend * regime + rng.normal(0, 0.01, len(idx))
    return pd.DataFrame(cols, index=idx)


def test_tsmom_planted_trend_passes_noise_fails():
    r = Q.run_tsmom(_daily(0.0015), Q.DEV_YEARS)
    assert r["verdict"]["pass"] and r["gross"]["ann_return"] > r["judged"]["ann_return"] > r["cost_x2"]["ann_return"]
    assert not Q.run_tsmom(_daily(0.0, seed=2), Q.DEV_YEARS)["verdict"]["pass"]


def test_st_reversal_runs_and_noise_fails():
    r = Q.run_streversal(_daily(0.0, seed=3), Q.DEV_YEARS)
    assert not r["verdict"]["pass"] and r["instruments"] == 12


def test_holdout_and_missing_daily_data(tmp_path):
    with pytest.raises(SystemExit, match="holdout"):
        Q.load_daily(tmp_path, (2025, 2026))
    with pytest.raises(SystemExit, match="no daily futures bars"):
        Q.load_daily(tmp_path, (2022, 2023))
    with pytest.raises(SystemExit, match="confirm refused"):
        Q.run(tmp_path, mode="confirm", out=io.StringIO())

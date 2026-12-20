"""Offline tests for ml_data.research.india_vrp_v1 (costs, straddle P&L, planted variance premium end to end)."""
from __future__ import annotations

import io

import numpy as np
import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")
pytest.importorskip("scipy")

from ml_data.research import india_gex_v1 as G  # noqa: E402
from ml_data.research import india_index_v1 as V1  # noqa: E402
from ml_data.research import india_vrp_v1 as R  # noqa: E402


def test_leg_cost_has_stt_on_the_sell_side_only():
    short = R.leg_cost("NIFTY", 200.0, 200.0, True)
    assert short == pytest.approx(R.leg_cost("NIFTY", 200.0, 200.0, False))      # same prices: symmetric
    a, b = R.leg_cost("NIFTY", 300.0, 100.0, True), R.leg_cost("NIFTY", 300.0, 100.0, False)
    assert a - b == pytest.approx((R.STT_O - R.STAMP_O) * (300 - 100), rel=1e-9)
    assert 2.0 < short < 5.0                                                        # points per unit at 200


def test_delta_hedged_straddle_is_flat_for_a_small_move():
    S, K, T, sig = 10000.0, 10000.0, 7 / 365, 0.15
    c = lambda s, t: float(G.bs_price(np.array([s]), np.array([K]), np.array([t]), np.array([sig]), np.array([True]))[0])  # noqa: E731
    p = lambda s, t: float(G.bs_price(np.array([s]), np.array([K]), np.array([t]), np.array([sig]), np.array([False]))[0])  # noqa: E731
    h = R.bs_delta(S, K, T, sig, True) + R.bs_delta(S, K, T, sig, False)
    move = 5.0
    pnl = (c(S, T) + p(S, T)) - (c(S + move, T) + p(S + move, T)) + h * move
    assert abs(pnl) < 0.05 * move                                                   # direction mostly hedged


def _thursdays_after(d, n=2):
    out, x = [], pd.Timestamp(d) + pd.Timedelta(days=1)
    while len(out) < n:
        if x.weekday() == 3:
            out.append(x)
        x += pd.Timedelta(days=1)
    return out


def _store(root, iv, daily_sd, seed):
    rng = np.random.default_rng(seed)
    for sym, px0, step in (("NIFTY", 10000.0, 50), ("BANKNIFTY", 25000.0, 100)):
        px = px0
        bhav = {}
        for y in range(2015, 2024):
            rows = []
            for d in pd.bdate_range(f"{y}-01-01", f"{y}-12-31"):
                o0 = px
                for s in range(V1.SLOTS):
                    o = px
                    px *= 1 + rng.normal(0, daily_sd / np.sqrt(V1.SLOTS))
                    ts = (pd.Timestamp(d) + pd.Timedelta(minutes=555 + 5 * s)).tz_localize("Asia/Kolkata")
                    rows.append((ts, o, max(o, px), min(o, px), px, 0))
                put_heavy = rng.random() < 0.3
                for e in _thursdays_after(d):
                    T = (e - pd.Timestamp(d)).days / 365
                    k0 = round(px / step) * step
                    for k in np.arange(k0 - 8 * step, k0 + 9 * step, step):
                        for inst in ("CE", "PE"):
                            p = float(G.bs_price(np.array([px]), np.array([float(k)]), np.array([T]),
                                                 np.array([iv]), np.array([inst == "CE"]))[0])
                            w = (3.0 if inst == "PE" else 1.0) if put_heavy else 1.0
                            bhav.setdefault(y, []).append({"date": d.date().isoformat(), "symbol": sym, "inst": inst,
                                                           "expiry": e.date().isoformat(), "strike": float(k),
                                                           "close": p, "settle": p, "oi": 1000.0 * w})
                _ = o0
            p5 = root / "india" / "bars" / "5m" / sym / f"{y}.parquet"
            p5.parent.mkdir(parents=True, exist_ok=True)
            pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"]).to_parquet(p5, index=False)
        for y, rows in bhav.items():
            pb = root / "india" / "fo_bhav" / f"{y}.parquet"
            pb.parent.mkdir(parents=True, exist_ok=True)
            old = pd.read_parquet(pb) if pb.exists() else None
            df = pd.DataFrame(rows)
            (pd.concat([old, df]) if old is not None else df).to_parquet(pb, index=False)


def test_rich_implied_vol_passes_fair_vol_fails(tmp_path):
    rich, fair = tmp_path / "rich", tmp_path / "fair"
    _store(rich, iv=0.30, daily_sd=0.007, seed=1)           # implied 30% vs realised ~11%
    _store(fair, iv=0.11, daily_sd=0.007, seed=2)           # implied ~= realised
    out = io.StringIO()
    rep = R.run(rich, mode="dev", out=out)
    s = rep["tests"]["sell_all"]
    assert s["verdict"]["pass"] and s["risk"]["dd_ok"], out.getvalue()
    assert not rep["tests"]["buy_short_gamma"]["verdict"]["pass"]
    assert rep["vrp"]["NIFTY"]["mean_iv"] == pytest.approx(0.30, abs=0.02)
    assert "config " + R.config_hash() in out.getvalue()
    rep2 = R.run(fair, mode="dev", out=io.StringIO())
    assert not rep2["tests"]["sell_all"]["verdict"]["pass"]
    with pytest.raises(SystemExit, match="confirm refused"):
        R.run(fair, mode="confirm", out=io.StringIO())

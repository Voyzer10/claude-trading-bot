"""The VPS scorer's pure-Python features and JSON trees must match the offline research pipeline exactly."""
from __future__ import annotations

import math

import numpy as np
import pytest

pd = pytest.importorskip("pandas")

from ml_data.pipeline import us_intraday_samples as S  # noqa: E402
from ml_shadow import event_h60 as E  # noqa: E402


def _bars(seed=0, days=("2024-03-04", "2024-03-05"), sym="AAA", holes=(7, 8, 40)):
    rng = np.random.default_rng(seed)
    rows = []
    for d in days:
        t0 = pd.Timestamp(f"{d} 09:30", tz="America/New_York")
        px = 50 * np.exp(np.cumsum(rng.normal(0, 0.003, 78)))
        for i in range(78):
            if i in holes:                                              # bars that never printed
                continue
            o = px[i] * (1 + rng.normal(0, 0.0005))
            rows.append({"symbol": sym, "ts_utc": (t0 + pd.Timedelta(minutes=5 * i)).tz_convert("UTC"),
                         "open": o, "high": max(o, px[i]) * 1.001, "low": min(o, px[i]) * 0.999, "close": px[i],
                         "volume": float(rng.integers(100, 5000)), "trade_count": float(rng.integers(5, 50)),
                         "vwap": (o + px[i]) / 2, "session": "regular"})
    return pd.DataFrame(rows)


def _alpaca(df):
    return [{"t": r.ts_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), "o": r.open, "h": r.high, "l": r.low, "c": r.close,
             "v": r.volume, "n": r.trade_count, "vw": r.vwap} for r in df.itertuples()]


def test_live_features_match_offline_samples():
    b = _bars()
    day1, day2 = pd.Timestamp("2024-03-04").date(), pd.Timestamp("2024-03-05").date()
    ctx_daily = {"prev_close_adj": 49.0, "adv20": 2e5, "d_vol20": 0.015, "d_mom20": 0.02, "d_rank_prev": np.nan}
    off = S.samples_from_bars(b, {("AAA", day2): ctx_daily}, horizon_min=60)
    off = off[off.date == day2].set_index("tod_min")
    o1 = pd.Timestamp("2024-03-04 09:30", tz="America/New_York").tz_convert("UTC").to_pydatetime()
    o2 = pd.Timestamp("2024-03-05 09:30", tz="America/New_York").tz_convert("UTC").to_pydatetime()
    g1 = E.day_grid(_alpaca(b[b.ts_utc.dt.tz_convert("America/New_York").dt.date == day1]), o1, 78)
    g2 = E.day_grid(_alpaca(b[b.ts_utc.dt.tz_convert("America/New_York").dt.date == day2]), o2, 78)
    ctx = dict(ctx_daily, spread_est=E.ar_spread(g1), prev_last_hour=E.last_hour(g1))
    checked = 0
    for t in S.DECISIONS_MIN:
        if t not in off.index:
            continue
        live = E.symbol_features(g2, t, ctx)
        for f in S.FEATURES_SYMBOL_V11:
            if f in ("d_rank_prev", "tod_min"):
                continue
            x, y = off.at[t, f], live[f]
            if y is None or (isinstance(y, float) and math.isnan(y)):
                assert np.isnan(x), (t, f, x, y)
            else:
                assert x == pytest.approx(y, rel=1e-4, abs=1e-6), (t, f, x, y)
            checked += 1
    assert checked > 150


def test_json_trees_match_sklearn():
    pytest.importorskip("sklearn")
    from sklearn.ensemble import HistGradientBoostingRegressor
    from ml_data.research.us_intraday_v1_2_freeze import export_hgb
    rng = np.random.default_rng(1)
    X = rng.normal(size=(3000, 5)).astype(np.float32)
    X[rng.random(X.shape) < 0.1] = np.nan
    y = np.nan_to_num(X[:, 0]) - 0.5 * np.nan_to_num(X[:, 3]) + rng.normal(0, 0.1, 3000)
    m = HistGradientBoostingRegressor(max_iter=50, random_state=0).fit(X, y)
    names = [f"f{i}" for i in range(5)]
    ens = E.TreeEnsemble(export_hgb(m, names))
    ref = m.predict(X[:500])
    mine = [ens.predict({n: (None if np.isnan(v) else float(v)) for n, v in zip(names, row)}) for row in X[:500]]
    assert np.max(np.abs(ref - np.array(mine))) < 1e-6

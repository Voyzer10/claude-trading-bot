"""Offline tests for intraday v1.1 (cost-aware conviction trades) on synthetic samples."""
from __future__ import annotations

import io

import numpy as np
import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("sklearn")

from ml_data.pipeline import us_intraday_samples as S  # noqa: E402
from ml_data.research import us_intraday_v1_1 as V  # noqa: E402


def _samples(signal, years=(2020, 2021, 2022, 2023), n_sym=40, seed=0, spread=4e-4):
    rng = np.random.default_rng(seed)
    days = list(pd.bdate_range(f"{years[0]}-01-02", f"{years[-1]}-12-29"))[::4]
    rows = []
    for d in days:
        for t in V.ROUND_TIMES:
            x = rng.normal(0, 1, n_sym)
            df = pd.DataFrame({c: rng.normal(0, 1, n_sym).astype("float32") for c in S.FEATURES_SYMBOL_V11})
            df["ret_30m"] = (x * 0.01).astype("float32")
            df["spread_est"] = np.float32(spread)
            df["tod_min"] = float(t)
            df["symbol"] = [f"S{i}" for i in range(n_sym)]
            df["date"] = d
            df["fwd"] = -signal * x + rng.normal(0, 0.004, n_sym)          # strong 30m reversal when signal > 0
            rows.append(df)
    return V.prepare(pd.concat(rows, ignore_index=True))


def _clf(s):
    from sklearn.ensemble import HistGradientBoostingClassifier
    return HistGradientBoostingClassifier(max_iter=40, random_state=s)


def test_cost_model():
    c = V.cost_per_side(np.array([4e-4, 0.0, np.nan, 0.004]))
    assert c == pytest.approx([3e-4, 1.5e-4, 3e-4, 2.1e-3])


def test_strong_signal_passes_and_thresholds_come_from_the_year_before():
    df = _samples(signal=0.006)
    pred, folds = V.walk_forward(df, [2022, 2023], k=5, max_train_rows=200_000, seed=1, factory=_clf, log=lambda s: None)
    assert [f["validation_year"] for f in folds] == [2021, 2022]
    s = V.summarize(*V.simulate_folds(pred, 5), k=5)
    assert s["daily_mean_bps"] > 0 and s["tstat_daily"] > 2
    assert V.verdict(s, [2022, 2023])["pass"]
    free = V.summarize(*V.simulate_folds(pred, 5, cost_mult=0.0), k=5)
    assert free["daily_mean_bps"] > s["daily_mean_bps"]                        # costs are charged


def test_noise_fails_or_stays_out():
    df = _samples(signal=0.0, seed=3)
    pred, folds = V.walk_forward(df, [2022, 2023], k=5, max_train_rows=200_000, seed=1, factory=_clf, log=lambda s: None)
    s = V.summarize(*V.simulate_folds(pred, 5), k=5)
    assert not V.verdict(s, [2022, 2023])["pass"]


def test_sample_builder_v11_features_and_previous_day_spread():
    rng = np.random.default_rng(0)
    frames = []
    for day in ("2024-03-04", "2024-03-05"):
        t0 = pd.Timestamp(f"{day} 09:30", tz="America/New_York")
        px = 50 * np.exp(np.cumsum(rng.normal(0, 0.002, 78)))
        frames.append(pd.DataFrame({"symbol": "AAA", "ts_utc": pd.DatetimeIndex([t0 + pd.Timedelta(minutes=5 * i)
                                                                                  for i in range(78)]).tz_convert("UTC"),
                                    "open": px, "high": px * 1.001, "low": px * 0.999, "close": px * 1.0004,
                                    "volume": 1000, "trade_count": 10, "vwap": px, "session": "regular"}))
    d = S.samples_from_bars(pd.concat(frames, ignore_index=True), {}, horizon_min=60)
    first, second = d[d.date == d.date.min()], d[d.date == d.date.max()]
    assert first["spread_est"].isna().all() and second["spread_est"].notna().all()   # only previous days are used
    assert np.isfinite(second["prev_last_hour"]).all()
    assert set(S.FEATURES_SYMBOL_V11) <= set(d.columns)

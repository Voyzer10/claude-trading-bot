"""Offline tests for intraday v1 (sample builder + walk-forward/evaluation) on synthetic data."""
from __future__ import annotations

import io
import json

import numpy as np
import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("sklearn")

from ml_data.pipeline import us_intraday_samples as S  # noqa: E402
from ml_data.research import us_intraday_v1 as V  # noqa: E402


def _bars(sym="AAA", day="2024-03-05", seed=0, n=78):
    rng = np.random.default_rng(seed)
    t0 = pd.Timestamp(f"{day} 09:30", tz="America/New_York")
    px = 50 * np.exp(np.cumsum(rng.normal(0, 0.002, n)))
    ts = [t0 + pd.Timedelta(minutes=5 * i) for i in range(n)]
    return pd.DataFrame({"symbol": sym, "ts_utc": pd.DatetimeIndex(ts).tz_convert("UTC"), "open": px * 0.999,
                         "high": px * 1.002, "low": px * 0.997, "close": px, "volume": 1000, "trade_count": 10,
                         "vwap": px, "session": "regular"})


def test_samples_use_only_closed_bars_and_label_next_open_to_horizon():
    b = _bars()
    d = S.samples_from_bars(b, {}, horizon_min=60)
    assert sorted(d["tod_min"].unique()) == list(S.DECISIONS_MIN)
    r = d[d.tod_min == 30].iloc[0]
    assert r["entry_px"] == pytest.approx(b["open"].iloc[6])                 # 10:00 bar open
    assert r["fwd"] == pytest.approx(b["close"].iloc[17] / b["open"].iloc[6] - 1)   # 10:55 bar close
    assert r["ret_open"] == pytest.approx(b["close"].iloc[5] / b["open"].iloc[0] - 1, rel=1e-5)
    b2 = b.copy()
    b2.loc[6:, ["open", "high", "low", "close", "vwap"]] *= 1.5             # change everything from 10:00 on
    d2 = S.samples_from_bars(b2, {}, horizon_min=60)
    r2 = d2[d2.tod_min == 30].iloc[0]
    for c in S.FEATURES_SYMBOL:
        x, y = r[c], r2[c]
        assert (np.isnan(x) and np.isnan(y)) or x == pytest.approx(y), c
    last = d[d.tod_min == 330].iloc[0]
    assert bool(last["exit_is_close"]) and last["fwd"] == pytest.approx(b["close"].iloc[77] / b["open"].iloc[66] - 1)


def test_early_close_day_stops_decisions():
    b = _bars(day="2024-11-29", n=42)                                         # Black Friday: 13:00 close
    d = S.samples_from_bars(b, {}, horizon_min=60)
    assert d["tod_min"].max() == 180 and bool(d[d.tod_min == 180]["exit_is_close"].iloc[0])


def _synthetic_samples(signal=0.002, years=(2022, 2023, 2024), n_sym=60, seed=1):
    rng = np.random.default_rng(seed)
    rows = []
    days = [d for d in pd.bdate_range(f"{years[0]}-01-03", f"{years[-1]}-12-29")][::3]
    for d in days:
        for t in S.DECISIONS_MIN:
            x = rng.normal(0, 1, n_sym)
            fwd = signal * -x + rng.normal(0, 0.01, n_sym)                   # planted 30m reversal
            df = pd.DataFrame({c: rng.normal(0, 1, n_sym).astype("float32") for c in S.FEATURES_SYMBOL})
            df["ret_30m"] = (x * 0.01).astype("float32")
            df["tod_min"] = float(t)
            df["symbol"] = [f"S{i}" for i in range(n_sym)]
            df["date"] = d
            df["fwd"] = fwd
            rows.append(df)
    return pd.concat(rows, ignore_index=True)


def test_walk_forward_finds_planted_signal_and_random_does_not():
    from sklearn.ensemble import HistGradientBoostingRegressor
    df = V.add_cross_sectional(_synthetic_samples())
    pred, folds = V.walk_forward(df, [2023, 2024], max_train_rows=500_000, seed=3, log=lambda s: None,
                                 model_factory=lambda s: HistGradientBoostingRegressor(max_iter=60, random_state=s))
    assert [f["test_year"] for f in folds] == [2023, 2024]
    assert all(pd.Timestamp(f["train_end"]) < pd.Timestamp(year=f["test_year"], month=1, day=1) for f in folds)
    m = V.evaluate(pred, "score_model", k=5)
    r = V.evaluate(pred, "score_random", k=5)
    rev = V.evaluate(pred, "neg_ret_30m", k=5)
    assert m["rank_ic_mean"] > 0.1 and rev["rank_ic_mean"] > 0.1 and abs(r["rank_ic_mean"]) < 0.03
    assert m["gross_bps_per_round"]["long_short"] > 5 * abs(r["gross_bps_per_round"]["long_short"])
    s0 = m["strategies"]["cost_0bps"]["long_short"]["ann_return"]
    s6 = m["strategies"]["cost_6bps"]["long_short"]["ann_return"]
    assert s0 > s6                                                            # costs are charged


def test_confirm_runs_are_logged_and_counted(tmp_path, monkeypatch):
    root = tmp_path / "store"
    od = root / "derived" / "intraday_samples_v1"
    od.mkdir(parents=True)
    _synthetic_samples(years=(2023, 2024, 2025), n_sym=40).to_parquet(od / "2023-01-01.parquet")
    from sklearn.ensemble import HistGradientBoostingRegressor
    monkeypatch.setattr(V, "default_model", lambda s: HistGradientBoostingRegressor(max_iter=20, random_state=s))
    V.run(root, mode="confirm", k=5, cost_bps=3, max_train_rows=200_000, seed=1, mlflow_uri=None, out=io.StringIO())
    rep = V.run(root, mode="confirm", k=6, cost_bps=3, max_train_rows=200_000, seed=1, mlflow_uri=None,
                out=io.StringIO())
    assert rep["confirm_configs_seen"] == 2
    assert "Confirm runs with different configs so far: 2" in V._md(rep)


def test_all_nan_feature_in_a_training_window_is_left_out():
    from sklearn.ensemble import HistGradientBoostingRegressor
    df = V.add_cross_sectional(_synthetic_samples(years=(2022, 2023)))
    df.loc[df["date"] < pd.Timestamp("2023-01-01"), "d_rank_prev"] = np.nan   # only exists later, like the real score
    pred, folds = V.walk_forward(df, [2023], max_train_rows=200_000, seed=1, log=lambda s: None,
                                 model_factory=lambda s: HistGradientBoostingRegressor(max_iter=20, random_state=s))
    assert folds[0]["features_dropped"] == ["d_rank_prev"] and pred["score_model"].notna().all()

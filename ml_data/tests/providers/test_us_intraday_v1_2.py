"""Offline tests for intraday v1.2 (event days) on synthetic samples."""
from __future__ import annotations

import numpy as np
import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("sklearn")

from ml_data.pipeline import us_intraday_samples as S  # noqa: E402
from ml_data.research import us_intraday_v1_2 as V  # noqa: E402


def _samples(signal, years=(2020, 2021, 2022, 2023), n_sym=40, seed=0):
    """Every 4th name gaps 4% each day (an event); on events the close-to-close drift follows the gap if signal>0."""
    rng = np.random.default_rng(seed)
    days = list(pd.bdate_range(f"{years[0]}-01-02", f"{years[-1]}-12-29"))[::5]
    rows = []
    for d in days:
        gap = rng.choice([-1, 1], n_sym) * np.where(np.arange(n_sym) % 4 == 0, 0.04, 0.002)
        for t in S.DECISIONS_MIN:
            df = pd.DataFrame({c: rng.normal(0, 1, n_sym).astype("float32") for c in S.FEATURES_SYMBOL_V11})
            df["gap"] = gap.astype("float32")
            df["rel_vol"] = np.float32(1.0)
            df["spread_est"] = np.float32(4e-4)
            df["tod_min"] = float(t)
            df["symbol"] = [f"S{i}" for i in range(n_sym)]
            df["date"] = d
            df["fwd"] = signal * np.sign(gap) * 0.5 + rng.normal(0, 0.006, n_sym)
            df["fwd_close"] = signal * np.sign(gap) * 3 + rng.normal(0, 0.01, n_sym)
            rows.append(df)
    return V.flag_events(pd.concat(rows, ignore_index=True))


def _reg(s):
    from sklearn.ensemble import HistGradientBoostingRegressor
    return HistGradientBoostingRegressor(max_iter=40, random_state=s)


def test_only_event_names_are_kept():
    df = _samples(0.0, years=(2023,))
    assert set(df["symbol"].unique()) == {f"S{i}" for i in range(0, 40, 4)}
    assert (df["abs_gap"] >= V.GAP_EVENT).all()


def test_to_close_signal_passes_and_margin_comes_from_the_year_before():
    df = _samples(0.004)
    pred, folds = V.walk_forward(df, [2022, 2023], "to_close", k=5, max_train_rows=200_000, seed=1, factory=_reg,
                                 log=lambda s: None)
    assert [f["validation_year"] for f in folds] == [2021, 2022] and all(f["margin"] is not None for f in folds)
    s = V.summarize(*V.score_folds(pred, "to_close", 5), k=5)
    assert V.verdict(s, [2022, 2023])["pass"]
    free = V.summarize(*V.score_folds(pred, "to_close", 5, cost_mult=0.0), k=5)
    assert free["daily_mean_bps"] > s["daily_mean_bps"]
    assert V.baselines(pred, "to_close", 5)["gap_continuation"]["daily_mean_bps"] > 0


def test_noise_fails():
    df = _samples(0.0, seed=4)
    pred, _ = V.walk_forward(df, [2022, 2023], "h60", k=5, max_train_rows=200_000, seed=1, factory=_reg,
                             log=lambda s: None)
    s = V.summarize(*V.score_folds(pred, "h60", 5), k=5)
    assert not V.verdict(s, [2022, 2023])["pass"]


def test_cost_sensitivity_rows_use_the_same_trades():
    df = _samples(0.004, years=(2022, 2023))
    df["pred"] = df["fwd"]
    a = V.simulate(df, label="fwd", rounds=(30,), margin=2.0, k=5)
    b = V.simulate(df, label="fwd", rounds=(30,), margin=2.0, k=5, cost_mult=0.0)
    assert a[1] == b[1] and (b[0] >= a[0] - 1e-12).all()

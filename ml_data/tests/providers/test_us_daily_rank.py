"""Offline tests for ml_data.research.us_daily_rank on a synthetic panel with a planted signal."""
from __future__ import annotations

import io

import numpy as np
import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("sklearn")

from ml_data.research import us_daily_rank as R  # noqa: E402


def _panel(n_sym=60, start="2021-01-04", end="2025-12-31", seed=0, signal=0.004):
    rng = np.random.default_rng(seed)
    days = pd.bdate_range(start, end)
    rows = []
    for i in range(n_sym):
        sym = f"S{chr(65 + i // 26)}{chr(65 + i % 26)}"
        q = rng.normal(0, 1, len(days))            # persistent per-day "quality": tomorrow's return follows today's
        ret = np.r_[0.0, signal * q[:-1]] + rng.normal(0, 0.02, len(days))
        close = 20 * np.exp(np.cumsum(ret))
        openp = np.r_[20.0, close[:-1]] * np.exp(rng.normal(0, 0.002, len(days)))   # opens near the prior close
        rows.append(pd.DataFrame({"symbol": sym, "date": days.date, "segment": 1, "open": openp, "close": close,
                                  "volume": 200_000, "adj_factor": 1.0, "ret_1d": np.r_[np.nan, np.expm1(ret[1:])],
                                  "instrument_hint": "common_or_fund", "etf_hint": False, "tradable_v1": True,
                                  "q": q}))
    return pd.concat(rows, ignore_index=True)


def test_features_are_point_in_time_and_label_is_next_open_to_close():
    df = _panel(n_sym=3, start="2024-01-02", end="2024-12-31").drop(columns=["q"])
    df["date"] = pd.to_datetime(df["date"])
    feat = R.build_features(df.sort_values(["symbol", "segment", "date"]).reset_index(drop=True), horizon=5)
    a = df[df.symbol == "SAA"].reset_index(drop=True)
    fa = feat[feat.symbol == "SAA"].set_index("date")
    t = a.loc[100, "date"]
    assert fa.loc[t, "fwd"] == pytest.approx(a.loc[105, "close"] / a.loc[101, "open"] - 1, rel=1e-5)
    assert fa.loc[t, "mom_5"] == pytest.approx(np.log(a.loc[100, "close"] / a.loc[95, "close"]), rel=1e-5)
    # changing the future must not change today's features
    b = df.copy()
    b.loc[(b.symbol == "SAA") & (b.date > t), ["close", "open", "ret_1d"]] *= 3
    fb = R.build_features(b.sort_values(["symbol", "segment", "date"]).reset_index(drop=True), horizon=5)
    fb = fb[fb.symbol == "SAA"].set_index("date")
    for c in R.FEATURES:
        x, y = fa.loc[t, c], fb.loc[t, c]
        assert (np.isnan(x) and np.isnan(y)) or x == pytest.approx(y), c


def test_dedupe_drops_shorter_duplicate():
    df = _panel(n_sym=2, start="2024-01-02", end="2024-06-28").drop(columns=["q"])
    clone = df[df.symbol == "SAA"].iloc[10:].assign(symbol="ZZZZ")
    out, info = R.dedupe_symbols(pd.concat([df, clone], ignore_index=True))
    assert info and info[0]["dropped"] == "ZZZZ" and "ZZZZ" not in set(out.symbol)


def test_walk_forward_has_no_train_test_overlap_and_finds_planted_signal(tmp_path):
    from sklearn.ensemble import HistGradientBoostingRegressor
    df = _panel()
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values(["symbol", "segment", "date"]).reset_index(drop=True)
    feat = R.build_features(df.drop(columns=["q"]), horizon=1)
    # make the planted signal visible to the model as a feature (stand-in for a real predictive feature)
    feat = feat.merge(df[["symbol", "date", "q"]], on=["symbol", "date"])
    feat["rev_1"] = feat["q"].astype("float32")
    logs = []
    pred, folds = R.walk_forward(feat, [2024, 2025], horizon=1, max_train_rows=200_000, log=logs.append,
                                 model_factory=lambda s: HistGradientBoostingRegressor(max_iter=60, random_state=s))
    assert [f["test_year"] for f in folds] == [2024, 2025]
    for f in folds:
        assert pd.Timestamp(f["train_end"]) < pd.Timestamp(year=f["test_year"], month=1, day=1)
    m = R.evaluate(pred, "score_model", horizon=1, top_n=5, cost_bps=10)
    r = R.evaluate(pred, "score_random", horizon=1, top_n=5, cost_bps=10)
    assert m["rank_ic_mean"] > 0.1 and abs(r["rank_ic_mean"]) < 0.05
    assert m["portfolio"]["ann_return_gross"] > r["portfolio"]["ann_return_gross"]


def test_cli_refuses_holdout_years(tmp_path):
    with pytest.raises(SystemExit):
        R.main(["--root", str(tmp_path), "--test-years", "2025-2026"], stdout=io.StringIO())

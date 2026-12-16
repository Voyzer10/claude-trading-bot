"""Offline tests for ml_data.research.etf_intraday_v1 (synthetic ETF bars and samples)."""
from __future__ import annotations

import io
import json

import numpy as np
import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("sklearn")

from ml_data.pipeline import us_intraday_samples as S  # noqa: E402
from ml_data.research import etf_intraday_v1 as E  # noqa: E402


def _store(tmp_path, days=("2024-03-04", "2024-03-05", "2024-03-06")):
    root = tmp_path / "store"
    etf = root / "etf"
    rng = np.random.default_rng(0)
    rows = []
    for sym in ("SPY", "QQQ"):
        for d in days:
            t0 = pd.Timestamp(f"{d} 09:30", tz="America/New_York")
            px = 400 * np.exp(np.cumsum(rng.normal(0, 0.001, 78)))
            for i in range(78):
                rows.append({"symbol": sym, "ts_utc": (t0 + pd.Timedelta(minutes=5 * i)).tz_convert("UTC"),
                             "open": px[i], "high": px[i] * 1.0005, "low": px[i] * 0.9995, "close": px[i],
                             "volume": 1e5, "trade_count": 100.0, "vwap": px[i], "session": "regular"})
    p = etf / "bars" / "5m" / "year=2024" / "c1.parquet"
    p.parent.mkdir(parents=True)
    pd.DataFrame(rows).to_parquet(p)
    (etf / "manifests" / "5m").mkdir(parents=True)
    (etf / "manifests" / "5m" / "c1.json").write_text(json.dumps({"files": {"parquet": {"path": "bars/5m/year=2024/c1.parquet"}}}))
    (etf / "plans").mkdir()
    (etf / "plans" / "5m_x.json").write_text(json.dumps({"plan_sha256": "x" * 64, "chunks": [{"chunk_id": "c1"}]}))
    sd = root / "derived" / S.SAMPLES_DIR
    sd.mkdir(parents=True)
    st = []
    for d in days:
        for t in S.DECISIONS_MIN:
            st.append(pd.DataFrame({"date": pd.Timestamp(d).date(), "tod_min": np.float32(t),
                                    "ret_open": rng.normal(0, 0.01, 50), "dist_vwap": rng.normal(0, 0.01, 50),
                                    "rel_vol": rng.random(50), "ret_30m": rng.normal(0, 0.01, 50)}))
    pd.concat(st).to_parquet(sd / "2024-01-01.parquet")
    return root


def test_samples_have_last_half_hour_breadth_and_first30(tmp_path):
    df, codes = E.build_samples(_store(tmp_path), log=lambda s: None)
    assert set(codes) == {"QQQ", "SPY"} and 360 in set(df["tod_min"])
    last = df[(df.tod_min == 360) & (df.date == pd.Timestamp("2024-03-05"))]
    assert last["b_frac_up"].notna().all()                          # 15:30 uses the 15:00 breadth (as-of)
    assert last["r_first30"].notna().all() and last["gap"].notna().all()
    assert last["fwd_close"].notna().all() and (df["cost_side"] >= E.COST_FLOOR).all()


def _synthetic(signal, years=(2020, 2021, 2022, 2023), seed=0):
    rng = np.random.default_rng(seed)
    rows = []
    for d in pd.bdate_range(f"{years[0]}-01-02", f"{years[-1]}-12-29"):
        r1 = rng.normal(0, 0.01)
        for sym in E.INDEX_ETFS:
            df = {c: np.float32(rng.normal()) for c in E.FEATURES}
            df.update(symbol=sym, date=d, tod_min=360.0, r_first30=np.float32(r1), cost_side=np.float32(1e-4),
                      fwd_close=signal * np.sign(r1) + rng.normal(0, 0.002), fwd=np.nan, ret_30m=0.0, ret_open=0.0)
            rows.append(df)
    return pd.DataFrame(rows)


def _reg(s):
    from sklearn.ensemble import HistGradientBoostingRegressor
    return HistGradientBoostingRegressor(max_iter=30, random_state=s)


def test_last30_planted_signal_passes_and_noise_fails():
    good = _synthetic(0.002)
    pred, folds = E.walk_forward(good, [2022, 2023], "last30", seed=1, factory=_reg, log=lambda s: None)
    s = E.V.summarize(*E.score(pred, "last30"), k=4)
    assert E.V.verdict(s, [2022, 2023])["pass"] and all(f["margin"] is not None for f in folds)
    assert E.baselines(pred, "last30", 1)["classic_first30_momentum"]["daily_mean_bps"] > 0
    noise = _synthetic(0.0, seed=5)
    pn, _ = E.walk_forward(noise, [2022, 2023], "last30", seed=1, factory=_reg, log=lambda s: None)
    assert not E.V.verdict(E.V.summarize(*E.score(pn, "last30"), k=4), [2022, 2023])["pass"]

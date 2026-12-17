"""Offline tests for ml_data.research.futures_v2 (synthetic sparse 1-minute futures bars)."""
from __future__ import annotations

import io

import numpy as np
import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")

from ml_data.research import futures_v2 as F  # noqa: E402

MIN = 60 * 10**9


def _ns(day, hhmm):
    return pd.Timestamp(f"{day} {hhmm}", tz="America/New_York").tz_convert("UTC").value


def test_close_and_open_at_are_causal_and_stale_aware():
    starts = np.array([_ns("2021-03-01", "08:29"), _ns("2021-03-01", "08:34"), _ns("2021-03-01", "08:35")])
    b = F.Bars(starts, np.array([10.0, 11.0, 12.0]), np.array([10.5, 11.5, 12.5]), np.array([1, 1, 2]))
    c, i = b.close_at(np.array([_ns("2021-03-01", "08:30"), _ns("2021-03-01", "08:35"), _ns("2021-03-01", "08:45")]))
    assert c[0] == 10.5 and c[1] == 11.5 and np.isnan(c[2]) and i[2] == -1      # 08:45: last bar ended 08:36 > 5m stale? no
    o, io_ = b.open_at(np.array([_ns("2021-03-01", "08:35")]))
    assert o[0] == 12.0 and io_[0] == 2


def test_cost_side_micro_es():
    # MES: half a tick (0.25 x $5 / 2) + $0.85 on 5 x 4000
    assert F.cost_side("ES", 4000.0)[()] == pytest.approx((0.625 + 0.85) / 20000)
    assert F.cost_side("ES", 4000.0, 1.0)[()] > F.cost_side("ES", 4000.0)[()]


def _store(days, rng, edge=0.0, roll_day=None):
    """Sparse bars around 03:00 / 08:30 / 09:30 for ES, NQ, ZN, 6E, GC; planted 08:30 momentum = edge x move."""
    out = {}
    for r in ("ES", "NQ", "ZN", "6E", "GC"):
        starts, o, c, iid = [], [], [], []
        px = {"ES": 4000.0, "NQ": 13000.0, "ZN": 120.0, "6E": 1.1, "GC": 1800.0}[r]
        for d in days:
            ds = d.strftime("%Y-%m-%d")
            m830 = rng.normal(0, 0.002)
            m300 = rng.normal(0, 0.001)
            path = [("02:59", px), ("03:29", px * (1 + m300)), ("03:30", px * (1 + m300)),
                    ("08:29", px), ("08:34", px * (1 + m830)), ("08:35", px * (1 + m830)),
                    ("09:29", px * (1 + m830) * (1 + edge * m830 + rng.normal(0, 0.0005))), ("09:30", px)]
            for hhmm, p in path:
                starts.append(_ns(ds, hhmm))
                o.append(p)
                c.append(p)
                iid.append(2 if (roll_day is not None and d == roll_day and hhmm >= "09:29") else 1)
        out[r] = F.Bars(np.array(starts), np.array(o), np.array(c), np.array(iid))
    return out


def test_macro_830_planted_momentum_passes_noise_fails_and_rolls_are_dropped():
    days = pd.bdate_range("2016-01-04", "2023-12-29")
    bars = _store(days, np.random.default_rng(0), edge=1.0)
    c = F.event_candidates(bars, days, F.MACRO)
    assert set(c["root"]) == {"ES", "NQ", "ZN"} and c["z"].notna().all()
    sel, chosen = F.threshold_walk_forward(c, days, F.DEV_YEARS, F.MACRO["ks"])
    r = F.evaluate(sel, days, F.DEV_YEARS)
    assert r["verdict"]["pass"] and r["gross_bps_per_trade"] > 0
    assert all(chosen[y]["k"] is not None for y in F.DEV_YEARS)
    assert sel.groupby("date").size().max() <= F.MAX_TRADES_DAY
    noise = _store(days, np.random.default_rng(1), edge=0.0)
    sel, _ = F.threshold_walk_forward(F.event_candidates(noise, days, F.MACRO), days, F.DEV_YEARS, F.MACRO["ks"])
    assert not F.evaluate(sel, days, F.DEV_YEARS)["verdict"]["pass"]
    roll = pd.Timestamp("2020-06-15")
    rb = _store(days, np.random.default_rng(0), edge=1.0, roll_day=roll)
    assert roll not in set(F.event_candidates(rb, days, F.MACRO)["date"])


def test_xa_samples_and_model_run_with_a_stub_factory():
    days = pd.bdate_range("2016-01-04", "2018-12-31")
    rng = np.random.default_rng(3)
    bars = {}
    for r in F.ROOTS:
        starts = []
        for d in days:
            ds = d.strftime("%Y-%m-%d")
            starts += [_ns(ds, f"{h:02d}:{m:02d}") for h in range(9, 17) for m in range(0, 60, 5)]
            starts.append(_ns((d - pd.Timedelta(days=1)).strftime("%Y-%m-%d"), "15:59"))
        starts = np.array(sorted(set(starts)))
        px = 100 * np.exp(np.cumsum(rng.normal(0, 0.0005, len(starts))))
        bars[r] = F.Bars(starts, px, px, np.ones(len(starts), dtype=np.int64))
    s = F.xa_samples(bars, days)
    feats = F.xa_features(s)
    assert len(feats) == 2 + 8 * 6 and {"ES_r5", "6E_ron", "GC_rday"} <= set(feats)
    assert set(s["root"]) == {"ES", "NQ"} and len(s) == len(days) * len(F.XA_TIMES) * 2

    class Stub:
        def fit(self, X, y):
            self.m = float(np.mean(y))

        def predict(self, X):
            return np.full(len(X), 1.0)                      # always long, huge prediction
    tr, folds = F.cross_asset(bars, days, (2018,), log=lambda m: None, factory=lambda seed: Stub())
    assert 2018 in folds
    if len(tr):
        assert tr.groupby("date").size().max() <= 12 and (tr["side"] == 1).all()


def test_holdout_refused(tmp_path):
    with pytest.raises(SystemExit, match="holdout"):
        F.load_bars(tmp_path, ("ES",), (2025, 2026))
    with pytest.raises(SystemExit, match="confirm refused"):
        F.run(tmp_path, mode="confirm", out=io.StringIO())

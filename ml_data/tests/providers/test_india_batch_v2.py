"""Offline tests for ml_data.research.india_batch_v2 (synthetic 5-minute index bars)."""
from __future__ import annotations

import io

import numpy as np
import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")

from ml_data.research import india_batch_v2 as B  # noqa: E402
from ml_data.research import india_index_v1 as V1  # noqa: E402


def _store(root, years, rng, overnight_drift=0.0):
    for sym, px0 in (("NIFTY", 10000.0), ("BANKNIFTY", 25000.0)):
        px = px0
        for y in years:
            rows = []
            for d in pd.bdate_range(f"{y}-01-01", f"{y}-12-31"):
                px *= 1 + overnight_drift + rng.normal(0, 0.004)
                for s in range(V1.SLOTS):
                    o = px
                    px *= 1 + rng.normal(0, 0.0008)
                    ts = (pd.Timestamp(d) + pd.Timedelta(minutes=555 + 5 * s)).tz_localize("Asia/Kolkata")
                    rows.append((ts, o, max(o, px), min(o, px), px, 0))
            p = root / "india" / "bars" / "5m" / sym / f"{y}.parquet"
            p.parent.mkdir(parents=True, exist_ok=True)
            pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"]).to_parquet(p, index=False)


def _grid(closes, start="2020-01-01"):
    days = pd.bdate_range(start, periods=len(closes))
    o = np.repeat(np.array(closes, float)[:, None], V1.SLOTS, axis=1)
    return V1.Grid(days, o, o.copy(), o.copy(), o.copy())


def test_holiday_eve():
    days = pd.DatetimeIndex(["2021-03-26", "2021-03-30", "2021-03-31", "2021-04-01", "2021-04-05"])
    # 29 Mar (Mon) holiday -> 26 Mar is an eve; 2 Apr (Fri) holiday -> 1 Apr is an eve; last day unknown
    assert list(B.holiday_eve(days)) == [True, False, False, True, False]


def test_trend_costs_roll_and_carry():
    g = _grid([100.0] * 25 + [110.0] * 30)            # flat (close == SMA -> short), then above SMA(20) -> long
    rows = B.trend({"NIFTY": g}, 20)
    rt = float(V1.round_trip_cost("NIFTY", 100.0))
    assert rows[0]["side"] == -1 and rows[0]["cost"] >= rt / 2 - 3 * B.carry_per_day()   # from flat: half a trip
    flip = next(r for r in rows if r["side"] == 1)
    assert flip["cost"] >= float(V1.round_trip_cost("NIFTY", 110.0)) * 0.99                # short -> long: one trip
    longs = [r for r in rows if r["side"] == 1][1:]
    plain = [r for r in longs if r["cost"] < rt / 2]
    assert plain and all(r["cost"] > 0 for r in plain)                                    # carry paid when long
    assert any(r["cost"] > rt * 0.9 for r in longs)                                       # roll at a month change
    shorts = [r for r in rows if r["side"] == -1][1:]
    assert any(r["cost"] < 0 for r in shorts)                                             # short earns carry


def test_overnight_pays_cost_and_carry():
    g = _grid([100.0, 101.0, 102.0])
    rows = B.overnight({"NIFTY": g})
    assert len(rows) == 2 and all(r["side"] == 1 for r in rows)
    assert rows[0]["cost"] > float(V1.round_trip_cost("NIFTY", 100.0))


def test_planted_overnight_drift_passes_noise_fails_confirm_gated(tmp_path):
    years = list(range(2015, 2024))
    _store(tmp_path, years, np.random.default_rng(3), overnight_drift=0.0025)
    out = io.StringIO()
    rep = B.run(tmp_path, mode="dev", out=out)
    assert set(rep["strategies"]) == set(B.STRATEGIES)
    assert rep["strategies"]["overnight"]["verdict"]["pass"], out.getvalue()
    assert "config " + B.config_hash() in out.getvalue()
    assert rep["strategies"]["overnight"]["profit_factor"] > 1

    noise = tmp_path / "noise"
    _store(noise, years, np.random.default_rng(4))
    rep2 = B.run(noise, mode="dev", out=io.StringIO(), strategies=["overnight", "pre_holiday", "expiry_cont"])
    assert not any(s["verdict"]["pass"] for s in rep2["strategies"].values())
    with pytest.raises(SystemExit, match="confirm refused"):
        B.run(noise, mode="confirm", out=io.StringIO())


def test_t_bar_is_stricter_than_v1():
    s = {"daily_mean_bps": 1.0, "tstat_daily": 2.8, "trades": 10, "by_year_mean_bps": {y: 1.0 for y in B.DEV_YEARS}}
    assert not B.verdict(s, B.DEV_YEARS)["pass"] and V1.verdict(s, B.DEV_YEARS)["pass"]

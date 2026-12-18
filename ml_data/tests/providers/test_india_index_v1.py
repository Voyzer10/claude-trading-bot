"""Offline tests for ml_data.research.india_index_v1 (synthetic 5-minute index bars)."""
from __future__ import annotations

import io
import json
from datetime import date

import numpy as np
import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")

from ml_data.research import india_index_v1 as I  # noqa: E402


def _write_store(root, years, rng, gap_edge=0.0):
    """Random-walk 5m bars; with gap_edge > 0 the day's 09:20->15:20 move reverses the overnight gap."""
    for sym, px0 in (("NIFTY", 10000.0), ("BANKNIFTY", 25000.0)):
        px = px0
        for y in years:
            rows = []
            for d in pd.bdate_range(f"{y}-01-01", f"{y}-12-31"):
                gap = rng.normal(0, 0.004)
                px *= 1 + gap
                drift = -gap_edge * gap / 72
                for s in range(I.SLOTS):
                    o = px
                    px *= 1 + drift + rng.normal(0, 0.0008)
                    ts = pd.Timestamp(d) + pd.Timedelta(minutes=9 * 60 + 15 + 5 * s)
                    rows.append((ts.tz_localize("Asia/Kolkata"), o, max(o, px) * 1.0002, min(o, px) * 0.9998, px, 0))
            p = root / "india" / "bars" / "5m" / sym / f"{y}.parquet"
            p.parent.mkdir(parents=True, exist_ok=True)
            pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"]).to_parquet(p, index=False)


def test_cost_is_about_seven_bps_and_dominated_by_stt():
    c = float(I.round_trip_cost("NIFTY", 25000.0))
    assert 6.5e-4 < c < 7.5e-4
    assert I.STT_SELL / c > 0.7


def test_slots_and_grid_drop_short_sessions(tmp_path):
    assert I.slot_of(9, 15) == 0 and I.slot_of(15, 20) == I.EXIT_SLOT and I.slot_of(13, 0) == I.EXPIRY_SLOT
    ts = [pd.Timestamp("2020-01-02 09:15", tz="Asia/Kolkata") + pd.Timedelta(minutes=5 * i) for i in range(75)]
    ts += [pd.Timestamp("2020-11-14 18:15", tz="Asia/Kolkata") + pd.Timedelta(minutes=5 * i) for i in range(12)]
    df = pd.DataFrame({"ts": ts, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0})
    g = I.to_grid(df)
    assert list(g.days) == [pd.Timestamp("2020-01-02")] and g.o.shape == (1, 75)


def test_holdout_refused():
    df = pd.DataFrame({"ts": [pd.Timestamp("2026-01-02 09:15", tz="Asia/Kolkata")], "open": 1.0, "high": 1.0,
                       "low": 1.0, "close": 1.0})
    with pytest.raises(SystemExit):
        I.to_grid(df)
    with pytest.raises(SystemExit):
        I.load(__import__("pathlib").Path("."), [2025, 2026])


def test_expiry_calendar_rules_and_holiday_shift():
    nifty = I.scheduled_expiries("NIFTY", date(2019, 1, 1), date(2019, 2, 28))
    assert date(2019, 1, 31) in nifty and date(2019, 2, 7) not in nifty and date(2019, 2, 14) in nifty
    assert date(2025, 9, 2) in I.scheduled_expiries("NIFTY", date(2025, 9, 1), date(2025, 9, 7))      # Tuesday
    bn = I.scheduled_expiries("BANKNIFTY", date(2023, 8, 28), date(2023, 9, 10))
    assert bn == [date(2023, 8, 31), date(2023, 9, 6)]                                              # Thu -> Wed
    days = pd.DatetimeIndex([d for d in pd.bdate_range("2021-03-22", "2021-04-02") if d != pd.Timestamp("2021-03-25")])
    m = I.expiry_mask("NIFTY", days)
    assert list(days[m]) == [pd.Timestamp("2021-03-24"), pd.Timestamp("2021-04-01")]               # holiday -> Wed


def test_walk_forward_no_positive_param_means_no_trades():
    days = pd.bdate_range("2015-01-01", "2016-12-31")
    t = I.frame([{"sym": "NIFTY", "date": d, "side": 1, "entry_slot": 1, "strength": 1.0, "param": 1.0,
                  "ret": 0.0001, "cost": 0.0007} for d in days])
    sel, chosen = I.walk_forward({1.0: t}, days, [2016])
    assert sel.empty and chosen[2016]["param"] is None


def test_planted_gap_fade_passes_noise_fails_and_confirm_gated(tmp_path):
    years = list(range(2015, 2024))
    _write_store(tmp_path, years, np.random.default_rng(1), gap_edge=0.6)
    out = io.StringIO()
    rep = I.run(tmp_path, mode="dev", out=out, strategies=["gap", "orb", "expiry_fade"])
    g = rep["strategies"]["gap"]
    assert g["verdict"]["pass"], out.getvalue()
    assert all(c["param"] and c["param"].startswith("fade") for c in g["params"].values())
    assert g["long_short_gross_bps"]
    assert "coin_flip" in g and g["coin_flip"]["tstat_daily"] < g["main"]["tstat_daily"]
    assert "config " + I.config_hash() in out.getvalue()

    noise = tmp_path / "noise"
    _write_store(noise, years, np.random.default_rng(2), gap_edge=0.0)
    rep2 = I.run(noise, mode="dev", out=io.StringIO())
    assert not any(s["verdict"]["pass"] for s in rep2["strategies"].values())
    with pytest.raises(SystemExit, match="confirm refused"):
        I.run(noise, mode="confirm", out=io.StringIO())
    saved = json.loads(next((tmp_path / "derived" / "models" / "india_index_v1").glob("*/report.json")).read_text())
    assert saved["config_hash"] == I.config_hash()

"""Offline tests for ml_data.research.india_gex_levels_v1 (walls, flip, wall fade, end to end)."""
from __future__ import annotations

import io

import numpy as np
import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")
pytest.importorskip("scipy")

from ml_data.research import india_gex_levels_v1 as L  # noqa: E402
from ml_data.research import india_gex_v1 as G  # noqa: E402
from ml_data.research import india_index_v1 as V1  # noqa: E402


def _chain(date, S, call_oi, put_oi, step=50, sym="NIFTY"):
    rows = []
    exp = (pd.Timestamp(date) + pd.Timedelta(days=7)).date().isoformat()
    for k in np.arange(round(S / step) * step - 10 * step, round(S / step) * step + 11 * step, step):
        for inst, oi in (("CE", call_oi(k)), ("PE", put_oi(k))):
            p = float(G.bs_price(np.array([S]), np.array([float(k)]), np.array([7 / 365]), np.array([0.15]),
                                 np.array([inst == "CE"]))[0])
            rows.append({"date": pd.Timestamp(date).date().isoformat(), "symbol": sym, "inst": inst, "expiry": exp,
                         "strike": float(k), "close": p, "settle": p, "oi": float(oi)})
    return rows


def test_walls_and_flip_from_one_chain():
    S = 10000.0
    df = pd.DataFrame(_chain("2020-01-02", S, lambda k: 50000 if k == 10200 else 1000,
                             lambda k: 60000 if k == 9800 else 1000))
    lv = L.levels(df, {"NIFTY": pd.Series([S], index=pd.DatetimeIndex(["2020-01-02"]))})["NIFTY"]
    v = lv[pd.Timestamp("2020-01-02")]
    assert v["cw"] == 10200 and v["pw"] == 9800
    assert np.isfinite(v["flip"]) and 9800 < v["flip"] < 10200     # put gamma below, call gamma above: flip between


def test_levels_apply_to_the_next_session_only():
    d1, d2 = pd.Timestamp("2020-01-02"), pd.Timestamp("2020-01-03")
    s = L.for_sessions({d1: {"cw": 1.0}}, [d1, d2])
    assert d1 not in s and s[d2]["cw"] == 1.0


def _grid(path):
    """One day of 75 bars following `path` (a function slot -> price)."""
    px = np.array([path(s) for s in range(V1.SLOTS + 1)], float)
    o, c = px[:-1], px[1:]
    h, l_ = np.maximum(o, c) + 0.5, np.minimum(o, c) - 0.5
    days = pd.DatetimeIndex(["2020-01-03"])
    return V1.Grid(days, o[None], h[None], l_[None], c[None])


def test_wall_fade_profit_and_stop():
    lv = {"NIFTY": {pd.Timestamp("2020-01-03"): {"cw": 10050.0, "pw": 9900.0, "flip": np.nan}}}
    rejects = _grid(lambda s: 10000 + 5 * s if s <= 10 else 10050 - 3 * (s - 10))
    rows = L.wall_fade({"NIFTY": rejects}, lv)
    assert len(rows) == 1 and rows[0]["side"] == -1 and rows[0]["ret"] > 0 and rows[0]["param"] == "time"
    breaks = _grid(lambda s: 10000 + 5 * s)
    rows = L.wall_fade({"NIFTY": breaks}, lv)
    assert rows[0]["param"] == "stop" and rows[0]["ret"] == pytest.approx(-L.STOP_PCT, rel=0.05)


def test_wall_touch_stats_counts_reject():
    lv = {"NIFTY": {pd.Timestamp("2020-01-03"): {"cw": 10050.0, "pw": np.nan, "flip": np.nan}}}
    g = _grid(lambda s: 10000 + 5 * s if s <= 12 else 10060 - 4 * (s - 12))
    w = L.wall_touch_stats({"NIFTY": g}, lv, [2020])["NIFTY"]
    assert w["call_wall"]["n"] == 1 and w["call_wall"]["reject"] == 1.0


def test_end_to_end_noise_fails_and_confirm_gated(tmp_path):
    rng = np.random.default_rng(4)
    bh = {}
    for sym, px0, step in (("NIFTY", 10000.0, 50), ("BANKNIFTY", 25000.0, 100)):
        px = px0
        for y in range(2015, 2024):
            rows = []
            for d in pd.bdate_range(f"{y}-01-01", f"{y}-12-31"):
                px *= 1 + rng.normal(0, 0.004)
                for s in range(V1.SLOTS):
                    o = px
                    px *= 1 + rng.normal(0, 0.0008)
                    ts = (pd.Timestamp(d) + pd.Timedelta(minutes=555 + 5 * s)).tz_localize("Asia/Kolkata")
                    rows.append((ts, o, max(o, px), min(o, px), px, 0))
                cw = rng.integers(1, 8) * step
                bh.setdefault(y, []).extend(_chain(d, px, lambda k, a=round(px / step) * step + cw: 30000 if k == a else 1000,
                                                   lambda k, b=round(px / step) * step - cw: 30000 if k == b else 1000,
                                                   step, sym))
            p = tmp_path / "india" / "bars" / "5m" / sym / f"{y}.parquet"
            p.parent.mkdir(parents=True, exist_ok=True)
            pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"]).to_parquet(p, index=False)
    for y, rows in bh.items():
        p = tmp_path / "india" / "fo_bhav" / f"{y}.parquet"
        p.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(rows).to_parquet(p, index=False)
    out = io.StringIO()
    rep = L.run(tmp_path, mode="dev", out=out)
    assert not any(r["verdict"]["pass"] for r in rep["tests"].values())
    w = rep["walls"]["NIFTY"]["call_wall"]
    assert w["n"] > 50 and abs(w["reject"] - w["other_reject"]) < 0.15        # random walk: walls are not special
    assert "config " + L.config_hash() in out.getvalue()
    with pytest.raises(SystemExit, match="confirm refused"):
        L.run(tmp_path, mode="confirm", out=io.StringIO())

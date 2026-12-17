"""Offline tests for ml_data.research.futures_proxy_v1 (synthetic index-ETF 5m bars)."""
from __future__ import annotations

import io

import numpy as np
import pytest

pd = pytest.importorskip("pandas")

from ml_data.research import futures_proxy_v1 as F  # noqa: E402


def _day(sym, day, path, n=78):
    """Bars from a list of closes (padded flat to n bars); open = previous close; high/low = +-0.02."""
    path = list(path) + [path[-1]] * (n - len(path))
    rows = []
    prev = path[0]
    for i, c in enumerate(path):
        o = prev
        rows.append({"symbol": sym, "date": pd.Timestamp(day), "tod": 5 * i, "open": o, "high": max(o, c) + 0.02,
                     "low": min(o, c) - 0.02, "close": c, "volume": 1000.0})
        prev = c
    return pd.DataFrame(rows)


def test_orb_long_breakout_and_stop():
    rng = [100.0, 100.2, 99.9, 100.1, 100.0, 100.05]           # 09:30-10:00 range ~99.88..100.22
    up = rng + [100.1, 100.4, 100.6, 100.8]                      # 10:05 bar closes 100.4 > OR high: long
    t = F.orb_trades(_day("SPY", "2021-03-01", up))
    assert len(t) == 1 and t.iloc[0]["side"] == 1 and t.iloc[0]["sig_tod"] == 40
    assert t.iloc[0]["ret"] == pytest.approx(100.8 / 100.4 - 1)          # entry 10:40 open, exit last bar close
    down = rng + [100.1, 100.4, 100.3, 99.5, 99.4]                # long, then a close below the OR low: stop
    s = F.orb_trades(_day("SPY", "2021-03-02", down))
    assert s.iloc[0]["side"] == 1 and s.iloc[0]["ret"] == pytest.approx(99.5 / 100.4 - 1)   # next bar open = 99.5


def test_gap_fade_fills_or_times_out():
    d1 = _day("QQQ", "2021-03-01", [300.0] * 78)
    d2 = _day("QQQ", "2021-03-02", [303.0, 302.5, 301.0, 299.9] + [299.9] * 74)
    d2.loc[0, "open"] = 303.0                                    # gap up 1%
    t = F.gap_trades(pd.concat([d1, d2]))
    r = t[t["date"] == pd.Timestamp("2021-03-02")].iloc[0]
    assert r["side"] == -1 and r["gap"] == pytest.approx(0.01)
    assert r["ret"] == pytest.approx(-(299.9 / 303.0 - 1))       # entry 09:35 open 303.0, bar 4 trades to 300
    d3 = _day("QQQ", "2021-03-03", [302.0] * 78)
    d3.loc[0, "open"] = 302.0                                    # gap up from 299.9, never fills
    t = F.gap_trades(pd.concat([d1, d2, d3]))
    r = t[t["date"] == pd.Timestamp("2021-03-03")].iloc[0]
    assert r["exit_tod"] == F.GAP_EXIT_TOD + 5


def test_max_three_trades_a_day_earliest_first_one_per_instrument():
    t = pd.DataFrame({"symbol": ["SPY", "QQQ", "IWM", "DIA", "SPY"], "date": [pd.Timestamp("2021-01-04")] * 5,
                      "sig_tod": [40, 40, 50, 35, 60], "side": [1] * 5, "strength": [0.1, 0.3, 0.2, 0.1, 0.5],
                      "ret": [0.0] * 5, "exit_tod": [100, 100, 100, 100, 120]})
    k = F.cap_per_day(t)
    assert len(k) == 3 and list(k["symbol"]) == ["DIA", "QQQ", "SPY"]    # 35, then 40 (QQQ stronger), 40 SPY
    assert "IWM" not in set(k["symbol"])


def _cands(edge_by_year, seed=0):
    rng = np.random.default_rng(seed)
    rows = []
    days = {}
    for y, e in edge_by_year.items():
        ds = list(pd.bdate_range(f"{y}-01-02", f"{y}-12-29"))
        days[y] = ds
        for d in ds:
            for sym in F.INSTRUMENTS:
                g = float(rng.choice(F.GAPS + (0.001,)))
                side = int(rng.choice([-1, 1]))
                rows.append({"symbol": sym, "date": d, "sig_tod": 5, "side": side, "strength": g, "gap": g,
                             "ret": e(g) + rng.normal(0, 0.002), "exit_tod": 120})
    return pd.DataFrame(rows), days


def test_gap_threshold_from_prior_year_and_verdicts():
    edge = {y: (lambda g: 0.002 if g >= 0.0075 else -0.001) for y in range(2018, 2024)}
    gt, days = _cands(edge)
    sel, chosen = F.gap_walk_forward(gt, days, F.DEV_YEARS)
    assert all(chosen[y]["gap"] == 0.0075 for y in F.DEV_YEARS)
    r = F.evaluate(sel, days, F.DEV_YEARS)
    assert r["verdict"]["pass"] and r["no_cost"]["daily_mean_bps"] > r["main"]["daily_mean_bps"] > r["cost_x2"]["daily_mean_bps"]
    noise, days = _cands({y: (lambda g: 0.0) for y in range(2018, 2024)}, seed=1)
    r = F.evaluate(noise, days, F.DEV_YEARS)
    assert not r["verdict"]["pass"] and r["gross_bps_per_trade"] == pytest.approx(0, abs=1.0)


def test_confirm_refused_and_holdout(tmp_path):
    with pytest.raises(SystemExit, match="confirm refused"):
        F.run(tmp_path, mode="confirm", out=io.StringIO())
    assert F.CONFIRM_YEARS == (2024, 2025) and max(F.DEV_YEARS) == 2023


def test_run_on_a_fake_etf_store_skips_holdout_bars(tmp_path):
    import json
    root = tmp_path / "store"
    etf = root / "etf"
    rng = np.random.default_rng(2)
    rows = []
    for sym in ("SPY", "QQQ", "XLF"):
        for d in ("2018-12-27", "2018-12-28", "2019-01-02", "2019-01-03", "2026-01-05"):
            t0 = pd.Timestamp(f"{d} 09:30", tz="America/New_York")
            px = 100 * np.exp(np.cumsum(rng.normal(0, 0.002, 78)))
            for i in range(78):
                o = px[i - 1] if i else px[0]
                rows.append({"symbol": sym, "ts_utc": (t0 + pd.Timedelta(minutes=5 * i)).tz_convert("UTC"),
                             "session": "regular", "open": o, "high": max(o, px[i]) * 1.0005,
                             "low": min(o, px[i]) * 0.9995, "close": px[i], "volume": 1e5})
    p = etf / "bars" / "5m" / "c1.parquet"
    p.parent.mkdir(parents=True)
    pd.DataFrame(rows).to_parquet(p)
    (etf / "manifests" / "5m").mkdir(parents=True)
    (etf / "manifests" / "5m" / "c1.json").write_text(json.dumps({"files": {"parquet": {"path": "bars/5m/c1.parquet"}}}))
    (etf / "plans").mkdir()
    (etf / "plans" / "5m_x.json").write_text(json.dumps({"plan_sha256": "x" * 64, "chunks": [{"chunk_id": "c1"}]}))
    out = io.StringIO()
    rep = F.run(root, mode="dev", out=out, strategies=("orb", "gap_fade"))
    assert set(rep["strategies"]) == {"orb", "gap_fade"} and "sessions" in out.getvalue()
    bars = F.load_index_bars(root, (2018, 2019))
    assert set(bars["symbol"]) == {"SPY", "QQQ"} and bars["date"].max() < pd.Timestamp("2026-01-01")

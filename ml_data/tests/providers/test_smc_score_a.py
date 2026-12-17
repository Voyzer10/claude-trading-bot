"""Offline tests for ml_data.research.smc_score_a (SMC score model A: synthetic candles, trades and a fake store)."""
from __future__ import annotations

import io
import json

import numpy as np
import pytest

pd = pytest.importorskip("pandas")

from ml_data.research import smc_score_a as A  # noqa: E402

PY = getattr(A.components, "py_func", A.components)          # the pure-Python body (numba or not)
PY_SCAN = getattr(A.scan_trades, "py_func", A.scan_trades)


def _arr(candles, day0=19000, per_day=78):
    o, h, l, c = (np.array([x[k] for x in candles], dtype=np.float64) for k in range(4))
    n = len(candles)
    day = np.array([day0 + i // per_day for i in range(n)], dtype=np.int64)
    tod = np.array([5 * (i % per_day) for i in range(n)], dtype=np.int64)
    v = np.full(n, 1000.0)
    return o, h, l, c, v, day, tod


def _comp(candles, **kw):
    o, h, l, c, v, day, tod = _arr(candles, **kw)
    out = np.zeros((len(c), 11))
    PY(o, h, l, c, v, day, tod, out)
    return dict(zip(A.COMPONENTS + ("atr",), out.T))


def _bar(px, up=True, rng=0.2):
    return (px - 0.1, px + rng / 2, px - rng / 2, px + 0.1) if up else (px + 0.1, px + rng / 2, px - rng / 2, px - 0.1)


def _downtrend_then_choch():
    """Falling market with clear swings, then a rally that closes above the last swing high (CHoCH up)."""
    cs = []
    px = 110.0
    for k in range(6):                       # lower highs / lower lows: 4 down bars, 3 small up bars
        for _ in range(4):
            px -= 0.5
            cs.append(_bar(px, up=False))
        for _ in range(3):
            px += 0.2
            cs.append(_bar(px, up=True))
    last_sh = max(x[1] for x in cs[-7:])
    for _ in range(6):                       # rally through the swing high
        px += 0.6
        cs.append(_bar(px, up=True))
    return cs, last_sh


def test_choch_then_bos_and_trend():
    cs, _ = _downtrend_then_choch()
    comp = _comp(cs)
    tr, brk = comp["trend"], comp["brk"]
    first_up = int(np.argmax(tr > 0))
    assert tr[first_up - 1] == -1.0 and brk[first_up] == 1.0           # bearish structure, then a CHoCH up
    # pull back, then break the new swing high: a BOS (+0.5) in an up trend
    px = cs[-1][3]
    for _ in range(4):
        px -= 0.25
        cs.append(_bar(px, up=False))
    for _ in range(8):
        px += 0.5
        cs.append(_bar(px, up=True))
    comp2 = _comp(cs)
    assert (comp2["brk"][len(cs) - 8:] == 0.5).any() and comp2["trend"][-1] == 1.0


def test_components_are_causal():
    rng = np.random.default_rng(3)
    px = 100 * np.exp(np.cumsum(rng.normal(0, 0.002, 400)))
    cs = [(p * (1 + rng.normal(0, 3e-4)), p * 1.001, p * 0.999, p) for p in px]
    full = _comp(cs)
    part = _comp(cs[:250])
    for k in A.COMPONENTS:
        assert np.allclose(full[k][:250], part[k]), k


def test_numba_and_python_agree():
    if not hasattr(A.components, "py_func"):
        pytest.skip("numba not installed")
    rng = np.random.default_rng(5)
    px = 50 * np.exp(np.cumsum(rng.normal(0, 0.003, 600)))
    cs = [(p * (1 + rng.normal(0, 5e-4)), p * 1.002, p * 0.998, p * (1 + rng.normal(0, 5e-4))) for p in px]
    o, h, l, c, v, day, tod = _arr(cs)
    a, b = np.zeros((600, 11)), np.zeros((600, 11))
    A.components(o, h, l, c, v, day, tod, a)
    PY(o, h, l, c, v, day, tod, b)
    assert np.allclose(a, b)


def test_sweep_fvg_and_order_block():
    cs, _ = _downtrend_then_choch()
    comp = _comp(cs)
    b = int(np.argmax(comp["trend"] > 0))                 # the CHoCH bar
    k = max(i for i in range(b) if cs[i][3] < cs[i][0])  # order block: last down candle before it
    lo, hi = cs[k][2], cs[k][1]
    mid = (lo + hi) / 2
    cs.append((mid + 0.4, mid + 0.5, mid, mid + 0.1))     # dip into the block, close inside it
    assert _comp(cs)["ob"][-1] == 1.0
    # a wick below the last swing low that closes back above it is a bullish sweep
    base = [_bar(100 + 0.3 * np.sin(i / 2), up=i % 2 == 0, rng=0.4) for i in range(40)]
    sl = min(x[2] for x in base[-10:-3])
    base.append((sl + 0.1, sl + 0.2, sl - 0.5, sl + 0.15))
    s = _comp(base)["sweep"]
    assert s[-1] == 1.0
    # a three-candle gap up, then price trades back into it: FVG +1
    g = [_bar(100, up=True, rng=0.2) for _ in range(30)]
    g += [(100.0, 100.1, 99.9, 100.05), (100.1, 101.0, 100.05, 100.9), (101.0, 101.4, 100.6, 101.3),
          (101.2, 101.3, 100.3, 100.8)]
    f = _comp(g)["fvg"]
    assert f[-1] == 1.0 and f[-2] == 0.0                  # not on the creation bar, yes on the revisit


def test_scan_trades_entry_exit_and_no_overlap():
    n = 78 * 3
    score = np.zeros(n)
    score[A.WARMUP_BARS + 10] = 0.9                       # a long signal
    score[A.WARMUP_BARS + 12] = -0.9                      # inside the first trade: skipped
    o = np.full(n, 10.0)
    c = np.full(n, 10.0)
    v = np.full(n, 100.0)
    day = np.repeat([1, 2, 3], 78).astype(np.int64)
    tod = np.tile(np.arange(0, 390, 5), 3).astype(np.int64)
    oi, ox = np.zeros(n, np.int64), np.zeros(n, np.int64)
    m = PY_SCAN(score, o, c, v, day, tod, 0.5, 12, oi, ox)
    i = A.WARMUP_BARS + 10
    assert m == 1 and oi[0] == i and ox[0] == i + 12 and tod[ox[0]] == tod[i] + 60
    late = np.zeros(n)
    late[78 * 2 + 70] = 0.9                               # signal at 15:20 ET: outside 10:00-15:00
    late[78 * 2 + 64] = 0.9                               # bar closing 14:55 ET: exit at the 15:55 bar's close
    m = PY_SCAN(late, o, c, v, day, tod, 0.5, 12, oi, ox)
    assert m == 1 and oi[0] == 78 * 2 + 64 and ox[0] == 78 * 2 + 76
    # early close (13:00 ET, 42 bars): a 12:30 signal exits at the session's last bar
    keep = np.r_[0:78 * 2, 78 * 2:78 * 2 + 42]
    e = np.zeros(len(keep))
    e[78 * 2 + 35] = 0.9
    m = PY_SCAN(e, o[keep], c[keep], v[keep], day[keep], tod[keep], 0.5, 12, oi, ox)
    assert m == 1 and ox[0] == len(keep) - 1


# ------------------------------------------------------------------------------------------------- evaluation

def _trades_store(tmp_path, edge_by_year, n_sym=30, seed=0):
    """Fake stage-1 output: candidate trades for every variant / theta with a planted per-year net edge."""
    rng = np.random.default_rng(seed)
    od = tmp_path / "derived" / A.OUT_DIR
    od.mkdir(parents=True)
    for y, edge in edge_by_year.items():
        days = pd.bdate_range(f"{y}-01-02", f"{y}-12-29")
        rows = []
        for d in days:
            for s in range(n_sym):
                for var in A.WEIGHTS:
                    for th in A.THETAS:
                        side = int(rng.choice([-1, 1]))
                        e = edge(var, th)
                        rows.append({"symbol": f"S{s}", "date": (d - pd.Timestamp("1970-01-01")).days, "tod_min": 60,
                                     "variant": var, "theta": th, "side": side, "score": side * 0.5, "smc": 0.0,
                                     "ind": 0.0, "sr": 0.0, "fwd": side * e + rng.normal(0, 0.004),
                                     "exit_is_close": False, "cost_side": 2e-4,
                                     **{f"c_{k}": float(side) for k in A.COMPONENTS[:5]}})
        f = pd.DataFrame(rows)
        f.to_parquet(od / f"{y}-01-01.parquet")
        (od / f"{y}-01-01.json").write_text(json.dumps({"days": [int((d - pd.Timestamp('1970-01-01')).days) for d in days]}))
    return tmp_path


def test_planted_edge_passes_and_theta_comes_from_the_prior_year(tmp_path):
    # 0.45 is the best theta in every year; net edge = 10 bps - 4 bps cost
    edge = {y: (lambda var, th: 0.001 if th == 0.45 else 0.0) for y in range(2018, 2024)}
    rep = A.evaluate(_trades_store(tmp_path, edge), mode="dev")
    a = rep["variants"]["A"]
    assert a["verdict"]["pass"] and all(a["thresholds"][y]["theta"] == 0.45 for y in A.DEV_YEARS)
    assert a["no_cost"]["daily_mean_bps"] > a["main"]["daily_mean_bps"] > a["cost_x1.5"]["daily_mean_bps"]
    assert abs(a["coin_flip"]["daily_mean_bps"]) < a["main"]["daily_mean_bps"]


def test_noise_fails_and_unprofitable_prior_year_means_no_trades(tmp_path):
    edge = {y: (lambda var, th: 0.0) for y in range(2018, 2024)}
    rep = A.evaluate(_trades_store(tmp_path, edge, n_sym=10), mode="dev")
    a = rep["variants"]["A"]
    assert not a["verdict"]["pass"]
    assert any(a["thresholds"][y]["theta"] is None for y in A.DEV_YEARS)


def test_holdout_years_are_never_read(tmp_path):
    root = _trades_store(tmp_path, {2026: (lambda v, t: 0.0)}, n_sym=2)
    with pytest.raises(SystemExit):
        A.load_trades(root, (2026,))


# ------------------------------------------------------------------------------------------------- fake store e2e

def _bars_store(tmp_path, quarters=(("2018-10-01", 2018), ("2019-01-02", 2019), ("2024-01-02", 2024))):
    root = tmp_path / "store"
    rng = np.random.default_rng(1)
    chunks = []
    for start, y in quarters:
        rows = []
        for sym in ("AAA", "BBB"):
            px = 50.0
            for d in pd.bdate_range(start, periods=6):
                t0 = pd.Timestamp(f"{d.date()} 09:30", tz="America/New_York")
                for i in range(78):
                    o = px
                    px *= float(np.exp(rng.normal(0, 0.003)))
                    rows.append({"symbol": sym, "ts_utc": (t0 + pd.Timedelta(minutes=5 * i)).tz_convert("UTC"),
                                 "open": o, "high": max(o, px) * 1.001, "low": min(o, px) * 0.999, "close": px,
                                 "volume": 1000.0 + i, "session": "regular"})
        cid = f"5m_{start}_x"
        p = root / "bars" / "5m" / f"year={y}" / f"{cid}.parquet"
        p.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(rows).to_parquet(p)
        (root / "manifests" / "5m").mkdir(parents=True, exist_ok=True)
        (root / "manifests" / "5m" / f"{cid}.json").write_text(
            json.dumps({"files": {"parquet": {"path": f"bars/5m/year={y}/{cid}.parquet"}}}))
        chunks.append({"chunk_id": cid, "symbols": ["AAA", "BBB"]})
    (root / "plans").mkdir()
    (root / "plans" / "5m_x.json").write_text(json.dumps({"plan_sha256": "x" * 64, "chunks": chunks}))
    return root


def test_stage1_builds_dev_quarters_only_and_is_resumable(tmp_path):
    root = _bars_store(tmp_path)
    out = io.StringIO()
    od = A.build_trades(root, mode="dev", out=out)
    files = sorted(p.name for p in od.glob("*.parquet"))
    assert files == ["2018-10-01.parquet", "2019-01-02.parquet"]          # 2024 is sealed in dev mode
    t = pd.read_parquet(od / "2019-01-02.parquet")
    assert len(t) > 0 and set(t["variant"]) <= set(A.WEIGHTS) and t["tod_min"].between(30, 330).all()
    assert (t["cost_side"] >= A.COST_FLOOR).all()
    meta = json.loads((od / "2019-01-02.json").read_text())
    assert len(meta["days"]) == 6
    out2 = io.StringIO()
    A.build_trades(root, mode="dev", out=out2)
    assert "candidate trades" not in out2.getvalue()                    # nothing recomputed


def test_confirm_is_refused_without_a_dev_pass(tmp_path):
    with pytest.raises(SystemExit, match="confirm refused"):
        A.run(_bars_store(tmp_path), mode="confirm", out=io.StringIO())

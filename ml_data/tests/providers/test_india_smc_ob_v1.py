"""Offline tests for ml_data.research.india_smc_ob_v1 (hand-built structure + synthetic noise store)."""
from __future__ import annotations

import io

import numpy as np
import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")

from ml_data.research import india_smc_ob_v1 as S  # noqa: E402
from ml_data.research import india_index_v1 as V1  # noqa: E402


def _path(wps):
    out = [wps[0]]
    for a, b in zip(wps, wps[1:]):
        st = 1 if b > a else -1
        x = a
        while x != b:
            x += st
            out.append(x)
    return [float(x) for x in out]


def _bars(closes, step=2):
    o = [closes[0]] + closes[:-1]
    h = [max(a, b) + 0.2 for a, b in zip(o, closes)]
    l = [min(a, b) - 0.2 for a, b in zip(o, closes)]
    n = len(closes)
    return S.Bars(o, h, l, closes, [np.datetime64("2020-01-02")] * n, [15 + step * i for i in range(n)])


# down-trend, CHoCH up, BOS up, pull back into the origin OB, rally through the leg high
SETUP = [100, 120, 112, 122, 108, 115, 104, 111, 117, 113, 119, 104, 125]


def test_structure_choch_then_bos():
    ev = S.structure_events(_bars(_path(SETUP)))
    kinds = [(e["dir"], e["kind"]) for e in ev]
    i = kinds.index((1, "CHOCH"))
    assert (1, "BOS") in kinds[i + 1:]
    assert (-1, "CHOCH") in kinds                                   # the pullback breaks a minor swing low


def test_ob_retest_trade_hits_target():
    tr = S.long_trades(_bars(_path(SETUP)), "ob", "5m")
    assert len(tr) == 1
    t = tr[0]
    assert t["how"] == "target" and t["target"] == pytest.approx(119.2)
    assert 104 < t["fill"] <= 105.2 and t["stop"] < 104
    assert (t["exit"] - t["fill"]) / t["risk"] > 5


def test_mirrored_setup_gives_a_short():
    b = _bars([-x + 300 for x in _path(SETUP)])                      # the same picture upside down
    rows = S.long_trades(b.mirrored(), "ob", "5m")
    assert len(rows) == 1 and rows[0]["how"] == "target"


def test_stop_wins_a_tie_and_entry_bar_can_only_stop():
    b2 = S.Bars([10, 10], [10.5, 12], [9.5, 8], [10, 10], [np.datetime64("2020-01-02")] * 2, [30, 35])
    assert S.manage(b2, 0, 10.0, 9.0, 11.0, 365)["how"] == "stop"   # both hit on bar 1: stop first
    b3 = S.Bars([10], [12], [8], [10], [np.datetime64("2020-01-02")], [30])
    assert S.manage(b3, 0, 10.0, 9.0, 11.0, 365)["how"] == "stop"   # entry bar touching both: stop


def test_time_exit_and_entry_window():
    o = [10.0] * 4
    b = S.Bars(o, [10.2] * 4, [9.8] * 4, o, [np.datetime64("2020-01-02")] * 4, [300, 340, 360, 365])
    m = S.manage(b, 0, 10.0, 9.0, 11.0, S.EXIT_AT["5m"])
    assert m["how"] == "time" and m["k"] == 3
    late = _bars(_path(SETUP), step=4)                              # entries would start after 14:30
    assert S.long_trades(late, "ob", "5m") == []


def _store(root, years, rng):
    for sym, px0 in (("NIFTY", 10000.0), ("BANKNIFTY", 25000.0)):
        px = px0
        for y in years:
            rows = []
            for d in pd.bdate_range(f"{y}-01-01", f"{y}-12-31"):
                px *= 1 + rng.normal(0, 0.004)
                for s in range(V1.SLOTS):
                    o = px
                    px *= 1 + rng.normal(0, 0.0012)
                    ts = (pd.Timestamp(d) + pd.Timedelta(minutes=555 + 5 * s)).tz_localize("Asia/Kolkata")
                    rows.append((ts, o, max(o, px) * 1.0003, min(o, px) * 0.9997, px, 0))
            p = root / "india" / "bars" / "5m" / sym / f"{y}.parquet"
            p.parent.mkdir(parents=True, exist_ok=True)
            pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"]).to_parquet(p, index=False)


def test_noise_fails_and_confirm_is_gated(tmp_path):
    _store(tmp_path, list(range(2015, 2024)), np.random.default_rng(7))
    out = io.StringIO()
    rep = S.run(tmp_path, mode="dev", out=out)
    assert set(rep["tests"]) == {f"{s}_{tf}" for tf in S.TFS for s in S.SETUPS}
    assert not any(r["verdict"]["pass"] for r in rep["tests"].values()), out.getvalue()
    r = rep["tests"]["ob_15m"]
    assert r["main"]["trades"] > 50 and "mirror_gross_r" in r and abs(r["gross_r"]) < 0.5
    assert "config " + S.config_hash() in out.getvalue()
    with pytest.raises(SystemExit, match="confirm refused"):
        S.run(tmp_path, mode="confirm", out=io.StringIO())

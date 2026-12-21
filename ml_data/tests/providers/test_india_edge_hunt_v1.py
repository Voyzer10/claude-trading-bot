"""Offline tests for ml_data.research.india_edge_hunt_v1 (synthetic 5-minute index bars)."""
from __future__ import annotations

import io

import numpy as np
import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")
pytest.importorskip("scipy")
pytest.importorskip("sklearn")

from ml_data.research import india_edge_hunt_v1 as E  # noqa: E402
from ml_data.research import india_index_v1 as V1  # noqa: E402

YEARS = list(range(2015, 2024))


def _store(root, rng, plant=0.0):
    """Random walk; with plant > 0, from 10:00 for an hour price keeps drifting the way it moved since the open."""
    for sym, px0 in (("NIFTY", 10000.0), ("BANKNIFTY", 25000.0)):
        px = px0
        for y in YEARS:
            rows = []
            for d in pd.bdate_range(f"{y}-01-01", f"{y}-12-31"):
                px *= 1 + rng.normal(0, 0.004)
                open_px = px
                for s in range(V1.SLOTS):
                    o = px
                    drift = plant * np.sign(px / open_px - 1) if 9 <= s < 21 else 0.0
                    px *= 1 + drift + rng.normal(0, 0.0008)
                    ts = (pd.Timestamp(d) + pd.Timedelta(minutes=555 + 5 * s)).tz_localize("Asia/Kolkata")
                    rows.append((ts, o, max(o, px) * 1.0002, min(o, px) * 0.9998, px, 0))
            p = root / "india" / "bars" / "5m" / sym / f"{y}.parquet"
            p.parent.mkdir(parents=True, exist_ok=True)
            pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"]).to_parquet(p, index=False)


def test_bh():
    p = [0.001, 0.008, 0.039, 0.041, 0.042, 0.06, 0.074, 0.205, 0.212, 0.216]
    assert list(E.bh(p, 0.05)) == [True, True] + [False] * 8
    assert not E.bh([0.5, 0.6], 0.1).any()


def test_cross_and_rsi():
    a = np.array([1.0, 2.0, 3.0, 2.0, 1.0])
    assert list(E.xup(a, 2.5)) == [False, False, True, False, False]
    assert list(E.xdn(a, 1.5)) == [False, False, False, False, True]
    r = E.rsi(np.arange(1.0, 40.0), 14)
    assert r[-1] > 99


def test_noise_has_no_survivors_and_confirm_is_refused(tmp_path):
    _store(tmp_path, np.random.default_rng(11))
    out = io.StringIO()
    rep = E.run(tmp_path, mode="dev", out=out, with_ml=False, with_gex=False)
    assert rep["n_tested"] > 500
    assert rep["survivors"] == [], out.getvalue()
    assert "config " + E.config_hash() in out.getvalue()
    with pytest.raises(SystemExit):
        E.run(tmp_path, mode="confirm", out=io.StringIO(), with_ml=False, with_gex=False)


def test_planted_edge_is_found_by_rules_and_ml(tmp_path):
    _store(tmp_path, np.random.default_rng(12), plant=0.0004)
    out = io.StringIO()
    rep = E.run(tmp_path, mode="dev", out=out, with_gex=False)
    assert rep["survivors"], out.getvalue()
    assert any(r["spec"].get("mode") == "follow" for r in rep["survivors"] if not r["spec"].get("ml"))
    ml = {r["rule"]: r for r in rep["ml"]}
    assert ml["ml_gbm|1h"]["val"]["daily_bps"] > 0, out.getvalue()

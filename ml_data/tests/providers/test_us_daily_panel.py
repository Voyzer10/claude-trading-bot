"""Offline tests for ml_data.pipeline.us_daily_panel (synthetic raw/adjusted frames)."""
from __future__ import annotations

import math

import pytest

pd = pytest.importorskip("pandas")

from ml_data.pipeline import us_daily_panel as P  # noqa: E402


def _frames(sym, raw_closes, adj_closes, start="2020-08-26"):
    days = [d for d in sorted(P.session_index()) if str(d) >= start][: len(raw_closes)]
    ts = pd.DatetimeIndex([pd.Timestamp(d, tz="America/New_York") for d in days]).tz_convert("UTC")
    raw = pd.DataFrame({"symbol": sym, "ts_utc": ts, "open": raw_closes, "high": raw_closes, "low": raw_closes,
                        "close": raw_closes, "volume": 100, "trade_count": 5, "vwap": raw_closes, "session": "day"})
    adj = raw.copy()
    adj["close"] = adj_closes
    if any(a is None for a in adj_closes):
        adj = adj[[a is not None for a in adj_closes]]
    return raw, adj


def test_split_dividend_and_plain_days():
    # 4:1 split on day 3, dividend step on day 5
    raw_c = [500.0, 505.0, 128.0, 130.0, 131.0, 130.0]
    f = [0.24, 0.24, 0.96, 0.96, 0.99, 0.99]
    raw, adj = _frames("AAPL", raw_c, [r * x for r, x in zip(raw_c, f)])
    df, qa = P.process_chunk(raw, adj)
    assert list(df["event"]) == ["", "", "split", "", "dividend", ""]
    assert math.isnan(df["ret_1d"].iloc[0])
    assert df["ret_1d"].iloc[1] == pytest.approx(505 / 500 - 1)            # plain day: exact raw return
    assert df["ret_source"].iloc[2] == "adj"
    assert df["ret_1d"].iloc[2] == pytest.approx((128 * 0.96) / (505 * 0.24) - 1)
    assert abs(df["ret_1d"].iloc[2]) < 0.1                                  # no fake -75% split crash
    assert qa["steps"] == {"split": 1, "dividend": 1} and qa["adj_bad"] == []


def test_negative_or_missing_adjustment_falls_back_with_split_guard():
    raw_c = [40.0, 41.0, 20.6, 21.0]                                         # day 3 looks like a 2:1 split
    raw, adj = _frames("IP", raw_c, [-30.0, -31.0, -15.0, -16.0])
    df, qa = P.process_chunk(raw, adj)
    assert [d["symbol"] for d in qa["adj_bad"]] == ["IP"]
    assert list(df["ret_source"].iloc[1:]) == ["raw_fallback", "raw_split_guard", "raw_fallback"]
    assert math.isnan(df["ret_1d"].iloc[2]) and qa["split_guarded"] == 1
    raw2, adj2 = _frames("JTAI", [5.0, 5.5, 6.0], [5.0, None, 6.0])
    df2, qa2 = P.process_chunk(raw2, adj2)
    assert qa2["adj_bad"][0]["symbol"] == "JTAI" and set(df2["ret_source"].dropna()) == {"raw_fallback"}


def test_instrument_hints():
    assert P.instrument_hint("ABR.PRA") == "preferred"
    assert P.instrument_hint("AAC.WS") == "warrant" and P.instrument_hint("AACIW") == "warrant"
    assert P.instrument_hint("AACIU") == "unit" and P.instrument_hint("AAC.U") == "unit"
    assert P.instrument_hint("AACPR") == "right"
    assert P.instrument_hint("AAPL") == "common_or_fund" and P.instrument_hint("BRK.B") == "common_or_fund"


def test_gap_starts_new_segment_without_return():
    raw, adj = _frames("AAC", [10.0, 10.5, 11.0, 11.2], [10.0, 10.5, 11.0, 11.2], start="2020-01-06")
    later = [d for d in sorted(P.session_index()) if str(d) >= "2020-03-16"][:2]   # relisted / reused ticker later
    raw.loc[2:, "ts_utc"] = [pd.Timestamp(d, tz="America/New_York").tz_convert("UTC") for d in later]
    adj["ts_utc"] = raw["ts_utc"]
    df, qa = P.process_chunk(raw, adj)
    assert list(df["segment"]) == [1, 1, 2, 2]
    assert df["ret_source"].iloc[2] == "gap" and math.isnan(df["ret_1d"].iloc[2])
    assert qa["gap_breaks"] == 1 and qa["multi_segment"] == [{"symbol": "AAC", "segments": 2}]


def test_tradable_flag_uses_only_prior_information():
    n = 300
    closes = [20.0] * n
    raw, adj = _frames("GOOD", closes, closes, start="2016-01-04")
    raw["volume"] = 100_000                                                   # $2M a day
    df, _ = P.process_chunk(raw, adj)
    df["instrument_hint"], df["etf_hint"] = "common_or_fund", False
    P.add_tradable_flag(df)
    assert not df["tradable_v1"].iloc[:P.TRADABLE_MIN_HISTORY].any()
    assert df["tradable_v1"].iloc[P.TRADABLE_MIN_HISTORY:].all()
    df.loc[df.index[-1], "close"] = 1.0                                      # today's price does not affect today's flag
    P.add_tradable_flag(df)
    assert bool(df["tradable_v1"].iloc[-1])

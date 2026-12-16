"""Offline tests for ml_data.pipeline.us_intraday_universe."""
from __future__ import annotations

from datetime import date

import pytest

pd = pytest.importorskip("pandas")

from ml_data.pipeline import us_intraday_universe as U  # noqa: E402


def _panel():
    rows = []
    for y in (2016, 2017):
        for i, sym in enumerate(["AAA", "BBB", "CCC", "ETFX", "PENY", "DEAD"]):
            if sym == "DEAD" and y == 2017:
                continue                                         # delisted after 2016: still in the union
            vol = {"AAA": 9e6, "BBB": 5e6 if y == 2016 else 1e5, "CCC": 1e5 if y == 2016 else 8e6,
                   "ETFX": 9e9, "PENY": 9e9, "DEAD": 7e6}[sym]
            rows.append({"symbol": sym, "date": date(y, 6, 1), "close": 1.0 if sym == "PENY" else 20.0,
                         "volume": vol, "instrument_hint": "common_or_fund", "etf_hint": sym == "ETFX"})
    return pd.DataFrame(rows)


def test_yearly_top_union_and_point_in_time_membership():
    res = U.select_universe(_panel(), top=2)
    assert res["by_year"] == {2016: ["AAA", "DEAD"], 2017: ["AAA", "CCC"]}
    assert res["union"] == ["AAA", "CCC", "DEAD"]                 # ETF and < $5 names never selected
    assert res["membership"][2017] == {"symbols": ["AAA", "DEAD"], "selected_from_year": 2016,
                                       "not_point_in_time": False}
    assert res["membership"][2016]["not_point_in_time"] is True

"""Comprehensive regression tests for session-isolated 1h candle aggregation (Priority 1)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from typing import Any, Dict, List

import pytest

from ml_data.calendars.us_equity import USEquityCalendarAdapter
from ml_data.instruments import AssetClass, Instrument, Market, Segment
from ml_data.pipeline.quality import measure_and_normalize_raw_bars
from ml_data.pipeline.storage_layers import aggregate_context_bars
from ml_data.storage import CanonicalCandle, SchemaValidationError, resample_candles
from ml_data.universes.security_master import PointInTimeSecurityMaster, SecurityType
from ml_data.us.config import NY_TZ

UTC = timezone.utc


def _eq(symbol: str = "AAPL", exchange: str = "NASDAQ") -> Instrument:
    return Instrument(
        instrument_id="",
        market=Market.US,
        asset_class=AssetClass.EQUITY,
        segment=Segment.US_EQUITY,
        exchange=exchange,
        canonical_symbol=symbol,
        trading_symbol=symbol,
        display_name=symbol,
        price_currency="USD",
        primary_provider="alpaca",
        tick_size=D("0.01"),
    )


def _c5(
    inst: Instrument,
    start_ny: datetime,
    *,
    o: str = "100",
    h: str = "101",
    l: str = "99",
    c: str = "100.5",
    v: str = "100",
    tc: int = 5,
    trading_session: str = "REGULAR",
    session_id: str | None = None,
    calendar_id: str = "XNAS",
    quality_flags: tuple[str, ...] = (),
) -> CanonicalCandle:
    start_utc = start_ny.astimezone(UTC)
    end_utc = start_utc + timedelta(minutes=5)
    td = start_ny.date()
    return CanonicalCandle(
        instrument_id=inst.instrument_id,
        market="US",
        asset_class="EQUITY",
        segment="US_EQUITY",
        exchange=inst.exchange,
        provider="alpaca",
        provider_symbol=inst.trading_symbol,
        provider_instrument_id=inst.trading_symbol,
        timestamp_start_utc=start_utc,
        timestamp_end_utc=end_utc,
        event_time_utc=end_utc,
        received_at_utc=end_utc,
        timeframe="5m",
        trading_date=td,
        trading_session=trading_session,
        session_id=session_id or f"{calendar_id}_{td.isoformat()}",  # matches quality.py daily session_id
        calendar_id=calendar_id,
        calendar_version="2026.1",
        open=D(o),
        high=D(h),
        low=D(l),
        close=D(c),
        volume=D(v),
        trade_count=tc,
        provider_feed="sip",
        source_snapshot_id="snap-1",
        source_record_id=f"rec:{inst.trading_symbol}:{start_utc.isoformat()}",
        dataset_version="v1",
        adjustment_mode="RAW",
        retrieval_run_id="run-1",
        quality_status="VERIFIED",
        quality_flags=quality_flags,
    )


def _raw_bar(ts_ny: datetime, o: str = "100", h: str = "101", l: str = "99", c: str = "100.5", v: str = "100", sym: str = "AAPL") -> Dict[str, Any]:
    return {
        "t": ts_ny.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "o": o,
        "h": h,
        "l": l,
        "c": c,
        "v": v,
        "n": 10,
        "S": sym,
        "feed": "sip",
    }


def _gen_day_5m(inst: Instrument, d: date, *, close_hour: int = 16, cal_id: str = "XNAS") -> List[CanonicalCandle]:
    bars: List[CanonicalCandle] = []
    # PRE_MARKET: 04:00 .. 09:25 ET (66 bars)
    cur = datetime(d.year, d.month, d.day, 4, 0, tzinfo=NY_TZ)
    reg_open = datetime(d.year, d.month, d.day, 9, 30, tzinfo=NY_TZ)
    reg_close = datetime(d.year, d.month, d.day, close_hour, 0, tzinfo=NY_TZ)
    post_close = datetime(d.year, d.month, d.day, 20, 0, tzinfo=NY_TZ)
    idx = 0
    while cur < post_close:
        sess = "PRE_MARKET" if cur < reg_open else "REGULAR" if cur < reg_close else "POST_MARKET"
        px = D("100") + D(idx) * D("0.1")
        bars.append(
            _c5(
                inst,
                cur,
                o=str(px),
                h=str(px + D("1")),
                l=str(px - D("1")),
                c=str(px + D("0.5")),
                v="10",
                tc=2,
                trading_session=sess,
                calendar_id=cal_id,
            )
        )
        cur += timedelta(minutes=5)
        idx += 1
    return bars


def test_reproduces_0900_et_defect_and_verifies_fix_and_15m_unchanged() -> None:
    """Reproduces the original 09:00 ET cross-session defect and verifies both 1h isolation and 15m invariance."""
    cal = USEquityCalendarAdapter(calendar_id="XNYS")
    iid = PointInTimeSecurityMaster.build_instrument_id(exchange_mic="XNYS", security_type=SecurityType.COMMON_STOCK, primary_symbol="XOM")
    d = date(2026, 1, 5)
    raw = [
        _raw_bar(datetime(2026, 1, 5, 9, 0, tzinfo=NY_TZ), o="100", h="102", l="99", c="101", v="50", sym="XOM"),
        _raw_bar(datetime(2026, 1, 5, 9, 25, tzinfo=NY_TZ), o="101", h="103", l="100", c="102", v="60", sym="XOM"),
        _raw_bar(datetime(2026, 1, 5, 9, 30, tzinfo=NY_TZ), o="105", h="108", l="104", c="107", v="500", sym="XOM"),
        _raw_bar(datetime(2026, 1, 5, 9, 55, tzinfo=NY_TZ), o="107", h="109", l="106", c="108", v="400", sym="XOM"),
        _raw_bar(datetime(2026, 1, 5, 10, 0, tzinfo=NY_TZ), o="108", h="110", l="107", c="109", v="300", sym="XOM"),
    ]
    _, norm_5m, _ = measure_and_normalize_raw_bars(
        raw,
        instrument_id=iid,
        symbol="XOM",
        exchange="XNYS",
        calendar=cal,
        requested_start_utc=datetime(2026, 1, 5, 13, 0, tzinfo=UTC),
        requested_end_utc=datetime(2026, 1, 5, 16, 0, tzinfo=UTC),
        require_verified_calendar=True,
    )
    # All daily canonical bars share session_id="XNYS_2026-01-05" across PRE_MARKET & REGULAR
    assert len({c.session_id for c in norm_5m}) == 1
    assert {c.trading_session for c in norm_5m} == {"PRE_MARKET", "REGULAR"}

    # Under the old 3-tuple key (instrument_id, trading_date, session_id) anchored to 04:00 ET,
    # 09:00..09:55 would collapse into a single 09:00 ET bar. Verify the fixed resample_candles isolates them:
    res_1h, _ = aggregate_context_bars(norm_5m, target_timeframe="1h", calendar=cal, partial_policy="MARK")
    assert [(b.timestamp_start_utc.astimezone(NY_TZ).strftime("%H:%M"), b.timestamp_end_utc.astimezone(NY_TZ).strftime("%H:%M"), b.trading_session) for b in res_1h] == [
        ("09:00", "09:30", "PRE_MARKET"),
        ("09:30", "10:05", "REGULAR"),
    ]
    assert res_1h[0].open == D("100") and res_1h[0].close == D("102") and res_1h[0].volume == D("110")
    assert res_1h[1].open == D("105") and res_1h[1].close == D("109") and res_1h[1].volume == D("1200")

    # 15m aggregation produces exact expected buckets unchanged across 09:00/09:15/09:30/10:00 boundaries
    res_15m, _ = aggregate_context_bars(norm_5m, target_timeframe="15m", calendar=cal, partial_policy="MARK")
    assert [(b.timestamp_start_utc.astimezone(NY_TZ).strftime("%H:%M"), b.trading_session) for b in res_15m] == [
        ("09:00", "PRE_MARKET"),
        ("09:15", "PRE_MARKET"),
        ("09:30", "REGULAR"),
        ("09:45", "REGULAR"),
        ("10:00", "REGULAR"),
    ]


def test_full_day_and_early_close_1h_anchors_and_partial_buckets() -> None:
    cal = USEquityCalendarAdapter(calendar_id="XNYS")
    inst = _eq("JPM", "NYSE")

    # 1. Normal full trading day (2026-01-05 EST): 6 PRE_MARKET + 7 REGULAR + 4 POST_MARKET = 17 1h bars
    full_5m = _gen_day_5m(inst, date(2026, 1, 5), close_hour=16, cal_id="XNYS")
    full_1h = resample_candles(full_5m, "1h", calendar=cal.inner, partial_policy="MARK")
    assert len(full_1h) == 17

    pre_bars = [b for b in full_1h if b.trading_session == "PRE_MARKET"]
    reg_bars = [b for b in full_1h if b.trading_session == "REGULAR"]
    post_bars = [b for b in full_1h if b.trading_session == "POST_MARKET"]

    assert [b.timestamp_start_utc.astimezone(NY_TZ).strftime("%H:%M") for b in pre_bars] == ["04:00", "05:00", "06:00", "07:00", "08:00", "09:00"]
    assert pre_bars[-1].timestamp_end_utc.astimezone(NY_TZ).strftime("%H:%M") == "09:30"
    assert "partial_bucket" in pre_bars[-1].quality_flags

    assert [b.timestamp_start_utc.astimezone(NY_TZ).strftime("%H:%M") for b in reg_bars] == ["09:30", "10:30", "11:30", "12:30", "13:30", "14:30", "15:30"]
    assert all("partial_bucket" not in b.quality_flags for b in reg_bars[:-1])
    assert reg_bars[-1].timestamp_end_utc.astimezone(NY_TZ).strftime("%H:%M") == "16:00"
    assert "partial_bucket" in reg_bars[-1].quality_flags and reg_bars[-1].quality_status == "PARTIAL_DATA"

    assert [b.timestamp_start_utc.astimezone(NY_TZ).strftime("%H:%M") for b in post_bars] == ["16:00", "17:00", "18:00", "19:00"]
    assert all("partial_bucket" not in b.quality_flags for b in post_bars)

    # Reject policy raises on partial final hourly buckets
    with pytest.raises(SchemaValidationError):
        resample_candles(full_5m, "1h", calendar=cal.inner, partial_policy="REJECT")

    # 2. Early-close trading day (2026-11-27, 13:00 ET close): 6 PRE_MARKET + 4 REGULAR (last 12:30-13:00) + 7 POST_MARKET (13:00..19:00)
    ec_5m = _gen_day_5m(inst, date(2026, 11, 27), close_hour=13, cal_id="XNYS")
    ec_1h = resample_candles(ec_5m, "1h", calendar=cal.inner, partial_policy="MARK")
    ec_reg = [b for b in ec_1h if b.trading_session == "REGULAR"]
    ec_post = [b for b in ec_1h if b.trading_session == "POST_MARKET"]
    assert [b.timestamp_start_utc.astimezone(NY_TZ).strftime("%H:%M") for b in ec_reg] == ["09:30", "10:30", "11:30", "12:30"]
    assert ec_reg[-1].timestamp_end_utc.astimezone(NY_TZ).strftime("%H:%M") == "13:00"
    assert "partial_bucket" in ec_reg[-1].quality_flags
    assert [b.timestamp_start_utc.astimezone(NY_TZ).strftime("%H:%M") for b in ec_post] == ["13:00", "14:00", "15:00", "16:00", "17:00", "18:00", "19:00"]
    assert all("partial_bucket" not in b.quality_flags for b in ec_post)


def test_missing_5m_bars_no_forward_fill_and_anchor_preserved() -> None:
    cal = USEquityCalendarAdapter(calendar_id="XNAS")
    inst = _eq("AAPL", "NASDAQ")
    # Simulate missing 09:30 open + missing 09:35..09:40 (e.g., halt): first bar at 09:45 ET must STILL anchor to 09:30 ET!
    bars = [
        _c5(inst, datetime(2020, 3, 9, 9, 45, tzinfo=NY_TZ), o="270", h="275", l="269", c="272", v="1000"),
        _c5(inst, datetime(2020, 3, 9, 9, 50, tzinfo=NY_TZ), o="272", h="276", l="271", c="274", v="1200"),
    ]
    res = resample_candles(bars, "1h", calendar=cal.inner, partial_policy="MARK")
    assert len(res) == 1
    b = res[0]
    assert b.timestamp_start_utc == datetime(2020, 3, 9, 9, 30, tzinfo=NY_TZ).astimezone(UTC)
    assert b.timestamp_end_utc == datetime(2020, 3, 9, 9, 55, tzinfo=NY_TZ).astimezone(UTC)
    assert b.open == D("270") and b.high == D("276") and b.low == D("269") and b.close == D("274") and b.volume == D("2200")
    assert "partial_bucket" in b.quality_flags


def test_dst_transitions_and_multi_instrument_multi_date_isolation() -> None:
    cal = USEquityCalendarAdapter(calendar_id="XNAS")
    aapl = _eq("AAPL", "NASDAQ")
    msft = _eq("MSFT", "NASDAQ")

    # Spring DST (2026-03-09 EDT UTC-4) and Fall EST (2026-11-02 EST UTC-5)
    d_edt = date(2026, 3, 9)
    d_est = date(2026, 11, 2)
    bars: List[CanonicalCandle] = []
    for inst, mult in ((aapl, D("1")), (msft, D("2"))):
        for d in (d_edt, d_est):
            bars.extend([
                _c5(inst, datetime(d.year, d.month, d.day, 9, 25, tzinfo=NY_TZ), o=str(D("10") * mult), h=str(D("12") * mult), l=str(D("9") * mult), c=str(D("11") * mult), v="10", trading_session="PRE_MARKET"),
                _c5(inst, datetime(d.year, d.month, d.day, 9, 30, tzinfo=NY_TZ), o=str(D("20") * mult), h=str(D("25") * mult), l=str(D("19") * mult), c=str(D("24") * mult), v="20", trading_session="REGULAR"),
                _c5(inst, datetime(d.year, d.month, d.day, 15, 55, tzinfo=NY_TZ), o=str(D("30") * mult), h=str(D("31") * mult), l=str(D("29") * mult), c=str(D("30") * mult), v="30", trading_session="REGULAR"),
                _c5(inst, datetime(d.year, d.month, d.day, 16, 0, tzinfo=NY_TZ), o=str(D("40") * mult), h=str(D("42") * mult), l=str(D("39") * mult), c=str(D("41") * mult), v="40", trading_session="POST_MARKET"),
            ])

    res = resample_candles(bars, "1h", calendar=cal.inner, partial_policy="MARK")
    # 2 instruments * 2 dates * 4 session-buckets = 16 output bars
    assert len(res) == 16

    # Check EDT (UTC-4) vs EST (UTC-5) UTC start times for AAPL REGULAR 09:30 ET
    aapl_edt_reg = [b for b in res if b.provider_symbol == "AAPL" and b.trading_date == d_edt and b.trading_session == "REGULAR"]
    aapl_est_reg = [b for b in res if b.provider_symbol == "AAPL" and b.trading_date == d_est and b.trading_session == "REGULAR"]
    assert aapl_edt_reg[0].timestamp_start_utc == datetime(2026, 3, 9, 13, 30, tzinfo=UTC)  # 09:30 EDT = 13:30 UTC
    assert aapl_est_reg[0].timestamp_start_utc == datetime(2026, 11, 2, 14, 30, tzinfo=UTC)  # 09:30 EST = 14:30 UTC

    # No cross-symbol OHLCV bleed and no future leakage beyond source end
    for b in res:
        assert b.event_time_utc <= b.timestamp_end_utc
        assert b.received_at_utc <= b.timestamp_end_utc
        if b.provider_symbol == "AAPL":
            assert b.open in (D("10"), D("20"), D("30"), D("40"))
        else:
            assert b.open in (D("20"), D("40"), D("60"), D("80"))

"""Unit tests for Stage A 5m bar aggregation, feed health/reconnect, and delayed SIP comparator."""
from __future__ import annotations

import json
from datetime import date, datetime, time as dt_time, timedelta, timezone
from decimal import Decimal

import pytest

from ml_data.prospective_shadow import FAKEPACA_SYMBOL, FEED_IEX, FEED_TEST, IEX_WS_URL, TEST_WS_URL
from ml_data.prospective_shadow.aggregator import (
    BarAggregationError,
    BarAggregator5m,
    IncomingBarEvent,
)
from ml_data.prospective_shadow.client import AlpacaStreamRunner, parse_alpaca_ws_json
from ml_data.prospective_shadow.config import ShadowConfigError, ShadowDataCredential, ShadowRuntimeConfig, ShadowSafetyError
from ml_data.prospective_shadow.health import FeedHealthMonitor, StreamStatus
from ml_data.prospective_shadow.sip_comparator import (
    DelayedSipEligibilityError,
    DelayedSipTransportError,
    build_strict_https_sip_transport,
    compare_iex_vs_delayed_sip,
    fetch_delayed_sip_bars,
    parse_sip_json_payload,
)
from ml_data.us.config import USCalendar


def _dt(y: int, m: int, d: int, hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, ss, tzinfo=timezone.utc)


def _ev(
    sym: str = "AAPL",
    ev_ts: datetime = _dt(2026, 6, 15, 13, 30),
    rx_ts: datetime = _dt(2026, 6, 15, 13, 30, 1),
    t_code: str = "b",
    o: str = "190.00",
    h: str = "191.00",
    l: str = "189.50",
    c: str = "190.50",
    v: str = "100",
    feed: str = FEED_IEX,
) -> IncomingBarEvent:
    return IncomingBarEvent.from_alpaca_ws_dict(
        {
            "T": t_code,
            "S": sym,
            "t": ev_ts.isoformat().replace("+00:00", "Z"),
            "o": o,
            "h": h,
            "l": l,
            "c": c,
            "v": v,
        },
        feed_identity=feed,
        received_timestamp_utc=rx_ts,
    )


def test_5m_aggregation_complete_duplicates_out_of_order_and_late_revision():
    agg = BarAggregator5m()
    base = _dt(2026, 6, 15, 13, 30)  # 09:30 ET (EDT = UTC-4 -> REGULAR)

    # 5 constituent 1m bars -> COMPLETE_5M
    for i in range(5):
        res = agg.ingest_event(
            _ev(
                ev_ts=base + timedelta(minutes=i),
                rx_ts=base + timedelta(minutes=i, seconds=1),
                o=str(100 + i),
                h=str(102 + i),
                l=str(99 + i),
                c=str(101 + i),
                v="10",
            )
        )
        assert res["status"] == "ACCEPTED"

    # Exact duplicate suppressed cleanly
    dup = agg.ingest_event(_ev(ev_ts=base + timedelta(minutes=2), o="102", h="104", l="101", c="103", v="10"))
    assert dup["status"] == "DUPLICATE_SUPPRESSED"
    assert agg.duplicate_events_dropped == 1

    # Earlier unseen minute arriving after later minute -> OUT_OF_ORDER_REJECTED (use fresh partial bucket)
    ooo_base = _dt(2026, 6, 15, 13, 40)
    agg.ingest_event(_ev(ev_ts=ooo_base + timedelta(minutes=3), o="110", h="111", l="109", c="110", v="5"))
    ooo = agg.ingest_event(_ev(ev_ts=ooo_base + timedelta(minutes=1), o="109", h="110", l="108", c="109", v="5"))
    assert ooo["status"] == "OUT_OF_ORDER_REJECTED"
    assert len(agg.out_of_order_events) == 1

    # Close ready buckets at 13:35:05 watermark -> closes 13:30..13:35 ONLY
    closed = agg.close_ready_buckets(_dt(2026, 6, 15, 13, 35, 5))
    assert len(closed) == 1
    b0 = closed[0]
    assert b0.timestamp_start_utc == base
    assert b0.timestamp_end_utc == base + timedelta(minutes=5)
    assert b0.trading_date_ny == date(2026, 6, 15)
    assert b0.session_identity == "REGULAR"
    assert b0.open == Decimal("100")
    assert b0.high == Decimal("106")
    assert b0.low == Decimal("99")
    assert b0.close == Decimal("105")
    assert b0.volume == Decimal("50")
    assert b0.observed_sub_bars == 5
    assert b0.quality_state == "COMPLETE_5M"

    # Late 'u' revision after bucket close is NEVER silently mutated into b0; logged as immutable drift record
    late = agg.ingest_event(_ev(ev_ts=base + timedelta(minutes=4), t_code="u", o="104", h="108", l="103", c="107", v="12"))
    assert late["status"] == "LATE_REVISION_LOGGED"
    assert len(agg.late_revisions) == 1
    assert agg.late_revisions[0].reason == "LATE_IEX_REVISION_DRIFT"
    assert b0.close == Decimal("105")

    # Flush incomplete partial bucket (only 1 sub-bar) -> zero synthetic fabrication
    flushed = agg.flush_all_remaining()
    assert len(flushed) == 1
    assert flushed[0].observed_sub_bars == 1
    assert flushed[0].quality_state == "INCOMPLETE_MISSING_SUB_BARS"

    # Explicit missing bucket log contains no synthetic OHLC values
    miss = agg.record_missing_bucket(symbol="JPM", feed_identity=FEED_IEX, bucket_start_utc=_dt(2026, 6, 15, 14, 0))
    assert miss.reason == "IEX_NO_PRINT"
    assert miss.exchange == "XNYS"


def test_session_boundaries_dst_and_float_rejection():
    cal = USCalendar(
        holidays=frozenset({date(2026, 12, 25)}),
        early_closes={date(2026, 11, 27): dt_time(13, 0)},
        verified_years=frozenset({2026}),
    )
    agg = BarAggregator5m(calendar=cal)
    # Winter EST (UTC-5): 09:30 ET == 14:30 UTC -> REGULAR; 08:00 ET == 13:00 UTC -> PRE_MARKET
    assert agg.classify_session_ny(_dt(2026, 12, 10, 14, 30))[1] == "REGULAR"
    assert agg.classify_session_ny(_dt(2026, 12, 10, 13, 0))[1] == "PRE_MARKET"
    assert agg.classify_session_ny(_dt(2026, 11, 27, 18, 0))[1] == "POST_MARKET"  # 13:00 ET early close
    assert agg.classify_session_ny(_dt(2026, 12, 25, 15, 0))[1] == "CLOSED"

    with pytest.raises(BarAggregationError, match="float/bool forbidden"):
        IncomingBarEvent.from_alpaca_ws_dict(
            {"T": "b", "S": "AAPL", "t": "2026-06-15T13:30:00Z", "o": 10.5, "h": 11, "l": 10, "c": 10.8, "v": 1},
            feed_identity=FEED_IEX,
            received_timestamp_utc=_dt(2026, 6, 15, 13, 30, 1),
        )


def test_health_reconnect_406_clock_skew_and_subscription_invariance():
    hm = FeedHealthMonitor(
        feed_identity=FEED_IEX,
        locked_symbols=("AAPL", "JPM"),
        clock_skew_warn_ms=2000,
        base_backoff_seconds=2.0,
        max_backoff_seconds=60.0,
        cooloff_406_seconds=10.0,
    )
    d1 = hm.on_disconnect("tcp reset")
    d2 = hm.on_disconnect("connection limit exceeded", error_code=406)
    assert 2.0 <= d1 <= 60.0
    assert 10.0 <= d2 <= 60.0
    assert hm.connection_limit_406_count == 1
    assert hm.status == StreamStatus.RECONNECT_BACKOFF

    # Reconnect MUST NOT add extra symbols or change feed
    with pytest.raises(ShadowConfigError):
        hm.assert_subscription_invariant(feed_identity=FEED_IEX, symbols=("AAPL", "JPM", "MSFT"))
    with pytest.raises(ShadowSafetyError):
        hm.assert_subscription_invariant(feed_identity="sip", symbols=("AAPL", "JPM"))

    # Clock skew > 2000ms emits warning cleanly
    skew_ms, warn = hm.check_clock_skew(_dt(2026, 6, 15, 13, 30, 0), _dt(2026, 6, 15, 13, 30, 4))
    assert skew_ms == 4000.0
    assert warn is True
    assert hm.clock_skew_warning_count == 1

    # Auth failure
    hm.on_auth_failure(401, "not authenticated")
    assert hm.status == StreamStatus.AUTH_FAILED


def test_stream_runner_json_decoding_and_406_handling():
    cfg = ShadowRuntimeConfig(feed=FEED_TEST, ws_url=TEST_WS_URL, symbols=(FAKEPACA_SYMBOL,))
    runner = AlpacaStreamRunner(runtime_config=cfg)
    assert runner.handle_json_payload('[{"T":"success","msg":"connected"}]')["connected"] is True
    assert runner.handle_json_payload('[{"T":"success","msg":"authenticated"}]')["authenticated"] is True
    assert runner.handle_json_payload('[{"T":"subscription","bars":["FAKEPACA"]}]')["subscribed"] is True

    bar_res = runner.handle_json_payload(
        json.dumps([{"T": "b", "S": "FAKEPACA", "t": "2026-12-07T08:00:00Z", "o": "100", "h": "101", "l": "99", "c": "100.5", "v": 250}]),
        receive_ts_utc=_dt(2026, 12, 7, 8, 0, 1),
    )
    assert bar_res["bars_decoded"] == 1

    err_res = runner.handle_json_payload('[{"T":"error","code":406,"msg":"connection limit exceeded"}]')
    assert err_res["errors"][0]["code"] == 406
    assert runner.health.connection_limit_406_count == 1


def test_delayed_sip_comparator_respects_20m_delay_and_preserves_iex_identity():
    cred = ShadowDataCredential(key_id="PKTEST000", secret_key="SECRET", source="unit-test")
    now = _dt(2026, 12, 7, 21, 20, 0)  # 16:20 ET (T_close + 20m)
    start = _dt(2026, 12, 7, 20, 50, 0)
    too_recent_end = _dt(2026, 12, 7, 21, 10, 0)  # Only 10m old -> inside 15m embargo

    with pytest.raises(DelayedSipEligibilityError):
        fetch_delayed_sip_bars(
            symbol="AAPL",
            start_utc=start,
            end_utc=too_recent_end,
            now_utc=now,
            credential=cred,
            transport=lambda *a: {},
        )

    valid_end = _dt(2026, 12, 7, 21, 0, 0)  # 20m old -> valid
    seen_urls = []

    def _mock_transport(method, url, headers):
        seen_urls.append((method, url))
        return {
            "bars": [
                {"t": "2026-12-07T20:50:00Z", "o": "190.00", "h": "191.50", "l": "189.90", "c": "190.75", "v": 50000},
                {"t": "2026-12-07T20:55:00Z", "o": "190.75", "h": "191.00", "l": "190.10", "c": "190.25", "v": 40000},
            ]
        }

    sip_bars = fetch_delayed_sip_bars(
        symbol="AAPL", start_utc=start, end_utc=valid_end, now_utc=now, credential=cred, transport=_mock_transport
    )
    assert len(seen_urls) == 1
    assert "feed=sip" in seen_urls[0][1]
    assert all(b.feed_identity == "alpaca_rest_sip_delayed_eod" for b in sip_bars)

    # Build 1 IEX 5m bar at 20:50 (20:55 missing in IEX)
    agg = BarAggregator5m()
    for i in range(5):
        agg.ingest_event(
            _ev(
                sym="AAPL",
                ev_ts=start + timedelta(minutes=i),
                rx_ts=start + timedelta(minutes=i, seconds=1),
                o="190.00",
                h="191.00",
                l="190.00",
                c="190.50",
                v="200",
            )
        )
    iex_bars = agg.flush_all_remaining()
    orig_close = iex_bars[0].close

    report = compare_iex_vs_delayed_sip(symbol="AAPL", iex_bars=iex_bars, sip_bars=sip_bars, feed_disconnect_count=1)
    assert report.iex_bar_count == 1
    assert report.sip_bar_count == 2
    assert report.bar_count_diff == -1
    assert report.matched_bar_count == 1
    assert len(report.missing_in_iex_timestamps) == 1
    assert report.max_abs_high_diff == Decimal("0.50")
    assert report.max_abs_close_diff == Decimal("0.25")
    assert report.total_volume_iex == Decimal("1000")
    assert report.total_volume_sip == Decimal("90000")
    assert report.feed_disconnect_count == 1
    # Verify IEX bar never overwritten by SIP close
    assert iex_bars[0].close == orig_close
    assert iex_bars[0].feed_identity == FEED_IEX


def test_f01_exact_numeric_fakepaca_json_decoding_and_bad_constants():
    """F-01 mandatory regression: unquoted JSON decimals decode cleanly via parse_float=Decimal."""
    raw_wire_payload = (
        '[{"T":"b","S":"FAKEPACA","o":132.65,"h":136,"l":132.12,'
        '"c":134.65,"v":205,"t":"2026-12-07T08:52:00Z","n":16,"vw":133.7}]'
    )
    cfg = ShadowRuntimeConfig(feed=FEED_TEST, ws_url=TEST_WS_URL, symbols=(FAKEPACA_SYMBOL,))
    runner = AlpacaStreamRunner(runtime_config=cfg)
    res = runner.handle_json_payload(raw_wire_payload, receive_ts_utc=_dt(2026, 12, 7, 8, 52, 1))
    assert res["bars_decoded"] == 1
    assert res["decoded_symbols"] == ["FAKEPACA"]

    flushed = runner.aggregator.flush_all_remaining()
    assert len(flushed) == 1
    bar = flushed[0]
    assert type(bar.open) is Decimal and bar.open == Decimal("132.65")
    assert type(bar.high) is Decimal and bar.high == Decimal("136")
    assert type(bar.low) is Decimal and bar.low == Decimal("132.12")
    assert type(bar.close) is Decimal and bar.close == Decimal("134.65")
    assert type(bar.volume) is Decimal and bar.volume == Decimal("205")

    parsed_item = parse_alpaca_ws_json(raw_wire_payload)[0]
    ev = IncomingBarEvent.from_alpaca_ws_dict(
        parsed_item,
        feed_identity=FEED_TEST,
        received_timestamp_utc=_dt(2026, 12, 7, 8, 52, 1),
    )
    assert type(ev.open) is Decimal
    assert ev.provenance_metadata["vw"] == "133.7"
    assert ev.provenance_metadata["trade_count"] == 16 and type(ev.provenance_metadata["trade_count"]) is int

    # Non-finite JSON constants, bool, naive timestamp, negative/bad n, and malformed JSON must fail closed
    for bad_json in (
        '[{"T":"b","S":"FAKEPACA","o":NaN,"h":136,"l":132,"c":134,"v":10,"t":"2026-12-07T08:52:00Z"}]',
        '[{"T":"b","S":"FAKEPACA","o":Infinity,"h":136,"l":132,"c":134,"v":10,"t":"2026-12-07T08:52:00Z"}]',
        '[{"T":"b","S":"FAKEPACA","o":true,"h":136,"l":132,"c":134,"v":10,"t":"2026-12-07T08:52:00Z"}]',
        '[{"T":"b","S":"FAKEPACA","o":132,"h":136,"l":132,"c":134,"v":10,"t":"2026-12-07T08:52:00Z","n":true}]',
        '[{"T":"b","S":"FAKEPACA","o":132,"h":136,"l":132,"c":134,"v":10,"t":"2026-12-07T08:52:00Z","n":-1}]',
        '[{"T":"b","S":"FAKEPACA","o":132,"h":136,"l":132,"c":134,"v":10,"t":"2026-12-07T08:52:00Z","vw":0}]',
        '[{"T":"b","S":"FAKEPACA","o":132,"h":136,"l":132,"c":134,"v":10,"t":"2026-12-07T08:52:00"}]',
        '{malformed-json',
    ):
        with pytest.raises(BarAggregationError):
            runner.handle_json_payload(bad_json, receive_ts_utc=_dt(2026, 12, 7, 8, 52, 1))


def test_f05_sip_redirect_rejection_and_decimal_parsing():
    """F-05: 301/302/303/307/308 redirects fail closed, and SIP JSON parses strictly as Decimal."""
    import urllib.request
    from io import BytesIO
    from ml_data.prospective_shadow.sip_comparator import _StrictNoRedirectHandler

    handler = _StrictNoRedirectHandler()
    req = urllib.request.Request("https://data.alpaca.markets/v2/stocks/AAPL/bars")
    for status in (301, 302, 303, 307, 308):
        with pytest.raises(ShadowSafetyError, match="never follows redirects"):
            getattr(handler, f"http_error_{status}")(req, BytesIO(b""), status, "Redirect", {"Location": "https://evil.example/"})

    class _FakeResp:
        def __init__(self, status: int, body: bytes) -> None:
            self.status = status
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _RedirectOpener:
        def __init__(self, status: int) -> None:
            self.status = status

        def open(self, req_obj, timeout=15.0):
            return _FakeResp(self.status, b"")

    for status in (301, 302, 303, 307, 308):
        t = build_strict_https_sip_transport(opener=_RedirectOpener(status), unbudgeted_test_opener=True)
        with pytest.raises(ShadowSafetyError, match="redirect"):
            t("GET", "https://data.alpaca.markets/v2/stocks/AAPL/bars?feed=sip", {})

    class _JsonOpener:
        def __init__(self, status: int, body: bytes) -> None:
            self.status = status
            self.body = body

        def open(self, req_obj, timeout=15.0):
            return _FakeResp(self.status, self.body)

    # Decimal JSON payload without binary float round-trip
    good_t = build_strict_https_sip_transport(
        opener=_JsonOpener(200, b'{"bars":[{"t":"2026-12-07T20:50:00Z","o":190.123,"h":191.5,"l":189.9,"c":190.75,"v":50000}]}'),
        unbudgeted_test_opener=True,
    )
    cred = ShadowDataCredential(key_id="PKTEST000", secret_key="SECRET", source="unit-test")
    bars = fetch_delayed_sip_bars(
        symbol="AAPL",
        start_utc=_dt(2026, 12, 7, 20, 50),
        end_utc=_dt(2026, 12, 7, 21, 0),
        now_utc=_dt(2026, 12, 7, 21, 20),
        credential=cred,
        transport=good_t,
    )
    assert len(bars) == 1
    assert type(bars[0].open) is Decimal and bars[0].open == Decimal("190.123")

    # Non-finite JSON constants and HTTP 500 fail closed
    with pytest.raises(DelayedSipTransportError):
        parse_sip_json_payload(b'{"bars":[{"o":NaN}]}')
    err_t = build_strict_https_sip_transport(opener=_JsonOpener(500, b'{"error":"server"}'), unbudgeted_test_opener=True)
    with pytest.raises(DelayedSipTransportError, match="500"):
        err_t("GET", "https://data.alpaca.markets/v2/stocks/AAPL/bars?feed=sip", {})

    # Mock returning raw float must also fail closed inside fetch_delayed_sip_bars
    with pytest.raises(DelayedSipTransportError, match="float/bool forbidden"):
        fetch_delayed_sip_bars(
            symbol="AAPL",
            start_utc=_dt(2026, 12, 7, 20, 50),
            end_utc=_dt(2026, 12, 7, 21, 0),
            now_utc=_dt(2026, 12, 7, 21, 20),
            credential=cred,
            transport=lambda *a: {"bars": [{"t": "2026-12-07T20:50:00Z", "o": 190.5, "h": 191, "l": 190, "c": 190.5, "v": 1}]},
        )


def test_v314_production_iex_runner_rth_enforcement_counters_and_unknown_feed(tmp_path, monkeypatch):
    """V3.14 Sections 4, 7, 9: Enforce RTH-only on FEED_IEX, separate counters cleanly, & reject bypasses."""
    import asyncio
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo
    import aiohttp

    import ml_data.prospective_shadow.config as ps_cfg
    from ml_data.prospective_shadow.storage import GIB, ShadowStorageWriter, StorageCircuitBreaker, reset_process_storage_accounting_for_root

    # 1. Global aggregator default is strict RTH-only
    assert BarAggregator5m().regular_session_only is True

    # 2. Temporarily test FEED_IEX path strictly under pytest monkeypatch (source defaults remain False)
    monkeypatch.setattr(ps_cfg, "_STAGE_A_LIVE_IEX_AUTHORIZED", True)
    monkeypatch.setattr(ps_cfg, "LIVE_INGESTION_ENABLED", True)
    iex_cfg = ShadowRuntimeConfig(
        feed=FEED_IEX,
        ws_url=IEX_WS_URL,
        symbols=("AAPL",),
        live_ingestion_enabled=True,
    )

    # Default IEX runner creates RTH-only aggregator + logs RTH diagnostic
    runner = AlpacaStreamRunner(runtime_config=iex_cfg)
    assert runner.aggregator.regular_session_only is True
    assert runner.rth_policy_enforced is True
    assert any(ev.event_kind == "RTH_POLICY_CONFIGURED" and ev.details.get("regular_session_only") is True for ev in runner.health.events)

    # Injecting permissive aggregator into FEED_IEX fails closed
    with pytest.raises(ShadowConfigError, match="regular_session_only=True"):
        AlpacaStreamRunner(runtime_config=iex_cfg, aggregator=BarAggregator5m(regular_session_only=False))

    # Unknown feed fails closed even on duck-typed config
    bad_cfg = SimpleNamespace(
        feed="polygon",
        ws_url=TEST_WS_URL,
        symbols=("AAPL",),
        live_ingestion_enabled=False,
        live_activation_approval_id=None,
        t_shadow_start_utc=None,
    )
    with pytest.raises(ShadowConfigError, match="Unsupported feed"):
        AlpacaStreamRunner(runtime_config=bad_cfg)  # type: ignore[arg-type]

    # Post-init mutation of regular_session_only on FEED_IEX fails closed
    mut_runner = AlpacaStreamRunner(runtime_config=iex_cfg)
    mut_runner.aggregator.regular_session_only = False
    with pytest.raises(ShadowConfigError, match="RTH policy violation"):
        mut_runner.handle_json_payload("[]", receive_ts_utc=_dt(2026, 12, 7, 14, 30))

    # 3. Full FEED_IEX offline session verifying Nasdaq 23/5 + pre/post exclusion and exact 5 counters
    ny_tz = ZoneInfo("America/New_York")

    def _et(y: int, m: int, d: int, hh: int, mm: int) -> str:
        return datetime(y, m, d, hh, mm, tzinfo=ny_tz).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    class _FakeMsg:
        def __init__(self, t, data=None):
            self.type = t
            self.data = data

    class _FakeWS:
        def __init__(self, frames):
            self._frames = list(frames)
            self.sent = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def send_json(self, p):
            self.sent.append(p)

        async def receive(self):
            return self._frames.pop(0) if self._frames else _FakeMsg(aiohttp.WSMsgType.CLOSE)

        async def close(self):
            return None

    rth_1 = [{"T": "b", "S": "AAPL", "t": _et(2026, 12, 7, 9, 30 + i), "o": "190", "h": "191", "l": "189", "c": "190.5", "v": "10"} for i in range(5)]
    oos_mixed = [
        {"T": "b", "S": "AAPL", "t": _et(2026, 12, 7, 4, 0), "o": "190", "h": "191", "l": "189", "c": "190.5", "v": "10"},    # premarket
        {"T": "b", "S": "AAPL", "t": _et(2026, 12, 7, 16, 0), "o": "190", "h": "191", "l": "189", "c": "190.5", "v": "10"},   # postmarket
        {"T": "b", "S": "AAPL", "t": _et(2026, 12, 7, 21, 0), "o": "190", "h": "191", "l": "189", "c": "190.5", "v": "10"},   # Nasdaq 23/5 night
        {"T": "b", "S": "AAPL", "t": _et(2026, 12, 7, 23, 59), "o": "190", "h": "191", "l": "189", "c": "190.5", "v": "10"},  # Nasdaq 23/5 night
        {"T": "b", "S": "AAPL", "t": _et(2026, 12, 8, 3, 55), "o": "190", "h": "191", "l": "189", "c": "190.5", "v": "10"},   # Nasdaq 23/5 night end
    ]
    # Include exact duplicate retry of RTH minute 09:30 -> decoded again, NOT double-counted in bars_accepted!
    dup_retry = [{"T": "b", "S": "AAPL", "t": _et(2026, 12, 7, 9, 30), "o": "190", "h": "191", "l": "189", "c": "190.5", "v": "10"}]
    bad_frame = '[{"T":"b","S":"AAPL","o":NaN,"h":191,"l":189,"c":190,"v":10,"t":"2026-12-07T14:35:00Z"}]'

    root = tmp_path / "iex_rth_root"
    reset_process_storage_accounting_for_root(root)
    writer = ShadowStorageWriter(root, circuit_breaker=StorageCircuitBreaker(root, free_bytes_fn=lambda _: 45 * GIB))

    ws = _FakeWS(
        [
            _FakeMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"connected"}]'),
            _FakeMsg(aiohttp.WSMsgType.TEXT, '[{"T":"success","msg":"authenticated"}]'),
            _FakeMsg(aiohttp.WSMsgType.TEXT, '[{"T":"subscription","bars":["AAPL"]}]'),
            _FakeMsg(aiohttp.WSMsgType.TEXT, json.dumps(rth_1 + oos_mixed)),
            _FakeMsg(aiohttp.WSMsgType.TEXT, json.dumps(dup_retry)),
            _FakeMsg(aiohttp.WSMsgType.TEXT, bad_frame),
        ]
    )
    sess_runner = AlpacaStreamRunner(runtime_config=iex_cfg)
    cred = ShadowDataCredential(key_id="PKTEST", secret_key="SECRET", source="test")
    # Watermark after Dec 7 09:35 ET (14:35:10 UTC)
    rep = asyncio.run(
        sess_runner.run_session_async(
            ws_factory=lambda _: ws,
            credential=cred,
            storage_writer=writer,
            clock_fn=lambda: _dt(2026, 12, 7, 14, 35, 10),
            max_frames=6,
        )
    )
    assert rep.rth_policy_enforced is True
    assert rep.bars_decoded == 11  # 5 RTH + 5 out-of-session + 1 duplicate retry
    assert rep.bars_accepted == 5  # Strictly the 5 distinct valid RTH frames!
    assert rep.bars_rejected_out_of_session == 5
    assert rep.bars_rejected_invalid == 1
    assert rep.bars_persisted == 1
    assert rep.closed_ready_bars_count == 1
    assert len(sess_runner.aggregator.missing_bars) == 0
    assert sess_runner.health.missing_bar_count == 0
    assert sess_runner.health.disconnect_count == 0  # Out-of-session exclusions NEVER record a disconnect
    assert rep.halted_reason is None
    assert any(ev.event_kind == "SESSION_RTH_POLICY" for ev in sess_runner.health.events)

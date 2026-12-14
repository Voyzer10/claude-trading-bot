"""Offline tests for the Alpaca adapter: in-memory transports and a fake credential only (no network, no secrets)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from ml_data.calendars.verified_schedules import build_verified_us_equity_calendar
from ml_data.providers import (
    BarsRequest,
    CapabilityUnavailableError,
    DataKind,
    EntitlementError,
    EntitlementStatus,
    HistoricalBarsProvider,
    HoldoutAccessError,
    LatencyMode,
    LicenceError,
    PaginationIncompleteError,
    ProviderPolicyError,
    RateLimitedError,
    RequestValidationError,
    SecurityMetadataProvider,
    StorageRights,
    Support,
    normalize_asof_date,
)
from ml_data.providers.alpaca_adapter import (
    ALPACA_ADAPTER_VERSION,
    AlpacaBarsAdapter,
    AlpacaSecurityMetadataAdapter,
    alpaca_basic_descriptor,
)
from ml_data.tests.us.fixtures import TEST_CRED, FakeAlpacaTransport
from ml_data.us import AlpacaDataClient, AlpacaHistoricalStocks
from ml_data.us.client import AlpacaHTTPResponse

UTC = timezone.utc
NOW = datetime(2026, 12, 8, tzinfo=UTC)
HDR = {"X-RateLimit-Limit": "200", "X-RateLimit-Remaining": "199", "X-Request-ID": "req-test"}


class BarsTransport:
    """Two pages of 2024 bars; optional repeated token, 403 or 429."""

    def __init__(self, *, mode: str = "ok") -> None:
        self.mode, self.calls = mode, []

    def __call__(self, method, url, headers, params, timeout_s):
        p = dict(params or {})
        self.calls.append((method, url, p))
        if self.mode == "403":
            return AlpacaHTTPResponse(403, {"message": "subscription does not permit querying recent SIP data"}, HDR)
        if self.mode == "429":
            return AlpacaHTTPResponse(429, {"message": "too many requests"}, {**HDR, "X-RateLimit-Remaining": "0"})
        if p.get("page_token") == "b2":
            nxt = "b2" if self.mode == "loop" else None
            return AlpacaHTTPResponse(200, {"bars": {"MSFT": [
                {"t": "2024-03-05T14:30:00Z", "o": 400.0, "h": 401.0, "l": 399.5, "c": 400.5, "v": 1500, "n": 10, "vw": 400.2}]},
                "next_page_token": nxt}, HDR)
        return AlpacaHTTPResponse(200, {"bars": {"AAPL": [
            {"t": "2024-03-05T14:30:00Z", "o": 170.0, "h": 171.0, "l": 169.5, "c": 170.5, "v": 2000, "n": 20, "vw": 170.2},
            {"t": "2024-03-05T14:35:00Z", "o": 170.5, "h": 171.5, "l": 170.0, "c": 171.0, "v": 1800, "n": 18, "vw": 170.9},
            {"t": "2024-03-05T15:00:00Z", "o": 171.0, "h": 171.2, "l": 170.8, "c": 171.1, "v": 900, "n": 9, "vw": 171.0}]},
            "next_page_token": "b2"}, HDR)


def _shared_limiter():
    from ml_data.providers.alpaca_rate_limit import SharedAlpacaRateLimiter, alpaca_basic_budget
    from ml_data.providers.rate_limit import RateLimiterRegistry

    clock = {"t": 0.0}

    def sleep(s):
        clock["t"] += s
    reg = RateLimiterRegistry(clock=lambda: clock["t"], sleeper=sleep)
    return SharedAlpacaRateLimiter(reg.limiter(alpaca_basic_budget()), wall_clock=lambda: 1_700_000_000.0 + clock["t"])


def _hist(transport, *, rate_limiter=None, **kw):
    client = AlpacaDataClient(credential=TEST_CRED, transport=transport, sleeper=lambda s: None, max_retries=0,
                              rate_limiter=rate_limiter or _shared_limiter())
    return AlpacaHistoricalStocks(client=client, calendar=build_verified_us_equity_calendar(), **kw)


def _req(**kw):
    base = dict(symbols=("AAPL", "MSFT"), timeframe="5m", start_utc=datetime(2024, 3, 5, 14, 30, tzinfo=UTC),
                end_utc=datetime(2024, 3, 5, 15, 0, tzinfo=UTC), feed="iex", adjustment="raw")
    base.update(kw)
    return BarsRequest(**base)


def test_descriptor_declares_only_implemented_capabilities():
    d = alpaca_basic_descriptor()
    assert d.adapter_version == ALPACA_ADAPTER_VERSION and not d.is_paid
    assert d.licence.storage_rights is StorageRights.NOT_CONFIRMED and not d.licence.redistribution_allowed
    bars = d.capability(DataKind.BARS)
    assert bars.coverage_start.year == 2016 and bars.entitlement is EntitlementStatus.ASSUMED_FROM_PUBLIC_DOCS
    assert bars.coverage_end_lag == timedelta(minutes=15)
    for k in (DataKind.TRADES, DataKind.QUOTES, DataKind.CORPORATE_ACTIONS, DataKind.LISTING_HISTORY):
        with pytest.raises(CapabilityUnavailableError):
            d.capability(k)
    with pytest.raises(LicenceError):
        alpaca_basic_descriptor(storage_confirmation_ref="OWNER-O2-TEST")
    assert bars.point_in_time is Support.UNKNOWN and bars.delisted_coverage is Support.UNKNOWN
    assert bars.latency_mode is LatencyMode.HISTORICAL_ONLY and bars.known_limitations
    assert d.capability(DataKind.SECURITY_METADATA).point_in_time is Support.NOT_SUPPORTED


def test_descriptor_feeds_and_timeframes_are_configurable_subsets_only():
    d = alpaca_basic_descriptor(feeds=("iex",), timeframes=("5m",))
    assert d.capability(DataKind.BARS).feeds == ("iex",) and d.capability(DataKind.BARS).timeframes == ("5m",)
    for bad in (dict(feeds=("delayed_sip",)), dict(timeframes=("1d",)), dict(feeds=())):
        with pytest.raises(ProviderPolicyError):
            alpaca_basic_descriptor(**bad)
    a = AlpacaBarsAdapter(_hist(BarsTransport()), descriptor=d, now_fn=lambda: NOW)
    with pytest.raises(CapabilityUnavailableError):
        a.fetch_bars(_req(feed="sip"))
    assert alpaca_basic_descriptor(entitlement_confirmation_ref="A1-PROBE-TEST").capability(DataKind.BARS).entitlement \
        is EntitlementStatus.CONFIRMED


def test_adapter_requires_injected_instances():
    with pytest.raises(ProviderPolicyError):
        AlpacaBarsAdapter(object())
    with pytest.raises(ProviderPolicyError):
        AlpacaSecurityMetadataAdapter(object())


def test_adapter_refuses_raw_page_checkpoints_without_storage_rights(tmp_path):
    from ml_data.tests.providers.test_o2_storage_authorization import NOW as O2_NOW, write_o2_bundle

    with pytest.raises(LicenceError):
        AlpacaBarsAdapter(_hist(BarsTransport(), checkpoint_dir=str(tmp_path / "ck")))
    assert not (tmp_path / "ck").exists()
    with pytest.raises(LicenceError):
        alpaca_basic_descriptor(storage_confirmation_ref="OWNER-O2-TEST")
    jp = write_o2_bundle(tmp_path / "o2", feeds=["iex"], intervals=["5m"], storage_roots=["TEMP", str(tmp_path / "ck")])
    desc = alpaca_basic_descriptor(
        o2_authorization_path=jp,
        evidence_base_dir=tmp_path / "o2",
        now_utc=O2_NOW,
        storage_root=tmp_path / "ck",
        feeds=("iex",),
        timeframes=("5m",),
    )
    assert desc.licence.storage_rights is StorageRights.APPROVED
    AlpacaBarsAdapter(_hist(BarsTransport(), checkpoint_dir=str(tmp_path / "ck")), descriptor=desc, now_fn=lambda: O2_NOW)


def test_fetch_bars_maps_to_contract_half_open():
    tr = BarsTransport()
    a = AlpacaBarsAdapter(_hist(tr), now_fn=lambda: NOW)
    assert isinstance(a, HistoricalBarsProvider)
    res = a.fetch_bars(_req())
    aapl = res.bars_by_symbol["AAPL"]
    assert [b.start_utc.minute for b in aapl] == [30, 35]  # the bar stamped exactly at end (15:00) is dropped
    assert res.out_of_range_dropped >= 1
    b = aapl[0]
    assert b.open == Decimal("170.0") and isinstance(b.volume, Decimal) and b.end_utc - b.start_utc == timedelta(minutes=5)
    assert b.provider_id == "alpaca" and b.feed == "iex" and b.adjustment == "raw"
    assert len(res.bars_by_symbol["MSFT"]) == 1 and res.pages_fetched == 2 and res.pagination_complete
    sent = tr.calls[0][2]
    assert sent["timeframe"] == "5Min" and sent["feed"] == "iex" and sent["adjustment"] == "raw"
    assert a.fetch_bars(_req()).content_sha256() == res.content_sha256()
    assert res.descriptor_sha256 == a.descriptor.sha256 and res.adapter_version == ALPACA_ADAPTER_VERSION
    assert all(b.start_utc.tzinfo is not None and b.start_utc.utcoffset() == timedelta(0) for b in aapl)


def test_policy_refusals_happen_before_any_request():
    tr = BarsTransport()
    a = AlpacaBarsAdapter(_hist(tr), now_fn=lambda: NOW)
    with pytest.raises(CapabilityUnavailableError):
        a.fetch_bars(_req(start_utc=datetime(2015, 6, 1, 14, 30, tzinfo=UTC), end_utc=datetime(2015, 6, 1, 15, tzinfo=UTC)))
    with pytest.raises(HoldoutAccessError):
        a.fetch_bars(_req(start_utc=datetime(2025, 12, 31, 14, 30, tzinfo=UTC), end_utc=datetime(2026, 1, 2, 15, tzinfo=UTC)))
    with pytest.raises(CapabilityUnavailableError):
        a.fetch_bars(_req(feed="delayed_sip"))
    with pytest.raises(CapabilityUnavailableError):
        a.fetch_bars(_req(timeframe="1d"))
    late = AlpacaBarsAdapter(_hist(tr), now_fn=lambda: datetime(2024, 3, 5, 15, 5, tzinfo=UTC))
    with pytest.raises(CapabilityUnavailableError):
        late.fetch_bars(_req())  # inside the restricted latest-15-minutes window
    assert tr.calls == []


def test_error_mapping():
    with pytest.raises(EntitlementError):
        AlpacaBarsAdapter(_hist(BarsTransport(mode="403")), now_fn=lambda: NOW).fetch_bars(_req(feed="sip"))
    with pytest.raises(RateLimitedError):
        AlpacaBarsAdapter(_hist(BarsTransport(mode="429")), now_fn=lambda: NOW).fetch_bars(_req())
    with pytest.raises(PaginationIncompleteError):
        AlpacaBarsAdapter(_hist(BarsTransport(mode="loop")), now_fn=lambda: NOW).fetch_bars(_req())


def test_security_metadata_in_memory():
    client = AlpacaDataClient(credential=TEST_CRED, transport=FakeAlpacaTransport(), sleeper=lambda s: None,
                              rate_limiter=_shared_limiter())
    m = AlpacaSecurityMetadataAdapter(client, now_fn=lambda: datetime(2025, 6, 2, tzinfo=UTC))
    assert isinstance(m, SecurityMetadataProvider)
    recs = m.list_securities()
    syms = {(r.symbol, r.status) for r in recs}
    assert ("AAPL", "ACTIVE") in syms and ("OLDCO", "INACTIVE") in syms and ("BRK.A", "ACTIVE") in syms
    assert all(r.provider_id == "alpaca" and r.as_of_utc == datetime(2025, 6, 2, tzinfo=UTC) for r in recs)
    assert [r.symbol for r in recs] == sorted(r.symbol for r in recs)


def test_adapter_module_is_not_imported_by_package_init():
    import subprocess
    import sys

    # Provider-specific adapters are opt-in: importing the contracts or the harness must not load them.
    code = ("import sys, ml_data.providers, ml_data.providers.fake, ml_data.providers.resumable, ml_data.strategy_harness; "
            "bad = [m for m in sys.modules if m.startswith('ml_data.providers.') and m.endswith('_adapter')]; "
            "print(bad); sys.exit(1 if bad else 0)")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr


def test_adapters_refuse_a_client_without_the_shared_budget():
    from ml_data.us.config import AlpacaRateLimiter

    plain = AlpacaDataClient(credential=TEST_CRED, transport=BarsTransport(), sleeper=lambda s: None,
                             rate_limiter=AlpacaRateLimiter())
    with pytest.raises(ProviderPolicyError):
        AlpacaBarsAdapter(AlpacaHistoricalStocks(client=plain, calendar=build_verified_us_equity_calendar()))
    with pytest.raises(ProviderPolicyError):
        AlpacaSecurityMetadataAdapter(plain)


def test_every_alpaca_page_draws_from_the_shared_budget():
    lim = _shared_limiter()
    a = AlpacaBarsAdapter(_hist(BarsTransport(), rate_limiter=lim), now_fn=lambda: NOW)
    a.fetch_bars(_req())
    assert lim.shared.granted == 2          # two pages -> two grants from the shared scope
    assert a.rate_limiter is lim.shared


class AsofMappingTransport:
    """Offline Alpaca mock resolving symbol+asof independently of wall-clock today()."""

    def __init__(self, *, tampered_asof: str | None = None) -> None:
        self.calls = []
        self.tampered_asof = tampered_asof

    def __call__(self, method, url, headers, params, timeout_s):
        p = dict(params or {})
        self.calls.append((method, url, p))
        syms = [s.strip() for s in str(p.get("symbols") or "").split(",") if s.strip()]
        asof_str = p.get("asof")
        bars_map = {}
        for s in syms:
            if s == "FB" and asof_str == "2019-12-31":
                bars_map[s] = [
                    {"t": "2019-12-31T14:30:00Z", "o": 204.0, "h": 205.0, "l": 203.5, "c": 204.5, "v": 500, "n": 5, "vw": 204.2}
                ]
            elif s == "META" and asof_str == "2023-06-15":
                bars_map[s] = [
                    {"t": "2019-12-31T14:30:00Z", "o": 204.0, "h": 205.0, "l": 203.5, "c": 204.5, "v": 500, "n": 5, "vw": 204.2}
                ]
            elif s == "DOW" and asof_str == "2016-06-01":
                bars_map[s] = [
                    {"t": "2016-06-01T14:30:00Z", "o": 51.0, "h": 51.5, "l": 50.8, "c": 51.2, "v": 300, "n": 3, "vw": 51.1}
                ]
            elif s == "DOW" and asof_str == "2020-06-01":
                bars_map[s] = [
                    {"t": "2020-06-01T14:30:00Z", "o": 38.0, "h": 38.5, "l": 37.8, "c": 38.2, "v": 400, "n": 4, "vw": 38.1}
                ]
            else:
                bars_map[s] = []
        return AlpacaHTTPResponse(200, {"bars": bars_map, "next_page_token": None}, HDR)


def test_asof_forwarded_unchanged_and_retained_in_provenance():
    tr = AsofMappingTransport()
    a = AlpacaBarsAdapter(_hist(tr), now_fn=lambda: NOW)
    r_old = _req(symbols=("FB",), start_utc=datetime(2019, 12, 31, 14, 30, tzinfo=UTC),
                 end_utc=datetime(2019, 12, 31, 15, 0, tzinfo=UTC), feed="sip",
                 asof=date(2019, 12, 31), require_asof=True)
    res_old = a.fetch_bars(r_old)
    assert tr.calls[0][2]["asof"] == "2019-12-31"
    assert res_old.asof == date(2019, 12, 31) and "asof=2019-12-31" in res_old.notes
    bar_old = res_old.bars_by_symbol["FB"][0]
    assert bar_old.asof == date(2019, 12, 31) and bar_old.start_utc == datetime(2019, 12, 31, 14, 30, tzinfo=UTC)
    assert bar_old.asof != bar_old.start_utc  # mapping date kept distinct from bar timestamp

    r_new = _req(symbols=("META",), start_utc=datetime(2019, 12, 31, 14, 30, tzinfo=UTC),
                 end_utc=datetime(2019, 12, 31, 15, 0, tzinfo=UTC), feed="sip",
                 asof=date(2023, 6, 15), require_asof=True)
    res_new = a.fetch_bars(r_new)
    assert tr.calls[1][2]["asof"] == "2023-06-15"
    bar_new = res_new.bars_by_symbol["META"][0]
    assert bar_new.open == bar_old.open and bar_new.close == bar_old.close and bar_new.asof == date(2023, 6, 15)


def test_asof_missing_or_invalid_fails_closed_and_never_uses_today():
    with pytest.raises(RequestValidationError):
        _req(require_asof=True, asof=None)
    for bad in (datetime(2024, 3, 5, tzinfo=UTC), "2024-03-05", True, 20240305, date(1850, 1, 1)):
        with pytest.raises(RequestValidationError):
            _req(asof=bad)  # type: ignore[arg-type]

    tr = AsofMappingTransport()
    a = AlpacaBarsAdapter(_hist(tr), now_fn=lambda: datetime(2024, 3, 6, 12, 0, tzinfo=UTC))
    with pytest.raises(RequestValidationError):
        a.fetch_bars(_req(asof=date(2024, 3, 7)))  # future relative to now_fn
    # Ordinary non-historical request stays compatible without injecting wall-clock asof
    a.fetch_bars(_req(asof=None, require_asof=False))
    assert "asof" not in tr.calls[0][2]


def test_asof_timezone_date_normalization():
    ny = ZoneInfo("America/New_York")
    # 2020-01-01T01:30Z is 2019-12-31 20:30 in New York -> date(2019, 12, 31)
    d_ny = normalize_asof_date(datetime(2020, 1, 1, 1, 30, tzinfo=UTC), tz=ny)
    assert d_ny == date(2019, 12, 31)
    assert normalize_asof_date(date(2018, 10, 31)) == date(2018, 10, 31)
    for bad in (datetime(2020, 1, 1, 1, 30), True, "2020-01-01", 123):
        with pytest.raises(RequestValidationError):
            normalize_asof_date(bad)


def test_asof_fingerprint_separation_and_fake_symbol_lifecycle():
    from ml_data.providers.fake import FakeBarsProvider, fake_descriptor
    from ml_data.providers.resumable import request_fingerprint

    d = alpaca_basic_descriptor()
    base = _req(symbols=("DOW",), start_utc=datetime(2016, 6, 1, 14, 30, tzinfo=UTC),
                end_utc=datetime(2016, 6, 1, 15, 0, tzinfo=UTC), feed="sip", asof=date(2016, 6, 1))
    diff_asof = _req(symbols=("DOW",), start_utc=datetime(2016, 6, 1, 14, 30, tzinfo=UTC),
                     end_utc=datetime(2016, 6, 1, 15, 0, tzinfo=UTC), feed="sip", asof=date(2020, 6, 1))
    assert request_fingerprint(d.provider_id, d.adapter_version, base) != request_fingerprint(
        d.provider_id, d.adapter_version, diff_asof)
    assert "asof" in base.to_dict() and base.to_dict()["asof"] == "2016-06-01"

    # Synthetic same-security symbol change (FB -> META) and recycled ticker (DOW old vs new)
    mappings = (
        ("FB", date(2012, 5, 18), date(2022, 6, 9), "ENTITY_META"),
        ("META", date(2022, 6, 9), None, "ENTITY_META"),
        ("DOW", date(2016, 1, 1), date(2017, 9, 1), "ENTITY_DOW_CHEM_OLD"),
        ("DOW", date(2019, 4, 2), None, "ENTITY_DOW_INC_NEW"),
    )
    fp = FakeBarsProvider(symbol_mappings=mappings, now_utc=NOW)
    r_fb = fp.fetch_bars(_req(symbols=("FB",), feed="synthetic", start_utc=datetime(2018, 3, 5, 14, 30, tzinfo=UTC),
                              end_utc=datetime(2018, 3, 5, 15, 0, tzinfo=UTC), asof=date(2019, 12, 31), require_asof=True))
    r_meta = fp.fetch_bars(_req(symbols=("META",), feed="synthetic", start_utc=datetime(2018, 3, 5, 14, 30, tzinfo=UTC),
                                end_utc=datetime(2018, 3, 5, 15, 0, tzinfo=UTC), asof=date(2023, 6, 15), require_asof=True))
    assert r_fb.bars_by_symbol["FB"][0].open == r_meta.bars_by_symbol["META"][0].open
    # Asking for FB after its rename does NOT leak ENTITY_META through present-day mapping
    r_fb_late = fp.fetch_bars(_req(symbols=("FB",), feed="synthetic", start_utc=datetime(2018, 3, 5, 14, 30, tzinfo=UTC),
                                   end_utc=datetime(2018, 3, 5, 15, 0, tzinfo=UTC), asof=date(2023, 6, 15), require_asof=True))
    assert r_fb_late.bars_by_symbol["FB"] == ()
    # Reused ticker DOW at 2016 vs 2020 yields two distinct entity price series
    d_old = fp.fetch_bars(_req(symbols=("DOW",), feed="synthetic", start_utc=datetime(2016, 6, 1, 14, 30, tzinfo=UTC),
                               end_utc=datetime(2016, 6, 1, 15, 0, tzinfo=UTC), asof=date(2016, 6, 1), require_asof=True))
    d_new = fp.fetch_bars(_req(symbols=("DOW",), feed="synthetic", start_utc=datetime(2016, 6, 1, 14, 30, tzinfo=UTC),
                               end_utc=datetime(2016, 6, 1, 15, 0, tzinfo=UTC), asof=date(2020, 6, 1), require_asof=True))
    assert d_old.bars_by_symbol["DOW"][0].open != d_new.bars_by_symbol["DOW"][0].open
    # Unsupported asof_support fails closed before any call in ResumableBarsFetcher and on direct fetch_bars
    from ml_data.providers.resumable import InMemoryCheckpointBackend, ResumableBarsFetcher

    no_asof_prov = FakeBarsProvider(descriptor=fake_descriptor(asof_support=Support.NOT_SUPPORTED), now_utc=NOW)
    fetcher = ResumableBarsFetcher(no_asof_prov, InMemoryCheckpointBackend(), now_fn=lambda: NOW, sleeper=lambda s: None)
    with pytest.raises(CapabilityUnavailableError):
        fetcher.run(_req(feed="synthetic", asof=date(2019, 12, 31)), chunk=timedelta(days=1), sink=lambda r: None)
    assert no_asof_prov.calls == 0 and no_asof_prov.page_requests == 0
    with pytest.raises(CapabilityUnavailableError):
        no_asof_prov.fetch_bars(_req(feed="synthetic", asof=date(2019, 12, 31)))
    assert no_asof_prov.page_requests == 0

    no_asof_alpaca = AlpacaBarsAdapter(_hist(AsofMappingTransport()),
                                       descriptor=alpaca_basic_descriptor(asof_support=Support.UNKNOWN), now_fn=lambda: NOW)
    assert no_asof_alpaca.descriptor.capability(DataKind.BARS).asof_support is Support.UNKNOWN
    with pytest.raises(CapabilityUnavailableError):
        no_asof_alpaca.fetch_bars(_req(asof=date(2019, 12, 31)))

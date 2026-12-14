"""Offline tests for the B1 provider-independent contracts, policy, transport, resumable fetcher and fakes."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from ml_data.providers import (
    BarsRequest,
    CapabilityDeclaration,
    CapabilityUnavailableError,
    CorporateAction,
    CorporateActionsProvider,
    DataKind,
    EntitlementError,
    EntitlementStatus,
    ErrorCategory,
    HistoricalBarsProvider,
    HoldoutAccessError,
    LicenceError,
    LicenceTerms,
    ListingEvent,
    ListingHistoryProvider,
    MalformedResponseError,
    PaginationIncompleteError,
    ProviderBar,
    ProviderPolicyError,
    RateLimitedError,
    RateLimitPolicy,
    RequestValidationError,
    SecurityMetadataProvider,
    StorageRights,
    TransientProviderError,
    authorize_bars_request,
    authorize_date_range,
    normalize_symbol,
    require_persistent_storage,
    storage_permitted,
    to_provider_symbol,
)
from ml_data.providers.contracts import require_protocol
from ml_data.providers.fake import FakeBarsProvider, FakeReferenceProvider, FakeSecurityMetadataProvider, fake_descriptor
from ml_data.providers.sec_config import SEC_USER_AGENT_ENV_VAR, SecClientConfig, validate_sec_user_agent
from ml_data.providers.resumable import InMemoryCheckpointBackend, ResumableBarsFetcher
from ml_data.providers.transport import (
    RateLimiter,
    backoff_delay,
    call_with_retries,
    classify_http_status,
    paginate,
    plan_time_chunks,
)

UTC = timezone.utc
NOW = datetime(2026, 12, 8, tzinfo=UTC)


def req(start=datetime(2024, 3, 5, 14, 30, tzinfo=UTC), end=datetime(2024, 3, 5, 21, 0, tzinfo=UTC), **kw):
    base = dict(symbols=("AAPL", "MSFT"), timeframe="5m", start_utc=start, end_utc=end, feed="synthetic", adjustment="raw")
    base.update(kw)
    return BarsRequest(**base)


# ---------------------------------------------------------------- symbols
@pytest.mark.parametrize("raw,canon", [("aapl", "AAPL"), ("BRK/B", "BRK.B"), ("BRK-B", "BRK.B"), ("BRK B", "BRK.B"), (" msft ", "MSFT")])
def test_normalize_symbol(raw, canon):
    assert normalize_symbol(raw) == canon


@pytest.mark.parametrize("bad", ["", "1ABC", "AAPL$", "BRK.BBB", None, 5, "TOOLONGSYMBOL1"])
def test_normalize_symbol_rejects(bad):
    with pytest.raises(RequestValidationError):
        normalize_symbol(bad)


def test_to_provider_symbol():
    assert to_provider_symbol("BRK.B", class_separator="/") == "BRK/B"
    assert to_provider_symbol("AAPL", class_separator="-") == "AAPL"


# ---------------------------------------------------------------- request / bar validation
def test_request_requires_explicit_feed_utc_and_order():
    with pytest.raises(RequestValidationError):
        req(feed="")
    with pytest.raises(RequestValidationError):
        req(start=datetime(2024, 3, 5, 14, 30))  # naive
    with pytest.raises(RequestValidationError):
        req(end=datetime(2024, 3, 5, 14, 30, tzinfo=UTC))
    with pytest.raises(RequestValidationError):
        req(symbols=("AAPL", "aapl"))
    with pytest.raises(RequestValidationError):
        req(symbols="AAPL")
    with pytest.raises(RequestValidationError):
        req(timeframe="2m")
    assert req(symbols=("brk/b",)).symbols == ("BRK.B",)


def _bar(**kw):
    t = datetime(2024, 3, 5, 14, 30, tzinfo=UTC)
    base = dict(symbol="AAPL", timeframe="5m", start_utc=t, end_utc=t + timedelta(minutes=5), open=Decimal("10"),
                high=Decimal("11"), low=Decimal("9"), close=Decimal("10.5"), volume=Decimal(100), provider_id="fake",
                feed="synthetic", adjustment="raw", source_record_id="x")
    base.update(kw)
    return ProviderBar(**base)


def test_provider_bar_validation():
    _bar()
    with pytest.raises(Exception):
        _bar(open=10.0)  # float refused
    with pytest.raises(Exception):
        _bar(high=Decimal("9.5"))
    with pytest.raises(Exception):
        _bar(low=Decimal("0"), open=Decimal("0.5"), close=Decimal("0.5"), high=Decimal(1))
    with pytest.raises(Exception):
        _bar(end_utc=datetime(2024, 3, 5, 14, 40, tzinfo=UTC))  # duration != timeframe


# ---------------------------------------------------------------- licence / descriptor
def test_permitted_storage_requires_owner_confirmation():
    with pytest.raises(Exception):
        LicenceTerms(storage_rights=StorageRights.PERMITTED, redistribution_allowed=False, terms_source="x",
                     terms_verified_on=None, owner_confirmation_ref=None)
    d = fake_descriptor()
    assert not storage_permitted(d)
    with pytest.raises(LicenceError):
        require_persistent_storage(d, purpose="raw pages")
    ok = fake_descriptor(storage=StorageRights.PERMITTED, owner_confirmation_ref="OWNER-TEST-1")
    require_persistent_storage(ok, purpose="raw pages")


def test_undeclared_capability_fails_closed():
    d = fake_descriptor()
    with pytest.raises(CapabilityUnavailableError):
        d.capability(DataKind.TRADES)
    with pytest.raises(CapabilityUnavailableError):
        d.capability(DataKind.QUOTES)


def test_descriptor_hash_is_stable():
    assert fake_descriptor().sha256 == fake_descriptor().sha256
    assert fake_descriptor().sha256 != fake_descriptor(provider_id="fake2").sha256


# ---------------------------------------------------------------- policy
def test_authorize_happy_path():
    cap = authorize_bars_request(fake_descriptor(), req(), now_utc=NOW)
    assert cap.kind is DataKind.BARS


@pytest.mark.parametrize("kw,exc", [
    (dict(timeframe="1d"), CapabilityUnavailableError),
    (dict(feed="sip"), CapabilityUnavailableError),
    (dict(adjustment="split"), CapabilityUnavailableError),
    (dict(start=datetime(2015, 12, 31, 14, 30, tzinfo=UTC), end=datetime(2015, 12, 31, 21, 0, tzinfo=UTC)), CapabilityUnavailableError),
    (dict(start=datetime(2025, 12, 31, 14, 30, tzinfo=UTC), end=datetime(2026, 1, 2, tzinfo=UTC)), HoldoutAccessError),
])
def test_authorize_refusals(kw, exc):
    with pytest.raises(exc):
        authorize_bars_request(fake_descriptor(), req(**kw), now_utc=NOW)


def test_authorize_refuses_recent_restricted_window():
    with pytest.raises(CapabilityUnavailableError):
        authorize_bars_request(fake_descriptor(), req(), now_utc=datetime(2024, 3, 5, 21, 5, tzinfo=UTC))


def test_authorize_refuses_paid_and_unknown_entitlement():
    with pytest.raises(ProviderPolicyError):
        authorize_bars_request(fake_descriptor(is_paid=True), req(), now_utc=NOW)
    for ent in (EntitlementStatus.UNKNOWN, EntitlementStatus.DENIED):
        with pytest.raises(EntitlementError):
            authorize_bars_request(fake_descriptor(entitlement=ent), req(), now_utc=NOW)


# ---------------------------------------------------------------- transport
def test_classify_http_status():
    assert classify_http_status(200) is None
    assert isinstance(classify_http_status(429), RateLimitedError)
    assert isinstance(classify_http_status(403), EntitlementError)
    assert isinstance(classify_http_status(422), RequestValidationError)
    assert isinstance(classify_http_status(503), TransientProviderError)
    assert classify_http_status(503).retryable and not classify_http_status(403).retryable
    assert classify_http_status(418).category is ErrorCategory.PERMANENT


def test_rate_limiter_min_interval():
    clock = {"t": 0.0}
    slept = []
    rl = RateLimiter(RateLimitPolicy(requests_per_minute=60), clock=lambda: clock["t"], sleeper=slept.append)
    rl.acquire()
    clock["t"] = 0.25
    rl.acquire()
    assert slept == [pytest.approx(0.75)]
    clock["t"] = 5.0
    rl.acquire()
    assert len(slept) == 1


def test_retries_only_retryable_and_bounded():
    pol = RateLimitPolicy(requests_per_minute=60, max_retries=2, base_backoff_s=1.0, max_backoff_s=3.0)
    seq = [RateLimitedError("x"), TransientProviderError("y")]
    slept = []

    def fn():
        if seq:
            raise seq.pop(0)
        return "ok"
    assert call_with_retries(fn, pol, sleeper=slept.append) == "ok"
    assert slept == [1.0, 2.0]
    assert backoff_delay(pol, 5) == 3.0

    calls = {"n": 0}

    def perm():
        calls["n"] += 1
        raise EntitlementError("no")
    with pytest.raises(EntitlementError):
        call_with_retries(perm, pol, sleeper=slept.append)
    assert calls["n"] == 1

    def always():
        raise TransientProviderError("down")
    with pytest.raises(TransientProviderError):
        call_with_retries(always, pol, sleeper=lambda s: None)


def test_paginate():
    pages = {None: ([1, 2], "a"), "a": ([3], "b"), "b": ([4], None)}
    out = paginate(lambda tok: pages[tok], max_pages=5)
    assert out.items == (1, 2, 3, 4) and out.complete and out.pages_fetched == 3
    with pytest.raises(PaginationIncompleteError):
        paginate(lambda tok: pages[tok], max_pages=2)
    part = paginate(lambda tok: pages[tok], max_pages=2, raise_on_incomplete=False)
    assert not part.complete and part.last_token == "b"
    with pytest.raises(PaginationIncompleteError):
        paginate(lambda tok: ([0], "loop"), max_pages=5)
    with pytest.raises(MalformedResponseError):
        paginate(lambda tok: ({"x": 1}, None), max_pages=5)


def test_plan_time_chunks_covers_exactly():
    s, e = datetime(2024, 1, 1, tzinfo=UTC), datetime(2024, 1, 10, 12, tzinfo=UTC)
    ch = plan_time_chunks(s, e, timedelta(days=3))
    assert ch[0][0] == s and ch[-1][1] == e
    assert all(a[1] == b[0] for a, b in zip(ch, ch[1:]))
    with pytest.raises(RequestValidationError):
        plan_time_chunks(e, s, timedelta(days=1))


# ---------------------------------------------------------------- fakes / protocols
def test_fake_provider_is_deterministic_and_session_aligned():
    p1, p2 = FakeBarsProvider(), FakeBarsProvider()
    r1, r2 = p1.fetch_bars(req()), p2.fetch_bars(req())
    assert r1.content_sha256() == r2.content_sha256()
    bars = r1.bars_by_symbol["AAPL"]
    assert len(bars) == 78  # 09:30-16:00 NY in 5m bars
    assert bars[0].start_utc == datetime(2024, 3, 5, 14, 30, tzinfo=UTC)
    assert FakeBarsProvider(seed=8).fetch_bars(req()).content_sha256() != r1.content_sha256()
    assert require_protocol(p1, HistoricalBarsProvider) is p1


def test_fake_provider_missing_bars_and_weekend():
    t = datetime(2024, 3, 5, 15, 0, tzinfo=UTC)
    r = FakeBarsProvider(missing=[("AAPL", t)]).fetch_bars(req())
    assert len(r.bars_by_symbol["AAPL"]) == 77 and len(r.bars_by_symbol["MSFT"]) == 78
    wk = FakeBarsProvider().fetch_bars(req(start=datetime(2024, 3, 9, tzinfo=UTC), end=datetime(2024, 3, 10, 23, tzinfo=UTC)))
    assert wk.bars_by_symbol["AAPL"] == ()


def test_fake_security_metadata():
    p = FakeSecurityMetadataProvider([{"symbol": "AAPL", "exchange_mic": "XNAS"}])
    assert isinstance(p, SecurityMetadataProvider)
    assert p.list_securities()[0].symbol == "AAPL"


# ---------------------------------------------------------------- resumable fetcher
def test_resumable_skips_completed_chunks_and_stores_no_prices():
    prov = FakeBarsProvider()
    ck = InMemoryCheckpointBackend()
    sink = []
    f = ResumableBarsFetcher(prov, ck, now_fn=lambda: NOW, sleeper=lambda s: None)
    r = req(start=datetime(2024, 3, 4, tzinfo=UTC), end=datetime(2024, 3, 8, tzinfo=UTC))
    rep1 = f.run(r, chunk=timedelta(days=1), sink=sink.append)
    assert [c.status for c in rep1] == ["COMPLETE"] * 4
    calls = prov.calls
    rep2 = f.run(r, chunk=timedelta(days=1), sink=sink.append)
    assert [c.status for c in rep2] == ["SKIPPED_ALREADY_COMPLETE"] * 4
    assert prov.calls == calls
    assert [c.content_sha256 for c in rep1] == [c.content_sha256 for c in rep2]
    for doc in ck._d.values():
        assert set(doc) <= {"status", "bars", "content_sha256", "error_category"}


def test_resumable_retries_transient_then_fails_closed_on_incomplete():
    prov = FakeBarsProvider(faults=[TransientProviderError("blip")])
    rep = ResumableBarsFetcher(prov, InMemoryCheckpointBackend(), now_fn=lambda: NOW, sleeper=lambda s: None).run(
        req(), chunk=timedelta(days=1), sink=lambda r: None)
    assert rep[0].status == "COMPLETE"
    bad = FakeBarsProvider(incomplete=True)
    rep = ResumableBarsFetcher(bad, InMemoryCheckpointBackend(), now_fn=lambda: NOW, sleeper=lambda s: None).run(
        req(start=datetime(2024, 3, 4, tzinfo=UTC), end=datetime(2024, 3, 8, tzinfo=UTC)), chunk=timedelta(days=1), sink=lambda r: None)
    assert len(rep) == 1 and rep[0].status == "FAILED" and rep[0].error_category == "PAGINATION_INCOMPLETE"


def test_resumable_authorizes_whole_range_before_any_chunk():
    prov = FakeBarsProvider()
    f = ResumableBarsFetcher(prov, InMemoryCheckpointBackend(), now_fn=lambda: NOW, sleeper=lambda s: None)
    with pytest.raises(HoldoutAccessError):
        f.run(req(start=datetime(2025, 12, 30, tzinfo=UTC), end=datetime(2026, 1, 5, tzinfo=UTC)), chunk=timedelta(days=1),
              sink=lambda r: None)
    assert prov.calls == 0


def test_unknown_coverage_is_explicit_and_fails_closed():
    d = fake_descriptor(coverage_start=None)
    cap = d.capability(DataKind.BARS)
    assert cap.to_dict()["coverage_start"] == "UNKNOWN"
    with pytest.raises(CapabilityUnavailableError):
        authorize_bars_request(d, req(), now_utc=NOW)


def test_capability_metadata_defaults_to_unknown():
    cap = CapabilityDeclaration(kind=DataKind.BARS, coverage_start=date(2016, 1, 1), coverage_end_lag=timedelta(0),
                                entitlement=EntitlementStatus.UNKNOWN, source="x")
    dct = cap.to_dict()
    assert dct["latency_mode"] == "UNKNOWN" and dct["point_in_time"] == "UNKNOWN" and dct["delisted_coverage"] == "UNKNOWN"
    assert dct["pagination"] == "UNKNOWN"
    with pytest.raises(ProviderPolicyError):
        CapabilityDeclaration(kind=DataKind.BARS, coverage_start=datetime(2016, 1, 1), coverage_end_lag=timedelta(0),  # type: ignore[arg-type]
                              entitlement=EntitlementStatus.CONFIRMED, source="x")
    with pytest.raises(ProviderPolicyError):
        CapabilityDeclaration(kind=DataKind.BARS, coverage_start=date(2016, 1, 1), coverage_end_lag=timedelta(0),
                              entitlement=EntitlementStatus.CONFIRMED, source=" ")
    with pytest.raises(ProviderPolicyError):
        CapabilityDeclaration(kind=DataKind.BARS, coverage_start=date(2016, 1, 1), coverage_end=date(2015, 1, 1),
                              coverage_end_lag=timedelta(0), entitlement=EntitlementStatus.CONFIRMED, source="x")


def test_declared_coverage_end_is_enforced():
    base = fake_descriptor()
    bars = replace(base.capability(DataKind.BARS), coverage_end=date(2024, 3, 4))
    d = replace(base, capabilities=(bars,) + tuple(c for c in base.capabilities if c.kind is not DataKind.BARS))
    with pytest.raises(CapabilityUnavailableError):
        authorize_bars_request(d, req(), now_utc=NOW)


# ---------------------------------------------------------------- fake pagination / no-trade / timeframes
def test_fake_pagination_matches_unpaged_and_counts_pages():
    whole = FakeBarsProvider().fetch_bars(req())
    paged_p = FakeBarsProvider(page_size=50)
    paged = paged_p.fetch_bars(req())
    assert paged.content_sha256() == whole.content_sha256()
    assert paged.pages_fetched == 4 == paged_p.page_requests  # 156 bars / 50
    with pytest.raises(PaginationIncompleteError):
        FakeBarsProvider(page_size=50, max_pages=3).fetch_bars(req())


def test_fake_no_trade_bars_are_flat_zero_volume():
    t = datetime(2024, 3, 5, 15, 0, tzinfo=UTC)
    r = FakeBarsProvider(no_trade=[("AAPL", t)]).fetch_bars(req())
    b = next(x for x in r.bars_by_symbol["AAPL"] if x.start_utc == t)
    prev = next(x for x in r.bars_by_symbol["AAPL"] if x.end_utc == t)
    assert b.volume == 0 and b.open == b.high == b.low == b.close == prev.close


def test_fake_multiple_timeframes_and_provenance():
    p = FakeBarsProvider()
    assert len(p.fetch_bars(req(timeframe="1h")).bars_by_symbol["AAPL"]) == 6  # no partial final hour
    assert len(p.fetch_bars(req(timeframe="15m")).bars_by_symbol["AAPL"]) == 26
    assert len(p.fetch_bars(req(timeframe="1m")).bars_by_symbol["AAPL"]) == 390
    r = p.fetch_bars(req())
    assert r.descriptor_sha256 == p.descriptor.sha256 and r.adapter_version == p.descriptor.adapter_version
    with pytest.raises(CapabilityUnavailableError):
        FakeBarsProvider(descriptor=fake_descriptor(timeframes=("5m",))).fetch_bars(req(timeframe="1m"))


# ---------------------------------------------------------------- listing history / corporate actions
def _listing(**kw):
    base = dict(symbol="NEWCO", exchange_mic="XNAS", event_type="LISTED", effective_date=date(2020, 5, 1),
                previous_symbol=None, provider_id="fake", source_record_id="l1")
    base.update(kw)
    return ListingEvent(**base)


def _action(**kw):
    base = dict(symbol="AAPL", action_type="SPLIT", ex_date=date(2020, 8, 31), ratio=Decimal(4), cash_amount=None,
                currency=None, provider_id="fake", source_record_id="c1")
    base.update(kw)
    return CorporateAction(**base)


def test_listing_and_corporate_action_validation():
    _listing()
    _action()
    _action(action_type="CASH_DIVIDEND", ratio=None, cash_amount=Decimal("0.24"), currency="USD")
    for bad in (dict(event_type="IPO"), dict(event_type="SYMBOL_CHANGE"), dict(source_record_id="")):
        with pytest.raises(RequestValidationError):
            _listing(**bad)
    for bad in (dict(ratio=None), dict(ratio=4.0), dict(action_type="CASH_DIVIDEND", ratio=None),
                dict(action_type="BUYBACK")):
        with pytest.raises((RequestValidationError, MalformedResponseError)):
            _action(**bad)


def test_fake_reference_provider_filters_and_fails_closed():
    evts = [_listing(), _listing(symbol="OLDCO", event_type="DELISTED", effective_date=date(2019, 1, 2), source_record_id="l2")]
    acts = [_action(), _action(symbol="MSFT", ex_date=date(2021, 1, 1), source_record_id="c2")]
    p = FakeReferenceProvider(listings=evts, actions=acts)
    assert isinstance(p, ListingHistoryProvider) and isinstance(p, CorporateActionsProvider)
    assert [e.symbol for e in p.fetch_listing_history(start=date(2019, 1, 1), end=date(2025, 12, 31))] == ["OLDCO", "NEWCO"]
    assert [a.symbol for a in p.fetch_corporate_actions(("AAPL",), start=date(2020, 1, 1), end=date(2021, 12, 31))] == ["AAPL"]
    with pytest.raises(HoldoutAccessError):
        p.fetch_listing_history(start=date(2025, 1, 1), end=date(2026, 1, 1))
    with pytest.raises(CapabilityUnavailableError):
        p.fetch_listing_history(start=date(2010, 1, 1), end=date(2012, 1, 1))  # before declared coverage
    blind = FakeReferenceProvider(descriptor=fake_descriptor(entitlement=EntitlementStatus.UNKNOWN))
    with pytest.raises(EntitlementError):
        blind.fetch_corporate_actions(("AAPL",), start=date(2020, 1, 1), end=date(2020, 2, 1))
    with pytest.raises(CapabilityUnavailableError):
        authorize_date_range(fake_descriptor(), DataKind.REFERENCE, date(2020, 1, 1), date(2020, 2, 1), now_utc=NOW)


# ---------------------------------------------------------------- SEC configuration contract (no requests)
def test_sec_user_agent_config_is_validated_and_redacted():
    ua = "ExampleResearch/1.0 someone@example.com"
    cfg = SecClientConfig.from_mapping({SEC_USER_AGENT_ENV_VAR: ua})
    assert cfg.user_agent == ua and cfg.max_requests_per_second == 10
    assert "example.com" not in repr(cfg)
    for bad in ("", "no-version someone@example.com", "App/1.0", "App/1.0 not-an-email"):
        with pytest.raises(ProviderPolicyError):
            validate_sec_user_agent(bad)
    with pytest.raises(ProviderPolicyError):
        SecClientConfig.from_mapping({})
    with pytest.raises(ProviderPolicyError):
        SecClientConfig(user_agent=ua, max_requests_per_second=11)

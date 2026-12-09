"""Corporate-actions contract and PIT listing history (sections 8 and 9). Synthetic fixtures only."""
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from ml_data.providers.contracts import CorporateAction, RequestValidationError
from ml_data.providers.corporate_actions import (CA_SOURCE_REGISTRY, AdjustmentRefusedError, CASourceStatus, CAType,
                                                 CorporateActionEvent, CoverageMetadata, CoverageStatus,
                                                 ProductionStatus, VerificationStatus, build_adjustment_table,
                                                 from_b1, is_production_source)
from ml_data.providers.listing_history import (FREE_20Y_PIT_UNIVERSE_COMPLETE, LISTING_SOURCE_REGISTRY,
                                               ListingCoverage, ListingEventType, ListingHistoryBook,
                                               is_production_listing_source,
                                               ListingHistoryEvent, ListingStatus, SecurityClass)

UTC = timezone.utc
RET = datetime(2025, 1, 2, tzinfo=UTC)


def ev(t, ex, **kw):
    base = dict(security_id="US:SEC#x", symbol="XYZ", mapping_version="map-v1", action_type=t, ex_date=ex,
                effective_date=ex, source_id="owner_fixture", source_record_id=f"{t.value}-{ex}", provenance="fixture doc",
                retrieved_utc=RET, verification_status=VerificationStatus.VERIFIED_PRIMARY_SOURCE)
    base.update(kw)
    return CorporateActionEvent(**base)


def cov(status=CoverageStatus.COMPLETE_VERIFIED, types=tuple(CAType), source="owner_fixture"):
    return CoverageMetadata(source, status, date(2016, 1, 1), date(2025, 12, 31), types, "1 security", "fixture")


# Test-only registry that marks the fixture source PRODUCTION_READY, to exercise the VERIFIED branch. The default
# registry has no production source, so nothing real can reach VERIFIED_COVERAGE today.
REG = CA_SOURCE_REGISTRY + (CASourceStatus("owner_fixture", ProductionStatus.PRODUCTION_READY,
                                           CoverageStatus.COMPLETE_VERIFIED, "test-only registry entry"),)


def test_ca_contract_fields_and_validation():
    e = ev(CAType.SPLIT, date(2020, 8, 31), ratio_new=Decimal(4), ratio_old=Decimal(1), announcement_date=date(2020, 7, 30),
           record_date=date(2020, 8, 24), pay_date=date(2020, 8, 28) if False else date(2020, 9, 1))
    assert e.event_id.startswith("CA#") and e.event_id == ev(CAType.SPLIT, date(2020, 8, 31), ratio_new=Decimal(4),
                                                              ratio_old=Decimal(1)).event_id
    d = e.to_dict()
    for f in ("event_id", "security_id", "mapping_version", "announcement_date", "ex_date", "record_date", "pay_date",
              "effective_date", "ratio_new", "ratio_old", "cash_amount", "currency", "source_id", "provenance",
              "retrieved_utc", "verification_status", "limitations"):
        assert f in d
    bad = [
        dict(t=CAType.SPLIT, ratio_new=Decimal(1), ratio_old=Decimal(2)),
        dict(t=CAType.REVERSE_SPLIT, ratio_new=Decimal(2), ratio_old=Decimal(1)),
        dict(t=CAType.CASH_DIVIDEND, cash_amount=Decimal("0.5"), currency="usd"),
        dict(t=CAType.CASH_DIVIDEND, cash_amount=0.5, currency="USD"),
        dict(t=CAType.SYMBOL_CHANGE),
        dict(t=CAType.MERGER),
        dict(t=CAType.SPLIT, ratio_new=Decimal(2), ratio_old=Decimal(1), announcement_date=date(2021, 1, 1)),
    ]
    for b in bad:
        t = b.pop("t")
        with pytest.raises(RequestValidationError):
            ev(t, date(2020, 8, 31), **b)
    with pytest.raises(RequestValidationError):
        ev(CAType.SPLIT, date(2020, 8, 31), ratio_new=Decimal(2), ratio_old=Decimal(1), retrieved_utc=datetime(2025, 1, 2))


def test_no_source_is_production_and_fake_never_is():
    assert not any(s.production_status is ProductionStatus.PRODUCTION_READY for s in CA_SOURCE_REGISTRY)
    assert not is_production_source("fake") and not is_production_source("unregistered")
    fake = ev(CAType.SPLIT, date(2020, 8, 31), ratio_new=Decimal(2), ratio_old=Decimal(1), source_id="fake",
              verification_status=VerificationStatus.SYNTHETIC_TEST)
    with pytest.raises(AdjustmentRefusedError):
        build_adjustment_table([fake], security_id="US:SEC#x", mode="split", as_of=date(2025, 1, 1), coverage=[cov()],
                               start=date(2016, 1, 1))


def test_unknown_coverage_refused_or_labelled():
    e = ev(CAType.SPLIT, date(2020, 8, 31), ratio_new=Decimal(4), ratio_old=Decimal(1))
    for c in ([], [cov(CoverageStatus.UNKNOWN)], [cov(CoverageStatus.PARTIAL)], [cov(types=(CAType.SPLIT,))]):
        with pytest.raises(AdjustmentRefusedError):
            build_adjustment_table([e], security_id="US:SEC#x", mode="split", as_of=date(2025, 1, 1), coverage=c,
                                   start=date(2016, 1, 1))
    t = build_adjustment_table([e], security_id="US:SEC#x", mode="split", as_of=date(2025, 1, 1), coverage=[],
                               start=date(2016, 1, 1), allow_unverified_coverage=True)
    assert t.status == "UNVERIFIED_COVERAGE"


def test_adjustment_factors_are_reproducible_and_versioned():
    events = [ev(CAType.SPLIT, date(2020, 8, 31), ratio_new=Decimal(4), ratio_old=Decimal(1)),
              ev(CAType.REVERSE_SPLIT, date(2022, 6, 1), ratio_new=Decimal(1), ratio_old=Decimal(10)),
              ev(CAType.STOCK_DIVIDEND, date(2023, 3, 1), ratio_new=Decimal("1.05"), ratio_old=Decimal(1)),
              ev(CAType.CASH_DIVIDEND, date(2024, 2, 9), cash_amount=Decimal("0.24"), currency="USD"),
              ev(CAType.SYMBOL_CHANGE, date(2024, 5, 1), new_symbol="XYZW"),
              ev(CAType.SPLIT, date(2026, 6, 1), ratio_new=Decimal(2), ratio_old=Decimal(1))]   # after as_of: excluded
    t1 = build_adjustment_table(events, security_id="US:SEC#x", mode="split", as_of=date(2025, 12, 31), coverage=[cov()],
                                start=date(2016, 1, 1), source_registry=REG)
    t2 = build_adjustment_table(list(reversed(events)), security_id="US:SEC#x", mode="split", as_of=date(2025, 12, 31),
                                coverage=[cov()], start=date(2016, 1, 1), source_registry=REG)
    assert t1.table_sha256 == t2.table_sha256 and t1.status == "VERIFIED_COVERAGE" and t1.algo_version
    assert [f.ex_date for f in t1.factors] == [date(2020, 8, 31), date(2022, 6, 1), date(2023, 3, 1)]
    assert t1.cumulative_price_factor(date(2020, 8, 28)) == Decimal("0.25") * Decimal(10) / Decimal("1.05")
    assert t1.cumulative_volume_factor(date(2020, 8, 28)) == Decimal(4) * Decimal("0.1") * Decimal("1.05")
    assert t1.cumulative_price_factor(date(2024, 1, 1)) == Decimal(1)
    with pytest.raises(AdjustmentRefusedError):        # 'all' needs the prior close for the cash dividend
        build_adjustment_table(events, security_id="US:SEC#x", mode="all", as_of=date(2025, 12, 31), coverage=[cov()],
                               start=date(2016, 1, 1), source_registry=REG)
    ta = build_adjustment_table(events, security_id="US:SEC#x", mode="all", as_of=date(2025, 12, 31), coverage=[cov()],
                                start=date(2016, 1, 1), source_registry=REG, prev_close={date(2024, 2, 9): Decimal("24")})
    assert ta.factors[-1].price_factor == Decimal("0.99")
    spin = ev(CAType.SPINOFF, date(2021, 1, 4), ratio_new=Decimal(1), ratio_old=Decimal(5), counterparty_security_id="US:SEC#c")
    with pytest.raises(AdjustmentRefusedError):
        build_adjustment_table(events + [spin], security_id="US:SEC#x", mode="all", as_of=date(2025, 12, 31),
                               coverage=[cov()], start=date(2016, 1, 1), source_registry=REG, prev_close={date(2024, 2, 9): Decimal("24")})


def test_verified_needs_a_production_source_not_a_caller_asserted_status():
    split = dict(ratio_new=Decimal(2), ratio_old=Decimal(1))
    good = ev(CAType.SPLIT, date(2020, 8, 31), **split)
    kw = dict(security_id="US:SEC#x", mode="split", as_of=date(2025, 1, 1), start=date(2016, 1, 1))
    # default registry: the fixture source is unregistered, so a COMPLETE_VERIFIED claim does not count
    with pytest.raises(AdjustmentRefusedError):
        build_adjustment_table([good], coverage=[cov()], **kw)
    assert build_adjustment_table([good], coverage=[cov()], allow_unverified_coverage=True, **kw).status \
        == "UNVERIFIED_COVERAGE"
    # (A) a synthetic event with fake coverage that claims COMPLETE_VERIFIED, plus the allow flag: never VERIFIED
    fake = ev(CAType.SPLIT, date(2020, 8, 31), source_id="fake", verification_status=VerificationStatus.SYNTHETIC_TEST,
              **split)
    t = build_adjustment_table([fake], coverage=[cov(source="fake")], allow_unverified_coverage=True,
                               source_registry=REG, **kw)
    assert t.status == "UNVERIFIED_COVERAGE"
    # a registry cannot promote the fake source
    # the promoting entry comes first, so a registry lookup alone would find it
    promoted = (CASourceStatus("fake", ProductionStatus.PRODUCTION_READY, CoverageStatus.COMPLETE_VERIFIED, "x"),) + REG
    assert not is_production_source("fake", promoted)
    assert build_adjustment_table([fake], coverage=[cov(source="fake")], allow_unverified_coverage=True,
                                  source_registry=promoted, **kw).status == "UNVERIFIED_COVERAGE"
    # (B) an UNVERIFIED legacy-source event with TEST_ONLY fake coverage, no allow flag: refused
    legacy = ev(CAType.SPLIT, date(2020, 8, 31), source_id="alpaca_corporate_actions",
                verification_status=VerificationStatus.UNVERIFIED, **split)
    with pytest.raises(AdjustmentRefusedError):
        build_adjustment_table([legacy], coverage=[cov(source="fake")], **kw)
    # an unverified event spoils production coverage too
    with pytest.raises(AdjustmentRefusedError):
        build_adjustment_table([good, ev(CAType.SPLIT, date(2021, 3, 1), source_id="alpaca_corporate_actions",
                                         verification_status=VerificationStatus.PROVIDER_REPORTED, **split)],
                               coverage=[cov()], source_registry=REG, **kw)
    # production events, but the COMPLETE_VERIFIED claim comes from a non-production source: refused
    for src in ("fake", "alpaca_corporate_actions", "unregistered"):
        with pytest.raises(AdjustmentRefusedError):
            build_adjustment_table([good], coverage=[cov(source=src)], source_registry=REG, **kw)
    v = build_adjustment_table([good], coverage=[cov()], source_registry=REG, **kw)
    assert v.status == "VERIFIED_COVERAGE" and v.registry_is_default is False     # the override is recorded (R2-05)
    assert t.registry_is_default is False and v.source_registry_sha256 != build_adjustment_table(
        [good], coverage=[cov()], allow_unverified_coverage=True, **kw).source_registry_sha256


def test_from_b1_lifts_the_minimal_contract():
    a = CorporateAction(symbol="XYZ", action_type="SPLIT", ex_date=date(2020, 8, 31), ratio=Decimal(4), cash_amount=None,
                        currency=None, provider_id="fake", source_record_id="r1")
    e = from_b1(a, security_id="US:SEC#x", mapping_version="m1", provenance="fake", retrieved_utc=RET,
                verification_status=VerificationStatus.SYNTHETIC_TEST)
    assert e.action_type is CAType.SPLIT and e.ratio_new == 4 and e.ratio_old == 1 and e.limitations


# ---------------------------------------------------------------- listing history
def L(t, eff, pub=None, **kw):
    base = dict(security_id="US:SEC#a", event_type=t, effective_utc=eff, published_utc=pub or eff, symbol="AAA",
                exchange_mic="XNAS", source_id="owner_fixture", source_record_id=f"{t.value}-{eff.isoformat()}",
                verification_status=VerificationStatus.VERIFIED_PRIMARY_SOURCE)
    base.update(kw)
    return ListingHistoryEvent(**base)


def d(y, m, dd):
    return datetime(y, m, dd, 14, 30, tzinfo=UTC)


def book():
    return ListingHistoryBook([
        L(ListingEventType.LISTED, d(2016, 1, 4), security_class=SecurityClass.ADR),
        L(ListingEventType.SYMBOL_CHANGE, d(2018, 5, 1), d(2018, 4, 1), symbol="AAB", previous_symbol="AAA"),
        L(ListingEventType.EXCHANGE_CHANGE, d(2019, 3, 1), exchange_mic="XNYS", previous_exchange_mic="XNAS", symbol="AAB"),
        L(ListingEventType.SUSPENDED, d(2020, 3, 2), symbol="AAB", exchange_mic="XNYS"),
        L(ListingEventType.RESUMED, d(2020, 3, 9), symbol="AAB", exchange_mic="XNYS"),
        L(ListingEventType.MERGER_ANNOUNCED, d(2021, 1, 4), symbol="AAB", exchange_mic="XNYS", counterparty_security_id="US:SEC#b"),
        L(ListingEventType.MERGER_TERMINATED, d(2021, 6, 1), symbol="AAB", exchange_mic="XNYS", counterparty_security_id="US:SEC#b"),
        # delisting published two weeks after it took effect
        L(ListingEventType.DELISTED, d(2023, 2, 1), d(2023, 2, 15), symbol="AAB", exchange_mic="XNYS"),
    ])


def test_as_of_has_no_leakage_and_separates_publication_from_effect():
    b = book()
    s = b.state_as_of("US:SEC#a", d(2023, 2, 10))
    assert s.status is ListingStatus.ACTIVE and not s.hindsight        # delisting not yet published
    h = b.state_as_of("US:SEC#a", d(2023, 2, 10), knowledge_at_utc=d(2023, 3, 1), allow_hindsight=True)
    assert h.status is ListingStatus.DELISTED and h.hindsight
    with pytest.raises(RequestValidationError):
        b.state_as_of("US:SEC#a", d(2023, 2, 10), knowledge_at_utc=d(2023, 3, 1))
    pre = b.state_as_of("US:SEC#a", d(2018, 4, 15))
    assert pre.symbol == "AAA"                                         # published early, not yet effective
    assert b.state_as_of("US:SEC#a", d(2019, 6, 1)).exchange_mic == "XNYS"
    assert b.state_as_of("US:SEC#a", d(2020, 3, 5)).status is ListingStatus.SUSPENDED
    assert b.state_as_of("US:SEC#a", d(2020, 3, 10)).status is ListingStatus.ACTIVE
    assert b.state_as_of("US:SEC#a", d(2021, 2, 1)).pending_merger_with == "US:SEC#b"
    assert b.state_as_of("US:SEC#a", d(2021, 7, 1)).pending_merger_with is None
    assert b.state_as_of("US:SEC#a", d(2017, 1, 1)).security_class == "ADR"


LREG = LISTING_SOURCE_REGISTRY + ({"source_id": "owner_fixture", "status": "PRODUCTION_READY",
                                   "coverage": "COMPLETE_VERIFIED", "notes": "test-only registry entry"},)


def test_unknown_stays_unknown_without_verified_coverage():
    b = book()
    s = b.state_as_of("US:SEC#a", d(2015, 6, 1))
    assert s.status is ListingStatus.UNKNOWN and s.coverage_status == "UNKNOWN"
    assert b.state_as_of("US:SEC#zzz", d(2020, 1, 2), exchange_hint="XNAS").status is ListingStatus.UNKNOWN
    claim = [ListingCoverage("owner_fixture", ("XNAS",), date(2010, 1, 1), date(2025, 12, 31),
                             CoverageStatus.COMPLETE_VERIFIED, "fixture")]
    # a caller-asserted COMPLETE_VERIFIED from a non-production source changes nothing
    unreg = ListingHistoryBook(list(book().events), claim)
    assert unreg.state_as_of("US:SEC#a", d(2015, 6, 1), exchange_hint="XNAS").status is ListingStatus.UNKNOWN
    assert unreg.universe_as_of(d(2017, 6, 1), exchanges=["XNAS"])["completeness"] == "UNKNOWN"
    fake_claim = [ListingCoverage("fake", ("XNAS", "XNYS"), date(2010, 1, 1), date(2025, 12, 31),
                                  CoverageStatus.COMPLETE_VERIFIED, "synthetic")]
    fake_reg = LREG + ({"source_id": "fake", "status": "PRODUCTION_READY", "coverage": "COMPLETE_VERIFIED"},)
    for fb in (ListingHistoryBook(list(book().events), fake_claim),
               ListingHistoryBook(list(book().events), fake_claim, source_registry=fake_reg)):
        u_f = fb.universe_as_of(d(2017, 6, 1), exchanges=["XNAS"])
        assert u_f["completeness"] == "UNKNOWN" and u_f["survivorship_bias_free"] is False
        assert fb.state_as_of("US:SEC#zzz", d(2020, 1, 2), exchange_hint="XNAS").status is ListingStatus.UNKNOWN
    assert not is_production_listing_source("fake", fake_reg)
    covered = ListingHistoryBook(list(book().events), claim, source_registry=LREG)
    assert covered.state_as_of("US:SEC#a", d(2015, 6, 1), exchange_hint="XNAS").status is ListingStatus.NOT_LISTED
    u = b.universe_as_of(d(2017, 6, 1), exchanges=["XNAS"])
    assert u["completeness"] == "UNKNOWN" and u["survivorship_bias_free"] is False and len(u["members"]) == 1
    cu = covered.universe_as_of(d(2017, 6, 1), exchanges=["XNAS"])
    assert cu["completeness"] == "COMPLETE_VERIFIED" and cu["registry_is_default"] is False
    assert u["registry_is_default"] is True and u["source_registry_sha256"] != cu["source_registry_sha256"]
    assert covered.universe_as_of(d(2017, 6, 1), exchanges=["XNAS", "XNYS"])["completeness"] == "UNKNOWN"


def test_no_complete_free_20_year_universe_is_claimed():
    assert FREE_20Y_PIT_UNIVERSE_COMPLETE is False
    sec = [s for s in LISTING_SOURCE_REGISTRY if s["source_id"] == "sec_edgar"][0]
    assert sec["coverage"] != "COMPLETE_VERIFIED" and sec["status"] == "NOT_IMPLEMENTED"
    assert not any(s["coverage"] == "COMPLETE_VERIFIED" for s in LISTING_SOURCE_REGISTRY)


def test_listing_event_validation_and_bridge_to_security_master():
    for t, kw in ((ListingEventType.SYMBOL_CHANGE, {}), (ListingEventType.EXCHANGE_CHANGE, {}),
                  (ListingEventType.IDENTITY_CHANGE, {}), (ListingEventType.MERGER_COMPLETED, {})):
        with pytest.raises(RequestValidationError):
            L(t, d(2020, 1, 2), **kw)
    with pytest.raises(RequestValidationError):
        L(ListingEventType.LISTED, datetime(2020, 1, 2))
    maps = book().symbol_mappings(provenance="fixture")
    assert [(m.ticker, m.exchange_mic, m.mapping_reason) for m in maps] == [
        ("AAA", "XNAS", "INITIAL_LISTING"), ("AAB", "XNAS", "TICKER_CHANGE"), ("AAB", "XNYS", "EXCHANGE_TRANSFER")]
    assert maps[-1].effective_end_utc == d(2023, 2, 15)            # PIT: the delisting was published 2023-02-15
    assert maps[1].effective_start_utc == d(2018, 5, 1)             # published early: takes effect on its date
    hind = book().symbol_mappings(provenance="fixture", knowledge_at_utc=d(2024, 1, 1))
    assert hind[-1].effective_end_utc == d(2023, 2, 1) and all("hindsight" in m.source_provenance for m in hind)
    early = book().symbol_mappings(provenance="fixture", knowledge_at_utc=d(2023, 2, 10))
    assert early[-1].effective_end_utc is None                      # delisting not yet published at that time
    # a change effective 2015-01-01 but published 2016-06-01 starts at publication, matching state_as_of
    late = ListingHistoryBook([L(ListingEventType.LISTED, d(2010, 1, 4), security_id="US:SEC#n", symbol="OLD"),
                               L(ListingEventType.SYMBOL_CHANGE, d(2015, 1, 1), d(2016, 6, 1), security_id="US:SEC#n",
                                 symbol="NEW", previous_symbol="OLD")])
    lm = late.symbol_mappings(provenance="fixture")
    assert [(m.ticker, m.effective_start_utc) for m in lm] == [("OLD", d(2010, 1, 4)), ("NEW", d(2016, 6, 1))]
    assert late.state_as_of("US:SEC#n", d(2015, 6, 1)).symbol == "OLD"


def _agrees(book_, sid, maps, times):
    """At every sample time the open mapping interval (if any) names exactly the state_as_of symbol and exchange."""
    for t in times:
        st = book_.state_as_of(sid, t)
        live = [m for m in maps if m.effective_start_utc <= t and (m.effective_end_utc is None or t < m.effective_end_utc)]
        if st.status in (ListingStatus.ACTIVE, ListingStatus.SUSPENDED):
            assert [(m.ticker, m.exchange_mic) for m in live] == [(st.symbol, st.exchange_mic)], (t, live, st)
        else:
            assert live == [], (t, live, st)


def test_symbol_mappings_agree_with_state_as_of_under_out_of_order_publication():
    """R2-03: a late-published older change must not reappear as the open-ended ticker."""
    sid = "US:SEC#o"
    b = ListingHistoryBook([
        L(ListingEventType.LISTED, d(2010, 1, 4), security_id=sid, symbol="OLD"),
        L(ListingEventType.SYMBOL_CHANGE, d(2015, 1, 2), d(2016, 6, 1), security_id=sid, symbol="NEW",
          previous_symbol="OLD"),
        L(ListingEventType.SYMBOL_CHANGE, d(2016, 1, 4), security_id=sid, symbol="NEWER", previous_symbol="NEW"),
        L(ListingEventType.DELISTED, d(2020, 3, 2), d(2020, 3, 20), security_id=sid, symbol="NEWER"),
    ])
    maps = b.symbol_mappings(provenance="fixture")
    assert [(m.ticker, m.effective_start_utc, m.effective_end_utc) for m in maps] == [
        ("OLD", d(2010, 1, 4), d(2016, 1, 4)), ("NEWER", d(2016, 1, 4), d(2020, 3, 20))]
    times = [d(y, m, 1) for y in range(2009, 2022) for m in (1, 4, 7, 10)] + [d(2016, 1, 4), d(2016, 6, 1), d(2020, 3, 20)]
    _agrees(b, sid, maps, times)
    _agrees(book(), "US:SEC#a", book().symbol_mappings(provenance="fixture"),
            [d(y, m, 1) for y in range(2015, 2025) for m in range(1, 13)] + [d(2018, 5, 1), d(2023, 2, 15)])

"""Historical Universe V1 (2016-2019): synthetic, in-memory tests only. No network, no stored market bars."""
import random
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest

from ml_data.ingestion.identity import StaticIdentityResolver
from ml_data.providers.alpaca_adapter import alpaca_basic_descriptor
from ml_data.providers.contracts import HoldoutAccessError, RequestValidationError
from ml_data.providers.corporate_actions import CoverageStatus, VerificationStatus
from ml_data.providers.listing_history import ListingCoverage, ListingEventType, ListingHistoryEvent
from ml_data.providers.policy import authorize_bars_request
from ml_data.universes import historical_universe as hu
from ml_data.universes.historical_universe import (
    AmbiguousMappingError, BaselineEvidence, CoverageInventoryRow, CoverageState, CurrentListAsHistoryError,
    DiscoveredSecurity, DuplicateSecurityError, Eligibility, EventTiming, FrozenArchiveBoundaryError,
    HistoricalPilotSpec, HistoricalUniverse, InstrumentClass, OutOfScopeWindowError, PilotNotAuthorizedError,
    PilotStage, SourceCapability, classify_baseline, filings_from_submissions, listing_event,
)

UTC = timezone.utc
V = VerificationStatus.VERIFIED_PRIMARY_SOURCE
SRC = "synthetic_listing_source"


def HU(*a, **kw):
    """All synthetic universes opt in to test sources explicitly (production code never does)."""
    kw.setdefault("allow_test_sources", True)
    return HistoricalUniverse(*a, **kw)


def ts(y, m, d, h=14, mi=30):
    return datetime(y, m, d, h, mi, tzinfo=UTC)


def sec(cik, cls=InstrumentClass.COMMON_STOCK, venue="XNAS", cstate=CoverageState.VERIFIED, **kw):
    sid = hu.stable_security_id(cik=cik, instrument_class=cls) if cls in hu.ELIGIBLE_CLASSES else f"UNRESOLVED#syn:{cik}"
    return DiscoveredSecurity(security_id=kw.pop("security_id", sid), instrument_class=cls, classification_state=cstate,
                              primary_venue=venue, source_id="synthetic", source_version="v1",
                              source_published_utc=kw.pop("published", ts(2015, 1, 2)), test_fixture=True,
                              verification_state=kw.pop("vstate", CoverageState.VERIFIED if cls in hu.ELIGIBLE_CLASSES
                                                        else CoverageState.PARTIAL),
                              identifiers=(("CIK", cik),), **kw)


def ev(s, kind, eff, sym, ex="XNAS", pub=None, rid=None, **kw):
    return listing_event(s, kind, EventTiming(effective_utc=eff, published_utc=pub or eff), symbol=sym,
                         exchange_mic=ex, source_id=SRC, source_record_id=rid or f"{sym}:{kind.value}:{eff.isoformat()}",
                         verification_status=V, allow_test_source=True, **kw)


def members(snap):
    return [(m["security_id"], m["symbol"], m["exchange_mic"]) for m in snap["members"]]


# ------------------------------------------------------------------------------------------ window & boundaries
def test_window_semantics_are_inclusive_ny_dates():
    assert hu.TARGET_START_UTC == datetime(2016, 1, 1, 5, tzinfo=UTC)
    assert hu.TARGET_END_EXCLUSIVE_UTC == datetime(2020, 1, 1, 5, tzinfo=UTC)
    hu.require_target_window(hu.TARGET_START_UTC, hu.TARGET_END_EXCLUSIVE_UTC)
    # 2019-12-31 after-hours bars (until 20:00 NY = 01:00Z next day) are inside the window
    hu.require_target_window(ts(2019, 12, 31, 21), datetime(2020, 1, 1, 1, tzinfo=UTC))
    with pytest.raises(FrozenArchiveBoundaryError):
        hu.require_target_window(ts(2019, 12, 31), hu.TARGET_END_EXCLUSIVE_UTC + timedelta(microseconds=1))
    with pytest.raises(OutOfScopeWindowError):
        hu.require_target_window(hu.TARGET_START_UTC - timedelta(microseconds=1), ts(2016, 2, 1))
    with pytest.raises(RequestValidationError):
        hu.require_target_window(datetime(2016, 2, 1), datetime(2016, 3, 1))
    with pytest.raises(RequestValidationError):
        hu.require_target_window(ts(2016, 3, 1), ts(2016, 2, 1))
    assert hu.require_target_date(date(2019, 12, 31)) == date(2019, 12, 31)
    with pytest.raises(FrozenArchiveBoundaryError):
        hu.require_target_date(date(2020, 1, 1))
    with pytest.raises(OutOfScopeWindowError):
        hu.require_target_date(date(2015, 12, 31))


def test_holdout_is_rejected_before_the_frozen_boundary():
    with pytest.raises(HoldoutAccessError):
        hu.require_target_window(ts(2019, 1, 1), datetime(2026, 1, 2, tzinfo=UTC))
    with pytest.raises(HoldoutAccessError):
        hu.require_target_instant(datetime(2026, 3, 1, tzinfo=UTC))
    a = sec("0000000001")
    with pytest.raises(HoldoutAccessError):
        HU([a], [ev(a, ListingEventType.LISTED, ts(2026, 2, 2), "AAA")])
    with pytest.raises(HoldoutAccessError):    # a 2016 effective event first published inside the holdout
        HU([a], [ev(a, ListingEventType.LISTED, ts(2016, 2, 2), "AAA", pub=ts(2026, 1, 5))])


def test_2020_boundary_isolation_for_snapshots_inventory_and_pilot():
    a = sec("0000000001")
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2015, 6, 1), "AAA")])
    with pytest.raises(FrozenArchiveBoundaryError):
        u.snapshot(hu.TARGET_END_EXCLUSIVE_UTC)
    u.snapshot(hu.TARGET_END_EXCLUSIVE_UTC - timedelta(microseconds=1))
    with pytest.raises(FrozenArchiveBoundaryError):
        CoverageInventoryRow(a.security_id, ("AAA",), ("XNAS",), ("2015-06-01", None), "COMMON_STOCK",
                             ts(2019, 6, 1), ts(2020, 1, 2), "alpaca", "sip", ("5m",))
    with pytest.raises(FrozenArchiveBoundaryError):
        HistoricalPilotSpec(PilotStage.D_BOUNDED_PILOT, ("AAA",), end_date=date(2020, 1, 2))


# --------------------------------------------------------------------------------------------- PIT membership
def test_excluded_before_first_listing_and_member_after():
    a = sec("0000000001")
    # listing announced (published) on 2017-02-01, effective 2017-03-01: known pre-listing at 2017-02-28
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2017, 3, 1), "AAA", pub=ts(2017, 2, 1))])
    s = u.snapshot(ts(2017, 2, 28))
    assert s["members"] == [] and s["unresolved"] == [] and [r["security_id"] for r in s["pre_listing"]] == [a.security_id]
    assert members(u.snapshot(ts(2017, 3, 2))) == [(a.security_id, "AAA", "XNAS")]
    # before the announcement nothing about the listing is known: unresolved, with id and reason (fail closed)
    s0 = u.snapshot(ts(2017, 1, 3))
    assert s0["pre_listing"] == [] and [r["security_id"] for r in s0["unresolved"]] == [a.security_id]


def test_ipo_after_window_is_never_a_member():
    a = sec("0000000002")
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2020, 9, 16), "SNOX", ex="XNYS")])
    for snap in u.annual_snapshots().values():
        assert snap["members"] == [] and snap["pre_listing"] == []
        assert [r["security_id"] for r in snap["unresolved"]] == [a.security_id]     # unknown at t, not "not listed"
    assert u.symbol_identities(mapping_version="m1", allow_test_export=True) == []


def test_future_published_events_never_change_an_earlier_snapshot():
    """R1-01: adding information published after t must leave the snapshot at t byte-identical."""
    a, b = sec("0000000040"), sec("0000000041", venue="XNYS")
    base = [ev(b, ListingEventType.LISTED, ts(2010, 1, 4), "BBB", ex="XNYS")]
    later = [ev(a, ListingEventType.LISTED, ts(2018, 3, 1), "AAA"),                       # 2018 IPO
             ev(b, ListingEventType.DELISTED, ts(2016, 5, 2), "BBB", ex="XNYS", pub=ts(2017, 1, 3)),   # late
             ev(a, ListingEventType.SYMBOL_CHANGE, ts(2019, 2, 1), "AAB", previous_symbol="AAA")]
    t = ts(2016, 6, 1)
    h0 = HU([a, b], base).snapshot(t)
    for k in range(1, len(later) + 1):
        h = HU([a, b], base + later[:k]).snapshot(t)
        assert {x: h[x] for x in ("members", "excluded", "unresolved", "pre_listing", "inactive", "not_listed_count")} == \
               {x: h0[x] for x in ("members", "excluded", "unresolved", "pre_listing", "inactive", "not_listed_count")}
        assert h["snapshot_sha256"] == h0["snapshot_sha256"]        # R2-02: the hash is point-in-time too
    assert [r["security_id"] for r in h0["unresolved"]] == [a.security_id]


def test_a_first_loaded_listing_without_coverage_is_not_pre_listing():
    """R1-01 (P2): a 2018 LISTED event (maybe a relisting whose history is not loaded) says nothing about 2016."""
    a = sec("0000000042")
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2018, 3, 1), "RLX", ex="XNYS")])
    s = u.snapshot(ts(2016, 6, 1))
    assert s["pre_listing"] == [] and s["not_listed_count"] == 0
    assert s["unresolved"] == [dict(security_id=a.security_id, symbol=None, exchange_mic=None, status="UNKNOWN",
                                    instrument_class="COMMON_STOCK",
                                    reason="no listing event known at as-of (point-in-time)")]


def test_verified_coverage_turns_unknown_into_not_listed():
    a = sec("0000000043")
    reg = ({"source_id": "fake_cov", "status": "PRODUCTION_READY", "coverage": "COMPLETE"},)
    cov = [ListingCoverage("fake_cov", ("XNAS", "XNYS"), date(2016, 1, 1), date(2019, 12, 31),
                           CoverageStatus.COMPLETE_VERIFIED, "synthetic")]
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2018, 3, 1), "NEWL")], coverage=cov,
                           source_registry=reg)
    s = u.snapshot(ts(2016, 6, 1))
    assert s["unresolved"] == [] and s["not_listed_count"] == 1 and s["membership_completeness"] == "VERIFIED"


def test_venue_is_point_in_time_not_the_static_primary_venue():
    """R1-02: primary_venue (current, XASE) must not decide 2017 membership while the security was on XNAS."""
    a = sec("0000000044", venue="XASE")
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2010, 1, 4), "MOVR"),
                                 ev(a, ListingEventType.EXCHANGE_CHANGE, ts(2018, 6, 1), "MOVR", ex="XASE",
                                    previous_exchange_mic="XNAS")])
    assert members(u.snapshot(ts(2017, 1, 3))) == [(a.security_id, "MOVR", "XNAS")]
    s = u.snapshot(ts(2019, 1, 2))
    assert s["members"] == [] and [r["reason"] for r in s["excluded"]] == ["venue XASE at as-of"]
    ids = u.symbol_identities(mapping_version="m1", allow_test_export=True)
    assert [(i.symbol, i.valid_from_utc, i.valid_to_utc) for i in ids] == [("MOVR", hu.TARGET_START_UTC, ts(2018, 6, 1))]
    assert u.category_counts()["exchange_transfers_2016_2019"]["observed_in_loaded_evidence"] == 1


def test_delisted_security_retained_for_its_valid_interval():
    a = sec("0000000003")
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2010, 1, 4), "DEAD"),
                                 ev(a, ListingEventType.DELISTED, ts(2018, 6, 1), "DEAD")])
    assert members(u.snapshot(ts(2016, 1, 4))) == [(a.security_id, "DEAD", "XNAS")]
    assert members(u.snapshot(ts(2018, 5, 31))) == [(a.security_id, "DEAD", "XNAS")]
    assert u.snapshot(ts(2018, 6, 1)) ["members"] == []          # effective delisting instant: excluded
    assert u.snapshot(ts(2019, 1, 2))["members"] == []


def test_late_published_delisting_does_not_leak_into_earlier_snapshots():
    a = sec("0000000004")
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2012, 1, 3), "LATE"),
                                 ev(a, ListingEventType.DELISTED, ts(2018, 6, 1), "LATE", pub=ts(2018, 9, 1))])
    # effective but not yet published: point-in-time membership is unchanged
    assert members(u.snapshot(ts(2018, 7, 2))) == [(a.security_id, "LATE", "XNAS")]
    assert u.snapshot(ts(2018, 9, 2))["members"] == []
    # hindsight is available only when requested explicitly, and labelled
    st = u.book.state_as_of(a.security_id, ts(2018, 7, 2), knowledge_at_utc=ts(2018, 9, 2), allow_hindsight=True)
    assert st.status.value == "DELISTED" and st.hindsight
    with pytest.raises(RequestValidationError):
        u.book.state_as_of(a.security_id, ts(2018, 7, 2), knowledge_at_utc=ts(2018, 9, 2))


def test_future_announcement_cannot_affect_earlier_knowledge():
    a, b = sec("0000000005"), sec("0000000006", venue="XNYS")
    timing = EventTiming(effective_utc=ts(2019, 5, 1), published_utc=ts(2019, 5, 1), announced_utc=ts(2019, 5, 1),
                         available_to_researcher_utc=ts(2026, 12, 9))
    ann = listing_event(a, ListingEventType.MERGER_ANNOUNCED, timing, symbol="TGT", exchange_mic="XNAS",
                        source_id=SRC, source_record_id="ann", verification_status=V,
                        counterparty_security_id=b.security_id, allow_test_source=True)
    u = HU([a, b], [ev(a, ListingEventType.LISTED, ts(2014, 1, 2), "TGT"),
                                    ev(b, ListingEventType.LISTED, ts(2014, 1, 2), "ACQ", ex="XNYS"), ann,
                                    ev(a, ListingEventType.MERGER_COMPLETED, ts(2019, 8, 1), "TGT",
                                       counterparty_security_id=b.security_id),
                                    ev(a, ListingEventType.DELISTED, ts(2019, 8, 1), "TGT")])
    assert u.book.state_as_of(a.security_id, ts(2019, 1, 2)).pending_merger_with is None
    assert u.book.state_as_of(a.security_id, ts(2019, 6, 3)).pending_merger_with == b.security_id
    assert a.security_id in {m[0] for m in members(u.snapshot(ts(2019, 7, 1)))}
    assert a.security_id not in {m[0] for m in members(u.snapshot(ts(2019, 8, 2)))}
    assert any("available_to_researcher_utc=2026-12-09" in x for x in ann.limitations)
    assert u.category_counts()["acquired_or_merged_2016_2019"]["observed_in_loaded_evidence"] == 1


def test_event_timing_distinguishes_the_four_times():
    with pytest.raises(RequestValidationError):     # an announcement is itself a publication
        EventTiming(effective_utc=ts(2018, 1, 2), published_utc=ts(2018, 1, 2), announced_utc=ts(2018, 2, 1))
    with pytest.raises(RequestValidationError):     # the researcher cannot learn it before publication
        EventTiming(effective_utc=ts(2018, 1, 2), published_utc=ts(2018, 3, 1),
                    available_to_researcher_utc=ts(2018, 2, 1))
    t = EventTiming(effective_utc=ts(2018, 1, 2), published_utc=ts(2018, 3, 1))   # late publication is legal
    assert t.published_utc > t.effective_utc


def test_unknown_effective_dates_fail_closed():
    a = sec("0000000007")
    with pytest.raises(RequestValidationError):
        EventTiming(effective_utc=None, published_utc=ts(2018, 1, 2))
    with pytest.raises(RequestValidationError):
        EventTiming(effective_utc=datetime(2018, 1, 2), published_utc=ts(2018, 1, 2))   # naive
    u = HU([a], [])          # known to exist, no dated listing event
    s = u.snapshot(ts(2017, 6, 1))
    assert s["members"] == [] and [r["security_id"] for r in s["unresolved"]] == [a.security_id]


def test_ticker_change_keeps_one_security():
    a = sec("0000000008")
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2012, 5, 18), "OLD"),
                                 ev(a, ListingEventType.SYMBOL_CHANGE, ts(2018, 2, 27), "NEW", previous_symbol="OLD")])
    assert members(u.snapshot(ts(2017, 1, 3))) == [(a.security_id, "OLD", "XNAS")]
    assert members(u.snapshot(ts(2019, 1, 3))) == [(a.security_id, "NEW", "XNAS")]
    ids = u.symbol_identities(mapping_version="m1", allow_test_export=True)
    assert {i.security_id for i in ids} == {a.security_id} and [i.symbol for i in ids] == ["NEW", "OLD"]
    assert u.category_counts()["symbol_changes_2016_2019"]["observed_in_loaded_evidence"] == 1


def test_exchange_transfer_updates_membership():
    a, b = sec("0000000009", venue="XNYS"), sec("0000000010", venue="XNYS")
    u = HU([a, b], [
        ev(a, ListingEventType.LISTED, ts(2005, 1, 3), "PEPX", ex="XNYS"),
        ev(a, ListingEventType.EXCHANGE_CHANGE, ts(2017, 12, 20), "PEPX", ex="XNAS", previous_exchange_mic="XNYS"),
        ev(b, ListingEventType.LISTED, ts(2005, 1, 3), "MOVE", ex="XNYS"),
        ev(b, ListingEventType.EXCHANGE_CHANGE, ts(2018, 4, 2), "MOVE", ex="ARCX", previous_exchange_mic="XNYS")])
    s17 = u.snapshot(ts(2017, 6, 1))
    assert sorted(m[2] for m in members(s17)) == ["XNYS", "XNYS"]
    s19 = u.snapshot(ts(2019, 6, 3))
    assert members(s19) == [(a.security_id, "PEPX", "XNAS")]
    assert [r["security_id"] for r in s19["excluded"]] == [b.security_id]       # moved off NASDAQ/NYSE
    assert u.category_counts()["exchange_transfers_2016_2019"]["observed_in_loaded_evidence"] == 2


def test_relisting_gap_is_not_membership():
    a = sec("0000000011")
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2014, 1, 2), "RELI"),
                                 ev(a, ListingEventType.DELISTED, ts(2016, 8, 1), "RELI"),
                                 ev(a, ListingEventType.LISTED, ts(2018, 3, 1), "RELI", ex="XNYS")])
    assert members(u.snapshot(ts(2016, 7, 1))) == [(a.security_id, "RELI", "XNAS")]
    assert u.snapshot(ts(2017, 5, 1))["members"] == []
    assert members(u.snapshot(ts(2018, 3, 2))) == [(a.security_id, "RELI", "XNYS")]
    ids = u.symbol_identities(mapping_version="m1", allow_test_export=True)
    assert [(i.valid_from_utc, i.valid_to_utc) for i in ids] == [
        (hu.TARGET_START_UTC, ts(2016, 8, 1)), (ts(2018, 3, 1), hu.TARGET_END_EXCLUSIVE_UTC)]


def test_annual_snapshots_cover_every_target_year_and_are_deterministic():
    secs = [sec(f"00000001{i:02d}") for i in range(6)]
    evs = [ev(s, ListingEventType.LISTED, ts(2015 + i, 3, 1), f"S{i}") for i, s in enumerate(secs)]
    u = HU(secs, evs)
    snaps = u.annual_snapshots()
    assert sorted(snaps) == [f"{y}-{p}" for y in range(2016, 2020) for p in ("end", "start")]
    assert [len(snaps[f"{y}-end"]["members"]) for y in range(2016, 2020)] == [2, 3, 4, 5]
    assert len(snaps["2016-start"]["members"]) == 1
    rnd = random.Random(3)
    s2, e2 = secs[:], evs[:]
    rnd.shuffle(s2), rnd.shuffle(e2)
    u2 = HU(s2, e2)
    for k, snap in snaps.items():
        assert u2.annual_snapshots()[k]["snapshot_sha256"] == snap["snapshot_sha256"]
        ids = [m["security_id"] for m in snap["members"]]
        assert ids == sorted(ids)
    counts = u.category_counts()
    assert [counts[f"first_listed_{y}"]["observed_in_loaded_evidence"] for y in range(2016, 2020)] == [1, 1, 1, 1]
    assert counts["active_on_2016_01_01"]["observed_in_loaded_evidence"] == 1
    assert set(counts) == set(hu.CATEGORY_KEYS)


# ------------------------------------------------------------------------------------------------- identity
def test_stable_ids_never_come_from_tickers():
    a1 = hu.stable_security_id(cik="0000320193", instrument_class=InstrumentClass.COMMON_STOCK)
    assert a1 == hu.stable_security_id(cik="0000320193", instrument_class=InstrumentClass.COMMON_STOCK)
    assert a1 != hu.stable_security_id(cik="0000320193", instrument_class=InstrumentClass.ADR)
    assert a1 != hu.stable_security_id(cik="0000320193", instrument_class=InstrumentClass.COMMON_STOCK,
                                       share_class="B")
    assert hu.stable_security_id(instrument_class=InstrumentClass.COMMON_STOCK) is None
    assert hu.stable_security_id(cik="1", instrument_class=InstrumentClass.ETF) is None
    with pytest.raises(RequestValidationError):
        sec("0000000012", security_id="AAPL")
    with pytest.raises(RequestValidationError):
        sec("0000000012", security_id="UNRESOLVED#syn:x", vstate=CoverageState.VERIFIED)


def test_duplicate_security_detection():
    a = sec("0000000013")
    with pytest.raises(DuplicateSecurityError):
        HU([a, a], [])
    twin = replace(a, security_id="UNRESOLVED#syn:twin", verification_state=CoverageState.PARTIAL)
    with pytest.raises(DuplicateSecurityError):
        HU([a, twin], [])
    other_class = replace(a, security_id="UNRESOLVED#syn:b", share_class="B", verification_state=CoverageState.PARTIAL)
    HU([a, other_class], [])


def test_ambiguous_mapping_rejected_but_disjoint_ticker_reuse_allowed():
    a, b = sec("0000000014"), sec("0000000015")
    with pytest.raises(AmbiguousMappingError):
        HU([a, b], [ev(a, ListingEventType.LISTED, ts(2016, 3, 1), "DUP"),
                                    ev(b, ListingEventType.LISTED, ts(2017, 3, 1), "DUP")])
    u = HU([a, b], [ev(a, ListingEventType.LISTED, ts(2014, 3, 3), "DOWX"),
                                    ev(a, ListingEventType.DELISTED, ts(2017, 9, 1), "DOWX"),
                                    ev(b, ListingEventType.LISTED, ts(2019, 4, 2), "DOWX")])
    assert members(u.snapshot(ts(2017, 1, 3))) == [(a.security_id, "DOWX", "XNAS")]
    assert members(u.snapshot(ts(2019, 4, 3))) == [(b.security_id, "DOWX", "XNAS")]
    res = StaticIdentityResolver(u.symbol_identities(mapping_version="m1", allow_test_export=True))
    assert res.resolve("DOWX", ts(2017, 1, 3), ts(2017, 1, 4)).security_id == a.security_id
    assert res.resolve("DOWX", ts(2019, 5, 1), ts(2019, 5, 2)).security_id == b.security_id


# ---------------------------------------------------------------------------- classification & unknown coverage
def test_classification_unknown_is_neither_included_nor_silently_excluded():
    good = sec("0000000016")
    unk = sec("0000000017", cls=InstrumentClass.UNKNOWN, cstate=CoverageState.UNKNOWN)
    etf = sec("0000000018", cls=InstrumentClass.ETF)
    soft = sec("0000000019", cstate=CoverageState.PARTIAL)        # common per a non-verified source
    novenue = sec("0000000020", venue=None)                       # informational field only (R1-02)
    adr = sec("0000000021", cls=InstrumentClass.ADR, venue="XNYS")
    allx = [good, unk, etf, soft, novenue, adr]
    evs = [ev(s, ListingEventType.LISTED, ts(2015, 1, 5), f"T{i}", ex="XNYS" if s is adr else "XNAS")
           for i, s in enumerate(allx)]
    u = HU(allx, evs)
    s = u.snapshot(ts(2017, 1, 3))
    assert {m[0] for m in members(s)} == {good.security_id, adr.security_id, novenue.security_id}
    assert {r["security_id"] for r in s["excluded"]} == {etf.security_id}
    assert {r["security_id"] for r in s["unresolved"]} == {unk.security_id, soft.security_id}
    assert [x.eligibility for x in allx] == [Eligibility.ELIGIBLE, Eligibility.UNRESOLVED, Eligibility.EXCLUDED,
                                             Eligibility.UNRESOLVED, Eligibility.ELIGIBLE, Eligibility.ELIGIBLE]
    # R1-14: an excluded class with no known listing state is still reported (excluded), never dropped
    etf2 = sec("0000000039", cls=InstrumentClass.ETF)
    s2 = HU(allx + [etf2], evs).snapshot(ts(2017, 1, 3))
    assert etf2.security_id in {r["security_id"] for r in s2["excluded"]}
    c = u.category_counts()
    assert c["adrs_active_2016_2019"]["observed_in_loaded_evidence"] == 1
    assert c["unresolved_exchange_membership"]["observed_in_loaded_evidence"] == 2     # unk + soft


def test_unknown_coverage_never_becomes_complete():
    a = sec("0000000022")
    cov = [ListingCoverage("fake", ("XNAS", "XNYS"), date(2010, 1, 1), date(2020, 12, 31),
                           CoverageStatus.COMPLETE_VERIFIED, "caller-asserted")]
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2015, 1, 5), "AAA")], coverage=cov)
    s = u.snapshot(ts(2017, 1, 3))
    assert s["membership_completeness"] == "UNKNOWN" and s["survivorship_bias_free"] is False
    assert all(v["exchange_wide"] == "UNKNOWN" for v in u.category_counts().values())
    comp = hu.pit_universe_completeness()
    assert comp["overall"] == "UNKNOWN" and all(v["sources"] == [] for k, v in comp.items() if k != "overall")
    # the gate is real: a hypothetical fully verified source would flip it (and only for its years)
    fully = SourceCapability("hypo", "hypothetical", "PRIMARY", False, "2016-2019", (2016, 2017, 2018, 2019),
                             ("XNAS", "XNYS"), "COMMON/ADR", *(["VERIFIED"] * 7), "NONE", ())
    assert hu.pit_universe_completeness((fully,))["overall"] == "VERIFIED"
    assert hu.pit_universe_completeness((replace(fully, verified_years=(2016,)),))["overall"] == "UNKNOWN"
    assert hu.pit_universe_completeness((replace(fully, data_rights=CoverageState.BLOCKED,
                                                 limitations=("x",)),))["overall"] == "UNKNOWN"
    # with a production listing source registered, the book's coverage (not the matrix) drives snapshot completeness
    reg = ({"source_id": "fake_2", "status": "PRODUCTION_READY", "coverage": "COMPLETE"},)
    cov2 = [replace(cov[0], source_id="fake_2")]
    u2 = HU([a], [ev(a, ListingEventType.LISTED, ts(2015, 1, 5), "AAA")], coverage=cov2,
                            source_registry=reg)
    assert u2.snapshot(ts(2017, 1, 3))["membership_completeness"] == "VERIFIED"


def test_no_current_list_as_history_fallback():
    with pytest.raises(CurrentListAsHistoryError):
        DiscoveredSecurity("UNRESOLVED#nasdaq:AAA", InstrumentClass.COMMON_STOCK, CoverageState.PARTIAL, "XNAS",
                           "nasdaq_symbol_directory", "2026-12-09", None, CoverageState.PARTIAL,
                           first_listing_date=date(2016, 1, 4))
    a = sec("0000000023")
    t = EventTiming(effective_utc=ts(2016, 1, 4), published_utc=ts(2016, 1, 4))
    for src in sorted(hu.SNAPSHOT_ONLY_SOURCE_IDS):
        with pytest.raises(CurrentListAsHistoryError):
            listing_event(a, ListingEventType.LISTED, t, symbol="AAA", exchange_mic="XNAS", source_id=src,
                          source_record_id="r", verification_status=V)
    raw = ListingHistoryEvent(a.security_id, ListingEventType.LISTED, ts(2016, 1, 4), ts(2016, 1, 4), "AAA", "XNAS",
                              "alpaca_assets", "r", V)
    with pytest.raises(CurrentListAsHistoryError):
        HU([a], [raw])
    with pytest.raises(RequestValidationError):
        SourceCapability("snap", "x", "PRIMARY", True, "now", (), ("XNAS",), "x", "UNKNOWN", "PARTIAL", "UNKNOWN",
                         "UNKNOWN", "UNKNOWN", "UNKNOWN", "UNKNOWN", "NONE", ("current",))
    assert {"nasdaq_symbol_directory", "alpaca_assets", "sec_company_tickers_exchange"} <= hu.SNAPSHOT_ONLY_SOURCE_IDS


def test_source_matrix_provenance_and_honesty():
    ids = [s.source_id for s in hu.SOURCE_CAPABILITY_MATRIX]
    assert len(ids) == len(set(ids))
    for s in hu.SOURCE_CAPABILITY_MATRIX:
        assert s.limitations, s.source_id
        assert not any(s.establishes_exchange_membership(x, y) for x in hu.TARGET_EXCHANGES for y in hu.TARGET_YEARS)
        d = s.to_dict()
        assert set(d) >= {"delisted_support", "pit_listing_history", "symbol_mappings", "effective_dates",
                          "publication_dates", "provenance", "data_rights", "historical_coverage"}
    by = {s.source_id: s for s in hu.SOURCE_CAPABILITY_MATRIX}
    assert by["sec_edgar_submissions"].pit_listing_history is CoverageState.PARTIAL
    assert by["nasdaq_daily_list"].data_rights is CoverageState.BLOCKED
    with pytest.raises(RequestValidationError):     # unverified claims without stated limitations
        SourceCapability("x", "x", "PRIMARY", False, "?", (), ("XNAS",), "x", "PARTIAL", "PARTIAL", "PARTIAL",
                         "PARTIAL", "PARTIAL", "PARTIAL", "PARTIAL", "NONE", ())
    with pytest.raises(RequestValidationError):
        DiscoveredSecurity("UNRESOLVED#x:1", InstrumentClass.COMMON_STOCK, "VERIFIED", "XNAS", "", "v1", None,
                           "PARTIAL")


def test_state_vocabulary_never_defaults_optimistically():
    assert hu.as_state(None) is CoverageState.UNKNOWN
    with pytest.raises(RequestValidationError):
        hu.as_state("OK")
    assert hu.combine_states([]) is CoverageState.UNKNOWN
    assert hu.combine_states(["VERIFIED", "PARTIAL"]) is CoverageState.PARTIAL
    assert hu.combine_states(["VERIFIED", "UNKNOWN", "PARTIAL"]) is CoverageState.UNKNOWN
    assert hu.combine_states(["NOT_SUPPORTED", "UNKNOWN"]) is CoverageState.NOT_SUPPORTED
    assert hu.combine_states(["VERIFIED", "BLOCKED", "NOT_SUPPORTED"]) is CoverageState.BLOCKED


# ------------------------------------------------------------------------------------------ coverage inventory
def test_inventory_separates_existence_capability_entitlement_and_bars():
    base = dict(security_id="US:SEC#" + "a" * 24, historical_symbols=("OLD", "NEW"), listing_exchanges=("XNAS",),
                listing_interval=("2012-05-18", None), instrument_type="COMMON_STOCK",
                requested_start_utc=hu.TARGET_START_UTC, requested_end_utc=hu.TARGET_END_EXCLUSIVE_UTC,
                provider="alpaca", feed="sip", timeframes=("5m",))
    r = CoverageInventoryRow(**base)
    assert r.overall_readiness is CoverageState.UNKNOWN and r.feed_scope == "CONSOLIDATED_SIP"
    assert all(v == "UNKNOWN" for k, v in r.to_dict().items() if k in CoverageInventoryRow._STATE_FIELDS)
    r2 = CoverageInventoryRow(**base, existence="VERIFIED", published_source_coverage="VERIFIED", data_rights="BLOCKED")
    assert r2.overall_readiness is CoverageState.BLOCKED and r2.actual_bar_availability is CoverageState.UNKNOWN
    with pytest.raises(RequestValidationError):
        CoverageInventoryRow(**base, existence="VERIFIED", actual_bar_availability="VERIFIED",
                             published_source_coverage="VERIFIED")
    with pytest.raises(RequestValidationError):
        CoverageInventoryRow(**base, actual_bar_availability="VERIFIED", account_entitlement="VERIFIED",
                             data_rights="VERIFIED")
    assert CoverageInventoryRow(**dict(base, feed="iex")).feed_scope == "SINGLE_VENUE_IEX"
    for bad in (dict(feed=""), dict(feed="otc"), dict(timeframes=("1h",)), dict(timeframes=())):
        with pytest.raises(RequestValidationError):
            CoverageInventoryRow(**dict(base, **bad))
    full = CoverageInventoryRow(**base, **{f: "VERIFIED" for f in CoverageInventoryRow._STATE_FIELDS})
    assert full.overall_readiness is CoverageState.VERIFIED


# -------------------------------------------------------------------------------------------------- pilot spec
def _authorised(**kw):
    d = dict(stage=PilotStage.D_BOUNDED_PILOT, symbols=("BBB", "AAA"), o2_storage_confirmation_ref="O2-ref",
             a1_entitlement_ref="A1-2026-12-10", owner_authorization_ref="OWNER-AUTH-2026-12-10-p1",
             storage_root="E:/x", account_rpm_allocation=100)
    d.update(kw)
    return HistoricalPilotSpec(**d)


def test_pilot_spec_is_dormant_and_fail_closed():
    p = HistoricalPilotSpec(PilotStage.D_BOUNDED_PILOT, ("AAA",))
    assert (p.timeframe, p.feed, p.adjustment, p.feed_scope) == ("5m", "sip", "raw", "CONSOLIDATED_SIP")
    bl = " | ".join(p.blockers())
    for k in ("O-2", "A1", "owner_authorization_ref", "storage root", "RPM", "Stage A"):
        assert k in bl, k
    with pytest.raises(PilotNotAuthorizedError):
        p.assert_authorized()
    with pytest.raises(PilotNotAuthorizedError):
        p.bars_requests()
    assert "O-1" in " ".join(HistoricalPilotSpec(PilotStage.A_METADATA_DISCOVERY, ()).blockers())
    assert "Stage D" in " ".join(_authorised(stage=PilotStage.E_FULL_BACKFILL).blockers())
    assert "owner_authorization_ref" in " ".join(_authorised(owner_authorization_ref="yes please").blockers())
    for bad in (dict(adjustment="split"), dict(timeframe="1h"), dict(feed="best"), dict(start_date=date(2015, 6, 1)),
                dict(end_date=date(2020, 1, 1)), dict(start_date=date(2019, 1, 2), end_date=date(2018, 1, 2))):
        with pytest.raises((RequestValidationError,)):
            _authorised(**bad)
    with pytest.raises(RequestValidationError):
        HistoricalPilotSpec(PilotStage.D_BOUNDED_PILOT, ())


def test_pilot_requests_fit_the_window_and_downloader_policy(monkeypatch):
    p = _authorised()
    # even fully referenced, Stage A (universe discovery) is still incomplete -> blocked
    assert any("Stage A" in b for b in p.blockers())
    monkeypatch.setattr(HistoricalPilotSpec, "blockers", lambda self: [])
    reqs = p.bars_requests()
    assert len(reqs) == 48 and reqs[0].start_utc == hu.TARGET_START_UTC
    assert reqs[-1].end_utc == hu.TARGET_END_EXCLUSIVE_UTC
    assert all(r.symbols == ("AAA", "BBB") and r.feed == "sip" and r.adjustment == "raw" for r in reqs)
    assert all(reqs[i].end_utc == reqs[i + 1].start_utc for i in range(47))
    assert all(r.require_asof and r.start_utc.date() <= r.asof < r.end_utc.date() for r in reqs)   # Phase 2.4 R1-02
    desc = alpaca_basic_descriptor()
    for r in (reqs[0], reqs[-1]):
        authorize_bars_request(desc, r, now_utc=datetime(2026, 12, 9, tzinfo=UTC))
    short = _authorised(start_date=date(2017, 3, 15), end_date=date(2017, 4, 10))
    rs = short.bars_requests()
    assert [(r.start_utc.date(), r.end_utc.date()) for r in rs] == [(date(2017, 3, 15), date(2017, 4, 1)),
                                                                    (date(2017, 4, 1), date(2017, 4, 11))]


# ------------------------------------------------------------------------------- downloader compatibility
def test_symbol_identities_feed_the_writer_resolver_and_a_synthetic_run(tmp_path):
    from ml_data.ingestion.run import IngestionRun
    from ml_data.ingestion.store import IngestionStore
    from ml_data.tests.ingestion import _fx

    a = sec("0000000024")
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2012, 5, 18), "OLDS"),
                                 ev(a, ListingEventType.SYMBOL_CHANGE, ts(2018, 2, 27), "NEWS",
                                    previous_symbol="OLDS")])
    res = StaticIdentityResolver(u.symbol_identities(mapping_version="hu-m1", allow_test_export=True))
    assert res.resolve("OLDS", ts(2017, 3, 6), ts(2017, 3, 8)).security_id == a.security_id
    assert res.resolve("NEWS", ts(2019, 3, 6), ts(2019, 3, 8)).security_id == a.security_id
    assert res.resolve("OLDS", ts(2018, 2, 20), ts(2018, 3, 5)) is None     # spans the rename: unresolved
    assert res.resolve("OLDS", ts(2020, 3, 2), ts(2020, 3, 3)) is None      # outside the window: unresolved

    reg, clock = _fx.registry()
    run = IngestionRun(str(tmp_path), run_id="hu1", provider=_fx.provider(reg), registry=reg, identities=res,
                       calendar_id="XNYS", code_version="test", now_fn=lambda: _fx.NOW, sleeper=clock.sleep)
    req = _fx.request(symbols=("OLDS",), start=datetime(2017, 3, 7, tzinfo=UTC), end=datetime(2017, 3, 9, tzinfo=UTC))
    m = run.execute(req, chunk=timedelta(days=1))
    assert m["status"] == "COMPLETE" and m["store"]["counts"]["bars"] == 2 * 78
    rows = IngestionStore(str(tmp_path)).query("SELECT DISTINCT security_id, mapping_version FROM bars")
    assert rows == [(a.security_id, "hu-m1")]


# ------------------------------------------------------------------------------------- 93 baseline comparison
def _bev(**kw):
    d = dict(ticker="AAA", cik="0000000001", master_listing_effective=date(2019, 12, 31), boundary_symbol="AAA",
             boundary_exchange="XNAS", master_lifecycle="ACTIVE", submissions_available=True, pages_complete=True,
             earliest_filing="1994-01-05", filings=(), former_names=(), current_name="AAA CORP")
    d.update(kw)
    return BaselineEvidence(**d)


def test_baseline_classification_rules():
    assert classify_baseline(_bev(master_listing_effective=date(2020, 9, 16)))["presence"] == "NOT_YET_LISTED"
    plain = classify_baseline(_bev())
    assert plain["presence"] == "FILER_CONTINUOUS_LISTING_UNVERIFIED" and plain["presence_state"] == "PARTIAL"
    ipo = classify_baseline(_bev(earliest_filing="2012-02-27",
                                 filings=(("2019-04-11", "S-1", "", "a"), ("2019-05-13", "424B4", "", "b"))))
    assert ipo["presence"] == "LISTED_PARTWAY" and "IPO_IN_WINDOW" in ipo["flags"]
    debt = classify_baseline(_bev(filings=(("2017-11-08", "424B4", "", "c"),)))     # prospectus without S-1
    assert debt["presence"] == "FILER_CONTINUOUS_LISTING_UNVERIFIED" and debt["flags"] == []
    succ = classify_baseline(_bev(earliest_filing="2018-02-06",
                                  filings=(("2018-04-04", "8-K12B", "1.01,3.03", "d"),)))
    assert succ["presence"] == "IDENTITY_TRANSFORMED_OR_UNLINKED" and succ["identity_state"] == "UNKNOWN"
    late = classify_baseline(_bev(earliest_filing="2024-02-20"))
    assert "PREDECESSOR_REQUIRED" in late["flags"] and late["presence_state"] == "UNKNOWN"
    t301 = classify_baseline(_bev(filings=(("2017-12-08", "8-K", "3.01,7.01,9.01", "e"),
                                           ("2015-12-08", "8-K", "3.01", "f"))))
    assert "ITEM_3_01_NOTICE_IN_WINDOW" in t301["flags"] and "2015" not in " ".join(t301["notes"])
    case_only = classify_baseline(_bev(current_name="Apple Inc.", former_names=(("APPLE INC", "2007-01-10",
                                                                                 "2019-08-05"),)))
    assert "NAME_CHANGE_IN_WINDOW" not in case_only["flags"]
    renamed = classify_baseline(_bev(current_name="Booking Holdings Inc.",
                                     former_names=(("Priceline Group Inc.", "2014-04-01", "2018-02-16"),)))
    assert "NAME_CHANGE_IN_WINDOW" in renamed["flags"] and "ticker change UNKNOWN" in " ".join(renamed["notes"])
    sym = classify_baseline(_bev(ticker="RTX", boundary_symbol="UTX"))
    assert "DIFFERENT_SYMBOL_AT_2019_12_31" in sym["flags"]
    none = classify_baseline(_bev(submissions_available=False))
    assert none["presence"] == "UNKNOWN" and none["presence_state"] == "UNKNOWN"


def test_filings_from_submissions_merges_pages_deterministically():
    main = {"filings": {"recent": {"filingDate": ["2019-01-02", "2018-01-02"], "form": ["8-K", "10-K"],
                                   "items": ["5.03", ""], "accessionNumber": ["a1", "a2"]}}}
    page = {"filingDate": ["2016-03-01", "2018-01-02"], "form": ["8-A12B", "10-K"], "items": ["", ""],
            "accessionNumber": ["a3", "a2"]}
    rows = filings_from_submissions(main, [page])
    assert rows == sorted(rows) and len(rows) == 3 and rows[0] == ("2016-03-01", "8-A12B", "", "a3")


def test_only_verified_identities_reach_the_downloader():
    good, soft = sec("0000000025"), sec("0000000026", vstate=CoverageState.PARTIAL)
    assert soft.eligibility is Eligibility.ELIGIBLE          # eligible class/venue, but identity only PARTIAL
    u = HU([good, soft], [ev(good, ListingEventType.LISTED, ts(2015, 1, 5), "GOOD"),
                                          ev(soft, ListingEventType.LISTED, ts(2015, 1, 5), "SOFT")])
    assert {m[1] for m in members(u.snapshot(ts(2017, 1, 3)))} == {"GOOD", "SOFT"}
    ids = u.symbol_identities(mapping_version="m1", allow_test_export=True)
    assert [(i.symbol, i.security_id) for i in ids] == [("GOOD", good.security_id)]
    assert StaticIdentityResolver(ids).resolve("SOFT", ts(2017, 1, 3), ts(2017, 1, 4)) is None


# ------------------------------------------------------------------------------------------ calendars 2016-2019
@pytest.mark.parametrize("cal", ["XNYS", "XNAS"])
def test_verified_calendar_grid_covers_every_target_year(cal):
    from ml_data.ingestion.quality import expected_grid

    for y in hu.TARGET_YEARS:
        slots, days, _ = expected_grid(cal, ny_start := hu.ny_midnight_utc(date(y, 1, 1)),
                                       hu.ny_midnight_utc(date(y + 1, 1, 1)), "5m")
        assert ny_start <= slots[0] and slots[-1] < hu.ny_midnight_utc(date(y + 1, 1, 1))
        assert date(y, 12, 25).weekday() >= 5 or days[f"{y}-12-25"] == "CLOSED_HOLIDAY_OR_CLOSURE"
        assert 250 <= sum(1 for v in days.values() if v in ("REGULAR", "EARLY_CLOSE")) <= 253
    # DST: 2016-03-11 opens 14:30Z (EST), 2016-03-14 opens 13:30Z (EDT); 2019-11-01 13:30Z, 2019-11-04 14:30Z
    s, _, _ = expected_grid(cal, ts(2016, 3, 11, 0, 0), ts(2016, 3, 15, 0, 0), "5m")
    opens = sorted({x for x in s if x.hour in (13, 14) and x.minute == 30 and (x - timedelta(minutes=5)) not in s})
    assert opens == [ts(2016, 3, 11, 14, 30), ts(2016, 3, 14, 13, 30)]
    s, _, _ = expected_grid(cal, ts(2019, 11, 1, 0, 0), ts(2019, 11, 5, 0, 0), "5m")
    assert s[0] == ts(2019, 11, 1, 13, 30) and ts(2019, 11, 4, 14, 30) in s and ts(2019, 11, 4, 13, 30) not in s
    # early close (day after Thanksgiving 2017, 13:00 NY = 18:00Z): 42 five-minute bars, last starts 17:55Z
    s, days, _ = expected_grid(cal, ts(2017, 11, 24, 0, 0), ts(2017, 11, 25, 0, 0), "5m")
    assert days["2017-11-24"] == "EARLY_CLOSE" and len(s) == 42 and s[-1] == ts(2017, 11, 24, 17, 55)


# ------------------------------------------------------------------------------ iteration-02 regressions (R1-*)
def test_metadata_and_permission_stages_never_produce_bar_requests():
    """R1-03: a fully referenced Stage A/B/C spec must never yield SIP bar requests."""
    for st in (PilotStage.A_METADATA_DISCOVERY, PilotStage.B_PROVIDER_COVERAGE, PilotStage.C_OWNER_PERMISSIONS):
        p = _authorised(stage=st, o1_sec_contact_ref="any string")
        with pytest.raises(PilotNotAuthorizedError):
            p.bars_requests()
    assert any(b.startswith("A1") for b in HistoricalPilotSpec(PilotStage.B_PROVIDER_COVERAGE, ()).blockers())
    assert not any("Stage A" in b for b in _authorised(stage=PilotStage.C_OWNER_PERMISSIONS).blockers())


def test_pilot_rejects_blank_symbols_and_invalid_owner_ref_dates():
    """R1-11"""
    with pytest.raises(RequestValidationError):
        _authorised(symbols=("AAA", "  "))
    assert not hu.valid_owner_ref("OWNER-AUTH-2026-13-45-x")
    assert not hu.valid_owner_ref("OWNER-AUTH-2026-12-10-")
    assert hu.valid_owner_ref("OWNER-AUTH-2026-12-10-p1")
    assert "owner_authorization_ref" in " ".join(_authorised(owner_authorization_ref="OWNER-AUTH-2026-02-30-a").blockers())


def test_adr_active_only_before_the_window_is_not_counted():
    """R1-04"""
    old = sec("0000000045", cls=InstrumentClass.ADR, venue="XNYS")
    live = sec("0000000046", cls=InstrumentClass.ADR, venue="XNYS")
    u = HU([old, live], [
        ev(old, ListingEventType.LISTED, ts(2010, 1, 4), "OLDA", ex="XNYS"),
        ev(old, ListingEventType.DELISTED, ts(2015, 6, 1), "OLDA", ex="XNYS"),
        ev(live, ListingEventType.LISTED, ts(2019, 12, 30), "LIVA", ex="XNYS")])
    assert u.category_counts()["adrs_active_2016_2019"]["observed_in_loaded_evidence"] == 1


def test_event_categories_ignore_excluded_classes_and_other_venues():
    """R1-05: an ETF delisted on ARCX and a common stock delisted from XASE are not counted."""
    etf = sec("0000000047", cls=InstrumentClass.ETF)
    cs = sec("0000000048")
    u = HU([etf, cs], [
        ev(etf, ListingEventType.LISTED, ts(2010, 1, 4), "ETFX", ex="ARCX"),
        ev(etf, ListingEventType.DELISTED, ts(2017, 6, 1), "ETFX", ex="ARCX"),
        ev(cs, ListingEventType.LISTED, ts(2010, 1, 4), "AMX", ex="XASE"),
        ev(cs, ListingEventType.DELISTED, ts(2017, 6, 1), "AMX", ex="XASE")])
    c = u.category_counts()
    assert c["delisted_2016_2019"]["observed_in_loaded_evidence"] == 0
    assert all(c[k]["observed_in_loaded_evidence"] == 0 for k in ("first_listed_2016", "first_listed_2017",
                                                                    "first_listed_2018", "first_listed_2019"))


def test_snapshot_uses_ny_date_and_completeness_needs_every_window_date():
    """R1-06: 2019-12-31 evening NY is 2020-01-01 UTC but still the 2019-12-31 NY session date."""
    a = sec("0000000049")
    reg = ({"source_id": "fake_cov", "status": "PRODUCTION_READY", "coverage": "COMPLETE"},)
    first_last = [ListingCoverage("fake_cov", ("XNAS", "XNYS"), date(2016, 1, 1), date(2016, 1, 1),
                                  CoverageStatus.COMPLETE_VERIFIED, "synthetic"),
                  ListingCoverage("fake_cov", ("XNAS", "XNYS"), date(2019, 12, 31), date(2019, 12, 31),
                                  CoverageStatus.COMPLETE_VERIFIED, "synthetic")]
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2010, 1, 4), "NYD")], coverage=first_last,
                           source_registry=reg)
    s = u.snapshot(datetime(2020, 1, 1, 0, 30, tzinfo=UTC))
    assert s["as_of_ny_date"] == "2019-12-31" and s["membership_completeness"] == "VERIFIED"
    assert u.category_counts()["active_on_2016_01_01"]["exchange_wide"] == "UNKNOWN"   # gap 2016-01-02..2019-12-30


def test_unverified_events_are_never_exported():
    """R1-07"""
    a = sec("0000000050")
    e = listing_event(a, ListingEventType.LISTED, EventTiming(effective_utc=ts(2010, 1, 4), published_utc=ts(2010, 1, 4)),
                      symbol="UNV", exchange_mic="XNAS", source_id=SRC, source_record_id="u1",
                      verification_status=VerificationStatus.SYNTHETIC_TEST, allow_test_source=True)
    u = HU([a], [e])
    s = u.snapshot(ts(2017, 1, 3))
    assert members(s) == [(a.security_id, "UNV", "XNAS")] and s["members"][0]["events_verified"] is False
    assert u.symbol_identities(mapping_version="m1", allow_test_export=True) == []


def test_holdout_dates_raise_holdout_error_first():
    """R1-09"""
    with pytest.raises(HoldoutAccessError):
        hu.require_target_date(date(2026, 1, 2))
    with pytest.raises(FrozenArchiveBoundaryError):
        hu.require_target_date(date(2021, 1, 4))


def test_same_ticker_on_two_venues_at_once_is_ambiguous():
    """R1-10"""
    a, b = sec("0000000051"), sec("0000000052", venue="XNYS")
    with pytest.raises(AmbiguousMappingError):
        HU([a, b], [ev(a, ListingEventType.LISTED, ts(2010, 1, 4), "DUP"),
                                    ev(b, ListingEventType.LISTED, ts(2012, 1, 4), "DUP", ex="XNYS")])


def test_baseline_ipo_and_direct_listing_heuristics():
    """R1-13"""
    s1_2015 = classify_baseline(_bev(earliest_filing="2015-08-01",
                                     filings=(("2015-11-20", "S-1", "", "a"), ("2016-01-28", "424B4", "", "b"))))
    assert "IPO_IN_WINDOW" in s1_2015["flags"] and s1_2015["presence"] == "LISTED_PARTWAY"
    follow_on = classify_baseline(_bev(filings=(("2016-01-05", "10-K", "", "k"), ("2017-03-01", "S-1", "", "a"),
                                                ("2017-03-20", "424B4", "", "b"))))
    assert "IPO_IN_WINDOW" not in follow_on["flags"] and follow_on["presence"] == "FILER_CONTINUOUS_LISTING_UNVERIFIED"
    direct = classify_baseline(_bev(earliest_filing="2017-11-01",
                                    filings=(("2018-02-28", "F-1", "", "a"), ("2018-03-27", "8-A12B", "", "b"))))
    assert "POSSIBLE_DIRECT_LISTING_IN_WINDOW" in direct["flags"] and direct["presence"] == "LISTED_PARTWAY"
    assert "IPO_IN_WINDOW" not in direct["flags"]


def test_post_2019_baseline_listing_has_no_boundary_venue():
    """R1-08"""
    r = classify_baseline(_bev(master_listing_effective=date(2020, 12, 10), boundary_symbol="ABNB",
                               boundary_exchange="XNAS"))
    assert r["boundary_symbol_2019_12_31"] is None and r["boundary_exchange_2019_12_31"] is None


def test_alias_and_snapshot_sources_are_refused_for_listing_facts():
    """R1-15"""
    a = sec("0000000053")
    for src in ("nasdaqlisted", "nasdaq_symbol_directory", "sec_company_tickers_exchange", "my_scraper"):
        with pytest.raises(CurrentListAsHistoryError):
            listing_event(a, ListingEventType.LISTED, EventTiming(effective_utc=ts(2016, 3, 1),
                                                                  published_utc=ts(2016, 3, 1)),
                          symbol="ALS", exchange_mic="XNAS", source_id=src, source_record_id="r",
                          verification_status=V)
    # R2-03: registered but without point-in-time listing capability -> refused as well
    for src in ("security_master_v4_2", "alpaca_bars_asof", "alpaca_corporate_actions"):
        with pytest.raises(CurrentListAsHistoryError):
            hu.require_historical_source(src)
    assert hu.require_historical_source("sec_edgar_submissions") == "sec_edgar_submissions"
    # R2-04: test sources only with an explicit opt-in
    for src in ("synthetic_x", "fake.prod", "synthetic:nasdaq_symbol_directory"):
        with pytest.raises(CurrentListAsHistoryError):
            hu.require_historical_source(src)
        assert hu.require_historical_source(src, allow_test=True) == src


def test_inventory_rejects_ticker_label_security_ids():
    """R1-16"""
    with pytest.raises(RequestValidationError):
        CoverageInventoryRow(security_id="AAPL", historical_symbols=("AAPL",), listing_exchanges=("XNAS",),
                             listing_interval=("1980-12-12", None), instrument_type="COMMON_STOCK",
                             requested_start_utc=hu.TARGET_START_UTC, requested_end_utc=hu.TARGET_END_EXCLUSIVE_UTC,
                             provider="alpaca", feed="sip", timeframes=("5m",))


def test_unresolved_identity_of_an_eligible_class_is_never_a_member():
    """Mutation M16: a COMMON_STOCK with an UNRESOLVED# id stays unresolved even while ACTIVE on XNAS."""
    u_sec = sec("0000000054", security_id="UNRESOLVED#syn:noanchor", vstate=CoverageState.PARTIAL)
    assert u_sec.class_eligibility is Eligibility.UNRESOLVED
    u = HU([u_sec], [ev(u_sec, ListingEventType.LISTED, ts(2010, 1, 4), "NOID")])
    s = u.snapshot(ts(2017, 1, 3))
    assert s["members"] == [] and [r["reason"] for r in s["unresolved"]] == ["classification or identity unresolved"]


def test_registration_older_than_a_year_is_not_an_ipo():
    """Mutation M41b: S-1 filed 2014, 424B4 in 2017 with no periodic reports: not flagged as an in-window IPO."""
    old = classify_baseline(_bev(earliest_filing="2014-03-01",
                                 filings=(("2014-03-03", "S-1", "", "a"), ("2017-05-01", "424B4", "", "b"))))
    assert "IPO_IN_WINDOW" not in old["flags"]


def test_first_listed_counts_use_the_first_listing_not_a_relisting():
    """Mutation M46: a 2016 listing relisted in 2018 counts once in 2016; a pre-window listing relisted in 2017 is not
    a first listing in the window."""
    a, b = sec("0000000055"), sec("0000000056", venue="XNYS")
    u = HU([a, b], [
        ev(a, ListingEventType.LISTED, ts(2016, 4, 1), "RLA"),
        ev(a, ListingEventType.DELISTED, ts(2017, 2, 1), "RLA"),
        ev(a, ListingEventType.LISTED, ts(2018, 5, 1), "RLA", rid="RLA:relist"),
        ev(b, ListingEventType.LISTED, ts(2012, 1, 4), "RLB", ex="XNYS"),
        ev(b, ListingEventType.DELISTED, ts(2015, 3, 2), "RLB", ex="XNYS"),
        ev(b, ListingEventType.LISTED, ts(2017, 6, 1), "RLB", ex="XNYS", rid="RLB:relist")])
    c = u.category_counts()
    assert [c[f"first_listed_{y}"]["observed_in_loaded_evidence"] for y in (2016, 2017, 2018, 2019)] == [1, 0, 0, 0]


def test_excluded_class_events_on_target_venues_are_not_counted():
    """Mutation M58: an ETF delisted from XNAS (a target venue) is still not a counted delisting."""
    etf = sec("0000000057", cls=InstrumentClass.ETF)
    u = HU([etf], [ev(etf, ListingEventType.LISTED, ts(2010, 1, 4), "ETFN"),
                                   ev(etf, ListingEventType.DELISTED, ts(2017, 6, 1), "ETFN")])
    assert u.category_counts()["delisted_2016_2019"]["observed_in_loaded_evidence"] == 0



# ------------------------------------------------------------------------------ iteration-03 regressions (R2-*)
def test_later_discovered_securities_never_change_an_earlier_snapshot():
    """R2-01: a security whose earliest public record is 2018 (and an ETF first recorded 2019) is invisible in 2016,
    in every bucket and in the hash; it appears from its publication time."""
    a = sec("0000000060")
    b = sec("0000000061", published=ts(2018, 3, 1))
    etf = sec("0000000062", cls=InstrumentClass.ETF, published=ts(2019, 1, 2))
    base = [ev(a, ListingEventType.LISTED, ts(2010, 1, 4), "AAA6")]
    more = base + [ev(b, ListingEventType.LISTED, ts(2018, 3, 1), "BBB6"),
                   ev(etf, ListingEventType.LISTED, ts(2019, 1, 2), "ETF6", ex="ARCX")]
    t = ts(2016, 6, 1)
    s0, s1 = HU([a], base).snapshot(t), HU([a, b, etf], more).snapshot(t)
    assert s0["snapshot_sha256"] == s1["snapshot_sha256"] and s1["unresolved"] == [] and s1["excluded"] == []
    u = HU([a, b, etf], more)
    assert u.category_counts()["unresolved_exchange_membership"]["observed_in_loaded_evidence"] == 0
    assert (a.security_id, "AAA6", "XNAS") in members(u.snapshot(ts(2018, 3, 2)))
    assert [r["security_id"] for r in u.snapshot(ts(2019, 1, 3))["excluded"]] == [etf.security_id]
    # known (published) but listing state unknown -> unresolved from that time on; counted once
    c = sec("0000000063", published=ts(2017, 6, 1))
    u2 = HU([a, c], base)
    assert u2.snapshot(ts(2016, 12, 30))["unresolved"] == []
    assert [r["security_id"] for r in u2.snapshot(ts(2017, 12, 29))["unresolved"]] == [c.security_id]
    assert u2.category_counts()["unresolved_exchange_membership"]["observed_in_loaded_evidence"] == 1
    with pytest.raises(RequestValidationError):
        sec("0000000064", published=None)
    with pytest.raises(HoldoutAccessError):
        HU([sec("0000000065", published=ts(2026, 1, 2))], [])


def test_coverage_sources_are_validated():
    """R2-03: coverage from a current list, or from a registered source that cannot establish membership, can never
    make a snapshot complete; test coverage needs the explicit opt-in."""
    a = sec("0000000066")
    evs = [ev(a, ListingEventType.LISTED, ts(2010, 1, 4), "COV6")]
    for src in ("nasdaq_symbol_directory", "wayback_nasdaq_directory", "sec_edgar_submissions", "fake_cov"):
        reg = ({"source_id": src, "status": "PRODUCTION_READY", "coverage": "COMPLETE"},)
        cov = [ListingCoverage(src, ("XNAS", "XNYS"), date(2016, 1, 1), date(2019, 12, 31),
                               CoverageStatus.COMPLETE_VERIFIED, "x")]
        with pytest.raises(CurrentListAsHistoryError):
            HistoricalUniverse([replace(a, source_id="sec_edgar_submissions", test_fixture=False)], [],
                               coverage=cov, source_registry=reg)
    with pytest.raises(CurrentListAsHistoryError):              # roster from a current list
        DiscoveredSecurity("UNRESOLVED#nasdaq:ZZZ", InstrumentClass.COMMON_STOCK, CoverageState.PARTIAL, "XNAS",
                           "nasdaq_symbol_directory", "v", ts(2016, 1, 4), CoverageState.PARTIAL)
    with pytest.raises(CurrentListAsHistoryError):              # test fixture without the universe opt-in
        HistoricalUniverse([a], evs)


def test_test_source_identities_need_an_explicit_export_opt_in():
    """R2-04"""
    a = sec("0000000067")
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2010, 1, 4), "TST6")])
    assert u.symbol_identities(mapping_version="m1") == []
    ids = u.symbol_identities(mapping_version="m1", allow_test_export=True)
    assert [i.symbol for i in ids] == ["TST6"] and ids[0].source.startswith("TEST_ONLY:")
    assert u.snapshot(ts(2017, 1, 3))["test_sources_allowed"] is True


def test_class_is_point_in_time_and_must_match_events():
    """R2-05"""
    a = sec("0000000068")
    bad = ListingHistoryEvent(a.security_id, ListingEventType.LISTED, ts(2010, 1, 4), ts(2010, 1, 4), "CLS6", "XNAS",
                              SRC, "c1", V, security_class=hu.SecurityClass.ETF)
    with pytest.raises(RequestValidationError):
        HU([a], [bad])
    chg = ListingHistoryEvent(a.security_id, ListingEventType.CLASS_CHANGE, ts(2017, 6, 1), ts(2017, 6, 1), "CLS6",
                              "XNAS", SRC, "c2", V, security_class=hu.SecurityClass.PREFERRED)
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2010, 1, 4), "CLS6"), chg])
    assert members(u.snapshot(ts(2017, 1, 3))) == [(a.security_id, "CLS6", "XNAS")]
    s = u.snapshot(ts(2018, 1, 3))
    assert s["members"] == [] and "point-in-time class PREFERRED" in s["unresolved"][0]["reason"]


def test_identity_history_count_ignores_excluded_classes():
    """R2-06 (and mutation X06)"""
    good, etf = sec("0000000069"), sec("0000000070", cls=InstrumentClass.ETF)
    gap = sec("0000000071", known_gaps=("2017 ticker unknown",))
    u = HU([good, etf, gap], [])
    assert u.category_counts()["incomplete_identity_history"]["observed_in_loaded_evidence"] == 1


def test_unresolved_ids_must_be_namespaced_never_ticker_labels():
    """R2-07"""
    for bad in ("UNRESOLVED#AAPL", "UNRESOLVED#ticker:AAPL", "UNRESOLVED#symbol:MSFT", "UNRESOLVED#Syn:x"):
        with pytest.raises(RequestValidationError):
            sec("0000000072", cls=InstrumentClass.UNKNOWN, cstate=CoverageState.UNKNOWN, security_id=bad)
    assert sec("0000000072", cls=InstrumentClass.UNKNOWN, cstate=CoverageState.UNKNOWN,
               security_id="UNRESOLVED#sec-cik:0000000072").security_id.endswith(":0000000072")


def test_merger_completed_without_delisting_is_not_a_clean_member():
    """R2-09"""
    a, acq = sec("0000000073"), sec("0000000082", venue="XNYS")
    u = HU([a, acq], [ev(a, ListingEventType.LISTED, ts(2010, 1, 4), "MRG6"),
                      ev(acq, ListingEventType.LISTED, ts(2010, 1, 4), "ACQ6", ex="XNYS"),
                      ev(a, ListingEventType.MERGER_COMPLETED, ts(2017, 1, 3), "MRG6",
                         counterparty_security_id=acq.security_id)])
    assert (a.security_id, "MRG6", "XNAS") in members(u.snapshot(ts(2016, 6, 1)))
    s = u.snapshot(ts(2018, 1, 3))
    assert members(s) == [(acq.security_id, "ACQ6", "XNYS")] and "no delisting record" in s["unresolved"][0]["reason"]


def test_pre_listing_needs_a_target_venue_listing_announcement():
    """R2-11 and mutation X20: an announced XASE listing or an announced delisting is not pre-listing."""
    a, b = sec("0000000074"), sec("0000000075")
    u = HU([a, b], [ev(a, ListingEventType.LISTED, ts(2017, 3, 1), "AMX6", ex="XASE", pub=ts(2017, 1, 3)),
                    ev(b, ListingEventType.DELISTED, ts(2017, 3, 1), "DLX6", pub=ts(2017, 1, 3))])
    s = u.snapshot(ts(2017, 2, 1))
    assert s["pre_listing"] == [] and {r["security_id"] for r in s["unresolved"]} == {a.security_id, b.security_id}


def test_owner_ref_rejects_trailing_newline():
    """R1-11 INFO follow-up"""
    assert not hu.valid_owner_ref("OWNER-AUTH-2026-12-09-abc\n")


# --------------------------------------------------------------- mutation killers from the iteration-02 review (R2-08)
def test_member_event_verification_is_point_in_time():
    """X03: an unverified event published in 2018 must not taint the 2017 member row."""
    a = sec("0000000076")
    late = listing_event(a, ListingEventType.SYMBOL_CHANGE, EventTiming(effective_utc=ts(2018, 5, 1),
                                                                         published_utc=ts(2018, 5, 1)),
                         symbol="NEW7", exchange_mic="XNAS", source_id=SRC, source_record_id="x3",
                         verification_status=VerificationStatus.SYNTHETIC_TEST, previous_symbol="OLD7",
                         allow_test_source=True)
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2010, 1, 4), "OLD7"), late])
    assert u.snapshot(ts(2017, 1, 3))["members"][0]["events_verified"] is True
    assert u.snapshot(ts(2019, 1, 3))["members"][0]["events_verified"] is False


def test_adr_window_activity_uses_publication_time():
    """X01: an ADR listing published late (2016-02) and delisted 2016-03 was knowably active inside the window."""
    adr = sec("0000000077", cls=InstrumentClass.ADR)
    u = HU([adr], [ev(adr, ListingEventType.LISTED, ts(2015, 6, 1), "ADR7", pub=ts(2016, 2, 1)),
                   ev(adr, ListingEventType.DELISTED, ts(2016, 3, 1), "ADR7")])
    assert u.category_counts()["adrs_active_2016_2019"]["observed_in_loaded_evidence"] == 1


def test_first_listed_year_is_the_ny_year_and_window_bounded():
    """X04, X05: 2017-01-01T03:00Z is 2016-12-31 in New York; a 2020 delisting is outside the window."""
    a, b = sec("0000000078"), sec("0000000079")
    u = HU([a, b], [ev(a, ListingEventType.LISTED, datetime(2017, 1, 1, 3, tzinfo=UTC), "NYY7"),
                    ev(b, ListingEventType.LISTED, ts(2010, 1, 4), "OUT7"),
                    ev(b, ListingEventType.DELISTED, ts(2020, 6, 1), "OUT7")])
    c = u.category_counts()
    assert c["first_listed_2016"]["observed_in_loaded_evidence"] == 1
    assert c["first_listed_2017"]["observed_in_loaded_evidence"] == 0
    assert c["delisted_2016_2019"]["observed_in_loaded_evidence"] == 0


def test_suspended_security_stays_a_member():
    """X08"""
    a = sec("0000000080")
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2010, 1, 4), "SUS7"),
                 ev(a, ListingEventType.SUSPENDED, ts(2017, 1, 3), "SUS7")])
    s = u.snapshot(ts(2017, 2, 1))
    assert members(s) == [(a.security_id, "SUS7", "XNAS")] and s["members"][0]["status"] == "SUSPENDED"


def test_year_end_snapshot_is_the_last_instant_of_the_ny_year():
    """X11: a listing effective 2019-12-31 14:30Z is in the 2019-end snapshot."""
    a = sec("0000000081")
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2019, 12, 31), "YE7")])
    assert members(u.annual_snapshots()["2019-end"]) == [(a.security_id, "YE7", "XNAS")]


def test_stage_c_lists_its_permission_blockers():
    """X16"""
    bl = " | ".join(HistoricalPilotSpec(PilotStage.C_OWNER_PERMISSIONS, ()).blockers())
    assert "O-2" in bl and "A1" in bl


def test_baseline_spinoff_and_successor_flags():
    """X18, X19"""
    spin = classify_baseline(_bev(earliest_filing="2018-09-07", filings=(("2018-09-07", "10-12B", "", "s"),)))
    assert "SPINOFF_REGISTRATION_IN_WINDOW" in spin["flags"] and spin["presence"] == "LISTED_PARTWAY"
    succ = classify_baseline(_bev(filings=(("2016-05-20", "8-K12B", "", "t"),)))
    assert "SUCCESSOR_ISSUER_IN_WINDOW" in succ["flags"]
    assert succ["presence"] == "IDENTITY_TRANSFORMED_OR_UNLINKED"


def test_delisted_securities_are_reported_as_inactive_not_dropped():
    """Mutation M98: a known, delisted security is listed in `inactive` with its status."""
    a = sec("0000000083")
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2010, 1, 4), "DEL8"),
                 ev(a, ListingEventType.DELISTED, ts(2017, 1, 3), "DEL8")])
    s = u.snapshot(ts(2018, 1, 3))
    assert s["members"] == [] and [(r["security_id"], r["status"]) for r in s["inactive"]] == [(a.security_id,
                                                                                                "DELISTED")]


# ------------------------------------------------------------------------------ iteration-04 regressions (R3-*)
def _exported_at(ids, sid, t):
    return [i.symbol for i in ids if i.security_id == sid and i.valid_from_utc <= t < i.valid_to_utc]


def _assert_export_matches_snapshots(u, sid, days):
    """With every event published at its effective time, the export covers t iff the PIT snapshot has a member."""
    ids = u.symbol_identities(mapping_version="m1", allow_test_export=True)
    for t in days:
        snap_syms = [m[1] for m in members(u.snapshot(t)) if m[0] == sid]
        assert _exported_at(ids, sid, t) == snap_syms, t


_DAYS = [ts(2016, 1, 4), ts(2016, 6, 1), ts(2016, 12, 30), ts(2017, 1, 4), ts(2017, 6, 1), ts(2018, 1, 4),
         ts(2018, 6, 1), ts(2019, 6, 3), ts(2019, 12, 31)]


def test_export_uses_the_same_class_and_merger_gates_as_snapshots():
    """R3-01: class change, merger without delisting, and relisting after a merger."""
    a = sec("0000000090")
    chg = ListingHistoryEvent(a.security_id, ListingEventType.CLASS_CHANGE, ts(2017, 1, 3), ts(2017, 1, 3), "CLS9",
                              "XNAS", SRC, "c9", V, security_class=hu.SecurityClass.PREFERRED)
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2015, 3, 2), "CLS9"), chg])
    ids = u.symbol_identities(mapping_version="m1", allow_test_export=True)
    assert [(i.symbol, i.valid_from_utc, i.valid_to_utc) for i in ids] == [("CLS9", hu.TARGET_START_UTC, ts(2017, 1, 3))]
    _assert_export_matches_snapshots(u, a.security_id, _DAYS)

    b, acq = sec("0000000091"), sec("0000000092", venue="XNYS")
    u2 = HU([b, acq], [ev(b, ListingEventType.LISTED, ts(2015, 3, 2), "MRG9"),
                       ev(acq, ListingEventType.LISTED, ts(2010, 1, 4), "ACQ9", ex="XNYS"),
                       ev(b, ListingEventType.MERGER_COMPLETED, ts(2017, 1, 3), "MRG9",
                          counterparty_security_id=acq.security_id)])
    assert _exported_at(u2.symbol_identities(mapping_version="m1", allow_test_export=True), b.security_id,
                        ts(2018, 1, 4)) == []
    _assert_export_matches_snapshots(u2, b.security_id, _DAYS)

    c, acq2 = sec("0000000093"), sec("0000000094", venue="XNYS")
    u3 = HU([c, acq2], [ev(c, ListingEventType.LISTED, ts(2015, 3, 2), "OLD9"),
                        ev(acq2, ListingEventType.LISTED, ts(2010, 1, 4), "AQ29", ex="XNYS"),
                        ev(c, ListingEventType.MERGER_COMPLETED, ts(2016, 6, 1), "OLD9",
                           counterparty_security_id=acq2.security_id),
                        ev(c, ListingEventType.DELISTED, ts(2016, 6, 1), "OLD9", rid="d9"),
                        ev(c, ListingEventType.LISTED, ts(2018, 1, 3), "NEW9", rid="r9")])
    assert (c.security_id, "NEW9", "XNAS") in members(u3.snapshot(ts(2019, 1, 3)))   # R3-08: relisting is clean
    assert c.security_id not in {r["security_id"] for r in u3.snapshot(ts(2019, 1, 3))["unresolved"]}
    _assert_export_matches_snapshots(u3, c.security_id, _DAYS)


def test_unknown_class_listing_events_are_members_consistently():
    """R3-01 Q4 / Y06: a LISTED event built with the default UNKNOWN class does not change the class."""
    a = sec("0000000095")
    raw = ListingHistoryEvent(a.security_id, ListingEventType.LISTED, ts(2015, 3, 2), ts(2015, 3, 2), "UNK9", "XNAS",
                              SRC, "u9", V)
    u = HU([a], [raw])
    assert members(u.snapshot(ts(2017, 1, 3))) == [(a.security_id, "UNK9", "XNAS")]
    _assert_export_matches_snapshots(u, a.security_id, _DAYS)


def test_class_change_is_not_reverted_by_later_events():
    """R3-02 / R4-02: after CLASS_CHANGE to PREFERRED, ordinary events must carry the class in force (PREFERRED) or
    UNKNOWN; a COMMON-stamped event effective after the change is refused at load. Ordinary events never move the
    class, and the security stays unresolved until a CLASS_CHANGE back."""
    a = sec("0000000096")
    chg = ListingHistoryEvent(a.security_id, ListingEventType.CLASS_CHANGE, ts(2017, 1, 3), ts(2017, 1, 3), "PRF9",
                              "XNAS", SRC, "c96", V, security_class=hu.SecurityClass.PREFERRED)
    common_stamped = ev(a, ListingEventType.SYMBOL_CHANGE, ts(2018, 1, 3), "PRF0", previous_symbol="PRF9")
    with pytest.raises(RequestValidationError):
        HU([a], [ev(a, ListingEventType.LISTED, ts(2015, 3, 2), "PRF9"), chg, common_stamped])
    sym = ev(a, ListingEventType.SYMBOL_CHANGE, ts(2018, 1, 3), "PRF0", previous_symbol="PRF9",
             security_class=hu.SecurityClass.PREFERRED)
    unk = ListingHistoryEvent(a.security_id, ListingEventType.SUSPENDED, ts(2018, 3, 1), ts(2018, 3, 1), "PRF0",
                              "XNAS", SRC, "s96", V)
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2015, 3, 2), "PRF9"), chg, sym, unk])
    for t in (ts(2017, 6, 1), ts(2018, 2, 1), ts(2018, 6, 1), ts(2019, 6, 3)):
        s = u.snapshot(t)
        assert s["members"] == [] and "point-in-time class PREFERRED" in s["unresolved"][0]["reason"]
    _assert_export_matches_snapshots(u, a.security_id, _DAYS)


def test_pit_hash_covers_event_and_security_content():
    """R3-03, Y02, Y03"""
    a = sec("0000000097")

    def h(e, **kw):
        return HU([a], [e], **kw).snapshot(ts(2017, 1, 3))["pit_knowledge_sha256"]
    base = h(ev(a, ListingEventType.LISTED, ts(2015, 3, 2), "HSH9", rid="same"))
    assert base != h(ev(a, ListingEventType.LISTED, ts(2015, 3, 2), "HSH9", ex="ARCX", rid="same"))
    assert base != h(listing_event(a, ListingEventType.LISTED, EventTiming(effective_utc=ts(2015, 3, 2),
                                                                           published_utc=ts(2015, 3, 2)),
                                   symbol="HSH9", exchange_mic="XNAS", source_id=SRC, source_record_id="same",
                                   verification_status=VerificationStatus.SYNTHETIC_TEST, allow_test_source=True))
    part = [ListingCoverage("sec_edgar_submissions", ("XNAS",), date(2016, 1, 1), date(2016, 12, 31),
                            CoverageStatus.PARTIAL, "partial")]
    assert base != h(ev(a, ListingEventType.LISTED, ts(2015, 3, 2), "HSH9", rid="same"), coverage=part)
    real = replace(a, source_id="sec_edgar_submissions", test_fixture=False)
    assert (HistoricalUniverse([real], []).snapshot(ts(2017, 1, 3))["pit_knowledge_sha256"]
            != HistoricalUniverse([real], [], allow_test_sources=True).snapshot(ts(2017, 1, 3))["pit_knowledge_sha256"])


def test_retrospective_categories_are_labelled():
    """R3-04: a listing effective 2017 but published 2021 is counted retrospectively, and the label says so."""
    a = sec("0000000098")
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2017, 3, 1), "RET9", pub=ts(2021, 3, 1))])
    c = u.category_counts()
    assert c["first_listed_2017"]["observed_in_loaded_evidence"] == 1
    assert u.annual_snapshots()["2017-end"]["members"] == []
    for k in ("first_listed_2017", "delisted_2016_2019", "acquired_or_merged_2016_2019", "symbol_changes_2016_2019"):
        assert c[k]["basis"].startswith("RETROSPECTIVE"), k


def test_holdout_dates_in_coverage_and_securities_are_refused():
    """R3-07, Y12"""
    a = sec("0000000099")
    with pytest.raises(HoldoutAccessError):
        HU([a], [], coverage=[ListingCoverage("sec_edgar_submissions", ("XNAS",), date(2019, 1, 1),
                                              date(2026, 1, 1), CoverageStatus.PARTIAL, "x")])
    with pytest.raises(HoldoutAccessError):
        sec("0000000100", delisting_date=date(2026, 3, 2))
    with pytest.raises(HoldoutAccessError):
        sec("0000000101", published=hu.DEVELOPMENT_CUTOFF_UTC)


def test_roster_is_known_only_from_its_own_record_and_merger_timing():
    """R4-05: a security first recorded 2018 is not known in 2016 even though an event about it was published 2015
    (its class/classification come from the 2018 record). Y11: a merger published 2017 but effective 2018 does not
    affect 2017."""
    late = sec("0000000102", published=ts(2018, 3, 1))
    u0 = HU([late], [ev(late, ListingEventType.LISTED, ts(2015, 3, 2), "EAR9")])
    s16 = u0.snapshot(ts(2016, 6, 1))
    assert all(late.security_id not in {r["security_id"] for r in s16[k]}
               for k in ("members", "excluded", "unresolved", "pre_listing", "inactive"))
    assert members(u0.snapshot(ts(2018, 3, 2))) == [(late.security_id, "EAR9", "XNAS")]
    a, acq = sec("0000000109"), sec("0000000103", venue="XNYS")
    u = HU([a, acq], [ev(a, ListingEventType.LISTED, ts(2015, 3, 2), "MRT9"),
                      ev(acq, ListingEventType.LISTED, ts(2010, 1, 4), "AQ39", ex="XNYS"),
                      ev(a, ListingEventType.MERGER_COMPLETED, ts(2018, 1, 3), "MRT9", pub=ts(2017, 3, 1),
                         counterparty_security_id=acq.security_id)])
    assert (a.security_id, "MRT9", "XNAS") in members(u.snapshot(ts(2017, 6, 1)))
    assert a.security_id in {r["security_id"] for r in u.snapshot(ts(2018, 6, 1))["unresolved"]}


def test_test_source_gates_on_roster_security_and_regex(monkeypatch):
    """Y07, Y14, Y15, Y24"""
    a = sec("0000000104")
    with pytest.raises(CurrentListAsHistoryError):                      # Y15: universe gate on the roster itself
        HistoricalUniverse([a], [])
    with pytest.raises(CurrentListAsHistoryError):                      # Y14: test_fixture is the security opt-in
        replace(a, test_fixture=False)
    with pytest.raises(CurrentListAsHistoryError):                      # Y24: only synthetic/fake + separator
        hu.require_historical_source("fakeX", allow_test=True)
    real_ev = listing_event(a, ListingEventType.LISTED, EventTiming(effective_utc=ts(2015, 3, 2),
                                                                    published_utc=ts(2015, 3, 2)),
                            symbol="REL9", exchange_mic="XNAS", source_id="sec_edgar_submissions",
                            source_record_id="r", verification_status=V)
    u = HU([a], [real_ev])                                              # Y07: test-source security, real event
    assert u.symbol_identities(mapping_version="m1") == []
    assert [i.source.startswith("TEST_ONLY:") for i in u.symbol_identities(mapping_version="m1",
                                                                            allow_test_export=True)] == [True]


def test_coverage_validation_checks_every_year(monkeypatch):
    """Y05: a source verified for 2016 only cannot certify 2016-2017 coverage."""
    cap = replace(hu._SOURCE_BY_ID["nasdaq_daily_list"], source_id="unit_cap", verified_years=(2016,),
                  exchanges=("XNAS", "XNYS"), **{f: CoverageState.VERIFIED for f in (
                      "delisted_support", "pit_listing_history", "symbol_mappings", "effective_dates",
                      "publication_dates", "provenance", "data_rights")})
    monkeypatch.setitem(hu._SOURCE_BY_ID, "unit_cap", cap)
    monkeypatch.setattr(hu, "HISTORICAL_SOURCE_IDS", hu.HISTORICAL_SOURCE_IDS | {"unit_cap"})
    ok = ListingCoverage("unit_cap", ("XNAS", "XNYS"), date(2016, 1, 1), date(2016, 12, 31),
                         CoverageStatus.COMPLETE_VERIFIED, "x")
    hu.require_coverage_source(ok)
    with pytest.raises(CurrentListAsHistoryError):
        hu.require_coverage_source(replace(ok, end=date(2017, 12, 31)))


def test_first_listed_ignores_listings_on_other_venues():
    """Y17"""
    a = sec("0000000105")
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2017, 3, 1), "VEN9", ex="ARCX"),
                 ev(a, ListingEventType.LISTED, ts(2018, 3, 1), "VEN9", rid="x18")])
    c = u.category_counts()
    assert [c[f"first_listed_{y}"]["observed_in_loaded_evidence"] for y in (2016, 2017, 2018, 2019)] == [0, 0, 1, 0]



def test_export_is_retrospective_for_late_published_renames():
    """M100: a rename effective 2018-02-27 but published 2018-06-01 still switches the exported symbol at its
    effective time (bars are labelled with complete knowledge; snapshots stay point-in-time)."""
    a = sec("0000000106")
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2012, 5, 18), "OLDR"),
                 ev(a, ListingEventType.SYMBOL_CHANGE, ts(2018, 2, 27), "NEWR", pub=ts(2018, 6, 1),
                    previous_symbol="OLDR")])
    ids = u.symbol_identities(mapping_version="m1", allow_test_export=True)
    assert [(i.symbol, i.valid_from_utc, i.valid_to_utc) for i in ids] == [
        ("NEWR", ts(2018, 2, 27), hu.TARGET_END_EXCLUSIVE_UTC), ("OLDR", hu.TARGET_START_UTC, ts(2018, 2, 27))]
    assert members(u.snapshot(ts(2018, 3, 15))) == [(a.security_id, "OLDR", "XNAS")]      # PIT: not yet known
    assert all(":retrospective" in i.source for i in ids)


def test_suspension_keeps_one_contiguous_export_interval():
    """M110"""
    a = sec("0000000107")
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2012, 5, 18), "SUSP"),
                 ev(a, ListingEventType.SUSPENDED, ts(2017, 3, 1), "SUSP"),
                 ev(a, ListingEventType.RESUMED, ts(2017, 3, 8), "SUSP")])
    ids = u.symbol_identities(mapping_version="m1", allow_test_export=True)
    assert [(i.symbol, i.valid_from_utc, i.valid_to_utc) for i in ids] == [
        ("SUSP", hu.TARGET_START_UTC, hu.TARGET_END_EXCLUSIVE_UTC)]


def test_pit_hash_covers_security_attributes():
    """M105"""
    a = sec("0000000108")
    b = replace(a, classification_state=CoverageState.PARTIAL)
    assert (HU([a], []).snapshot(ts(2017, 1, 3))["pit_knowledge_sha256"]
            != HU([b], []).snapshot(ts(2017, 1, 3))["pit_knowledge_sha256"])


# ------------------------------------------------------------------------------ iteration-05 regressions (R4-*)
def test_ambiguity_is_checked_on_the_exported_intervals():
    """R4-01 (a): B's listing of XYZ (effective 2016-06, published 2017-02) overlaps A's XYZ until 2017-01-03 in the
    retrospective export -> refused. (b): A delisted 2016-06-01 (published 2017-03) and B reusing XYZ from 2017-01-03
    are disjoint retrospectively -> accepted, export disjoint, resolver resolves each period."""
    a, b = sec("0000000110"), sec("0000000111")
    with pytest.raises(AmbiguousMappingError):
        HU([a, b], [ev(a, ListingEventType.LISTED, ts(2012, 1, 4), "XYZ"),
                    ev(a, ListingEventType.SYMBOL_CHANGE, ts(2017, 1, 3), "ABC", previous_symbol="XYZ"),
                    ev(b, ListingEventType.LISTED, ts(2016, 6, 1), "XYZ", pub=ts(2017, 2, 1))])
    u = HU([a, b], [ev(a, ListingEventType.LISTED, ts(2012, 1, 4), "XYZ"),
                    ev(a, ListingEventType.DELISTED, ts(2016, 6, 1), "XYZ", pub=ts(2017, 3, 1)),
                    ev(b, ListingEventType.LISTED, ts(2017, 1, 3), "XYZ")])
    ids = u.symbol_identities(mapping_version="m1", allow_test_export=True)
    assert [(i.security_id, i.valid_from_utc, i.valid_to_utc) for i in ids] == [
        (a.security_id, hu.TARGET_START_UTC, ts(2016, 6, 1)), (b.security_id, ts(2017, 1, 3), hu.TARGET_END_EXCLUSIVE_UTC)]
    res = StaticIdentityResolver(ids)
    assert res.resolve("XYZ", ts(2016, 3, 1), ts(2016, 3, 2)).security_id == a.security_id
    assert res.resolve("XYZ", ts(2018, 3, 1), ts(2018, 3, 2)).security_id == b.security_id


def test_touching_ticker_intervals_are_not_ambiguous():
    """Z09: A renames away from TCH at 2017-01-03 and B lists TCH at exactly 2017-01-03."""
    a, b = sec("0000000112"), sec("0000000113")
    u = HU([a, b], [ev(a, ListingEventType.LISTED, ts(2012, 1, 4), "TCH"),
                    ev(a, ListingEventType.SYMBOL_CHANGE, ts(2017, 1, 3), "TCX", previous_symbol="TCH"),
                    ev(b, ListingEventType.LISTED, ts(2017, 1, 3), "TCH")])
    assert len(u.symbol_identities(mapping_version="m1", allow_test_export=True)) == 3


def test_class_check_is_time_aware():
    """R4-02 C3: a 2012 event stamped PREFERRED is refused even if a 2019 CLASS_CHANGE goes to PREFERRED.
    C2: a CLASS_CHANGE to the class already in force is refused. Z04: a CLASS_CHANGE to UNKNOWN fails closed.
    R4-04: a CLASS_CHANGE back to COMMON makes it a member again."""
    a = sec("0000000114")
    pref_2012 = ev(a, ListingEventType.LISTED, ts(2012, 1, 4), "TAC9", security_class=hu.SecurityClass.PREFERRED)
    chg_2019 = ListingHistoryEvent(a.security_id, ListingEventType.CLASS_CHANGE, ts(2019, 1, 3), ts(2019, 1, 3),
                                   "TAC9", "XNAS", SRC, "c114", V, security_class=hu.SecurityClass.PREFERRED)
    with pytest.raises(RequestValidationError):
        HU([a], [pref_2012, chg_2019])
    noop = ListingHistoryEvent(a.security_id, ListingEventType.CLASS_CHANGE, ts(2017, 1, 3), ts(2017, 1, 3), "TAC9",
                               "XNAS", SRC, "n114", V, security_class=hu.SecurityClass.COMMON)
    with pytest.raises(RequestValidationError):
        HU([a], [ev(a, ListingEventType.LISTED, ts(2012, 1, 4), "TAC9"), noop])
    to_unk = ListingHistoryEvent(a.security_id, ListingEventType.CLASS_CHANGE, ts(2017, 1, 3), ts(2017, 1, 3), "TAC9",
                                 "XNAS", SRC, "u114", V, security_class=hu.SecurityClass.UNKNOWN)
    back = ListingHistoryEvent(a.security_id, ListingEventType.CLASS_CHANGE, ts(2018, 1, 3), ts(2018, 1, 3), "TAC9",
                               "XNAS", SRC, "b114", V, security_class=hu.SecurityClass.COMMON)
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2012, 1, 4), "TAC9"), to_unk, back])
    assert "point-in-time class UNKNOWN" in u.snapshot(ts(2017, 6, 1))["unresolved"][0]["reason"]
    assert members(u.snapshot(ts(2018, 6, 1))) == [(a.security_id, "TAC9", "XNAS")]
    _assert_export_matches_snapshots(u, a.security_id, _DAYS)


def test_late_published_class_change_does_not_leak_backwards():
    """Z03: CLASS_CHANGE effective 2017-01-03 but published 2018-01-03."""
    a = sec("0000000115")
    chg = ListingHistoryEvent(a.security_id, ListingEventType.CLASS_CHANGE, ts(2017, 1, 3), ts(2018, 1, 3), "LPC9",
                              "XNAS", SRC, "c115", V, security_class=hu.SecurityClass.PREFERRED)
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2012, 1, 4), "LPC9"), chg])
    assert members(u.snapshot(ts(2017, 6, 1))) == [(a.security_id, "LPC9", "XNAS")]
    assert u.snapshot(ts(2018, 6, 1))["members"] == []
    ids = u.symbol_identities(mapping_version="m1", allow_test_export=True)     # retrospective: ends at effective
    assert [(i.valid_from_utc, i.valid_to_utc) for i in ids] == [(hu.TARGET_START_UTC, ts(2017, 1, 3))]


def test_real_security_with_test_source_events_is_not_exported():
    """Z06"""
    real = replace(sec("0000000116"), source_id="sec_edgar_submissions", test_fixture=False)
    u = HU([real], [ev(real, ListingEventType.LISTED, ts(2012, 1, 4), "RTS9")])
    assert u.symbol_identities(mapping_version="m1") == []
    assert len(u.symbol_identities(mapping_version="m1", allow_test_export=True)) == 1


def test_hash_boundaries_and_coverage_content():
    """Z07, Z08, Z11: an event or a security record published exactly at t is part of t; coverage content (not just
    its source id) is hashed."""
    a = sec("0000000117")
    t = ts(2017, 1, 3)
    base = [ev(a, ListingEventType.LISTED, ts(2012, 1, 4), "HBD9")]
    extra = base + [ev(a, ListingEventType.SUSPENDED, ts(2016, 6, 1), "HBD9", pub=t)]
    assert HU([a], base).snapshot(t)["pit_knowledge_sha256"] != HU([a], extra).snapshot(t)["pit_knowledge_sha256"]
    at_t = sec("0000000118", published=t)
    assert at_t.security_id in {r["security_id"] for r in HU([at_t], []).snapshot(t)["unresolved"]}
    c1 = ListingCoverage("sec_edgar_submissions", ("XNAS",), date(2016, 1, 1), date(2016, 12, 31),
                         CoverageStatus.PARTIAL, "x")
    h1 = HU([a], base, coverage=[c1]).snapshot(t)["pit_knowledge_sha256"]
    h2 = HU([a], base, coverage=[replace(c1, end=date(2017, 12, 31))]).snapshot(t)["pit_knowledge_sha256"]
    assert h1 != h2
    with pytest.raises(RequestValidationError):
        HU([a], base, coverage=[replace(c1, start=date(2018, 1, 1))])           # start after end


def test_first_listing_date_holdout():
    """Z10"""
    with pytest.raises(HoldoutAccessError):
        sec("0000000119", first_listing_date=date(2026, 2, 2))


def test_only_a_later_listing_closes_the_merger_gate():
    """Z05, Z13: RESUMED, EXCHANGE_CHANGE, or a LISTED at the merger instant do not close the gate."""
    acq = sec("0000000120", venue="XNYS")
    for i, (kind, extra_kw, when) in enumerate([(ListingEventType.RESUMED, {}, ts(2017, 6, 1)),
                                                (ListingEventType.EXCHANGE_CHANGE,
                                                 {"ex": "XNYS", "previous_exchange_mic": "XNAS"}, ts(2017, 6, 1)),
                                                (ListingEventType.LISTED, {}, ts(2017, 1, 3))]):
        a = sec(f"00000001{30 + i}")
        evs = [ev(a, ListingEventType.LISTED, ts(2012, 1, 4), f"MG{i}"),
               ev(acq, ListingEventType.LISTED, ts(2010, 1, 4), "AQ59", ex="XNYS"),
               ev(a, ListingEventType.MERGER_COMPLETED, ts(2017, 1, 3), f"MG{i}",
                  counterparty_security_id=acq.security_id),
               ev(a, kind, when, f"MG{i}", rid=f"x{i}", **extra_kw)]
        s = HU([a, acq], evs).snapshot(ts(2018, 1, 3))
        assert a.security_id in {r["security_id"] for r in s["unresolved"]}, kind


def test_adr_count_uses_the_snapshot_classifier():
    """R4-05, Z17: a suspended ADR counts; an ADR that is unresolved in every snapshot (PREFERRED from before the
    window, or merged without delisting before the window) does not."""
    ok = sec("0000000140", cls=InstrumentClass.ADR, venue="XNYS")
    pref = sec("0000000141", cls=InstrumentClass.ADR, venue="XNYS")
    acq = sec("0000000142", venue="XNYS")
    merged = sec("0000000143", cls=InstrumentClass.ADR, venue="XNYS")
    chg = ListingHistoryEvent(pref.security_id, ListingEventType.CLASS_CHANGE, ts(2014, 1, 3), ts(2014, 1, 3), "PRA9",
                              "XNYS", SRC, "c141", V, security_class=hu.SecurityClass.PREFERRED)
    u = HU([ok, pref, acq, merged], [
        ev(ok, ListingEventType.LISTED, ts(2012, 1, 4), "OKA9", ex="XNYS"),
        ev(ok, ListingEventType.SUSPENDED, ts(2015, 6, 1), "OKA9", ex="XNYS"),
        ev(pref, ListingEventType.LISTED, ts(2012, 1, 4), "PRA9", ex="XNYS"), chg,
        ev(acq, ListingEventType.LISTED, ts(2010, 1, 4), "AQ69", ex="XNYS"),
        ev(merged, ListingEventType.LISTED, ts(2012, 1, 4), "MGA9", ex="XNYS"),
        ev(merged, ListingEventType.MERGER_COMPLETED, ts(2015, 1, 5), "MGA9", ex="XNYS",
           counterparty_security_id=acq.security_id)])
    c = u.category_counts()["adrs_active_2016_2019"]
    assert c["observed_in_loaded_evidence"] == 1 and c["basis"].startswith("POINT-IN-TIME")


def test_adr_first_recorded_mid_window_is_counted_from_its_record():
    """M118: an ADR listed in 2012 whose own record is first published 2017-05-01 (no events inside the window) is a
    member of the PIT snapshot from 2017-05-01, so it is counted."""
    adr = sec("0000000144", cls=InstrumentClass.ADR, venue="XNYS", published=ts(2017, 5, 1))
    u = HU([adr], [ev(adr, ListingEventType.LISTED, ts(2012, 1, 4), "MWA9", ex="XNYS")])
    assert u.snapshot(ts(2017, 1, 3))["members"] == []
    assert u.category_counts()["adrs_active_2016_2019"]["observed_in_loaded_evidence"] == 1

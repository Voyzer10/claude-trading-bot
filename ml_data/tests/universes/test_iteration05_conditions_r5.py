"""Phase 2.4 Workstream H: closes Iteration 05 conditions R5-01, R5-03, R5-04 (offline, synthetic)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from ml_data.providers.contracts import HoldoutAccessError, RequestValidationError
from ml_data.providers.listing_history import LISTING_SOURCE_REGISTRY, ListingEventType, ListingHistoryEvent
from ml_data.tests.universes.test_historical_universe_2016_2019 import HU, SRC, V, ev, sec, ts
from ml_data.universes import historical_universe as hu

UTC = timezone.utc


def _chg(a, when, cls, rid):
    return ListingHistoryEvent(a.security_id, ListingEventType.CLASS_CHANGE, when, when, "SAM9", "XNAS", SRC, rid, V,
                               security_class=cls)


def test_r5_01_same_instant_contradictory_class_changes_are_refused_in_any_order():
    a = sec("0000000501")
    listed = ev(a, ListingEventType.LISTED, ts(2015, 3, 2), "SAM9")
    p = _chg(a, ts(2017, 1, 3), hu.SecurityClass.PREFERRED, "c1")
    u = _chg(a, ts(2017, 1, 3), hu.SecurityClass.UNIT, "c2") if hasattr(hu.SecurityClass, "UNIT") else \
        _chg(a, ts(2017, 1, 3), hu.SecurityClass.UNKNOWN, "c2")
    for order in ([listed, p, u], [listed, u, p]):
        with pytest.raises(RequestValidationError, match="contradictory CLASS_CHANGEs"):
            HU([a], order)


def test_r5_01_same_instant_identical_class_changes_are_not_contradictory():
    a = sec("0000000502")
    listed = ev(a, ListingEventType.LISTED, ts(2015, 3, 2), "SAM9")
    p1 = _chg(a, ts(2017, 1, 3), hu.SecurityClass.PREFERRED, "c1")
    p2 = _chg(a, ts(2017, 1, 3), hu.SecurityClass.PREFERRED, "c2")
    u = HU([a], [listed, p1, p2])                  # R5D-12: identical same-instant changes load (not contradictory)
    assert not u.snapshot(ts(2017, 6, 1))["members"]  # and the PREFERRED class applies after the change


def test_r5_04_holdout_is_reported_before_class_checks():
    a = sec("0000000503")
    listed = ev(a, ListingEventType.LISTED, ts(2015, 3, 2), "SAM9")
    sealed_same_class = ListingHistoryEvent(a.security_id, ListingEventType.CLASS_CHANGE, datetime(2026, 2, 2, 15, tzinfo=UTC),
                                            datetime(2026, 2, 2, 15, tzinfo=UTC), "SAM9", "XNAS", SRC, "h1", V,
                                            security_class=hu.SecurityClass.COMMON)
    with pytest.raises(HoldoutAccessError):
        HU([a], [listed, sealed_same_class])


def test_r5_03_pit_hash_covers_the_source_registry():
    a = sec("0000000504")
    evs = [ev(a, ListingEventType.LISTED, ts(2015, 3, 2), "SAM9")]
    base = HU([a], evs).snapshot(ts(2017, 1, 3))["pit_knowledge_sha256"]
    other = tuple(LISTING_SOURCE_REGISTRY) + ({"source_id": "extra_test_registry_row", "kind": "test"},)
    assert base != HU([a], evs, source_registry=other).snapshot(ts(2017, 1, 3))["pit_knowledge_sha256"]
    assert base == HU([a], evs, source_registry=LISTING_SOURCE_REGISTRY).snapshot(ts(2017, 1, 3))["pit_knowledge_sha256"]


# ---------------------------------------------------------------- R5-02: tests that kill reviewer mutants Y01..Y22
def test_r5_02_y01_class_changes_are_applied_in_effective_order_not_input_order():
    a = sec("0000000511")
    listed = ev(a, ListingEventType.LISTED, ts(2015, 3, 2), "SAM9")
    c16 = _chg(a, ts(2016, 6, 1), hu.SecurityClass.PREFERRED, "y01a")
    c17 = _chg(a, ts(2017, 6, 1), hu.SecurityClass.COMMON, "y01b")
    c18 = _chg(a, ts(2018, 6, 1), hu.SecurityClass.PREFERRED, "y01c")
    for order in ([listed, c18, c17, c16], [listed, c16, c17, c18], [c17, listed, c18, c16]):
        u = HU([a], order)                       # alternating changes load in any input order
        assert u.snapshot(ts(2017, 9, 1))["members"]
        assert not u.snapshot(ts(2018, 9, 4))["members"]


def test_r5_02_y02_ordinary_event_at_a_class_change_instant_must_carry_the_new_class():
    a = sec("0000000512")
    listed = ev(a, ListingEventType.LISTED, ts(2015, 3, 2), "SAM9")
    chg = _chg(a, ts(2017, 1, 3), hu.SecurityClass.PREFERRED, "y02a")
    stale = ListingHistoryEvent(a.security_id, ListingEventType.SUSPENDED, ts(2017, 1, 3), ts(2017, 1, 3), "SAM9",
                                "XNAS", SRC, "y02b", V, security_class=hu.SecurityClass.COMMON)
    with pytest.raises(RequestValidationError, match="contradicts the class in force"):
        HU([a], [listed, chg, stale])


def _adr(cik, **kw):
    return sec(cik, cls=hu.InstrumentClass.ADR, venue="XNYS", **kw)


def _adr_count(u):
    return u.category_counts()["adrs_active_2016_2019"]["observed_in_loaded_evidence"]


def test_r5_02_y08_adr_sampled_at_effective_time_when_published_earlier():
    a = _adr("0000000513")
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2017, 3, 1), "ADRY", ex="XNYS", pub=ts(2017, 2, 1)),
                 ev(a, ListingEventType.DELISTED, ts(2017, 4, 3), "ADRY", ex="XNYS", pub=ts(2017, 2, 1))])
    assert _adr_count(u) == 1


def test_r5_02_y09_adr_whose_record_is_published_after_its_membership_is_not_counted():
    a = _adr("0000000514", published=ts(2018, 1, 2))
    u = HU([a], [ev(a, ListingEventType.LISTED, ts(2016, 3, 1), "ADRZ", ex="XNYS"),
                 ev(a, ListingEventType.DELISTED, ts(2017, 6, 1), "ADRZ", ex="XNYS")])
    assert _adr_count(u) == 0


def test_r5_02_y13_adr_listed_exactly_at_the_window_end_is_not_counted():
    a = _adr("0000000515")
    u = HU([a], [ev(a, ListingEventType.LISTED, hu.TARGET_END_EXCLUSIVE_UTC, "ADRE", ex="XNYS",
                    pub=ts(2019, 12, 2))])
    assert _adr_count(u) == 0


def test_r5_02_y22_snapshot_is_invariant_to_securities_recorded_after_the_as_of():
    a = sec("0000000516")
    late = sec("0000000517", published=ts(2018, 1, 2))
    base_evs = [ev(a, ListingEventType.LISTED, ts(2015, 3, 2), "SAM9")]
    late_evs = [ev(late, ListingEventType.LISTED, ts(2015, 5, 1), "LATE")]   # published before t, record after t
    t = ts(2017, 1, 3)
    base = HU([a], base_evs).snapshot(t)
    more = HU([a, late], base_evs + late_evs).snapshot(t)
    assert base["pit_knowledge_sha256"] == more["pit_knowledge_sha256"]
    assert base["snapshot_sha256"] == more["snapshot_sha256"]

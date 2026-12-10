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
    try:
        HU([a], [listed, p1, p2])
    except RequestValidationError as exc:
        assert "contradictory CLASS_CHANGEs" not in str(exc)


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

"""S0-R05: 2006-2018 XNYS/XNAS candidate calendars — cross-checks and fail-closed preservation.

Offline only. The candidate specs themselves stay PARTIALLY_VERIFIED (rule-engine cross-check objects). Since the
2026-12-08 owner-approved promotion, evidence-complete years (XNYS 2006-2018, XNAS 2013-2018) are registered as separate
VERIFIED_OFFICIAL specs in verified_schedules with archived-source SHA-256 provenance; XNAS 2006-2012 stay fail-closed.
Verified 2019+ specs stay byte-identical.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from ml_data.calendars import historical_us_equity_candidates as H
from ml_data.calendars.us_equity import USEquityCalendarAdapter
from ml_data.calendars.verified_schedules import (
    NASDAQ_EARLY_CLOSES,
    NASDAQ_HOLIDAYS,
    NYSE_EARLY_CLOSES,
    NYSE_HOLIDAYS,
    VERIFIED_CALENDAR_SPECS,
)
from ml_data.us.exceptions import USCalendarError

UTC = timezone.utc
YEARS = H.CANDIDATE_YEARS

# Published NYSE annual regular-session counts (independent of both derivations above).
ANNUAL_SESSION_COUNTS = {2006: 251, 2007: 251, 2008: 253, 2009: 252, 2010: 252, 2011: 252, 2012: 250,
                         2013: 252, 2014: 252, 2015: 252, 2016: 252, 2017: 251, 2018: 251}

# SHA-256 over the sorted (market:year, checksum) pairs of the verified 2019-2025 US specs before this change.
PINNED_VERIFIED_US_2019_2025 = "8f923d0c42d490b390ecd1ac14b8d48b372c303833e88f18d1c0315077f816f1"


def test_candidate_years_are_exactly_2006_2018() -> None:
    assert YEARS == tuple(range(2006, 2019))
    assert set(H.CANDIDATE_SPECS) == {(m, y) for m in ("us_equity", "nasdaq") for y in YEARS}


@pytest.mark.parametrize("year", YEARS)
def test_table_matches_independent_rule_engine(year: int) -> None:
    assert H.US_EQUITY_HOLIDAYS_2006_2018[year] == H.rule_derived_holidays(year)
    assert H.US_EQUITY_EARLY_CLOSES_2006_2018[year] == H.rule_derived_early_closes(year)


@pytest.mark.parametrize("year", YEARS)
def test_annual_session_counts(year: int) -> None:
    assert len(H.candidate_trading_days(year)) == ANNUAL_SESSION_COUNTS[year]


def _juneteenth(year: int):
    return {} if year < 2022 else {H._observed(date(year, 6, 19)).isoformat()}  # noqa: SLF001


@pytest.mark.parametrize("year", range(2019, 2029))
def test_rule_engine_reproduces_primary_sourced_nyse_2019_2028(year: int) -> None:
    """Validates the rule engine itself against the repository's primary-sourced verified NYSE tables."""
    extra = set(_juneteenth(year)) | ({"2025-01-09"} if year == 2025 else set())
    assert set(H.rule_derived_holidays(year)) | extra == set(NYSE_HOLIDAYS[year])
    hol = set(NYSE_HOLIDAYS[year])
    assert {k: v for k, v in H.rule_derived_early_closes(year).items() if k not in hol} == NYSE_EARLY_CLOSES[year]


@pytest.mark.parametrize("year", range(2019, 2027))
def test_rule_engine_reproduces_primary_sourced_nasdaq_2019_2026(year: int) -> None:
    extra = set(_juneteenth(year)) | ({"2025-01-09"} if year == 2025 else set())
    assert set(H.rule_derived_holidays(year)) | extra == set(NASDAQ_HOLIDAYS[year])
    assert H.rule_derived_early_closes(year) == NASDAQ_EARLY_CLOSES[year]


@pytest.mark.parametrize("day,reason", sorted(H.EXCEPTIONAL_CLOSURES.items()))
def test_unscheduled_closures_present_for_both_exchanges(day: str, reason: str) -> None:
    y = int(day[:4])
    for m in ("us_equity", "nasdaq"):
        spec = H.CANDIDATE_SPECS[(m, y)]
        assert day in spec.holidays
        assert (day, reason) in spec.exceptional_closures
    assert H.candidate_session_bounds_utc(date.fromisoformat(day)) is None


def test_saturday_new_year_not_observed_and_weekend_rolls() -> None:
    assert H.candidate_session_bounds_utc(date(2010, 12, 31)) is not None  # 2011-01-01 Saturday
    assert H.candidate_session_bounds_utc(date(2010, 12, 24)) is None      # Christmas Saturday -> Friday
    assert H.candidate_session_bounds_utc(date(2011, 12, 26)) is None      # Christmas Sunday -> Monday
    assert H.candidate_session_bounds_utc(date(2009, 7, 3)) is None        # July 4 Saturday -> Friday
    assert H.candidate_session_bounds_utc(date(2010, 7, 5)) is None        # July 4 Sunday -> Monday


@pytest.mark.parametrize("year", YEARS)
def test_structural_invariants(year: int) -> None:
    hol = H.US_EQUITY_HOLIDAYS_2006_2018[year]
    ec = H.US_EQUITY_EARLY_CLOSES_2006_2018[year]
    assert list(hol) == sorted(set(hol))
    for d in hol:
        assert date.fromisoformat(d).weekday() < 5 and int(d[:4]) == year
    for d, t in ec.items():
        assert t == "13:00" and d not in hol and date.fromisoformat(d).weekday() < 5
    assert len(hol) == 9 + sum(1 for k in H.EXCEPTIONAL_CLOSURES if int(k[:4]) == year) - (year == 2011)


@pytest.mark.parametrize(
    "day,open_utc,close_utc",
    [
        (date(2006, 3, 13), (14, 30), (21, 0)),   # EST: 2006 DST began first Sunday of April
        (date(2006, 4, 3), (13, 30), (20, 0)),    # EDT
        (date(2006, 10, 30), (14, 30), (21, 0)),  # EST: 2006 DST ended last Sunday of October
        (date(2007, 3, 12), (13, 30), (20, 0)),   # EDT: Energy Policy Act 2005, second Sunday of March
        (date(2007, 11, 2), (13, 30), (20, 0)),   # EDT: ends first Sunday of November
        (date(2007, 11, 5), (14, 30), (21, 0)),   # EST
        (date(2012, 11, 23), (14, 30), (18, 0)),  # early close 13:00 EST
        (date(2018, 7, 3), (13, 30), (17, 0)),    # early close 13:00 EDT
    ],
)
def test_dst_correct_utc_bounds(day, open_utc, close_utc) -> None:
    o, c = H.candidate_session_bounds_utc(day)
    assert (o.hour, o.minute) == open_utc and (c.hour, c.minute) == close_utc
    assert o.utcoffset() == timedelta(0)


def test_every_candidate_session_is_a_whole_number_of_5m_bars() -> None:
    for y in YEARS:
        for d in H.candidate_trading_days(y):
            o, c = H.candidate_session_bounds_utc(d)
            assert (c - o) in (timedelta(hours=6, minutes=30), timedelta(hours=3, minutes=30))


# ------------------------------------------------------------------ fail-closed preservation (NOT promoted)
@pytest.mark.parametrize("key", sorted(H.CANDIDATE_SPECS))
def test_candidates_are_not_promotable(key) -> None:
    spec = H.CANDIDATE_SPECS[key]
    assert spec.verification_status == "PARTIALLY_VERIFIED"
    assert spec.verified_at == "" and spec.source_sha256s == ()
    assert H.promotion_blockers(spec)


PROMOTED = {"XNYS": frozenset(range(2006, 2019)), "XNAS": frozenset(range(2013, 2019))}
FAIL_CLOSED = {cid: frozenset(YEARS) - PROMOTED[cid] for cid in PROMOTED}


def test_no_candidate_spec_counts_as_verified() -> None:
    assert H.candidate_verified_years() == frozenset()


@pytest.mark.parametrize("cid", ["XNYS", "XNAS"])
def test_promoted_historical_years_exact(cid: str) -> None:
    vy = USEquityCalendarAdapter(calendar_id=cid).inner.verified_years
    assert set(vy) & set(YEARS) == PROMOTED[cid]


@pytest.mark.parametrize("cid", ["XNYS", "XNAS"])
@pytest.mark.parametrize("year", YEARS)
def test_require_verified_promoted_or_fail_closed_2006_2018(cid: str, year: int) -> None:
    inner = USEquityCalendarAdapter(calendar_id=cid).inner
    d = H.candidate_trading_days(year)[40]
    if year in FAIL_CLOSED[cid]:
        with pytest.raises(USCalendarError):
            inner.session_bounds(d, require_verified=True)
        return
    # Promoted: every verified trading day equals the candidate table (incl. 13:00 early closes and closures).
    day = date(year, 1, 1)
    while day.year == year:
        cand = H.candidate_session_bounds_utc(day)
        got = inner.session_bounds(day, require_verified=True)
        if cand is None:
            assert got is None, day
        else:
            assert got is not None and (got[0].astimezone(UTC), got[1].astimezone(UTC)) == cand, day
        day += timedelta(days=1)


@pytest.mark.parametrize("market,cid", [("us_equity", "XNYS"), ("nasdaq", "XNAS")])
def test_promoted_specs_have_full_provenance(market: str, cid: str) -> None:
    for y in YEARS:
        spec = VERIFIED_CALENDAR_SPECS.get((market, y))
        if y not in PROMOTED[cid]:
            assert spec is None
            continue
        assert spec.verification_status == "VERIFIED_OFFICIAL"
        assert H.promotion_blockers(spec) == []
        assert len(spec.source_sha256s) == len(spec.source_evidence_ids) > 0
        assert all(len(h) == 64 for h in spec.source_sha256s)
        assert spec.holidays == H.US_EQUITY_HOLIDAYS_2006_2018[y]
        assert spec.early_closes == H.US_EQUITY_EARLY_CLOSES_2006_2018[y]
        assert dict(spec.exceptional_closures) == {k: v for k, v in H.EXCEPTIONAL_CLOSURES.items() if int(k[:4]) == y}


def test_unscheduled_2009_07_02_extension_recorded_not_applied() -> None:
    spec = VERIFIED_CALENDAR_SPECS[("us_equity", 2009)]
    assert spec.special_sessions == {"2009-07-02": ("09:30", "16:15")}
    b = USEquityCalendarAdapter(calendar_id="XNYS").inner.session_bounds(date(2009, 7, 2), require_verified=True)
    assert (b[1].hour, b[1].minute) == (16, 0)  # scheduled close kept


def test_verified_2019_2025_us_specs_unchanged() -> None:
    items = sorted((f"{m}:{y}", VERIFIED_CALENDAR_SPECS[(m, y)].checksum)
                   for m in ("us_equity", "nasdaq") for y in range(2019, 2026))
    assert hashlib.sha256(json.dumps(items).encode()).hexdigest() == PINNED_VERIFIED_US_2019_2025


def test_xnas_2027_is_intentionally_partially_verified() -> None:
    """Stage 0 observation: a ("nasdaq", 2027) spec exists but session_bounds(require_verified=True) fails.

    Cause: the spec is PARTIALLY_VERIFIED and build_verified_us_equity_calendar("XNAS") verifies 2019-2026 only.
    This is intentional fail-closed behaviour, not a defect.
    """
    assert VERIFIED_CALENDAR_SPECS[("nasdaq", 2027)].verification_status == "PARTIALLY_VERIFIED"
    assert 2027 not in USEquityCalendarAdapter(calendar_id="XNAS").inner.verified_years
    with pytest.raises(USCalendarError):
        USEquityCalendarAdapter(calendar_id="XNAS").inner.session_bounds(date(2027, 3, 11), require_verified=True)


def test_unknown_inputs_rejected() -> None:
    with pytest.raises(KeyError):
        H.candidate_spec("india", 2010)
    with pytest.raises(KeyError):
        H.candidate_spec("us_equity", 2005)
    with pytest.raises(KeyError):
        H.candidate_session_bounds_utc(date(2019, 1, 2))

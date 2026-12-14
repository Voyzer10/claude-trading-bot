"""Dedicated regression & provenance tests for Phase 1 Priority 3 (NASDAQ XNAS 2019-2026 verification)."""
from __future__ import annotations

import dataclasses
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from ml_data.calendars.audit import _validate_spec_contents, audit_calendar
from ml_data.calendars.us_equity import USEquityCalendarAdapter
from ml_data.calendars.verified_schedules import (
    NASDAQ_EARLY_CLOSES,
    NASDAQ_HOLIDAYS,
    VERIFIED_CALENDAR_SPECS,
    VerifiedCalendarSpec,
)
from ml_data.us.exceptions import USCalendarError

NY_TZ = ZoneInfo("America/New_York")
UTC = timezone.utc


@pytest.mark.parametrize("yr", list(range(2019, 2027)))
def test_xnas_official_verification_2019_through_2026(yr: int) -> None:
    au = audit_calendar("nasdaq", yr)
    assert au["content_valid"] is True
    assert au["content_errors"] == []
    assert yr in au["verified_years"]
    expected = "VERIFIED_OFFICIAL_WITH_UPDATES" if yr in (2022, 2025) else "VERIFIED_OFFICIAL"
    assert au["verification_status"] == expected

    spec = VERIFIED_CALENDAR_SPECS[("nasdaq", yr)]
    assert spec.calendar_id == "XNAS"
    assert spec.venue == "NASDAQ"
    assert spec.source_evidence_ids
    assert len(spec.source_evidence_ids) == len(spec.source_sha256s)
    assert spec.sessions["early_close_regular"] == "09:30-13:00"
    assert spec.sessions["early_close_extended"] == "13:00-17:00"

    xnas = USEquityCalendarAdapter(calendar_id="XNAS", effective_year=yr)
    assert xnas.metadata.calendar_id == "XNAS"
    assert xnas.metadata.verification_status == "VERIFIED"
    assert xnas.version_for_year(yr, require_verified=True) == f"{yr}.1"


def test_xnas_2027_and_2028_not_accidentally_promoted() -> None:
    au_2027 = audit_calendar("nasdaq", 2027)
    assert au_2027["verification_status"] == "PARTIALLY_VERIFIED"
    assert 2027 in au_2027["unverified_years"]
    assert 2027 not in au_2027["verified_years"]
    assert ("nasdaq", 2028) not in VERIFIED_CALENDAR_SPECS

    xnas = USEquityCalendarAdapter(calendar_id="XNAS")
    with pytest.raises(USCalendarError):
        xnas.version_for_year(2027, require_verified=True)
    with pytest.raises(USCalendarError):
        xnas.is_trading_day(date(2027, 1, 4), require_verified=True)


def test_xnas_holidays_early_closes_juneteenth_and_carter_mourning() -> None:
    xnas = USEquityCalendarAdapter(calendar_id="XNAS")
    # 2021-06-18 (Friday before first federal Juneteenth): explicitly OPEN on Nasdaq per ETA2021-45
    assert xnas.is_trading_day(date(2021, 6, 18), require_verified=True) is True
    # 2021-12-31 (Friday before Sat 2022-01-01): OPEN per SR-NASDAQ-2021-093 Footnote 9
    assert xnas.is_trading_day(date(2021, 12, 31), require_verified=True) is True
    # 2022-06-20 (First observed Juneteenth holiday on Nasdaq per SR-NASDAQ-2021-093 & ETA2022-55)
    assert xnas.is_trading_day(date(2022, 6, 20), require_verified=True) is False
    # 2025-01-09 (Carter Day of Mourning per ETA2024-86, pub 2024-12-30)
    assert xnas.is_trading_day(date(2025, 1, 9), require_verified=True) is False
    spec_2025 = VERIFIED_CALENDAR_SPECS[("nasdaq", 2025)]
    assert spec_2025.verification_status == "VERIFIED_OFFICIAL_WITH_UPDATES"
    assert any(d == "2025-01-09" for d, _ in spec_2025.exceptional_closures)
    # 2025-12-26 explicitly OPEN per ETA2025-101; 2025-12-24 closes 13:00 ET regular
    assert xnas.is_trading_day(date(2025, 12, 26), require_verified=True) is True
    assert xnas.classify_session(datetime(2025, 12, 24, 12, 55, tzinfo=NY_TZ), require_verified=True) == "REGULAR"
    assert xnas.classify_session(datetime(2025, 12, 24, 13, 5, tzinfo=NY_TZ), require_verified=True) == "POST_MARKET"
    assert sorted(NASDAQ_EARLY_CLOSES[2019]) == ["2019-07-03", "2019-11-29", "2019-12-24"]
    assert "2021-12-24" in NASDAQ_HOLIDAYS[2021]


def test_xnas_dst_and_utc_to_local_et_year_boundary() -> None:
    xnas = USEquityCalendarAdapter(calendar_id="XNAS")
    # 2020-01-01T00:30:00Z is 2019-12-31 19:30 EST -> local ET year 2019 POST_MARKET!
    ts_boundary = datetime(2020, 1, 1, 0, 30, tzinfo=UTC)
    assert ts_boundary.astimezone(NY_TZ).year == 2019
    assert xnas.classify_session(ts_boundary, require_verified=True) == "POST_MARKET"
    # 2020-01-01T15:00:00Z is 2020-01-01 10:00 EST -> New Year's Day CLOSED
    assert xnas.classify_session(datetime(2020, 1, 1, 15, 0, tzinfo=UTC), require_verified=True) == "CLOSED"
    # DST spring forward (EDT = UTC-4): 13:30 UTC == 09:30 EDT REGULAR
    assert xnas.classify_session(datetime(2024, 6, 10, 13, 30, tzinfo=UTC), require_verified=True) == "REGULAR"
    # DST standard time (EST = UTC-5): 13:30 UTC == 08:30 EST PRE_MARKET
    assert xnas.classify_session(datetime(2024, 12, 2, 13, 30, tzinfo=UTC), require_verified=True) == "PRE_MARKET"


def test_xnas_deterministic_checksum_and_venue_identity() -> None:
    s1 = VERIFIED_CALENDAR_SPECS[("nasdaq", 2025)]
    s2 = VERIFIED_CALENDAR_SPECS[("nasdaq", 2025)]
    assert s1.checksum == s2.checksum and len(s1.checksum) == 64
    xnys_2025 = VERIFIED_CALENDAR_SPECS[("us_equity", 2025)]
    assert s1.calendar_id == "XNAS" and xnys_2025.calendar_id == "XNYS"
    assert s1.checksum != xnys_2025.checksum


def test_negative_provenance_guards() -> None:
    base = VERIFIED_CALENDAR_SPECS[("nasdaq", 2024)]

    # 1. NYSE-only source cannot verify XNAS
    nyse_url_bad = dataclasses.replace(base, source_url="https://www.nyse.com/trade/hours-calendars")
    assert any("exchange/source mismatch" in e for e in _validate_spec_contents(nyse_url_bad))

    nyse_doc_bad = dataclasses.replace(base, source_document_reference="Copied from NYSE Holiday Calendar 2024")
    assert any("unacceptable XNAS provenance" in e for e in _validate_spec_contents(nyse_doc_bad))

    # 2. SIP bar observations alone cannot establish official provenance
    sip_only_bad = dataclasses.replace(base, source_document_reference="Inferred from Alpaca SIP bar observations")
    assert any("unacceptable XNAS provenance" in e for e in _validate_spec_contents(sip_only_bad))

    # 3. Missing or invalid source hashes / missing 2025 Day of Mourning update fail validation
    bad_sha = dataclasses.replace(base, source_sha256s=("deadbeef",) * len(base.source_evidence_ids))
    assert any("invalid XNAS source_sha256" in e for e in _validate_spec_contents(bad_sha))

    no_ev = dataclasses.replace(base, source_evidence_ids=(), source_sha256s=())
    assert any("archived source_evidence_ids" in e for e in _validate_spec_contents(no_ev))

    sp25 = VERIFIED_CALENDAR_SPECS[("nasdaq", 2025)]
    missing_mourning = dataclasses.replace(sp25, exceptional_closures=())
    assert any("exceptional_closures" in e for e in _validate_spec_contents(missing_mourning))

    # 4. Incomplete source status remains PARTIALLY_VERIFIED in audit_calendar
    assert audit_calendar("nasdaq", 2027)["verification_status"] == "PARTIALLY_VERIFIED"

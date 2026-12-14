"""Candidate (NOT verified) XNYS / XNAS regular-session calendars for 2006-2018 (Stage 0 S0-R05).

Status: ``PARTIALLY_VERIFIED`` candidates. The candidate spec objects themselves are never registered as verified.
Since the 2026-12-08 owner-approved promotion, years whose primary-source evidence is complete (XNYS 2006-2018,
XNAS 2013-2018) are registered separately in ``verified_schedules`` with archived-source SHA-256 provenance
(``historical_us_equity_provenance``); XNAS 2006-2012 stay fail-closed (early-close notices not archived).

What *is* established here, offline and reproducibly:
1. an explicit per-year table (holidays, 13:00 ET early closes, unscheduled closures);
2. an independent rule engine (NYSE holiday rules + Gregorian computus + listed unscheduled closures);
3. tests asserting (1) == (2) for every year and exchange, plus annual session counts and DST-correct UTC bounds.

:func:`promotion_blockers` lists what is missing before a candidate may be promoted to a verified spec.
"""
from __future__ import annotations

from datetime import date, datetime, time as dt_time, timedelta
from typing import Dict, FrozenSet, List, Optional, Tuple
from zoneinfo import ZoneInfo

from .verified_schedules import VerifiedCalendarSpec

NY_TZ = ZoneInfo("America/New_York")
CANDIDATE_YEARS: Tuple[int, ...] = tuple(range(2006, 2019))
CANDIDATE_STATUS = "PARTIALLY_VERIFIED"
CANDIDATE_CALENDAR_VERSION_SUFFIX = ".0-candidate"
REGULAR_OPEN = dt_time(9, 30)
REGULAR_CLOSE = dt_time(16, 0)
EARLY_CLOSE = dt_time(13, 0)

# (1) explicit table + unscheduled closures live in a data-only module shared with verified_schedules.
from .us_equity_2006_2018_tables import (  # noqa: E402
    EXCEPTIONAL_CLOSURES,
    US_EQUITY_EARLY_CLOSES_2006_2018,
    US_EQUITY_HOLIDAYS_2006_2018,
)


# ---------------------------------------------------------------- (2) independent rule engine
def _easter_sunday(year: int) -> date:
    """Anonymous Gregorian computus (Meeus/Jones/Butcher)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    d = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d: date, *, saturday_rolls_back: bool = True) -> Optional[date]:
    if d.weekday() == 5:
        return d - timedelta(days=1) if saturday_rolls_back else None
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def rule_derived_holidays(year: int) -> Tuple[str, ...]:
    """NYSE holiday rules in force 2006-2018 (MLK since 1998; Juneteenth only from 2022) + unscheduled closures."""
    hol = [
        _observed(date(year, 1, 1), saturday_rolls_back=False),  # Saturday New Year's Day is not observed
        _nth_weekday(year, 1, 0, 3),                           # Martin Luther King Jr. Day
        _nth_weekday(year, 2, 0, 3),                           # Washington's Birthday
        _easter_sunday(year) - timedelta(days=2),              # Good Friday
        _last_weekday(year, 5, 0),                             # Memorial Day
        _observed(date(year, 7, 4)),                           # Independence Day
        _nth_weekday(year, 9, 0, 1),                           # Labor Day
        _nth_weekday(year, 11, 3, 4),                          # Thanksgiving
        _observed(date(year, 12, 25)),                         # Christmas
    ]
    out = {d.isoformat() for d in hol if d is not None and d.year == year}
    out |= {k for k in EXCEPTIONAL_CLOSURES if int(k[:4]) == year}
    return tuple(sorted(out))


def rule_derived_early_closes(year: int) -> Dict[str, str]:
    """13:00 ET: July 3 (when Mon-Thu), day after Thanksgiving, Christmas Eve (when Mon-Thu)."""
    out = {(_nth_weekday(year, 11, 3, 4) + timedelta(days=1)).isoformat(): "13:00"}
    for d in (date(year, 7, 3), date(year, 12, 24)):
        if d.weekday() <= 3:
            out[d.isoformat()] = "13:00"
    hol = set(rule_derived_holidays(year))
    return {k: v for k, v in sorted(out.items()) if k not in hol}


# ---------------------------------------------------------------- sessions and specs
def candidate_session_bounds_utc(day: date) -> Optional[Tuple[datetime, datetime]]:
    """Regular-session UTC bounds from the candidate table (None on weekends/holidays). Candidate only."""
    if day.year not in US_EQUITY_HOLIDAYS_2006_2018:
        raise KeyError(f"no candidate calendar for {day.year}")
    if day.weekday() >= 5 or day.isoformat() in US_EQUITY_HOLIDAYS_2006_2018[day.year]:
        return None
    close_s = US_EQUITY_EARLY_CLOSES_2006_2018[day.year].get(day.isoformat())
    close_t = dt_time.fromisoformat(close_s) if close_s else REGULAR_CLOSE
    o = datetime.combine(day, REGULAR_OPEN, tzinfo=NY_TZ).astimezone(ZoneInfo("UTC"))
    c = datetime.combine(day, close_t, tzinfo=NY_TZ).astimezone(ZoneInfo("UTC"))
    return o, c


def candidate_trading_days(year: int) -> List[date]:
    d, out = date(year, 1, 1), []
    while d.year == year:
        if candidate_session_bounds_utc(d) is not None:
            out.append(d)
        d += timedelta(days=1)
    return out


def candidate_spec(market: str, year: int) -> VerifiedCalendarSpec:
    if market not in ("us_equity", "nasdaq"):
        raise KeyError(f"unknown market {market!r}")
    if year not in US_EQUITY_HOLIDAYS_2006_2018:
        raise KeyError(f"no candidate calendar for {year}")
    is_nasdaq = market == "nasdaq"
    exc = tuple((k, v) for k, v in sorted(EXCEPTIONAL_CLOSURES.items()) if int(k[:4]) == year)
    return VerifiedCalendarSpec(
        calendar_id="XNAS" if is_nasdaq else "XNYS",
        market="US",
        venue="NASDAQ" if is_nasdaq else "NYSE",
        product_group="US_EQUITIES_OPTIONS",
        timezone="America/New_York",
        year=year,
        sessions={"regular": "09:30-16:00", "early_close_regular": "09:30-13:00"},
        holidays=US_EQUITY_HOLIDAYS_2006_2018[year],
        early_closes=dict(US_EQUITY_EARLY_CLOSES_2006_2018[year]),
        special_sessions={},
        source_url="https://www.nasdaqtrader.com/Trader.aspx?id=Calendar" if is_nasdaq else "https://www.nyse.com/markets/hours-calendars",
        source_document_reference=(
            "CANDIDATE: NYSE holiday rules (Rule 51 / Rule 7.2) + unscheduled-closure notices listed in "
            "exceptional_closures; primary-source documents NOT yet archived"
        ),
        source_published_at="",
        retrieved_at="",
        verified_at="",
        calendar_version=f"{year}{CANDIDATE_CALENDAR_VERSION_SUFFIX}",
        verification_status=CANDIDATE_STATUS,
        notes="Offline candidate: explicit table cross-checked against independent rule engine; not promoted.",
        source_evidence_ids=(),
        source_sha256s=(),
        exceptional_closures=exc,
    )


CANDIDATE_SPECS: Dict[Tuple[str, int], VerifiedCalendarSpec] = {
    (m, y): candidate_spec(m, y) for m in ("us_equity", "nasdaq") for y in CANDIDATE_YEARS
}


def promotion_blockers(spec: VerifiedCalendarSpec) -> List[str]:
    """Reasons a candidate spec may not be promoted into VERIFIED_CALENDAR_SPECS / verified_years."""
    out: List[str] = []
    if spec.verification_status not in ("VERIFIED_OFFICIAL", "VERIFIED_OFFICIAL_WITH_UPDATES"):
        out.append(f"verification_status={spec.verification_status}")
    if not spec.source_evidence_ids:
        out.append("no source_evidence_ids (archived exchange notices)")
    if not spec.source_sha256s or len(spec.source_sha256s) != len(spec.source_evidence_ids):
        out.append("no source_sha256s matching source_evidence_ids")
    if not spec.source_published_at:
        out.append("no source_published_at")
    if not spec.verified_at:
        out.append("no verified_at")
    if spec.exceptional_closures and not spec.source_evidence_ids:
        out.append("exceptional closures lack primary-source evidence")
    return out


def candidate_verified_years() -> FrozenSet[int]:
    """Years whose candidate specs (both exchanges) have no promotion blockers. Currently empty by construction."""
    return frozenset(
        y for y in CANDIDATE_YEARS
        if not promotion_blockers(CANDIDATE_SPECS[("us_equity", y)]) and not promotion_blockers(CANDIDATE_SPECS[("nasdaq", y)])
    )

"""Candidate (NOT verified) XNYS / XNAS regular-session calendars for 2006-2018 (Stage 0 S0-R05).

Status: ``PARTIALLY_VERIFIED`` candidates. They are deliberately NOT registered in
``verified_schedules.VERIFIED_CALENDAR_SPECS`` and NOT added to any ``USCalendar.verified_years``, so
``session_bounds(require_verified=True)`` keeps failing closed for 2006-2018 until promotion.

Why not verified: every verified 2019+ spec in this repository carries primary-source provenance (exchange notices,
publication dates, and for XNAS SHA-256 hashes of archived source documents). That evidence for 2006-2018 cannot be
captured offline; capturing it needs a separately authorised source-retrieval step (no market data involved).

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

# Unscheduled full-day closures (both NYSE and Nasdaq were closed). Primary sources still to be captured.
EXCEPTIONAL_CLOSURES: Dict[str, str] = {
    "2007-01-02": "National Day of Mourning for former President Gerald R. Ford",
    "2012-10-29": "Hurricane Sandy (weather closure, day 1)",
    "2012-10-30": "Hurricane Sandy (weather closure, day 2)",
    "2018-12-05": "National Day of Mourning for former President George H. W. Bush",
}

# ---------------------------------------------------------------- (1) explicit table
US_EQUITY_HOLIDAYS_2006_2018: Dict[int, Tuple[str, ...]] = {
    2006: ("2006-01-02", "2006-01-16", "2006-02-20", "2006-04-14", "2006-05-29", "2006-07-04", "2006-09-04",
           "2006-11-23", "2006-12-25"),
    2007: ("2007-01-01", "2007-01-02", "2007-01-15", "2007-02-19", "2007-04-06", "2007-05-28", "2007-07-04",
           "2007-09-03", "2007-11-22", "2007-12-25"),
    2008: ("2008-01-01", "2008-01-21", "2008-02-18", "2008-03-21", "2008-05-26", "2008-07-04", "2008-09-01",
           "2008-11-27", "2008-12-25"),
    2009: ("2009-01-01", "2009-01-19", "2009-02-16", "2009-04-10", "2009-05-25", "2009-07-03", "2009-09-07",
           "2009-11-26", "2009-12-25"),
    2010: ("2010-01-01", "2010-01-18", "2010-02-15", "2010-04-02", "2010-05-31", "2010-07-05", "2010-09-06",
           "2010-11-25", "2010-12-24"),
    # 2011-01-01 fell on a Saturday: NYSE did not observe it on Friday 2010-12-31.
    2011: ("2011-01-17", "2011-02-21", "2011-04-22", "2011-05-30", "2011-07-04", "2011-09-05", "2011-11-24",
           "2011-12-26"),
    2012: ("2012-01-02", "2012-01-16", "2012-02-20", "2012-04-06", "2012-05-28", "2012-07-04", "2012-09-03",
           "2012-10-29", "2012-10-30", "2012-11-22", "2012-12-25"),
    2013: ("2013-01-01", "2013-01-21", "2013-02-18", "2013-03-29", "2013-05-27", "2013-07-04", "2013-09-02",
           "2013-11-28", "2013-12-25"),
    2014: ("2014-01-01", "2014-01-20", "2014-02-17", "2014-04-18", "2014-05-26", "2014-07-04", "2014-09-01",
           "2014-11-27", "2014-12-25"),
    2015: ("2015-01-01", "2015-01-19", "2015-02-16", "2015-04-03", "2015-05-25", "2015-07-03", "2015-09-07",
           "2015-11-26", "2015-12-25"),
    2016: ("2016-01-01", "2016-01-18", "2016-02-15", "2016-03-25", "2016-05-30", "2016-07-04", "2016-09-05",
           "2016-11-24", "2016-12-26"),
    2017: ("2017-01-02", "2017-01-16", "2017-02-20", "2017-04-14", "2017-05-29", "2017-07-04", "2017-09-04",
           "2017-11-23", "2017-12-25"),
    2018: ("2018-01-01", "2018-01-15", "2018-02-19", "2018-03-30", "2018-05-28", "2018-07-04", "2018-09-03",
           "2018-11-22", "2018-12-05", "2018-12-25"),
}

US_EQUITY_EARLY_CLOSES_2006_2018: Dict[int, Dict[str, str]] = {
    2006: {"2006-07-03": "13:00", "2006-11-24": "13:00"},
    2007: {"2007-07-03": "13:00", "2007-11-23": "13:00", "2007-12-24": "13:00"},
    2008: {"2008-07-03": "13:00", "2008-11-28": "13:00", "2008-12-24": "13:00"},
    2009: {"2009-11-27": "13:00", "2009-12-24": "13:00"},
    2010: {"2010-11-26": "13:00"},
    2011: {"2011-11-25": "13:00"},
    2012: {"2012-07-03": "13:00", "2012-11-23": "13:00", "2012-12-24": "13:00"},
    2013: {"2013-07-03": "13:00", "2013-11-29": "13:00", "2013-12-24": "13:00"},
    2014: {"2014-07-03": "13:00", "2014-11-28": "13:00", "2014-12-24": "13:00"},
    2015: {"2015-11-27": "13:00", "2015-12-24": "13:00"},
    2016: {"2016-11-25": "13:00"},
    2017: {"2017-07-03": "13:00", "2017-11-24": "13:00"},
    2018: {"2018-07-03": "13:00", "2018-11-23": "13:00", "2018-12-24": "13:00"},
}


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

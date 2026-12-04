"""Verified Cohort 1 canonical-v2 inputs for one symbol: REGULAR 5m RAW bars, gap windows, split ex-dates, sessions.

Every canonical manifest is re-verified (``storage.manifests.verify_manifest`` re-hashes each Parquet file) and its own
SHA-256 must equal the frozen simulation input manifest before a bar is used. Nothing here writes to the data lake.
"""
from __future__ import annotations

import hashlib
import json
from bisect import bisect_left
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

UTC = timezone.utc
FIVE_MIN = timedelta(minutes=5)


class InputIntegrityError(RuntimeError):
    """A frozen input (manifest, classification, CA file) no longer matches its recorded hash or content."""


@dataclass(frozen=True, slots=True)
class Bar:
    start: datetime
    end: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    trading_date: date
    exchange: str
    instrument_id: str
    source_record_id: str
    calendar_version: str

    def scanner_row(self) -> tuple:
        """Row in the live chart format the V6 bridge consumes: (bar open time, o, h, l, c, v)."""
        return (self.start, float(self.open), float(self.high), float(self.low), float(self.close), float(self.volume))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_regular_bars(segments: Sequence[Mapping[str, str]]) -> Tuple[List[Bar], Dict[str, int]]:
    """REGULAR bars of the given canonical segments ({manifest, manifest_sha256}), sorted by start, de-duplicated by
    start (a duplicate is an integrity error). Returns (bars, per-manifest {manifest: total rows}).
    The Parquet files are hash-verified by verify_manifest; the manifest file itself must match its frozen SHA-256."""
    from ..storage.manifests import verify_manifest
    from ..storage.parquet import read_candles_parquet

    bars: List[Bar] = []
    counts: Dict[str, int] = {}
    for seg in segments:
        mp = Path(seg["manifest"])
        got = sha256_file(mp)
        if got != seg["manifest_sha256"]:
            raise InputIntegrityError(f"{mp}: manifest sha256 {got} != frozen {seg['manifest_sha256']}")
        man = verify_manifest(str(mp))
        n = 0
        for fp in man.file_paths:
            for c in read_candles_parquet(fp):
                n += 1
                if c.trading_session != "REGULAR":
                    continue
                if c.adjustment_mode != "RAW" or c.timeframe != "5m":
                    raise InputIntegrityError(f"{fp}: expected RAW 5m candles, got {c.adjustment_mode} {c.timeframe}")
                bars.append(Bar(c.timestamp_start_utc, c.timestamp_end_utc, c.open, c.high, c.low, c.close, c.volume,
                                c.trading_date, c.exchange, c.instrument_id, c.source_record_id, c.calendar_version))
        if n != man.row_count:
            raise InputIntegrityError(f"{mp}: read {n} rows != manifest row_count {man.row_count}")
        counts[str(mp)] = n
    bars.sort(key=lambda b: b.start)
    for a, b in zip(bars, bars[1:]):
        if b.start == a.start:
            raise InputIntegrityError(f"duplicate REGULAR bar at {a.start.isoformat()} ({a.instrument_id})")
        if b.start < a.end:
            raise InputIntegrityError(f"overlapping bars at {b.start.isoformat()}")
    return bars, counts


class GapIndex:
    """Classified missing-bar windows of one symbol (Phase 1 gap classification), for labelling missing bars."""

    def __init__(self, windows: Iterable[Tuple[datetime, datetime, str]]):
        self.windows = sorted(windows)

    @classmethod
    def from_classification(cls, records: Sequence[Mapping[str, str]], symbol: str) -> "GapIndex":
        return cls((datetime.fromisoformat(r["timestamp_start_utc"]), datetime.fromisoformat(r["timestamp_end_utc"]),
                    r["classification"]) for r in records if r["symbol"] == symbol)

    def classes_between(self, start: datetime, end: datetime) -> Tuple[str, ...]:
        """Classifications of windows overlapping [start, end); UNCLASSIFIED when the interval has none."""
        out = {cls_ for ws, we, cls_ in self.windows if ws < end and we > start}
        return tuple(sorted(out)) or ("UNCLASSIFIED",)


class SessionBook:
    """Regular-session bounds from the verified exchange calendars (XNAS / XNYS)."""

    def __init__(self) -> None:
        from ..calendars.us_equity import USEquityCalendarAdapter

        self._cals = {m: USEquityCalendarAdapter(calendar_id=m) for m in ("XNAS", "XNYS")}

    def bounds(self, exchange: str, day: date) -> Tuple[datetime, datetime]:
        b = self._cals[exchange].inner.session_bounds(day, require_verified=True)
        if b is None:
            raise InputIntegrityError(f"{exchange} {day} has bars but is not a trading day in the verified calendar")
        return b[0].astimezone(UTC), b[1].astimezone(UTC)

    def expected_starts(self, exchange: str, day: date) -> List[datetime]:
        o, c = self.bounds(exchange, day)
        out, t = [], o
        while t < c:
            out.append(t)
            t += FIVE_MIN
        return out


def split_ex_dates(ca_events: Sequence[Mapping[str, object]], instrument_ids: Iterable[str]) -> List[date]:
    ids = set(instrument_ids)
    return sorted({date.fromisoformat(str(e["ex_date"])) for e in ca_events
                   if e.get("instrument_id") in ids and e.get("action_type") in ("FORWARD_SPLIT", "REVERSE_SPLIT")})


UNSUPPORTED_CA_TYPES = ("SPIN_OFF", "UNIT_SPLIT", "CASH_MERGER", "STOCK_MERGER", "STOCK_AND_CASH_MERGER", "MERGER",
                        "REDEMPTION", "WORTHLESS_REMOVAL", "RIGHTS_DISTRIBUTION", "DELISTING", "STOCK_DIVIDEND")


def unsupported_ca_dates(ca_events: Sequence[Mapping[str, object]], instrument_ids: Iterable[str]) -> List[date]:
    """Ex-dates of events whose price effect the split-reset rule does not handle (none in Cohort 1 CA v2)."""
    ids = set(instrument_ids)
    out = set()
    for e in ca_events:
        if e.get("instrument_id") in ids and e.get("action_type") in UNSUPPORTED_CA_TYPES:
            d = e.get("ex_date") or str(e.get("effective_ts_utc", ""))[:10]
            if d:
                out.add(date.fromisoformat(str(d)))
    return sorted(out)


def date_index(bars: Sequence[Bar]) -> Tuple[List[date], Dict[date, Tuple[int, int]]]:
    """Sorted trading dates and, per date, the [lo, hi) index range of its bars in ``bars``."""
    dates: List[date] = []
    rng: Dict[date, Tuple[int, int]] = {}
    for i, b in enumerate(bars):
        d = b.trading_date
        if d in rng:
            rng[d] = (rng[d][0], i + 1)
        else:
            dates.append(d)
            rng[d] = (i, i + 1)
    if dates != sorted(dates):
        raise InputIntegrityError("bars are not ordered by trading date")
    return dates, rng


def load_json(path: Path) -> object:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def first_index_at_or_after(starts: Sequence[datetime], t: datetime) -> int:
    return bisect_left(starts, t)


def optional_str(x: Optional[object]) -> Optional[str]:
    return None if x is None else str(x)

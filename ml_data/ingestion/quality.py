"""Ingestion-time data quality (Downloader Readiness V2, section 7).

Every delivered chunk (one ``BarsResult``) is assessed *before* anything is written to the normalized layer. The
report is deterministic: it holds no wall-clock times, its keys and lists are sorted, and ``report_sha256`` is the
canonical SHA-256 of the report body.

Expected bars come from the verified exchange calendar only (``require_verified=True``). For each expected slot that
has no bar, the cause is:

* ``HALT``, ``NO_TRADE`` or ``PROVIDER_OMISSION`` only when the caller supplies ``GapEvidence`` for that
  (symbol, slot) that is marked authoritative *and* names a source in the authoritative-source allow-list
  (``AUTHORITATIVE_GAP_SOURCES``, overridable per call). The default allow-list is empty, because no authoritative
  halt or trade-absence feed is implemented, so today every gap is ``UNKNOWN``. Evidence that is not allowed is
  ignored and counted in ``evidence_rejected``;
* ``UNKNOWN`` otherwise. The code never guesses a cause.

UNKNOWN gaps at or below the warning ratio still PASS, so the chunk is committed. The report then says
``recheck_required: true``, and the run manifest lists those chunks under ``dq_recheck_required``, so a small
unexplained gap is never silently final.

Holidays and unexpected closures produce no expected slots and are reported per day (``closed_days``). On early-close
days, slots end at the early close; a bar after it is outside the regular session. DST is handled by building the
grid in America/New_York and converting to UTC.

Severity and thresholds are explicit (``DQThresholds``, versioned, declared before any data). A report whose worst
severity is ERROR or CRITICAL has status FAIL, and the writer refuses to commit that chunk to the normalized layer
(fail closed).
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from functools import lru_cache
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..providers.contracts import CANONICAL_TIMEFRAMES, BarsResult, ProviderBar, canonical_sha256

UTC = timezone.utc
DQ_VERSION = "ingestion-dq-1.1.0"
# Timeframes whose bars are anchored at the regular-session open (the grid this module can verify). Other timeframes
# (1h: providers anchor them differently) have no verified grid, so completeness is UNKNOWN and the chunk fails closed.
GRID_TIMEFRAMES = ("1m", "5m", "15m")


class Severity(str, Enum):
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


_RANK = {Severity.INFO: 0, Severity.WARNING: 1, Severity.ERROR: 2, Severity.CRITICAL: 3}


class GapCause(str, Enum):
    HALT = "HALT"
    NO_TRADE = "NO_TRADE"
    PROVIDER_OMISSION = "PROVIDER_OMISSION"
    UNKNOWN = "UNKNOWN"


_AUTHORITATIVE_CAUSES = frozenset({GapCause.HALT, GapCause.NO_TRADE, GapCause.PROVIDER_OMISSION})


# Sources whose gap evidence may explain a missing bar. Empty: no authoritative halt / no-trade feed exists yet.
AUTHORITATIVE_GAP_SOURCES: Tuple[str, ...] = ()


@dataclass(frozen=True)
class GapEvidence:
    """Authoritative explanation for one missing slot (for example an exchange halt record)."""
    symbol: str
    slot_start_utc: datetime
    cause: GapCause
    source: str
    authoritative: bool

    def __post_init__(self) -> None:
        if self.slot_start_utc.tzinfo is None:
            raise ValueError("slot_start_utc must be timezone-aware")
        if self.cause not in _AUTHORITATIVE_CAUSES:
            raise ValueError("evidence must name HALT, NO_TRADE or PROVIDER_OMISSION")
        if not self.source.strip():
            raise ValueError("evidence needs a source")


@dataclass(frozen=True)
class DQThresholds:
    """Pre-declared thresholds (not tuned on any result). Ratios are of expected bars."""
    version: str = "dq-thresholds-1.0.0"
    unknown_missing_warning_ratio: float = 0.0      # any unexplained missing bar -> at least WARNING
    unknown_missing_error_ratio: float = 0.05       # >= 5% unexplained missing -> ERROR (chunk fails)
    zero_volume_warning_ratio: float = 0.5          # >= 50% zero-volume bars -> WARNING
    extended_session_severity: Severity = Severity.INFO

    def to_dict(self) -> Dict[str, Any]:
        return {"version": self.version, "unknown_missing_warning_ratio": self.unknown_missing_warning_ratio,
                "unknown_missing_error_ratio": self.unknown_missing_error_ratio,
                "zero_volume_warning_ratio": self.zero_volume_warning_ratio,
                "extended_session_severity": self.extended_session_severity.value,
                "fixed_rules": {
                    "conflicting_duplicate_in_batch": "CRITICAL", "bar_outside_any_session": "CRITICAL",
                    "misaligned_timestamp": "CRITICAL", "provider/feed/timeframe/adjustment mismatch": "CRITICAL",
                    "unexpected_symbol": "CRITICAL", "calendar_unverified": "CRITICAL",
                    "identity_unresolved": "CRITICAL", "no_verified_grid_for_timeframe": "ERROR",
                    "pagination_incomplete": "CRITICAL", "non_monotonic_order": "WARNING",
                    "identical_duplicate_in_batch": "WARNING"}}


DEFAULT_THRESHOLDS = DQThresholds()


# Calendars this module may use. The underlying builder maps unknown ids to a default calendar, so the id is checked
# here explicitly (an unknown exchange must fail closed, not silently borrow XNYS).
SUPPORTED_CALENDARS = ("XNYS", "XNAS")


class UnsupportedCalendarError(ValueError):
    pass


@lru_cache(maxsize=8)
def _calendar(calendar_id: str):
    from ..calendars.us_equity import USEquityCalendarAdapter

    if calendar_id not in SUPPORTED_CALENDARS:
        raise UnsupportedCalendarError(f"calendar {calendar_id!r} is not supported for ingestion DQ")
    return USEquityCalendarAdapter(calendar_id=calendar_id).inner


@dataclass
class _Sym:
    expected: int = 0
    received: int = 0
    regular: int = 0
    extended: int = 0
    outside: int = 0
    misaligned: int = 0
    zero_volume: int = 0
    dup_identical: int = 0
    dup_conflicting: int = 0
    non_monotonic: int = 0
    missing: Counter = field(default_factory=Counter)
    first: Optional[str] = None
    last: Optional[str] = None


def _row_key(b: ProviderBar) -> Tuple[str, ...]:
    return (b.provider_id, b.feed, b.symbol, b.timeframe, b.adjustment, b.start_utc.isoformat())


def _row_body(b: ProviderBar) -> Tuple[str, ...]:
    def d(x: Any) -> str:
        return "" if x is None else format(x.normalize(), "f")
    return (d(b.open), d(b.high), d(b.low), d(b.close), d(b.volume), str(b.trade_count), d(b.vwap))


def expected_grid(calendar_id: str, start_utc: datetime, end_utc: datetime, timeframe: str) -> Tuple[List[datetime], Dict[str, str], List[Tuple[datetime, datetime, datetime, datetime]]]:
    """Expected regular-session slot starts in [start, end), per-day status, and extended bounds of each session day.

    Raises ``USCalendarError`` if any touched year is not verified (the caller maps it to CRITICAL)."""
    cal = _calendar(calendar_id)
    step = CANONICAL_TIMEFRAMES[timeframe]
    slots: List[datetime] = []
    days: Dict[str, str] = {}
    ext: List[Tuple[datetime, datetime, datetime, datetime]] = []
    d = (start_utc - timedelta(days=1)).date()
    while d <= end_utc.date():
        if not cal.is_trading_day(d, require_verified=True):
            if d.weekday() < 5:
                days[d.isoformat()] = "CLOSED_HOLIDAY_OR_CLOSURE"
            d += timedelta(days=1)
            continue
        o, c = cal.session_bounds(d, require_verified=True)
        po, ro, rc, pc = cal.extended_hours_bounds(d, require_verified=True)
        ext.append(tuple(x.astimezone(UTC) for x in (po, ro, rc, pc)))       # type: ignore[arg-type]
        days[d.isoformat()] = "EARLY_CLOSE" if d in cal.early_closes else "REGULAR"
        t, close = o.astimezone(UTC), c.astimezone(UTC)
        while t + step <= close:
            if start_utc <= t < end_utc:
                slots.append(t)
            t += step
        d += timedelta(days=1)
    days = {k: v for k, v in days.items() if start_utc.date() <= date.fromisoformat(k) <= end_utc.date()}
    return slots, days, ext


def assess_batch(result: BarsResult, *, calendar_id: str, thresholds: DQThresholds = DEFAULT_THRESHOLDS,
                 evidence: Sequence[GapEvidence] = (), unresolved_symbols: Iterable[str] = (),
                 evidence_sources: Sequence[str] = AUTHORITATIVE_GAP_SOURCES) -> Dict[str, Any]:
    req = result.request
    issues: List[Dict[str, Any]] = []

    def issue(sev: Severity, code: str, detail: str, symbol: Optional[str] = None) -> None:
        issues.append({"severity": sev.value, "code": code, "symbol": symbol, "detail": detail})

    unresolved = sorted(set(unresolved_symbols))
    for s in unresolved:
        issue(Severity.CRITICAL, "IDENTITY_UNRESOLVED", "no security identity for symbol", s)
    if not result.pagination_complete:
        issue(Severity.CRITICAL, "PAGINATION_INCOMPLETE", "provider result is incomplete")

    grid_ok = req.timeframe in GRID_TIMEFRAMES
    slots: List[datetime] = []
    days: Dict[str, str] = {}
    ext: List[Tuple[datetime, datetime, datetime, datetime]] = []
    calendar_ok = True
    try:
        slots, days, ext = expected_grid(calendar_id, req.start_utc, req.end_utc, req.timeframe)
    except Exception as exc:                              # USCalendarError or unknown calendar: fail closed
        calendar_ok = False
        issue(Severity.CRITICAL, "CALENDAR_UNVERIFIED", f"{type(exc).__name__}: {str(exc)[:200]}")
    if not grid_ok:
        issue(Severity.ERROR, "NO_VERIFIED_GRID", f"timeframe {req.timeframe!r} has no verified bar grid; completeness UNKNOWN")
    slot_set = set(slots)
    step = CANONICAL_TIMEFRAMES[req.timeframe]

    ev: Dict[Tuple[str, datetime], GapEvidence] = {}
    allowed_sources = frozenset(evidence_sources)
    accepted = [e for e in evidence if e.authoritative and e.source in allowed_sources]
    for e in accepted:
        ev[(e.symbol, e.slot_start_utc.astimezone(UTC))] = e

    per: Dict[str, _Sym] = {s: _Sym() for s in req.symbols}
    unexpected = sorted(set(result.bars_by_symbol) - set(req.symbols))
    for s in unexpected:
        issue(Severity.CRITICAL, "UNEXPECTED_SYMBOL", "symbol not in request", s)
    for sym in req.symbols:
        st = per[sym]
        bars = result.bars_by_symbol.get(sym, ())
        seen: Dict[Tuple[str, ...], Tuple[str, ...]] = {}
        prev: Optional[datetime] = None
        for b in bars:
            st.received += 1
            if prev is not None and b.start_utc <= prev:
                st.non_monotonic += 1
            prev = b.start_utc if prev is None else max(prev, b.start_utc)
            mism = [k for k, want in (("provider_id", result.provider_id), ("feed", req.feed), ("timeframe", req.timeframe),
                                      ("adjustment", req.adjustment), ("symbol", sym)) if getattr(b, k) != want]
            if mism:
                issue(Severity.CRITICAL, "FIELD_MISMATCH", f"{mism} differ from the request at {b.start_utc.isoformat()}", sym)
            if not (req.start_utc <= b.start_utc < req.end_utc):
                issue(Severity.CRITICAL, "OUT_OF_RANGE", f"bar {b.start_utc.isoformat()} outside request", sym)
            k, body = _row_key(b), _row_body(b)
            if k in seen:
                if seen[k] == body:
                    st.dup_identical += 1
                else:
                    st.dup_conflicting += 1
                continue
            seen[k] = body
            if b.volume == 0:
                st.zero_volume += 1
            if calendar_ok:
                if b.start_utc in slot_set:
                    st.regular += 1
                elif any(po <= b.start_utc and b.end_utc <= pc for po, _ro, _rc, pc in ext):
                    in_regular = any(ro <= b.start_utc < rc for _po, ro, rc, _pc in ext)
                    if in_regular and grid_ok:
                        st.misaligned += 1             # inside RTH but not on the verified grid
                    else:
                        st.extended += 1
                else:
                    st.outside += 1
            iso = b.start_utc.isoformat()
            st.first = iso if st.first is None or iso < st.first else st.first
            st.last = iso if st.last is None or iso > st.last else st.last
        present = {b.start_utc for b in bars}
        if calendar_ok and grid_ok:
            st.expected = len(slots)
            for t in slots:
                if t not in present:
                    e = ev.get((sym, t))
                    st.missing[(e.cause if e else GapCause.UNKNOWN).value] += 1

    th = thresholds
    for sym in req.symbols:
        st = per[sym]
        if st.dup_conflicting:
            issue(Severity.CRITICAL, "CONFLICTING_DUPLICATE", f"{st.dup_conflicting} conflicting duplicate bars in batch", sym)
        if st.dup_identical:
            issue(Severity.WARNING, "IDENTICAL_DUPLICATE", f"{st.dup_identical} identical duplicate bars in batch", sym)
        if st.outside:
            issue(Severity.CRITICAL, "OUTSIDE_ANY_SESSION", f"{st.outside} bars outside every (extended) session", sym)
        if st.misaligned:
            issue(Severity.CRITICAL, "MISALIGNED_TIMESTAMP", f"{st.misaligned} regular-session bars off the verified grid", sym)
        if st.extended:
            issue(th.extended_session_severity, "EXTENDED_SESSION_BARS", f"{st.extended} pre/post-market bars", sym)
        if st.non_monotonic:
            issue(Severity.WARNING, "NON_MONOTONIC_ORDER", f"{st.non_monotonic} bars out of order", sym)
        if st.expected:
            unk = st.missing.get(GapCause.UNKNOWN.value, 0)
            r = unk / st.expected
            if unk and r >= th.unknown_missing_error_ratio:
                issue(Severity.ERROR, "MISSING_UNKNOWN_CAUSE", f"{unk}/{st.expected} expected bars missing, cause UNKNOWN", sym)
            elif unk and r > th.unknown_missing_warning_ratio:
                issue(Severity.WARNING, "MISSING_UNKNOWN_CAUSE", f"{unk}/{st.expected} expected bars missing, cause UNKNOWN", sym)
            for cause in (GapCause.HALT, GapCause.NO_TRADE, GapCause.PROVIDER_OMISSION):
                n = st.missing.get(cause.value, 0)
                if n:
                    issue(Severity.INFO, f"MISSING_{cause.value}", f"{n} missing bars explained by authoritative evidence", sym)
        received_unique = st.received - st.dup_identical - st.dup_conflicting
        if received_unique and st.zero_volume / received_unique >= th.zero_volume_warning_ratio:
            issue(Severity.WARNING, "ZERO_VOLUME_HEAVY", f"{st.zero_volume}/{received_unique} zero-volume bars", sym)

    worst = max((Severity(i["severity"]) for i in issues), key=lambda s: _RANK[s], default=Severity.INFO)
    status = "FAIL" if _RANK[worst] >= _RANK[Severity.ERROR] else "PASS"
    tot_expected = sum(p.expected for p in per.values())
    tot_missing = Counter()
    for p in per.values():
        tot_missing.update(p.missing)
    metrics = {
        "symbols_requested": len(req.symbols),
        "expected_bars": tot_expected if (calendar_ok and grid_ok) else None,
        "received_bars": sum(p.received for p in per.values()),
        "regular_session_bars": sum(p.regular for p in per.values()),
        "extended_session_bars": sum(p.extended for p in per.values()),
        "outside_session_bars": sum(p.outside for p in per.values()),
        "misaligned_bars": sum(p.misaligned for p in per.values()),
        "zero_volume_bars": sum(p.zero_volume for p in per.values()),
        "duplicate_identical_in_batch": sum(p.dup_identical for p in per.values()),
        "duplicate_conflicting_in_batch": sum(p.dup_conflicting for p in per.values()),
        "non_monotonic_bars": sum(p.non_monotonic for p in per.values()),
        "missing_bars_by_cause": dict(sorted(tot_missing.items())),
        "provider_duplicates_dropped": result.duplicates_dropped,
        "provider_out_of_range_dropped": result.out_of_range_dropped,
        "pages_fetched": result.pages_fetched,
        "pagination_complete": result.pagination_complete,
        "unexpected_symbols": unexpected,
        "unresolved_symbols": unresolved,
        "coverage_ratio": (round(sum(p.regular for p in per.values()) / tot_expected, 6) if tot_expected else None),
        "closed_days": sorted(k for k, v in days.items() if v == "CLOSED_HOLIDAY_OR_CLOSURE"),
        "early_close_days": sorted(k for k, v in days.items() if v == "EARLY_CLOSE"),
    }
    symbols = {s: {"expected": p.expected if (calendar_ok and grid_ok) else None, "received": p.received,
                   "regular": p.regular, "extended": p.extended, "outside": p.outside, "misaligned": p.misaligned,
                   "zero_volume": p.zero_volume, "duplicate_identical": p.dup_identical,
                   "duplicate_conflicting": p.dup_conflicting, "non_monotonic": p.non_monotonic,
                   "missing_by_cause": dict(sorted(p.missing.items())), "first_bar_utc": p.first, "last_bar_utc": p.last,
                   "worst_severity": max((Severity(i["severity"]) for i in issues if i["symbol"] == s),
                                         key=lambda x: _RANK[x], default=Severity.INFO).value}
               for s, p in sorted(per.items())}
    body = {
        "dq_version": DQ_VERSION, "thresholds": th.to_dict(), "calendar_id": calendar_id,
        "request": req.to_dict(), "provider_id": result.provider_id, "adapter_version": result.adapter_version,
        "descriptor_sha256": result.descriptor_sha256, "content_sha256": result.content_sha256(),
        "status": status, "worst_severity": worst.value, "metrics": metrics, "symbols": symbols,
        "issues": sorted(issues, key=lambda i: (-_RANK[Severity(i["severity"])], i["code"], i["symbol"] or "", i["detail"])),
        "evidence_used": sorted({f"{e.symbol}|{e.slot_start_utc.astimezone(UTC).isoformat()}|{e.cause.value}|{e.source}"
                                 for e in accepted}),
        "evidence_rejected": len(evidence) - len(accepted),
        "evidence_sources": sorted(allowed_sources),          # the allow-list actually used (R2-05)
        "recheck_required": bool(tot_missing.get(GapCause.UNKNOWN.value, 0)) or not (calendar_ok and grid_ok),
    }
    body["report_sha256"] = canonical_sha256(body)
    return body


def verify_report_checksum(report: Mapping[str, Any]) -> bool:
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    return canonical_sha256(body) == report.get("report_sha256")

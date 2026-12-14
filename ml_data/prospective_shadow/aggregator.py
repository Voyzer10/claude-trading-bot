"""Deterministic Stage A five-minute bar aggregator with strict Decimal/UTC and gap discipline.

Never fabricates synthetic OHLC bars for missing observations, never converts prices via float,
never imports H5 candidate/stop code, and never silently mutates closed buckets on late 'u'.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..calendars.audit import _validate_spec_contents
from ..calendars.us_equity import USEquityCalendarAdapter
from ..calendars.verified_schedules import VERIFIED_CALENDAR_SPECS, build_verified_us_equity_calendar
from ..us.config import NY_TZ, UTC_TZ, USCalendar, session_rules_fingerprint, session_rules_version
from ..us.exceptions import USCalendarError
from . import SCHEMA_VERSION
from .config import resolve_symbol_exchange

FIVE_MINUTES = timedelta(minutes=5)
ONE_MINUTE = timedelta(minutes=1)

# R5-01 bounded diagnostic retention limits (FIFO eviction of oldest entries; totals remain exact)
MAX_OUT_OF_SESSION_REJECTION_HISTORY: int = 1000
MAX_DIAGNOSTIC_HISTORY_RECORDS: int = 1000

# Fixed category keys so sustained non-RTH streams can never grow dynamic counter dictionaries
KNOWN_OUT_OF_SESSION_CLASSIFICATIONS: Tuple[str, ...] = (
    "PRE_MARKET",
    "POST_MARKET",
    "CLOSED",
    "HOLIDAY",
    "OUTSIDE_VERIFIED_SESSION",
)


def _append_bounded_fifo(target_list: List[Any], item: Any, max_len: int) -> int:
    """Append item with deterministic FIFO oldest eviction once len(target_list) reaches max_len."""
    if max_len <= 0:
        raise ValueError(f"max_len must be positive, got {max_len}")
    if len(target_list) >= max_len:
        overflow = len(target_list) - max_len + 1
        del target_list[:overflow]
        target_list.append(item)
        return overflow
    target_list.append(item)
    return 0


class BarAggregationError(ValueError):
    """Raised when an incoming bar event violates timestamp or finite Decimal/int contracts."""


def _require_decimal(value: Any, name: str, *, allow_zero: bool = False) -> Decimal:
    """Parse finite exact Decimal while strictly rejecting bool, binary float, NaN, and Infinity."""
    if isinstance(value, bool):
        raise BarAggregationError(f"{name}: float/bool forbidden (bool); require exact Decimal/str/int")
    if isinstance(value, float):
        raise BarAggregationError(f"{name}: float/bool forbidden (float); require exact Decimal/str/int")
    if isinstance(value, str) and not value.strip():
        raise BarAggregationError(f"{name}: empty string forbidden")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except Exception as exc:
        raise BarAggregationError(f"{name}: invalid decimal {value!r}") from exc
    if not dec.is_finite():
        raise BarAggregationError(f"{name}: non-finite Decimal {dec!r}")
    if allow_zero:
        if dec < Decimal("0"):
            raise BarAggregationError(f"{name}: cannot be negative ({dec})")
    else:
        if dec <= Decimal("0"):
            raise BarAggregationError(f"{name}: must be positive ({dec})")
    return dec


def _require_non_negative_int(value: Any, name: str) -> int:
    """Require an exact non-negative Python int while strictly rejecting bool, float, and str."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise BarAggregationError(f"{name}: must be non-negative int (got {type(value).__name__}: {value!r})")
    if value < 0:
        raise BarAggregationError(f"{name}: cannot be negative ({value})")
    return value


def _require_utc(ts: datetime, name: str) -> datetime:
    if not isinstance(ts, datetime) or ts.tzinfo is None:
        raise BarAggregationError(f"{name}: timestamp must be timezone-aware datetime")
    return ts.astimezone(UTC_TZ)


def align_five_minute_bucket(ts_utc: datetime) -> Tuple[datetime, datetime]:
    """Return exact aligned UTC [start, end) 5-minute interval containing ts_utc."""
    u = _require_utc(ts_utc, "ts_utc")
    minute_floor = (u.minute // 5) * 5
    start = u.replace(minute=minute_floor, second=0, microsecond=0)
    return start, start + FIVE_MINUTES


@dataclass(frozen=True)
class IncomingBarEvent:
    symbol: str
    exchange: str
    feed_identity: str
    event_type: str  # "b" (initial 1m bar) | "u" (corrected 1m bar)
    event_timestamp_utc: datetime
    received_timestamp_utc: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    source_sequence_id: str = ""
    provenance_metadata: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_alpaca_ws_dict(
        cls,
        item: Mapping[str, Any],
        *,
        feed_identity: str,
        received_timestamp_utc: datetime,
        sequence_id: str = "",
    ) -> "IncomingBarEvent":
        t_code = str(item.get("T") or "")
        if t_code not in ("b", "u"):
            raise BarAggregationError(f"Unsupported Alpaca bar event code {t_code!r}")
        sym = str(item.get("S") or "").strip().upper()
        ex = resolve_symbol_exchange(sym)
        ev_raw = item.get("t")
        if not isinstance(ev_raw, str) or not ev_raw.strip():
            raise BarAggregationError("Missing or invalid event timestamp 't'")
        try:
            ev_ts = datetime.fromisoformat(ev_raw.replace("Z", "+00:00"))
        except Exception as exc:
            raise BarAggregationError(f"Malformed event timestamp {ev_raw!r}") from exc
        if ev_ts.tzinfo is None:
            raise BarAggregationError(f"Naive event timestamp forbidden: {ev_raw!r}")

        for req_k in ("o", "h", "l", "c", "v"):
            if req_k not in item:
                raise BarAggregationError(f"Missing required field {req_k!r}")

        o = _require_decimal(item["o"], "open")
        h = _require_decimal(item["h"], "high")
        l = _require_decimal(item["l"], "low")
        c = _require_decimal(item["c"], "close")
        v = _require_decimal(item["v"], "volume", allow_zero=True)
        if h < max(o, c, l) or l > min(o, c, h):
            raise BarAggregationError(f"OHLC envelope violation for {sym} at {ev_raw}: o={o} h={h} l={l} c={c}")

        vw_str: Optional[str] = None
        if "vw" in item and item["vw"] is not None:
            vw_dec = _require_decimal(item["vw"], "vw", allow_zero=False)
            vw_str = str(vw_dec)

        n_trades: Optional[int] = None
        if "n" in item and item["n"] is not None:
            n_trades = _require_non_negative_int(item["n"], "n")

        return cls(
            symbol=sym,
            exchange=ex,
            feed_identity=feed_identity,
            event_type=t_code,
            event_timestamp_utc=_require_utc(ev_ts, "event_timestamp_utc"),
            received_timestamp_utc=_require_utc(received_timestamp_utc, "received_timestamp_utc"),
            open=o,
            high=h,
            low=l,
            close=c,
            volume=v,
            source_sequence_id=sequence_id or f"{t_code}:{sym}:{ev_ts.astimezone(UTC_TZ).isoformat()}",
            provenance_metadata={"ws_type": t_code, "vw": vw_str, "trade_count": n_trades},
        )


@dataclass(frozen=True)
class AggregatedBar5m:
    schema_version: str
    symbol: str
    exchange: str
    feed_identity: str
    timeframe: str
    session_identity: str
    trading_date_ny: date
    timestamp_start_utc: datetime
    timestamp_end_utc: datetime
    event_timestamp_utc: datetime
    received_timestamp_utc: datetime
    source_sequence_id: str
    provenance_metadata_json: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    observed_sub_bars: int
    quality_state: str  # COMPLETE_5M | INCOMPLETE_MISSING_SUB_BARS | INCOMPLETE_STREAM_INTERRUPTED
    late_revision_count: int = 0


@dataclass(frozen=True)
class OutOfOrderEventRecord:
    symbol: str
    feed_identity: str
    event_timestamp_utc: datetime
    received_timestamp_utc: datetime
    last_accepted_timestamp_utc: datetime
    source_sequence_id: str


@dataclass(frozen=True)
class LateRevisionRecord:
    symbol: str
    feed_identity: str
    bucket_start_utc: datetime
    event_timestamp_utc: datetime
    received_timestamp_utc: datetime
    reason: str
    source_sequence_id: str
    payload_summary: str


@dataclass(frozen=True)
class MissingBarRecord:
    symbol: str
    exchange: str
    feed_identity: str
    bucket_start_utc: datetime
    bucket_end_utc: datetime
    trading_date_ny: date
    session_identity: str
    reason: str  # IEX_NO_PRINT | STREAM_INTERRUPTED


@dataclass(frozen=True)
class OutOfRegularSessionRecord:
    """Audit record for decoded bar events intentionally excluded by RTH-only policy."""

    symbol: str
    exchange: str
    feed_identity: str
    event_timestamp_utc: datetime
    received_timestamp_utc: datetime
    trading_date_ny: date
    session_identity: str
    rejection_classification: str  # PRE_MARKET | POST_MARKET | CLOSED | HOLIDAY | OUTSIDE_VERIFIED_SESSION
    reason: str
    bucket_start_utc: datetime
    source_sequence_id: str


@dataclass
class _BucketState:
    symbol: str
    exchange: str
    feed_identity: str
    bucket_start_utc: datetime
    bucket_end_utc: datetime
    trading_date_ny: date
    session_identity: str
    sub_bars: Dict[datetime, IncomingBarEvent] = field(default_factory=dict)
    revisions_applied: int = 0
    interrupted: bool = False


VALID_CALENDAR_VERIFICATION_STATUSES = frozenset(
    {"VERIFIED", "VERIFIED_OFFICIAL", "VERIFIED_OFFICIAL_WITH_UPDATES"}
)
SUPPORTED_US_EQUITY_EXCHANGES = ("XNAS", "XNYS")


@dataclass(frozen=True)
class ExchangeCalendarBinding:
    """Verified US exchange calendar binding with rules fingerprint & per-year provenance."""

    exchange_id: str
    calendar: USCalendar
    calendar_version: str
    verification_status: str
    rules_version: str
    rules_fingerprint_sha256: str
    spec_status_by_year: Mapping[int, str] = field(default_factory=dict)
    spec_checksums_by_year: Mapping[int, str] = field(default_factory=dict)

    def assert_covers_date(self, ny_day: date) -> None:
        if self.verification_status not in VALID_CALENDAR_VERIFICATION_STATUSES:
            raise USCalendarError(
                f"Exchange {self.exchange_id} calendar status {self.verification_status!r} is not verified"
            )
        if not self.calendar.verified_years:
            raise USCalendarError(f"Exchange {self.exchange_id} calendar has empty verified_years")
        year_status = self.spec_status_by_year.get(ny_day.year)
        if ny_day.year not in self.calendar.verified_years:
            detail = f" (repository status={year_status!r})" if year_status else ""
            raise USCalendarError(
                f"{self.exchange_id} calendar is not verified for year {ny_day.year}{detail}"
            )
        if year_status is not None and year_status not in VALID_CALENDAR_VERIFICATION_STATUSES:
            raise USCalendarError(
                f"{self.exchange_id} calendar for year {ny_day.year} has non-official status {year_status!r}"
            )

    def provenance_for_day(self, ny_day: date) -> Dict[str, Any]:
        return {
            "calendar_id": self.exchange_id,
            "calendar_version": self.calendar_version,
            "calendar_verification_status": self.spec_status_by_year.get(ny_day.year, self.verification_status),
            "session_rules_version": self.rules_version,
            "calendar_fingerprint_sha256": self.rules_fingerprint_sha256,
            "spec_checksum_sha256": self.spec_checksums_by_year.get(ny_day.year),
        }


def build_verified_stage_a_exchange_binding(exchange_id: str) -> ExchangeCalendarBinding:
    """Build strict fail-closed ExchangeCalendarBinding from repository verified_schedules."""
    ex = str(exchange_id or "").strip().upper()
    if ex not in SUPPORTED_US_EQUITY_EXCHANGES:
        raise BarAggregationError(f"Unsupported US equity exchange identifier: {exchange_id!r}")
    market_key = "nasdaq" if ex == "XNAS" else "us_equity"
    cal = build_verified_us_equity_calendar(ex)
    verified_specs: Dict[int, Any] = {}
    status_by_year: Dict[int, str] = {}
    checksums: Dict[int, str] = {}
    for (mk, yr), spec in sorted(VERIFIED_CALENDAR_SPECS.items()):
        if mk == market_key and yr is not None:
            status_by_year[yr] = spec.verification_status
            checksums[yr] = spec.checksum
            if spec.calendar_id == ex and yr in cal.verified_years:
                errs = _validate_spec_contents(spec)
                if not errs and spec.verification_status in VALID_CALENDAR_VERIFICATION_STATUSES:
                    verified_specs[yr] = spec
    if not verified_specs:
        raise USCalendarError(f"No verified official calendar specifications found for {ex}")
    # Ensure runtime USCalendar verified_years equals ONLY validated official spec years
    if frozenset(verified_specs.keys()) != cal.verified_years:
        cal = USCalendar(
            holidays=cal.holidays,
            early_closes=cal.early_closes,
            unexpected_closures=cal.unexpected_closures,
            verified_years=frozenset(verified_specs.keys()),
            regular_open=cal.regular_open,
            regular_close=cal.regular_close,
            options_late_close_time=cal.options_late_close_time,
            premarket_open=cal.premarket_open,
            postmarket_close=cal.postmarket_close,
            postmarket_close_early=cal.postmarket_close_early,
        )
    max_yr = max(verified_specs.keys())
    return ExchangeCalendarBinding(
        exchange_id=ex,
        calendar=cal,
        calendar_version=verified_specs[max_yr].calendar_version,
        verification_status=verified_specs[max_yr].verification_status,
        rules_version=session_rules_version(cal),
        rules_fingerprint_sha256=session_rules_fingerprint(cal),
        spec_status_by_year=status_by_year,
        spec_checksums_by_year=checksums,
    )


def _normalize_calendar_binding(
    expected_exchange: Optional[str],
    entry: Any,
) -> Tuple[str, ExchangeCalendarBinding]:
    exp_ex = expected_exchange.strip().upper() if expected_exchange is not None else None
    if exp_ex is not None and exp_ex not in SUPPORTED_US_EQUITY_EXCHANGES:
        raise BarAggregationError(f"Unsupported expected exchange identifier: {expected_exchange!r}")
    if entry is None:
        raise BarAggregationError("Missing calendar binding (None forbidden)")

    if isinstance(entry, ExchangeCalendarBinding):
        if exp_ex is not None and entry.exchange_id != exp_ex:
            raise BarAggregationError(
                f"Exchange calendar mismatch: expected {exp_ex}, got {entry.exchange_id}"
            )
        if entry.verification_status not in VALID_CALENDAR_VERIFICATION_STATUSES:
            raise USCalendarError(
                f"Unverified/invalid calendar status {entry.verification_status!r} for {entry.exchange_id}"
            )
        if not entry.calendar.verified_years:
            raise USCalendarError(f"Exchange {entry.exchange_id} calendar has empty verified_years")
        return entry.exchange_id, entry

    if isinstance(entry, USEquityCalendarAdapter):
        adapter_ex = str(entry.calendar_id or "").strip().upper()
        if exp_ex is not None and adapter_ex != exp_ex:
            raise BarAggregationError(
                f"Exchange calendar mismatch: expected {exp_ex}, got {adapter_ex}"
            )
        meta = entry.metadata
        if meta.verification_status not in VALID_CALENDAR_VERIFICATION_STATUSES:
            raise USCalendarError(
                f"Unverified/incomplete calendar status {meta.verification_status!r} for {adapter_ex}"
            )
        if not entry.inner.verified_years:
            raise USCalendarError(f"Exchange {adapter_ex} adapter calendar has empty verified_years")
        market_key = "nasdaq" if adapter_ex == "XNAS" else "us_equity"
        status_by_year = {
            yr: sp.verification_status
            for (mk, yr), sp in VERIFIED_CALENDAR_SPECS.items()
            if mk == market_key and yr is not None
        }
        checksums = {
            yr: sp.checksum
            for (mk, yr), sp in VERIFIED_CALENDAR_SPECS.items()
            if mk == market_key and yr is not None
        }
        return adapter_ex, ExchangeCalendarBinding(
            exchange_id=adapter_ex,
            calendar=entry.inner,
            calendar_version=meta.calendar_version,
            verification_status=meta.verification_status,
            rules_version=session_rules_version(entry.inner),
            rules_fingerprint_sha256=session_rules_fingerprint(entry.inner),
            spec_status_by_year=status_by_year,
            spec_checksums_by_year=checksums,
        )

    if isinstance(entry, USCalendar):
        if not entry.verified_years:
            raise USCalendarError(
                "USCalendar verified_years is empty; unverified calendar cannot be used in BarAggregator5m"
            )
        ex_label = exp_ex or "XNAS"
        return ex_label, ExchangeCalendarBinding(
            exchange_id=ex_label,
            calendar=entry,
            calendar_version=f"{max(entry.verified_years)}.custom",
            verification_status="VERIFIED",
            rules_version=session_rules_version(entry),
            rules_fingerprint_sha256=session_rules_fingerprint(entry),
            spec_status_by_year={yr: "VERIFIED" for yr in entry.verified_years},
            spec_checksums_by_year={},
        )

    raise BarAggregationError(f"Unsupported calendar binding type: {type(entry).__name__}")


class BarAggregator5m:
    """Deterministic builder converting 1-minute stream frames into exact 5-minute UTC bars."""

    def __init__(
        self,
        *,
        calendar: Optional[USCalendar | USEquityCalendarAdapter | ExchangeCalendarBinding] = None,
        calendars_by_exchange: Optional[Mapping[str, Any]] = None,
        expected_exchange: Optional[str] = None,
        startup_utc: Optional[datetime] = None,
        required_exchanges: Optional[Sequence[str]] = None,
        regular_session_only: bool = True,
    ) -> None:
        if calendar is not None and calendars_by_exchange is not None:
            raise BarAggregationError("Specify either calendar or calendars_by_exchange, not both")

        self._bindings: Dict[str, ExchangeCalendarBinding] = {}
        if calendars_by_exchange is not None:
            if not calendars_by_exchange:
                raise BarAggregationError("Missing calendar coverage: calendars_by_exchange cannot be empty")
            for raw_ex, entry in calendars_by_exchange.items():
                ex_id, binding = _normalize_calendar_binding(str(raw_ex), entry)
                self._bindings[ex_id] = binding
        elif calendar is not None:
            if isinstance(calendar, USCalendar) and expected_exchange is None:
                # Single verified custom USCalendar covers XNAS & XNYS symmetrically unless scoped by expected_exchange
                for ex_id in SUPPORTED_US_EQUITY_EXCHANGES:
                    _, b = _normalize_calendar_binding(ex_id, calendar)
                    self._bindings[ex_id] = b
            else:
                ex_id, binding = _normalize_calendar_binding(expected_exchange, calendar)
                self._bindings[ex_id] = binding
        else:
            for ex_id in SUPPORTED_US_EQUITY_EXCHANGES:
                self._bindings[ex_id] = build_verified_stage_a_exchange_binding(ex_id)

        # Backwards-compatible primary calendar attribute (prefers XNAS then first registered)
        self.calendar: USCalendar = (
            self._bindings.get("XNAS") or next(iter(self._bindings.values()))
        ).calendar
        self.regular_session_only = bool(regular_session_only)

        self._buckets: Dict[Tuple[str, datetime], _BucketState] = {}
        self._closed_buckets: set[Tuple[str, datetime]] = set()
        self._last_minute_ts: Dict[str, datetime] = {}
        self._seen_initial_hashes: Dict[Tuple[str, datetime], str] = {}
        self.duplicate_events_dropped: int = 0
        self.non_regular_events_ignored: int = 0
        self.out_of_session_rejections: List[OutOfRegularSessionRecord] = []
        self.out_of_session_rejections_total: int = 0
        self.out_of_session_rejections_evicted: int = 0
        self.out_of_session_counts_by_category: Dict[str, int] = {
            cat: 0 for cat in KNOWN_OUT_OF_SESSION_CLASSIFICATIONS
        }
        self.out_of_order_events: List[OutOfOrderEventRecord] = []
        self.out_of_order_events_total: int = 0
        self.out_of_order_events_evicted: int = 0
        self.late_revisions: List[LateRevisionRecord] = []
        self.late_revisions_total: int = 0
        self.late_revisions_evicted: int = 0
        self.emitted_bars: List[AggregatedBar5m] = []
        self.missing_bars: List[MissingBarRecord] = []
        self.missing_bars_total: int = 0
        self.missing_bars_evicted: int = 0

        if startup_utc is not None:
            self.assert_live_startup_coverage(startup_utc, exchanges=required_exchanges)

    def diagnostic_summary(self) -> Dict[str, Any]:
        """Return bounded diagnostic retention metrics reconciling totals, evicted, and fixed categories."""
        return {
            "max_out_of_session_history": MAX_OUT_OF_SESSION_REJECTION_HISTORY,
            "max_diagnostic_history": MAX_DIAGNOSTIC_HISTORY_RECORDS,
            "out_of_session_retained": len(self.out_of_session_rejections),
            "out_of_session_total": self.out_of_session_rejections_total,
            "out_of_session_evicted": self.out_of_session_rejections_evicted,
            "out_of_session_by_category": dict(self.out_of_session_counts_by_category),
            "out_of_order_total": self.out_of_order_events_total,
            "out_of_order_evicted": self.out_of_order_events_evicted,
            "late_revisions_total": self.late_revisions_total,
            "late_revisions_evicted": self.late_revisions_evicted,
            "missing_bars_total": self.missing_bars_total,
            "missing_bars_evicted": self.missing_bars_evicted,
        }

    def binding_for_exchange(self, exchange: str) -> ExchangeCalendarBinding:
        ex = str(exchange or "").strip().upper()
        binding = self._bindings.get(ex)
        if binding is None:
            raise BarAggregationError(f"Missing verified calendar coverage for exchange {ex!r}")
        return binding

    def calendar_provenance(self, exchange: str, trading_date_ny: date) -> Dict[str, Any]:
        binding = self.binding_for_exchange(exchange)
        binding.assert_covers_date(trading_date_ny)
        return binding.provenance_for_day(trading_date_ny)

    def assert_live_startup_coverage(
        self,
        startup_utc: datetime,
        *,
        symbols: Optional[Sequence[str]] = None,
        exchanges: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Fail closed before live stream connect unless every target exchange has verified date coverage."""
        ny_day = _require_utc(startup_utc, "startup_utc").astimezone(NY_TZ).date()
        if exchanges is not None:
            target_exchanges = tuple(dict.fromkeys(str(e).strip().upper() for e in exchanges))
        elif symbols is not None:
            target_exchanges = tuple(dict.fromkeys(resolve_symbol_exchange(s) for s in symbols))
        else:
            target_exchanges = tuple(self._bindings.keys())

        if not target_exchanges:
            raise BarAggregationError("Cannot validate live startup calendar coverage with empty target exchanges")

        provenance: Dict[str, Any] = {}
        for ex in target_exchanges:
            binding = self.binding_for_exchange(ex)
            binding.assert_covers_date(ny_day)
            bounds = binding.calendar.extended_hours_bounds(ny_day, require_verified=True)
            prov = binding.provenance_for_day(ny_day)
            prov["trading_date_ny"] = ny_day.isoformat()
            prov["is_trading_day"] = bounds is not None
            prov["regular_bounds_utc"] = (
                [bounds[1].astimezone(UTC_TZ).isoformat(), bounds[2].astimezone(UTC_TZ).isoformat()]
                if bounds is not None
                else None
            )
            provenance[ex] = prov
        return provenance

    def classify_session_ny(self, ts_utc: datetime, *, exchange: Optional[str] = None) -> Tuple[date, str]:
        u = _require_utc(ts_utc, "ts_utc")
        ny_dt = u.astimezone(NY_TZ)
        ny_day = ny_dt.date()
        if exchange is not None:
            binding = self.binding_for_exchange(exchange)
            binding.assert_covers_date(ny_day)
            session = binding.calendar.classify_session(u, require_verified=True)
            return ny_day, session

        # Verify all active bindings cover ny_day when exchange is omitted
        sessions = []
        for binding in self._bindings.values():
            binding.assert_covers_date(ny_day)
            sessions.append(binding.calendar.classify_session(u, require_verified=True))
        return ny_day, sessions[0]

    def mark_bucket_interrupted(self, symbol: str, bucket_start_utc: datetime) -> None:
        key = (symbol.strip().upper(), _require_utc(bucket_start_utc, "bucket_start_utc"))
        st = self._buckets.get(key)
        if st is not None:
            st.interrupted = True

    def mark_all_open_interrupted(self) -> None:
        for st in self._buckets.values():
            st.interrupted = True

    def _evaluate_regular_session_for_minute(
        self,
        binding: ExchangeCalendarBinding,
        minute_utc: datetime,
        bucket_start_utc: datetime,
        bucket_end_utc: datetime,
    ) -> Tuple[date, str, Optional[str]]:
        """Return (ny_day, session_identity, rejection_classification_or_None_if_valid_RTH).

        Enforces exact half-open RTH bounds [reg_open, reg_close) for the 1m bar start AND
        containment of the aligned 5m bucket [bucket_start_utc, bucket_end_utc] inside [reg_open, reg_close].
        """
        ny_dt = minute_utc.astimezone(NY_TZ)
        ny_day = ny_dt.date()
        binding.assert_covers_date(ny_day)
        session_id = binding.calendar.classify_session(minute_utc, require_verified=True)
        ext = binding.calendar.extended_hours_bounds(ny_day, require_verified=True)

        if ext is None:
            if ny_day in binding.calendar.holidays:
                return ny_day, session_id, "HOLIDAY"
            return ny_day, session_id, "CLOSED"

        _, reg_open, reg_close, _ = ext
        if session_id == "REGULAR":
            b_start_ny = bucket_start_utc.astimezone(NY_TZ)
            b_end_ny = bucket_end_utc.astimezone(NY_TZ)
            if reg_open <= ny_dt < reg_close and reg_open <= b_start_ny and b_end_ny <= reg_close:
                return ny_day, "REGULAR", None
            return ny_day, session_id, "OUTSIDE_VERIFIED_SESSION"

        if session_id in ("PRE_MARKET", "POST_MARKET", "CLOSED"):
            return ny_day, session_id, session_id
        return ny_day, session_id, "OUTSIDE_VERIFIED_SESSION"

    def ingest_event(self, event: IncomingBarEvent) -> Dict[str, Any]:
        """Ingest one 1m bar frame ('b' or 'u') deterministically; return audit disposition."""
        ev_ts = _require_utc(event.event_timestamp_utc, "event_timestamp_utc")
        rx_ts = _require_utc(event.received_timestamp_utc, "received_timestamp_utc")
        minute_key = ev_ts.replace(second=0, microsecond=0)
        b_start, b_end = align_five_minute_bucket(minute_key)
        b_key = (event.symbol, b_start)
        sub_key = (event.symbol, minute_key)

        binding = self.binding_for_exchange(event.exchange)
        ny_day, session_id, rejection_cls = self._evaluate_regular_session_for_minute(
            binding, minute_key, b_start, b_end
        )
        if self.regular_session_only and rejection_cls is not None:
            rec = OutOfRegularSessionRecord(
                symbol=event.symbol,
                exchange=event.exchange,
                feed_identity=event.feed_identity,
                event_timestamp_utc=ev_ts,
                received_timestamp_utc=rx_ts,
                trading_date_ny=ny_day,
                session_identity=session_id,
                rejection_classification=rejection_cls,
                reason=f"OUT_OF_REGULAR_SESSION:{rejection_cls}",
                bucket_start_utc=b_start,
                source_sequence_id=event.source_sequence_id,
            )
            self.non_regular_events_ignored += 1
            self.out_of_session_rejections_total += 1
            cat_key = (
                rejection_cls
                if rejection_cls in self.out_of_session_counts_by_category
                else "OUTSIDE_VERIFIED_SESSION"
            )
            self.out_of_session_counts_by_category[cat_key] += 1
            self.out_of_session_rejections_evicted += _append_bounded_fifo(
                self.out_of_session_rejections,
                rec,
                MAX_OUT_OF_SESSION_REJECTION_HISTORY,
            )
            return {
                "status": "OUT_OF_REGULAR_SESSION",
                "disposition": "OUT_OF_REGULAR_SESSION",
                "session_identity": session_id,
                "session_classification": rejection_cls,
                "reason": rec.reason,
                "trading_date_ny": ny_day,
                "bucket_start_utc": b_start,
                "record": rec,
            }

        if b_key in self._closed_buckets:
            if event.event_type == "u":
                rec = LateRevisionRecord(
                    symbol=event.symbol,
                    feed_identity=event.feed_identity,
                    bucket_start_utc=b_start,
                    event_timestamp_utc=ev_ts,
                    received_timestamp_utc=rx_ts,
                    reason="LATE_IEX_REVISION_DRIFT",
                    source_sequence_id=event.source_sequence_id,
                    payload_summary=f"o={event.open},h={event.high},l={event.low},c={event.close},v={event.volume}",
                )
                self.late_revisions_total += 1
                self.late_revisions_evicted += _append_bounded_fifo(
                    self.late_revisions,
                    rec,
                    MAX_DIAGNOSTIC_HISTORY_RECORDS,
                )
                return {"status": "LATE_REVISION_LOGGED", "record": rec}
            self.duplicate_events_dropped += 1
            return {"status": "DUPLICATE_OR_CLOSED_IGNORED"}

        sig = f"{event.open}|{event.high}|{event.low}|{event.close}|{event.volume}"
        if event.event_type == "b":
            prev_sig = self._seen_initial_hashes.get(sub_key)
            if prev_sig is not None:
                self.duplicate_events_dropped += 1
                return {"status": "DUPLICATE_SUPPRESSED"}
            last_ts = self._last_minute_ts.get(event.symbol)
            if last_ts is not None and minute_key < last_ts:
                rec = OutOfOrderEventRecord(
                    symbol=event.symbol,
                    feed_identity=event.feed_identity,
                    event_timestamp_utc=ev_ts,
                    received_timestamp_utc=rx_ts,
                    last_accepted_timestamp_utc=last_ts,
                    source_sequence_id=event.source_sequence_id,
                )
                self.out_of_order_events_total += 1
                self.out_of_order_events_evicted += _append_bounded_fifo(
                    self.out_of_order_events,
                    rec,
                    MAX_DIAGNOSTIC_HISTORY_RECORDS,
                )
                return {"status": "OUT_OF_ORDER_REJECTED", "record": rec}
            self._seen_initial_hashes[sub_key] = sig
            self._last_minute_ts[event.symbol] = minute_key
        else:
            last_ts = self._last_minute_ts.get(event.symbol)
            if last_ts is None or minute_key > last_ts:
                self._last_minute_ts[event.symbol] = minute_key

        st = self._buckets.get(b_key)
        if st is None:
            st = _BucketState(
                symbol=event.symbol,
                exchange=event.exchange,
                feed_identity=event.feed_identity,
                bucket_start_utc=b_start,
                bucket_end_utc=b_end,
                trading_date_ny=ny_day,
                session_identity=session_id,
            )
            self._buckets[b_key] = st
        if event.event_type == "u" and minute_key in st.sub_bars:
            st.revisions_applied += 1
        st.sub_bars[minute_key] = event
        return {"status": "ACCEPTED", "bucket_start_utc": b_start}

    def close_ready_buckets(self, watermark_utc: datetime, *, close_grace: timedelta = timedelta(seconds=3)) -> List[AggregatedBar5m]:
        """Close all active 5m buckets whose end_utc + grace <= watermark_utc."""
        wm = _require_utc(watermark_utc, "watermark_utc")
        ready_keys = sorted(
            [k for k, st in self._buckets.items() if st.bucket_end_utc + close_grace <= wm],
            key=lambda item: (item[1], item[0]),
        )
        return [self._finalize_bucket(k) for k in ready_keys]

    def flush_all_remaining(self) -> List[AggregatedBar5m]:
        """Close remaining open buckets during clean shutdown, marking partial buckets accurately."""
        keys = sorted(self._buckets.keys(), key=lambda item: (item[1], item[0]))
        return [self._finalize_bucket(k) for k in keys]

    def record_missing_bucket(
        self,
        *,
        symbol: str,
        feed_identity: str,
        bucket_start_utc: datetime,
        interrupted: bool = False,
    ) -> MissingBarRecord:
        """Explicitly log an empty 5m interval without fabricating synthetic OHLC prices."""
        b_start, b_end = align_five_minute_bucket(bucket_start_utc)
        ex = resolve_symbol_exchange(symbol)
        ny_day, session_id = self.classify_session_ny(b_start, exchange=ex)
        rec = MissingBarRecord(
            symbol=symbol.strip().upper(),
            exchange=ex,
            feed_identity=feed_identity,
            bucket_start_utc=b_start,
            bucket_end_utc=b_end,
            trading_date_ny=ny_day,
            session_identity=session_id,
            reason="STREAM_INTERRUPTED" if interrupted else "IEX_NO_PRINT",
        )
        self.missing_bars_total += 1
        self.missing_bars_evicted += _append_bounded_fifo(
            self.missing_bars,
            rec,
            MAX_DIAGNOSTIC_HISTORY_RECORDS,
        )
        return rec

    def _finalize_bucket(self, b_key: Tuple[str, datetime]) -> AggregatedBar5m:
        st = self._buckets.pop(b_key)
        self._closed_buckets.add(b_key)
        ordered = [st.sub_bars[k] for k in sorted(st.sub_bars.keys())]
        first_ev = ordered[0]
        last_ev = ordered[-1]
        max_rx = max(ev.received_timestamp_utc for ev in ordered)
        count = len(ordered)
        if st.interrupted:
            q_state = "INCOMPLETE_STREAM_INTERRUPTED"
        elif count < 5:
            q_state = "INCOMPLETE_MISSING_SUB_BARS"
        else:
            q_state = "COMPLETE_5M"

        cal_prov = self.calendar_provenance(st.exchange, st.trading_date_ny)
        prov = json.dumps(
            {
                "observed_minutes": [ev.event_timestamp_utc.isoformat() for ev in ordered],
                "sub_bar_count": count,
                "interrupted": st.interrupted,
                "source_sequences": [ev.source_sequence_id for ev in ordered],
                "calendar_id": cal_prov["calendar_id"],
                "calendar_version": cal_prov["calendar_version"],
                "calendar_verification_status": cal_prov["calendar_verification_status"],
                "session_rules_version": cal_prov["session_rules_version"],
                "calendar_fingerprint_sha256": cal_prov["calendar_fingerprint_sha256"],
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        bar = AggregatedBar5m(
            schema_version=SCHEMA_VERSION,
            symbol=st.symbol,
            exchange=st.exchange,
            feed_identity=st.feed_identity,
            timeframe="5m",
            session_identity=st.session_identity,
            trading_date_ny=st.trading_date_ny,
            timestamp_start_utc=st.bucket_start_utc,
            timestamp_end_utc=st.bucket_end_utc,
            event_timestamp_utc=last_ev.event_timestamp_utc,
            received_timestamp_utc=max_rx,
            source_sequence_id=last_ev.source_sequence_id,
            provenance_metadata_json=prov,
            open=first_ev.open,
            high=max(ev.high for ev in ordered),
            low=min(ev.low for ev in ordered),
            close=last_ev.close,
            volume=sum((ev.volume for ev in ordered), Decimal("0")),
            observed_sub_bars=count,
            quality_state=q_state,
            late_revision_count=st.revisions_applied,
        )
        self.emitted_bars.append(bar)
        return bar

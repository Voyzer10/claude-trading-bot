"""Stage A WebSocket runner with Decimal JSON decoding & continuous injectable lifecycle.

Supports:
- Strict Decimal parsing (`parse_float=Decimal`) and non-finite constant rejection (`NaN`/`Infinity`)
- Continuous `run_session_async()` lifecycle with injectable WS, clock, sleep, and storage
- Auth failure terminal stop, bounded exponential backoff, and 406 cooloff
- Single-runner partition serialization & graceful cancellation / partial-bucket safety
- Live IEX (wss://stream.data.alpaca.markets/v2/iex) unconditionally blocked in Stage A-H
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from collections import OrderedDict
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set, Tuple

import aiohttp

from ..us.config import NY_TZ, UTC_TZ
from ..us.exceptions import USCalendarError
from . import FAKEPACA_SYMBOL, FEED_IEX, FEED_TEST, TEST_WS_URL
from .aggregator import (
    FIVE_MINUTES,
    KNOWN_OUT_OF_SESSION_CLASSIFICATIONS,
    VALID_CALENDAR_VERIFICATION_STATUSES,
    AggregatedBar5m,
    BarAggregationError,
    BarAggregator5m,
    IncomingBarEvent,
    _append_bounded_fifo,
)
from .config import ShadowConfigError, ShadowDataCredential, ShadowRuntimeConfig, resolve_symbol_exchange, validate_stream_target
from .health import FeedHealthMonitor, HealthEvent, StreamStatus
from .storage import (
    ShadowStorageWriter,
    StorageCapExceededError,
    StorageConflictError,
    StorageLockError,
    StorageReserveBreachError,
)

_RUNNER_LOCK = threading.Lock()
_ACTIVE_RUNNER_ROOTS: Set[str] = set()

# R5-01 / R5-02 bounded retention constants (FIFO eviction; exact aggregate counts preserved)
MAX_HEALTH_DIAGNOSTIC_EVENTS: int = 2000
MAX_COMMITTED_BAR_LEDGER_ENTRIES: int = 4096
MAX_FLUSH_REJECTION_DETAIL_RECORDS: int = 100
_FORBIDDEN_DIAGNOSTIC_KEYS = frozenset(
    {
        "raw_payload",
        "payload",
        "ws_frame",
        "secret",
        "secret_key",
        "key_id",
        "api_key",
        "authorization",
        "token",
        "password",
    }
)


def _sanitize_diagnostic_details(details: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Strip raw payloads/credentials and bound string sizes in diagnostic event details."""
    if not details:
        return {}
    clean: Dict[str, Any] = {}
    for k, v in details.items():
        lk = str(k).strip().lower()
        if lk in _FORBIDDEN_DIAGNOSTIC_KEYS:
            if "payload" in lk or "frame" in lk:
                continue
            clean[str(k)] = "[REDACTED]"
            continue
        if isinstance(v, str) and len(v) > 256:
            clean[str(k)] = v[:256] + "..."
        else:
            clean[str(k)] = v
    return clean


def _reject_non_finite_constant(token: str) -> Any:
    raise BarAggregationError(f"Non-finite JSON constant forbidden: {token!r}")


class OutOfRegularSessionFlushError(BarAggregationError):
    """Raised fail-closed when a storage batch contains out-of-session, forged, or unprovenanced bars."""


def parse_alpaca_ws_json(raw_payload: str | bytes) -> Any:
    """Decode Alpaca WebSocket JSON preserving decimals strictly as Decimal (never float)."""
    try:
        text = raw_payload.decode("utf-8") if isinstance(raw_payload, (bytes, bytearray)) else str(raw_payload)
        return json.loads(
            text,
            parse_float=Decimal,
            parse_constant=_reject_non_finite_constant,
        )
    except BarAggregationError:
        raise
    except Exception as exc:
        raise BarAggregationError(f"Malformed WebSocket JSON frame: {exc}") from exc


@dataclass(frozen=True)
class SmokeRunResult:
    ws_url: str
    feed: str
    connected: bool
    authenticated: bool
    subscribed: bool
    auth_error_code: Optional[int]
    auth_error_message: Optional[str]
    frames_received: int
    bars_decoded: int
    decoded_symbols: Tuple[str, ...] = field(default_factory=tuple)
    raw_messages_sample: Tuple[Any, ...] = field(default_factory=tuple)
    bars_accepted: int = 0
    bars_rejected_out_of_session: int = 0


@dataclass(frozen=True)
class SessionRunReport:
    """Session summary separating wire-decoded bars from RTH-accepted, rejected, and persisted bars."""

    ws_url: str
    feed: str
    connected_sessions: int
    authenticated: bool
    subscribed: bool
    reconnect_count: int
    frames_received: int
    bars_decoded: int
    malformed_frames_ignored: int
    closed_ready_bars_count: int
    flushed_storage_batches: int
    incomplete_bars_on_shutdown: Tuple[AggregatedBar5m, ...]
    halted_reason: Optional[str]
    final_health_status: StreamStatus
    bars_accepted: int = 0
    bars_rejected_out_of_session: int = 0
    bars_rejected_invalid: int = 0
    bars_persisted: int = 0
    rth_policy_enforced: bool = True
    health_events_total: int = 0
    health_events_evicted: int = 0
    committed_months: Tuple[str, ...] = field(default_factory=tuple)
    uncommitted_months: Tuple[str, ...] = field(default_factory=tuple)


def _count_invalid_bar_candidates(raw_payload: str | bytes) -> int:
    try:
        parsed = parse_alpaca_ws_json(raw_payload)
    except BarAggregationError:
        return 1
    items = parsed if isinstance(parsed, list) else [parsed]
    bar_items = sum(1 for item in items if isinstance(item, dict) and item.get("T") in ("b", "u"))
    return max(1, bar_items)


class AlpacaStreamRunner:
    """Bounded async WebSocket runner supporting injectable lifecycle tests and FAKEPACA smoke checks."""

    def __init__(
        self,
        *,
        runtime_config: ShadowRuntimeConfig,
        aggregator: Optional[BarAggregator5m] = None,
        health: Optional[FeedHealthMonitor] = None,
    ) -> None:
        self.runtime_config = runtime_config
        feed = str(getattr(runtime_config, "feed", "") or "")
        if feed not in (FEED_IEX, FEED_TEST):
            raise ShadowConfigError(f"Unsupported feed identity (fail closed): {feed!r}")
        validate_stream_target(
            ws_url=runtime_config.ws_url,
            feed=feed,
            symbols=runtime_config.symbols,
            live_ingestion_enabled=runtime_config.live_ingestion_enabled,
            live_activation_approval_id=runtime_config.live_activation_approval_id,
            t_shadow_start_utc=runtime_config.t_shadow_start_utc,
        )
        if aggregator is None:
            if feed == FEED_IEX:
                self.aggregator = BarAggregator5m(regular_session_only=True)
            else:
                # FEED_TEST strictly isolated to v2/test & FAKEPACA; non-RTH smoke decoding permitted test-only
                self.aggregator = BarAggregator5m(regular_session_only=False)
        else:
            if not isinstance(aggregator, BarAggregator5m):
                raise ShadowConfigError(f"Invalid aggregator type: {type(aggregator).__name__}")
            if feed == FEED_IEX and not bool(aggregator.regular_session_only):
                raise ShadowConfigError(
                    "Production FEED_IEX runner strictly requires BarAggregator5m(regular_session_only=True); "
                    "injected aggregator with regular_session_only=False rejected"
                )
            self.aggregator = aggregator

        self.rth_policy_enforced: bool = bool(self.aggregator.regular_session_only)
        # Observability ownership: runner owns cumulative decoded/accepted/rejected/persisted session telemetry
        self.bars_decoded: int = 0
        self.bars_accepted: int = 0
        self.bars_rejected_out_of_session: int = 0
        self.bars_rejected_invalid: int = 0
        self.bars_persisted: int = 0
        self.out_of_session_counts_by_category: Dict[str, int] = {
            cat: 0 for cat in KNOWN_OUT_OF_SESSION_CLASSIFICATIONS
        }
        self._committed_bar_ledger: OrderedDict[Tuple[str, str, str, str, datetime, str], str] = OrderedDict()
        self.last_flush_disposition: Optional[Dict[str, Any]] = None

        self.health = health or FeedHealthMonitor(
            feed_identity=feed,
            locked_symbols=runtime_config.symbols,
        )
        self._attach_bounded_health_monitor(self.health)
        self.health.record_event(
            "RTH_POLICY_CONFIGURED",
            "INFO",
            f"Runner RTH policy initialized for feed={feed!r} with regular_session_only={self.aggregator.regular_session_only}",
            details={
                "feed": feed,
                "regular_session_only": self.aggregator.regular_session_only,
                "rth_policy_enforced": self.rth_policy_enforced,
            },
        )

    def _attach_bounded_health_monitor(self, health_obj: FeedHealthMonitor) -> None:
        """Enforce MAX_HEALTH_DIAGNOSTIC_EVENTS FIFO cap and credential/payload scrubbing without editing health.py."""
        if not hasattr(health_obj, "events_total"):
            setattr(health_obj, "events_total", len(health_obj.events))
        if not hasattr(health_obj, "events_evicted"):
            setattr(health_obj, "events_evicted", 0)
        if len(health_obj.events) > MAX_HEALTH_DIAGNOSTIC_EVENTS:
            overflow = len(health_obj.events) - MAX_HEALTH_DIAGNOSTIC_EVENTS
            del health_obj.events[:overflow]
            health_obj.events_evicted = int(health_obj.events_evicted) + overflow  # type: ignore[attr-defined]

        if getattr(health_obj, "_v315_bounded_wrapped", False):
            return

        def _bounded_record_event(
            event_kind: str,
            severity: str,
            message: str,
            *,
            details: Optional[Dict[str, Any]] = None,
        ) -> HealthEvent:
            safe_msg = str(message)[:512]
            clean_details = _sanitize_diagnostic_details(details)
            now = health_obj._now_fn().astimezone(timezone.utc)
            ev = HealthEvent(
                event_ts_utc=now,
                received_ts_utc=now,
                feed_identity=health_obj.feed_identity,
                event_kind=event_kind,
                severity=severity,
                message=safe_msg,
                details=clean_details,
            )
            evicted = _append_bounded_fifo(health_obj.events, ev, MAX_HEALTH_DIAGNOSTIC_EVENTS)
            health_obj.events_total = int(getattr(health_obj, "events_total", len(health_obj.events))) + 1  # type: ignore[attr-defined]
            if evicted:
                health_obj.events_evicted = int(getattr(health_obj, "events_evicted", 0)) + evicted  # type: ignore[attr-defined]
            return ev

        health_obj.record_event = _bounded_record_event  # type: ignore[method-assign]
        setattr(health_obj, "_v315_bounded_wrapped", True)

    @property
    def health_events_total(self) -> int:
        return int(getattr(self.health, "events_total", len(self.health.events)))

    @property
    def health_events_evicted(self) -> int:
        return int(getattr(self.health, "events_evicted", 0))

    def _assert_runtime_rth_policy(self) -> None:
        feed = str(getattr(self.runtime_config, "feed", "") or "")
        if feed not in (FEED_IEX, FEED_TEST):
            raise ShadowConfigError(f"Unsupported runtime feed identity (fail closed): {feed!r}")
        if feed == FEED_IEX and not bool(getattr(self.aggregator, "regular_session_only", False)):
            raise ShadowConfigError(
                "Runtime RTH policy violation: FEED_IEX cannot operate with regular_session_only=False"
            )

    def _validate_calendar_for_timestamp(
        self,
        ts_utc: datetime,
        *,
        symbols: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Validate verified exchange calendar coverage for ts_utc & symbols using aggregator API."""
        return self.aggregator.assert_live_startup_coverage(
            ts_utc,
            symbols=symbols if symbols is not None else self.runtime_config.symbols,
        )

    def _check_calendar_or_record_block(
        self,
        ts_utc: datetime,
        *,
        symbols: Optional[Sequence[str]] = None,
        phase: str = "session",
    ) -> Optional[Dict[str, Any]]:
        """Validate calendar coverage; record CRITICAL audit event and return None on expected calendar failure."""
        target_syms = tuple(symbols) if symbols is not None else self.runtime_config.symbols
        try:
            return self._validate_calendar_for_timestamp(ts_utc, symbols=target_syms)
        except (USCalendarError, BarAggregationError, ShadowConfigError) as exc:
            self.health.record_event(
                "CALENDAR_COVERAGE_BLOCKED",
                "CRITICAL",
                f"Blocked during {phase} due to unverified/missing calendar coverage: {exc}",
                details={
                    "feed": self.runtime_config.feed,
                    "symbols": list(target_syms),
                    "phase": phase,
                    "timestamp_utc": ts_utc.astimezone(timezone.utc).isoformat() if ts_utc.tzinfo else repr(ts_utc),
                },
            )
            return None

    def handle_json_payload(self, raw_payload: str | bytes, *, receive_ts_utc: Optional[datetime] = None) -> Dict[str, Any]:
        """Decode and process one WebSocket JSON payload cleanly using parse_float=Decimal."""
        self._assert_runtime_rth_policy()
        rx = (receive_ts_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        decoded = parse_alpaca_ws_json(raw_payload)
        items = decoded if isinstance(decoded, list) else [decoded]

        # Pre-validate all bar items in the batch BEFORE mutating aggregator state or counters
        staged_bars: List[IncomingBarEvent] = []
        for idx, item in enumerate(items):
            if isinstance(item, dict) and item.get("T") in ("b", "u"):
                ev = IncomingBarEvent.from_alpaca_ws_dict(
                    item,
                    feed_identity=self.runtime_config.feed,
                    received_timestamp_utc=rx,
                    sequence_id=f"{item.get('T')}:{idx}:{rx.timestamp():.6f}",
                )
                # R3-01 (4.C): Validate incoming bar's actual UTC session date BEFORE touching aggregator state
                self._validate_calendar_for_timestamp(ev.event_timestamp_utc, symbols=(ev.symbol,))
                staged_bars.append(ev)

        summary: Dict[str, Any] = {
            "connected": False,
            "authenticated": False,
            "subscribed": False,
            "errors": [],
            "disconnect_delay": None,
            "bars_decoded": 0,
            "bars_accepted": 0,
            "bars_rejected_out_of_session": 0,
            "bars_rejected_invalid": 0,
            "decoded_symbols": [],
            "events": [],
            "out_of_session_events": [],
        }
        bar_cursor = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            t_code = item.get("T")
            if t_code == "success":
                msg = str(item.get("msg") or "")
                if msg == "connected":
                    self.health.on_connected()
                    summary["connected"] = True
                elif msg == "authenticated":
                    self.health.on_authenticated()
                    summary["authenticated"] = True
            elif t_code == "subscription":
                bars_list = tuple(str(s).upper() for s in (item.get("bars") or []))
                if bars_list:
                    self.health.assert_subscription_invariant(
                        feed_identity=self.runtime_config.feed, symbols=bars_list
                    )
                self.health.on_active()
                summary["subscribed"] = True
            elif t_code == "error":
                code = int(item.get("code") or 0)
                msg = str(item.get("msg") or "")
                summary["errors"].append({"code": code, "msg": msg})
                if code in (401, 402, 403):
                    self.health.on_auth_failure(code, msg)
                elif code == 406:
                    summary["disconnect_delay"] = self.health.on_disconnect(msg, error_code=406)
                else:
                    self.health.record_event("STREAM_ERROR", "WARN", f"WS error {code}: {msg}", details={"code": code})
            elif t_code in ("b", "u"):
                ev = staged_bars[bar_cursor]
                bar_cursor += 1
                self.health.check_clock_skew(ev.event_timestamp_utc, ev.received_timestamp_utc)
                disp = self.aggregator.ingest_event(ev)
                summary["bars_decoded"] += 1
                summary["decoded_symbols"].append(ev.symbol)
                summary["events"].append(disp)
                if disp["status"] == "ACCEPTED":
                    summary["bars_accepted"] += 1
                elif disp["status"] == "OUT_OF_REGULAR_SESSION":
                    summary["bars_rejected_out_of_session"] += 1
                    summary["out_of_session_events"].append(disp)
                    cls_key = str(disp.get("session_classification") or "OUTSIDE_VERIFIED_SESSION")
                    if cls_key not in self.out_of_session_counts_by_category:
                        cls_key = "OUTSIDE_VERIFIED_SESSION"
                    self.out_of_session_counts_by_category[cls_key] += 1
                    self.health.record_event(
                        "OUT_OF_REGULAR_SESSION",
                        "INFO",
                        f"Excluded {ev.symbol} out-of-session bar ({cls_key})",
                        details={
                            "symbol": ev.symbol,
                            "exchange": ev.exchange,
                            "classification": cls_key,
                            "session_identity": disp["session_identity"],
                            "event_timestamp_utc": ev.event_timestamp_utc.isoformat(),
                        },
                    )
                elif disp["status"].startswith("DUPLICATE"):
                    self.health.on_duplicates_suppressed(1)

        self.bars_decoded += summary["bars_decoded"]
        self.bars_accepted += summary["bars_accepted"]
        self.bars_rejected_out_of_session += summary["bars_rejected_out_of_session"]
        return summary

    def _verify_bar_for_storage(self, bar: AggregatedBar5m) -> str:
        """Independently verify all 8 RTH, exchange-date, interval, and provenance invariants before storage."""
        for attr_name in ("timestamp_start_utc", "timestamp_end_utc", "event_timestamp_utc", "received_timestamp_utc"):
            ts_val = getattr(bar, attr_name, None)
            if not isinstance(ts_val, datetime) or ts_val.tzinfo is None or ts_val.utcoffset() is None:
                raise OutOfRegularSessionFlushError(
                    f"OUT_OF_REGULAR_SESSION:OUTSIDE_VERIFIED_SESSION: {bar.symbol} missing tz-aware {attr_name}"
                )

        start_utc = bar.timestamp_start_utc.astimezone(UTC_TZ)
        end_utc = bar.timestamp_end_utc.astimezone(UTC_TZ)
        ev_utc = bar.event_timestamp_utc.astimezone(UTC_TZ)
        if (end_utc - start_utc) != FIVE_MINUTES or start_utc.second != 0 or start_utc.microsecond != 0 or (start_utc.minute % 5 != 0):
            raise OutOfRegularSessionFlushError(
                f"OUT_OF_REGULAR_SESSION:OUTSIDE_VERIFIED_SESSION: invalid 5m interval [{start_utc.isoformat()}, {end_utc.isoformat()})"
            )
        if not (start_utc <= ev_utc < end_utc):
            raise OutOfRegularSessionFlushError(
                f"OUT_OF_REGULAR_SESSION:OUTSIDE_VERIFIED_SESSION: event_timestamp_utc {ev_utc.isoformat()} outside [{start_utc.isoformat()}, {end_utc.isoformat()})"
            )

        expected_exchange = resolve_symbol_exchange(bar.symbol)
        if str(bar.exchange or "").strip().upper() != expected_exchange:
            raise OutOfRegularSessionFlushError(
                f"Exchange mismatch for {bar.symbol}: bar={bar.exchange!r}, expected={expected_exchange!r}"
            )
        if bar.feed_identity != self.runtime_config.feed:
            raise OutOfRegularSessionFlushError(
                f"Feed mismatch on storage flush for {bar.symbol}: bar={bar.feed_identity!r}, expected={self.runtime_config.feed!r}"
            )

        start_ny = start_utc.astimezone(NY_TZ)
        end_ny = end_utc.astimezone(NY_TZ)
        ny_day = start_ny.date()
        end_ny_day = (end_utc - timedelta(microseconds=1)).astimezone(NY_TZ).date()
        if bar.trading_date_ny != ny_day or end_ny_day != ny_day:
            raise OutOfRegularSessionFlushError(
                f"OUT_OF_REGULAR_SESSION:OUTSIDE_VERIFIED_SESSION: trading_date_ny mismatch ({bar.trading_date_ny} vs {ny_day}/{end_ny_day})"
            )

        # Query verified calendar & schedule independently (raises USCalendarError on unverified year/exchange)
        self._validate_calendar_for_timestamp(start_utc, symbols=(bar.symbol,))
        binding = self.aggregator.binding_for_exchange(expected_exchange)
        binding.assert_covers_date(ny_day)
        ext = binding.calendar.extended_hours_bounds(ny_day, require_verified=True)

        if not bar.session_identity or bar.session_identity != "REGULAR":
            raise OutOfRegularSessionFlushError(
                f"OUT_OF_REGULAR_SESSION:{bar.session_identity or 'MISSING'}: missing or non-REGULAR session_identity={bar.session_identity!r}"
            )

        if ext is None:
            cls_name = "HOLIDAY" if ny_day in binding.calendar.holidays else "CLOSED"
            raise OutOfRegularSessionFlushError(
                f"OUT_OF_REGULAR_SESSION:{cls_name}: {bar.symbol} {start_utc.isoformat()} on non-trading day {ny_day}"
            )

        _, reg_open, reg_close, _ = ext
        actual_start_session = binding.calendar.classify_session(start_utc, require_verified=True)
        actual_ev_session = binding.calendar.classify_session(ev_utc, require_verified=True)
        if actual_start_session != "REGULAR" or actual_ev_session != "REGULAR":
            bad_cls = actual_start_session if actual_start_session != "REGULAR" else actual_ev_session
            raise OutOfRegularSessionFlushError(
                f"OUT_OF_REGULAR_SESSION:{bad_cls}: bar for {bar.symbol} at {start_ny.isoformat()} failed schedule verification (claims REGULAR)"
            )

        if start_ny < reg_open or end_ny > reg_close:
            raise OutOfRegularSessionFlushError(
                f"OUT_OF_REGULAR_SESSION:OUTSIDE_VERIFIED_SESSION: 5m interval [{start_ny.isoformat()}, {end_ny.isoformat()}) exceeds RTH [{reg_open.isoformat()}, {reg_close.isoformat()})"
            )

        # Verify provenance JSON & SHA-256 fingerprint consistency
        raw_prov = getattr(bar, "provenance_metadata_json", None)
        if not isinstance(raw_prov, str) or not raw_prov.strip():
            raise OutOfRegularSessionFlushError(f"Missing provenance_metadata_json for {bar.symbol} on {ny_day}")
        try:
            meta = json.loads(raw_prov)
        except Exception as exc:
            raise OutOfRegularSessionFlushError(f"Invalid provenance_metadata_json for {bar.symbol}: {exc}") from exc
        if not isinstance(meta, dict):
            raise OutOfRegularSessionFlushError(f"Invalid provenance structure for {bar.symbol}")

        expected_prov = self.aggregator.calendar_provenance(expected_exchange, ny_day)
        if (
            meta.get("calendar_id") != expected_prov["calendar_id"]
            or meta.get("calendar_version") != expected_prov["calendar_version"]
            or meta.get("calendar_verification_status") != expected_prov["calendar_verification_status"]
            or meta.get("calendar_verification_status") not in VALID_CALENDAR_VERIFICATION_STATUSES
            or meta.get("session_rules_version") != expected_prov["session_rules_version"]
            or meta.get("calendar_fingerprint_sha256") != expected_prov["calendar_fingerprint_sha256"]
        ):
            raise OutOfRegularSessionFlushError(
                f"Calendar provenance/fingerprint mismatch or missing provenance for {bar.symbol} on {ny_day}"
            )

        return start_utc.strftime("%Y-%m")

    @staticmethod
    def _storage_writer_identity(storage_writer: Any) -> str:
        if hasattr(storage_writer, "resolved_root"):
            return f"root:{storage_writer.resolved_root}"
        return f"obj:{id(storage_writer)}"

    def _record_committed_bars_and_count_new(
        self,
        *,
        writer_id: str,
        feed_subdir: str,
        year_month: str,
        batch: Sequence[AggregatedBar5m],
    ) -> int:
        """Track newly committed bars within bounded LRU/FIFO memory to prevent retry double-crediting."""
        newly_credited = 0
        for bar in batch:
            ckey = (
                writer_id,
                feed_subdir,
                year_month,
                bar.symbol,
                bar.timestamp_start_utc.astimezone(UTC_TZ),
                bar.feed_identity,
            )
            digest = hashlib.sha256(
                f"{bar.open}|{bar.high}|{bar.low}|{bar.close}|{bar.volume}|{bar.observed_sub_bars}|{bar.quality_state}".encode("utf-8")
            ).hexdigest()[:16]
            if ckey not in self._committed_bar_ledger:
                newly_credited += 1
                if len(self._committed_bar_ledger) >= MAX_COMMITTED_BAR_LEDGER_ENTRIES:
                    self._committed_bar_ledger.popitem(last=False)
            else:
                self._committed_bar_ledger.move_to_end(ckey)
            self._committed_bar_ledger[ckey] = digest
        return newly_credited

    def _flush_ready_bars_to_storage(
        self,
        *,
        storage_writer: ShadowStorageWriter,
        bars: Sequence[AggregatedBar5m],
    ) -> int:
        self._assert_runtime_rth_policy()
        if not bars:
            self.last_flush_disposition = {
                "status": "EMPTY_NOOP",
                "accepted_count": 0,
                "rejected_count": 0,
                "committed_months": [],
                "uncommitted_months": [],
                "failed_months": [],
                "committed_bars_count": 0,
                "uncommitted_bars_count": 0,
                "newly_credited_bars_count": 0,
                "bars_persisted": 0,
                "committed_batches_delta": 0,
                "rejected": [],
            }
            return 0

        accepted: List[Tuple[str, AggregatedBar5m]] = []
        rejected: List[Dict[str, Any]] = []
        first_cal_err: Optional[USCalendarError] = None
        first_other_err: Optional[Exception] = None

        for idx, bar in enumerate(bars):
            try:
                ym = self._verify_bar_for_storage(bar)
                accepted.append((ym, bar))
            except USCalendarError as exc:
                if first_cal_err is None:
                    first_cal_err = exc
                if len(rejected) < MAX_FLUSH_REJECTION_DETAIL_RECORDS:
                    rejected.append({"index": idx, "symbol": getattr(bar, "symbol", "?"), "disposition": "CALENDAR_COVERAGE_UNVERIFIED", "reason": str(exc)[:256]})
            except (OutOfRegularSessionFlushError, BarAggregationError, ShadowConfigError) as exc:
                if first_other_err is None:
                    first_other_err = exc
                if len(rejected) < MAX_FLUSH_REJECTION_DETAIL_RECORDS:
                    rejected.append({"index": idx, "symbol": getattr(bar, "symbol", "?"), "disposition": "OUT_OF_REGULAR_SESSION", "reason": str(exc)[:256]})

        rejected_total = len(bars) - len(accepted)
        if rejected_total > 0:
            self.last_flush_disposition = {
                "status": "REJECTED_OUT_OF_REGULAR_SESSION" if first_cal_err is None else "REJECTED_CALENDAR_COVERAGE_UNVERIFIED",
                "accepted_count": len(accepted),
                "rejected_count": rejected_total,
                "committed_months": [],
                "uncommitted_months": [],
                "failed_months": [],
                "committed_bars_count": 0,
                "uncommitted_bars_count": len(bars),
                "newly_credited_bars_count": 0,
                "bars_persisted": 0,
                "committed_batches_delta": 0,
                "rejected": rejected,
            }
            self.health.record_event(
                "STORAGE_FLUSH_REJECTED",
                "CRITICAL",
                f"Blocked storage batch ({len(accepted)} valid, {rejected_total} rejected before any Parquet write)",
                details={
                    "status": self.last_flush_disposition["status"],
                    "accepted_count": len(accepted),
                    "rejected_count": rejected_total,
                },
            )
            if first_cal_err is not None:
                raise first_cal_err
            assert first_other_err is not None
            if isinstance(first_other_err, OutOfRegularSessionFlushError):
                raise first_other_err
            raise OutOfRegularSessionFlushError(str(first_other_err)) from first_other_err

        grouped: Dict[str, List[AggregatedBar5m]] = {}
        for ym, bar in accepted:
            grouped.setdefault(ym, []).append(bar)
        sorted_batches = sorted(grouped.items())
        writer_id = self._storage_writer_identity(storage_writer)
        feed_subdir = f"bars_{self.runtime_config.feed}_5m"

        flushed = 0
        committed_months: List[str] = []
        committed_bars_count = 0
        bars_persisted_delta = 0

        for idx, (ym, batch) in enumerate(sorted_batches):
            try:
                storage_writer.write_monthly_bars_parquet(
                    year_month=ym,
                    feed_subdir=feed_subdir,
                    bars=batch,
                )
            except Exception as exc:
                remaining_months = [m for m, _ in sorted_batches[idx:]]
                uncommitted_bars_count = sum(len(b) for _, b in sorted_batches[idx:])
                partial_status = "PARTIAL_COMMIT_FAILED" if committed_months else "FAILED"
                self.last_flush_disposition = {
                    "status": partial_status,
                    "accepted_count": len(accepted),
                    "rejected_count": 0,
                    "committed_months": list(committed_months),
                    "uncommitted_months": remaining_months,
                    "failed_months": [ym],
                    "committed_bars_count": committed_bars_count,
                    "uncommitted_bars_count": uncommitted_bars_count,
                    "newly_credited_bars_count": bars_persisted_delta,
                    "bars_persisted": bars_persisted_delta,
                    "committed_batches_delta": flushed,
                    "error_type": type(exc).__name__,
                    "error_message": str(exc)[:256],
                    "rejected": [],
                }
                self.health.record_event(
                    "PARTIAL_STORAGE_FLUSH_FAILED" if committed_months else "STORAGE_FLUSH_FAILED",
                    "CRITICAL",
                    f"Storage flush stopped on {ym} ({partial_status}: committed={committed_months}, uncommitted={remaining_months})",
                    details={
                        "status": partial_status,
                        "committed_months": list(committed_months),
                        "uncommitted_months": remaining_months,
                        "bars_persisted_delta": bars_persisted_delta,
                    },
                )
                raise

            # Immediately credit successful month without crediting uncommitted later months or retry duplicates
            flushed += 1
            committed_months.append(ym)
            committed_bars_count += len(batch)
            newly_credited = self._record_committed_bars_and_count_new(
                writer_id=writer_id,
                feed_subdir=feed_subdir,
                year_month=ym,
                batch=batch,
            )
            self.bars_persisted += newly_credited
            bars_persisted_delta += newly_credited

        self.last_flush_disposition = {
            "status": "ACCEPTED",
            "accepted_count": len(accepted),
            "rejected_count": 0,
            "committed_months": list(committed_months),
            "uncommitted_months": [],
            "failed_months": [],
            "committed_bars_count": committed_bars_count,
            "uncommitted_bars_count": 0,
            "newly_credited_bars_count": bars_persisted_delta,
            "bars_persisted": bars_persisted_delta,
            "committed_batches_delta": flushed,
            "rejected": [],
        }
        return flushed

    async def run_session_async(
        self,
        *,
        ws_factory: Optional[Callable[[str], Any]] = None,
        credential: Optional[ShadowDataCredential] = None,
        storage_writer: Optional[ShadowStorageWriter] = None,
        clock_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        max_reconnect_attempts: int = 3,
        max_frames: Optional[int] = None,
        timeout_seconds: Optional[float] = None,
        stop_event: Optional[asyncio.Event] = None,
        flush_incomplete_on_shutdown: bool = False,
        calendar_recheck_interval_seconds: Optional[float] = 60.0,
    ) -> SessionRunReport:
        """Continuous injectable lifecycle supporting auth, watermarks, reconnect/406, & clean shutdown."""
        self._assert_runtime_rth_policy()
        self.health.record_event(
            "SESSION_RTH_POLICY",
            "INFO",
            f"Session starting for feed={self.runtime_config.feed!r} with regular_session_only={self.aggregator.regular_session_only}",
            details={
                "feed": self.runtime_config.feed,
                "regular_session_only": self.aggregator.regular_session_only,
                "rth_policy_enforced": self.rth_policy_enforced,
            },
        )
        root_key: Optional[str] = None
        if storage_writer is not None:
            root_key = storage_writer._root_key
            with _RUNNER_LOCK:
                if root_key in _ACTIVE_RUNNER_ROOTS:
                    raise StorageLockError(
                        f"Competing AlpacaStreamRunner already active for storage root {storage_writer.resolved_root}"
                    )
                _ACTIVE_RUNNER_ROOTS.add(root_key)

        lock_ctx = storage_writer.acquire_exclusive_process_lock() if storage_writer is not None else nullcontext()
        connected_sessions = 0
        authenticated = False
        subscribed = False
        reconnect_count = 0
        frames_received = 0
        bars_decoded = 0
        bars_accepted = 0
        bars_rejected_out_of_session = 0
        bars_rejected_invalid = 0
        bars_persisted = 0
        malformed_frames = 0
        closed_ready_count = 0
        flushed_batches = 0
        halted_reason: Optional[str] = None
        active_ws: Any = None
        incomplete_bars: Tuple[AggregatedBar5m, ...] = ()
        session_committed_months: List[str] = []
        session_uncommitted_months: List[str] = []

        try:
            with lock_ctx:
                loop_time = asyncio.get_running_loop().time
                deadline = (loop_time() + float(timeout_seconds)) if timeout_seconds is not None else None
                recheck_iv: Optional[float] = (
                    float(calendar_recheck_interval_seconds)
                    if calendar_recheck_interval_seconds is not None and float(calendar_recheck_interval_seconds) > 0
                    else None
                )

                while True:
                    if stop_event is not None and stop_event.is_set():
                        halted_reason = halted_reason or "STOP_EVENT"
                        break
                    if max_frames is not None and frames_received >= max_frames:
                        break
                    if deadline is not None and loop_time() >= deadline:
                        halted_reason = halted_reason or "TIMEOUT"
                        break

                    # R3-01 (4.A & 4.B): Enforce verified calendar coverage BEFORE initial connect & EVERY reconnect
                    connect_ts = clock_fn()
                    if self._check_calendar_or_record_block(connect_ts, phase="connect_or_reconnect") is None:
                        halted_reason = "CALENDAR_COVERAGE_UNVERIFIED"
                        break
                    last_validated_ny_day = connect_ts.astimezone(NY_TZ).date()

                    if ws_factory is not None:
                        ws_cm = ws_factory(self.runtime_config.ws_url)
                        session_cm = nullcontext()
                    else:
                        if self.runtime_config.feed != FEED_TEST or self.runtime_config.ws_url != TEST_WS_URL:
                            raise ShadowConfigError("Built-in WebSocket runner supports only FEED_TEST unless mocked ws_factory")
                        session_cm = aiohttp.ClientSession()

                    try:
                        async with session_cm as http_sess:
                            if ws_factory is None:
                                ws_timeout = aiohttp.ClientWSTimeout(ws_receive=timeout_seconds or 15.0, ws_close=5.0)
                                ws_cm = http_sess.ws_connect(TEST_WS_URL, timeout=ws_timeout, heartbeat=20.0)
                            async with ws_cm as ws:
                                active_ws = ws
                                connected_sessions += 1
                                sent_auth = False
                                sent_sub = False
                                disconnected_for_retry = False
                                disconnect_delay = 0.0

                                while True:
                                    if stop_event is not None and stop_event.is_set():
                                        halted_reason = "STOP_EVENT"
                                        break
                                    if max_frames is not None and frames_received >= max_frames:
                                        break
                                    recv_timeout: Optional[float] = recheck_iv
                                    if deadline is not None:
                                        rem = deadline - loop_time()
                                        if rem <= 0:
                                            halted_reason = "TIMEOUT"
                                            break
                                        recv_timeout = rem if recv_timeout is None else min(rem, recv_timeout)
                                    try:
                                        msg = (
                                            await asyncio.wait_for(ws.receive(), timeout=recv_timeout)
                                            if recv_timeout is not None
                                            else await ws.receive()
                                        )
                                    except asyncio.TimeoutError:
                                        if deadline is not None and loop_time() >= deadline:
                                            halted_reason = "TIMEOUT"
                                            break
                                        # R3-01 (4.D): Periodic in-session clock/year-boundary revalidation when idle
                                        tick_ts = clock_fn()
                                        if self._check_calendar_or_record_block(tick_ts, phase="periodic_recheck") is None:
                                            halted_reason = "CALENDAR_COVERAGE_UNVERIFIED"
                                            self.aggregator.mark_all_open_interrupted()
                                            break
                                        last_validated_ny_day = tick_ts.astimezone(NY_TZ).date()
                                        continue

                                    if isinstance(msg, (str, bytes)):
                                        m_type = aiohttp.WSMsgType.TEXT
                                        m_data = msg
                                    elif hasattr(msg, "type"):
                                        m_type = msg.type
                                        m_data = getattr(msg, "data", None)
                                    else:
                                        continue

                                    if m_type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                        if stop_event is not None and stop_event.is_set():
                                            halted_reason = "STOP_EVENT"
                                            break
                                        self.aggregator.mark_all_open_interrupted()
                                        disconnect_delay = self.health.on_disconnect(f"ws_close:{m_type}")
                                        disconnected_for_retry = True
                                        break

                                    # R3-01 (4.D): Detect date/year transition on ANY active connection activity before processing
                                    rx_now = clock_fn()
                                    cur_ny_day = rx_now.astimezone(NY_TZ).date()
                                    if cur_ny_day != last_validated_ny_day:
                                        if self._check_calendar_or_record_block(rx_now, phase="date_transition") is None:
                                            halted_reason = "CALENDAR_COVERAGE_UNVERIFIED"
                                            self.aggregator.mark_all_open_interrupted()
                                            break
                                        last_validated_ny_day = cur_ny_day

                                    if m_type != aiohttp.WSMsgType.TEXT:
                                        continue

                                    frames_received += 1
                                    try:
                                        res = self.handle_json_payload(m_data, receive_ts_utc=rx_now)
                                    except USCalendarError as exc:
                                        self.health.record_event(
                                            "CALENDAR_COVERAGE_BLOCKED",
                                            "CRITICAL",
                                            f"Halted on bar frame failing verified calendar coverage: {exc}",
                                            details={"feed": self.runtime_config.feed},
                                        )
                                        self.aggregator.mark_all_open_interrupted()
                                        halted_reason = "CALENDAR_COVERAGE_UNVERIFIED"
                                        break
                                    except BarAggregationError as exc:
                                        if "calendar" in str(exc).lower() or "exchange" in str(exc).lower():
                                            self.health.record_event(
                                                "CALENDAR_COVERAGE_BLOCKED",
                                                "CRITICAL",
                                                f"Halted on missing/mismatched exchange calendar: {exc}",
                                                details={"feed": self.runtime_config.feed},
                                            )
                                            self.aggregator.mark_all_open_interrupted()
                                            halted_reason = "CALENDAR_COVERAGE_UNVERIFIED"
                                            break
                                        malformed_frames += 1
                                        bars_rejected_invalid += _count_invalid_bar_candidates(m_data)
                                        self.bars_rejected_invalid += _count_invalid_bar_candidates(m_data)
                                        self.health.record_event(
                                            "MALFORMED_FRAME_DROPPED",
                                            "WARN",
                                            f"Dropped invalid frame safely ({type(exc).__name__})",
                                            details={"error_type": type(exc).__name__},
                                        )
                                        continue

                                    bars_decoded += res["bars_decoded"]
                                    bars_accepted += res["bars_accepted"]
                                    bars_rejected_out_of_session += res["bars_rejected_out_of_session"]
                                    if res["connected"] and not sent_auth:
                                        sent_auth = True
                                        auth_msg = (
                                            credential.ws_auth_payload()
                                            if credential is not None
                                            else {"action": "auth", "key": "UNCONFIGURED_SMOKE_TEST", "secret": "NONE"}
                                        )
                                        await ws.send_json(auth_msg)
                                    if res["authenticated"] and not sent_sub:
                                        authenticated = True
                                        sent_sub = True
                                        await ws.send_json({"action": "subscribe", "bars": list(self.runtime_config.symbols)})
                                    if res["subscribed"]:
                                        subscribed = True

                                    if res["errors"]:
                                        err = res["errors"][0]
                                        code = int(err["code"])
                                        if code in (401, 402, 403):
                                            halted_reason = f"AUTH_FAILED_{code}"
                                            break
                                        if code == 406:
                                            self.aggregator.mark_all_open_interrupted()
                                            disconnect_delay = float(res.get("disconnect_delay") or 10.0)
                                            disconnected_for_retry = True
                                            break

                                    wm_now = clock_fn()
                                    if wm_now.astimezone(NY_TZ).date() != last_validated_ny_day:
                                        if self._check_calendar_or_record_block(wm_now, phase="watermark_transition") is None:
                                            halted_reason = "CALENDAR_COVERAGE_UNVERIFIED"
                                            self.aggregator.mark_all_open_interrupted()
                                            break
                                        last_validated_ny_day = wm_now.astimezone(NY_TZ).date()

                                    ready = self.aggregator.close_ready_buckets(wm_now)
                                    if ready:
                                        closed_ready_count += len(ready)
                                        if storage_writer is not None:
                                            before_persisted = self.bars_persisted
                                            try:
                                                flushed_batches += self._flush_ready_bars_to_storage(
                                                    storage_writer=storage_writer, bars=ready
                                                )
                                            except (StorageCapExceededError, StorageReserveBreachError, StorageConflictError) as exc:
                                                flushed_batches += int(
                                                    (self.last_flush_disposition or {}).get("committed_batches_delta", 0)
                                                )
                                                self.health.status = StreamStatus.HALTED_RESERVE
                                                self.health.record_event("STORAGE_HALT", "CRITICAL", str(exc))
                                                halted_reason = type(exc).__name__
                                                break
                                            except OutOfRegularSessionFlushError as exc:
                                                self.health.record_event(
                                                    "OUT_OF_REGULAR_SESSION_FLUSH_BLOCKED", "CRITICAL", str(exc)
                                                )
                                                halted_reason = "OUT_OF_REGULAR_SESSION_BLOCKED"
                                                break
                                            except (USCalendarError, BarAggregationError) as exc:
                                                self.health.record_event("CALENDAR_COVERAGE_BLOCKED", "CRITICAL", str(exc))
                                                halted_reason = "CALENDAR_COVERAGE_UNVERIFIED"
                                                break
                                            finally:
                                                bars_persisted += (self.bars_persisted - before_persisted)
                                                disp_f = self.last_flush_disposition or {}
                                                for m in disp_f.get("committed_months", []):
                                                    if m in session_uncommitted_months:
                                                        session_uncommitted_months.remove(m)
                                                    if m not in session_committed_months and len(session_committed_months) < 128:
                                                        session_committed_months.append(m)
                                                for m in disp_f.get("uncommitted_months", []):
                                                    if m not in session_uncommitted_months and len(session_uncommitted_months) < 128:
                                                        session_uncommitted_months.append(m)

                                active_ws = None
                                if halted_reason or (max_frames is not None and frames_received >= max_frames):
                                    break
                                if disconnected_for_retry:
                                    if reconnect_count >= max_reconnect_attempts:
                                        halted_reason = "MAX_RECONNECTS_EXCEEDED"
                                        break
                                    reconnect_count += 1
                                    await sleep_fn(disconnect_delay)
                                    continue
                                break
                    finally:
                        active_ws = None
        except asyncio.CancelledError:
            halted_reason = "CANCELLED"
            if active_ws is not None:
                try:
                    await active_ws.close()
                except Exception:
                    pass
            # Never lose clean partial-bar state metadata on cancellation; preserve incomplete quality tags!
            self.aggregator.mark_all_open_interrupted()
            incomplete_bars = tuple(self.aggregator.flush_all_remaining())
            raise
        finally:
            if not incomplete_bars:
                incomplete_bars = tuple(self.aggregator.flush_all_remaining())
            # Only persist verified partial bars if caller explicitly asks and shutdown was NOT halted by calendar failure
            if (
                flush_incomplete_on_shutdown
                and halted_reason not in ("CALENDAR_COVERAGE_UNVERIFIED", "OUT_OF_REGULAR_SESSION_BLOCKED", "CANCELLED")
                and incomplete_bars
                and storage_writer is not None
            ):
                before_shutdown_p = self.bars_persisted
                try:
                    flushed_batches += self._flush_ready_bars_to_storage(
                        storage_writer=storage_writer, bars=incomplete_bars
                    )
                except (StorageCapExceededError, StorageReserveBreachError):
                    flushed_batches += int((self.last_flush_disposition or {}).get("committed_batches_delta", 0))
                    self.health.status = StreamStatus.HALTED_RESERVE
                except OutOfRegularSessionFlushError as exc:
                    self.health.record_event("OUT_OF_REGULAR_SESSION_FLUSH_BLOCKED", "CRITICAL", str(exc))
                    halted_reason = "OUT_OF_REGULAR_SESSION_BLOCKED"
                except (USCalendarError, BarAggregationError) as exc:
                    self.health.record_event("CALENDAR_COVERAGE_BLOCKED", "CRITICAL", str(exc))
                    halted_reason = "CALENDAR_COVERAGE_UNVERIFIED"
                finally:
                    bars_persisted += (self.bars_persisted - before_shutdown_p)
                    disp_s = self.last_flush_disposition or {}
                    for m in disp_s.get("committed_months", []):
                        if m in session_uncommitted_months:
                            session_uncommitted_months.remove(m)
                        if m not in session_committed_months and len(session_committed_months) < 128:
                            session_committed_months.append(m)
                    for m in disp_s.get("uncommitted_months", []):
                        if m not in session_uncommitted_months and len(session_uncommitted_months) < 128:
                            session_uncommitted_months.append(m)
            if root_key is not None:
                with _RUNNER_LOCK:
                    _ACTIVE_RUNNER_ROOTS.discard(root_key)

        return SessionRunReport(
            ws_url=self.runtime_config.ws_url,
            feed=self.runtime_config.feed,
            connected_sessions=connected_sessions,
            authenticated=authenticated,
            subscribed=subscribed,
            reconnect_count=reconnect_count,
            frames_received=frames_received,
            bars_decoded=bars_decoded,
            malformed_frames_ignored=malformed_frames,
            closed_ready_bars_count=closed_ready_count,
            flushed_storage_batches=flushed_batches,
            incomplete_bars_on_shutdown=incomplete_bars,
            halted_reason=halted_reason,
            final_health_status=self.health.status,
            bars_accepted=bars_accepted,
            bars_rejected_out_of_session=bars_rejected_out_of_session,
            bars_rejected_invalid=bars_rejected_invalid,
            bars_persisted=bars_persisted,
            rth_policy_enforced=self.rth_policy_enforced,
            health_events_total=self.health_events_total,
            health_events_evicted=self.health_events_evicted,
            committed_months=tuple(session_committed_months),
            uncommitted_months=tuple(session_uncommitted_months),
        )

    async def run_fakepaca_smoke_async(
        self,
        *,
        credential: Optional[ShadowDataCredential] = None,
        max_frames: int = 4,
        timeout_seconds: float = 12.0,
        stop_on_first_bar: bool = False,
    ) -> SmokeRunResult:
        """Connect strictly to wss://stream.data.alpaca.markets/v2/test (FAKEPACA only) & shut down cleanly."""
        if self.runtime_config.feed != FEED_TEST or self.runtime_config.ws_url != TEST_WS_URL:
            raise ShadowConfigError("Smoke runner strictly permits ONLY wss://stream.data.alpaca.markets/v2/test")
        if self.runtime_config.symbols != (FAKEPACA_SYMBOL,):
            raise ShadowConfigError("Smoke runner strictly permits ONLY symbol FAKEPACA")

        connected = False
        authenticated = False
        subscribed = False
        auth_err_code: Optional[int] = None
        auth_err_msg: Optional[str] = None
        frames = 0
        bars_decoded = 0
        bars_accepted = 0
        bars_rejected_out_of_session = 0
        decoded_syms: List[str] = []
        samples: List[Any] = []

        async with aiohttp.ClientSession() as session:
            ws_timeout = aiohttp.ClientWSTimeout(ws_receive=timeout_seconds, ws_close=5.0)
            async with session.ws_connect(TEST_WS_URL, timeout=ws_timeout, heartbeat=20.0) as ws:
                loop_time = asyncio.get_running_loop().time
                deadline = loop_time() + float(timeout_seconds)
                while frames < max_frames:
                    remaining = deadline - loop_time()
                    if remaining <= 0:
                        break
                    try:
                        msg = await asyncio.wait_for(ws.receive(), timeout=remaining)
                    except asyncio.TimeoutError:
                        break
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            self.health.on_disconnect(f"ws_msg_type={msg.type}")
                            break
                        continue
                    frames += 1
                    parsed_raw = parse_alpaca_ws_json(msg.data)
                    if len(samples) < 5:
                        samples.append(parsed_raw)
                    res = self.handle_json_payload(msg.data)
                    bars_decoded += res["bars_decoded"]
                    bars_accepted += res["bars_accepted"]
                    bars_rejected_out_of_session += res["bars_rejected_out_of_session"]
                    decoded_syms.extend(res["decoded_symbols"])
                    if res["connected"] and not connected:
                        connected = True
                        if credential is not None:
                            await ws.send_json(credential.ws_auth_payload())
                        else:
                            await ws.send_json({"action": "auth", "key": "UNCONFIGURED_SMOKE_TEST", "secret": "NONE"})
                    if res["authenticated"] and not authenticated:
                        authenticated = True
                        await ws.send_json({"action": "subscribe", "bars": [FAKEPACA_SYMBOL]})
                    if res["subscribed"]:
                        subscribed = True
                    if res["errors"]:
                        err = res["errors"][0]
                        auth_err_code = err["code"]
                        auth_err_msg = err["msg"]
                        break
                    if stop_on_first_bar and bars_decoded >= 1:
                        break
                await ws.close()

        return SmokeRunResult(
            ws_url=TEST_WS_URL,
            feed=FEED_TEST,
            connected=connected,
            authenticated=authenticated,
            subscribed=subscribed,
            auth_error_code=auth_err_code,
            auth_error_message=auth_err_msg,
            frames_received=frames,
            bars_decoded=bars_decoded,
            decoded_symbols=tuple(decoded_syms),
            raw_messages_sample=tuple(samples),
            bars_accepted=bars_accepted,
            bars_rejected_out_of_session=bars_rejected_out_of_session,
        )

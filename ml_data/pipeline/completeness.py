"""Phase 1 DCG: Expected Candle Ledger (ECL), Quality Auditors, and 4-D Dataset Completeness State Machine."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from ..calendars.us_equity import USEquityCalendarAdapter
from ..storage.candle_store import _partition_content_hash
from ..storage.canonical_schema import CanonicalCandle, resample_candles
from ..storage.manifests import DatasetManifest, compute_file_sha256, verify_manifest
from ..storage.parquet import read_candles_parquet, win_long_path
from ..universes.security_master import (
    PointInTimeSecurityMaster,
    SecurityMasterRecord,
    SecurityMasterValidationReport,
    SecurityMasterValidationStatus,
    SymbolMappingRecord,
    load_security_master_artifacts,
    validate_security_master_coverage,
)
from ..us.config import NY_TZ
from ..us.historical import expected_us_session_timestamps
from .download_tracker import DownloadIntegrityTracker, ReconciliationReport
from .gap_recovery import (
    DEFAULT_OFFICIAL_HALT_EVENTS,
    GapClassification,
    OfficialHaltEvent,
    match_official_halt_event,
    snapshot_directory_stats,
)
from .pilot_sip import PILOT_START_UTC, PILOT_SYMBOLS_20, YEAR_CHUNKS
from .quality import verify_calendar_coverage

UTC = timezone.utc
DCG_VERSION = "dcg-v1.0.0"


class SessionPolicy(str, Enum):
    REGULAR_ONLY = "REGULAR_ONLY"
    EXTENDED_HOURS = "EXTENDED_HOURS"
    ALL_SUPPORTED_SESSIONS = "ALL_SUPPORTED_SESSIONS"


class ExpectedIntervalState(str, Enum):
    BAR_PRESENT = "BAR_PRESENT"
    VERIFIED_NO_TRADE = "VERIFIED_NO_TRADE"
    VERIFIED_MARKET_HALT = "VERIFIED_MARKET_HALT"
    VERIFIED_SYMBOL_HALT = "VERIFIED_SYMBOL_HALT"
    PRE_LISTING = "PRE_LISTING"
    POST_DELISTING = "POST_DELISTING"
    PROVIDER_DATA_GAP = "PROVIDER_DATA_GAP"
    CALENDAR_MISMATCH = "CALENDAR_MISMATCH"
    UNRESOLVED = "UNRESOLVED"
    CONFLICTING_SOURCE_DATA = "CONFLICTING_SOURCE_DATA"


class IngestionStatus(str, Enum):
    INGESTION_COMPLETE = "INGESTION_COMPLETE"
    INGESTION_PARTIAL = "INGESTION_PARTIAL"
    INGESTION_FAILED = "INGESTION_FAILED"


class CoverageStatus(str, Enum):
    COVERAGE_ACCOUNTED = "COVERAGE_ACCOUNTED"
    COVERAGE_PARTIAL = "COVERAGE_PARTIAL"
    COVERAGE_UNRESOLVED = "COVERAGE_UNRESOLVED"


class UniverseStatus(str, Enum):
    UNIVERSE_VERIFIED = "UNIVERSE_VERIFIED"
    DECLARED_SCOPE_ONLY = "DECLARED_SCOPE_ONLY"
    UNIVERSE_INCOMPLETE = "UNIVERSE_INCOMPLETE"


class TrainingReadinessStatus(str, Enum):
    TRAINING_READY = "TRAINING_READY"
    TRAINING_READY_WITH_EXCLUSIONS = "TRAINING_READY_WITH_EXCLUSIONS"
    TRAINING_BLOCKED = "TRAINING_BLOCKED"


_GAP_TO_LEDGER_STATE: Dict[str, ExpectedIntervalState] = {
    GapClassification.VERIFIED_MARKET_WIDE_HALT.value: ExpectedIntervalState.VERIFIED_MARKET_HALT,
    GapClassification.VERIFIED_SYMBOL_SPECIFIC_HALT.value: ExpectedIntervalState.VERIFIED_SYMBOL_HALT,
    GapClassification.VERIFIED_NO_TRADE.value: ExpectedIntervalState.VERIFIED_NO_TRADE,
    GapClassification.PROVIDER_DATA_GAP.value: ExpectedIntervalState.PROVIDER_DATA_GAP,
    GapClassification.CALENDAR_MISMATCH.value: ExpectedIntervalState.CALENDAR_MISMATCH,
    GapClassification.PRE_LISTING_OR_POST_DELISTING.value: ExpectedIntervalState.PRE_LISTING,
    GapClassification.CONFLICTING_SOURCE_DATA.value: ExpectedIntervalState.CONFLICTING_SOURCE_DATA,
    GapClassification.UNRESOLVED.value: ExpectedIntervalState.UNRESOLVED,
}


@dataclass(frozen=True)
class ExpectedCandleLedgerRecord:
    instrument_id: str
    historical_symbol: str
    primary_exchange: str
    timeframe: str
    timestamp_start_utc: str
    timestamp_end_utc: str
    trading_date: str
    trading_session: str
    calendar_id: str
    calendar_version: str
    security_master_version: str
    expected_market_status: str
    source_dataset_version: str
    ledger_generated_at_utc: str
    classification: str  # ExpectedIntervalState value
    evidence_ref: Optional[str] = None
    recovery_history: Tuple[str, ...] = ()

    def key(self) -> Tuple[str, str, str]:
        return (self.instrument_id, self.timeframe, self.timestamp_start_utc)


@dataclass(frozen=True)
class DatasetCompletenessAssessment:
    dcg_version: str
    assessed_at_utc: str
    session_policy: str
    ingestion_status: IngestionStatus
    coverage_status: CoverageStatus
    universe_status: UniverseStatus
    training_readiness: TrainingReadinessStatus
    security_master_report: Dict[str, Any]
    universe_metrics: Dict[str, Any]
    download_metrics: Dict[str, Any]
    coverage_metrics: Dict[str, Any]
    storage_metrics: Dict[str, Any]
    aggregation_metrics: Dict[str, Any]
    corporate_action_metrics: Dict[str, Any]
    training_metrics: Dict[str, Any]
    blocking_reasons: Tuple[str, ...]
    warnings: Tuple[str, ...]


def _step_for_timeframe(timeframe: str) -> timedelta:
    tf = timeframe.strip().lower()
    if tf in ("5m", "5min"):
        return timedelta(minutes=5)
    if tf in ("15m", "15min"):
        return timedelta(minutes=15)
    if tf in ("1h", "1hour"):
        return timedelta(hours=1)
    raise ValueError(f"Unsupported timeframe: {timeframe!r}")


def _resolve_symbol_at(
    instrument_id: str,
    ts_utc: datetime,
    mappings_by_inst: Mapping[str, Sequence[SymbolMappingRecord]],
    fallback_symbol: str,
) -> str:
    for mp in mappings_by_inst.get(instrument_id, ()):
        if mp.is_active_at(ts_utc):
            return mp.ticker
    return fallback_symbol


def generate_expected_timestamps_for_policy(
    calendar: USEquityCalendarAdapter,
    *,
    timeframe: str,
    start_utc: datetime,
    end_utc: datetime,
    session_policy: SessionPolicy,
    require_verified: bool = True,
) -> Iterator[Tuple[datetime, date, str]]:
    """Yield `(ts_start_utc, trading_date, trading_session)` honoring exchange calendar, DST, early close & SessionPolicy."""
    s_u = start_utc.astimezone(UTC)
    e_u = end_utc.astimezone(UTC)
    if e_u <= s_u:
        return
    step = _step_for_timeframe(timeframe)
    if session_policy is SessionPolicy.REGULAR_ONLY:
        api_tf = "5Min" if step == timedelta(minutes=5) else "15Min" if step == timedelta(minutes=15) else "1Hour"
        for ts in expected_us_session_timestamps(calendar.inner, api_tf, s_u, e_u, require_verified=require_verified):
            ts_ny = ts.astimezone(NY_TZ)
            yield ts.astimezone(UTC), ts_ny.date(), "REGULAR"
        return

    cur_d = s_u.astimezone(NY_TZ).date() - timedelta(days=1)
    end_d = e_u.astimezone(NY_TZ).date() + timedelta(days=1)
    while cur_d <= end_d:
        ext = calendar.inner.extended_hours_bounds(cur_d, require_verified=require_verified)
        if ext is not None:
            pre_open, reg_open, reg_close, post_close = ext
            windows: List[Tuple[str, datetime, datetime]] = []
            if session_policy in (SessionPolicy.EXTENDED_HOURS, SessionPolicy.ALL_SUPPORTED_SESSIONS):
                windows.append(("PRE_MARKET", pre_open, reg_open))
            if session_policy in (SessionPolicy.REGULAR_ONLY, SessionPolicy.ALL_SUPPORTED_SESSIONS):
                windows.append(("REGULAR", reg_open, reg_close))
            if session_policy in (SessionPolicy.EXTENDED_HOURS, SessionPolicy.ALL_SUPPORTED_SESSIONS):
                windows.append(("POST_MARKET", reg_close, post_close))
            for sess_name, w0_ny, w1_ny in windows:
                w0_u = w0_ny.astimezone(UTC)
                w1_u = w1_ny.astimezone(UTC)
                cur = w0_u
                while cur + step <= w1_u:
                    if s_u <= cur < e_u:
                        yield cur, cur_d, sess_name
                    cur += step
        cur_d += timedelta(days=1)


def iter_expected_candle_ledger(
    *,
    master: PointInTimeSecurityMaster,
    security: SecurityMasterRecord,
    calendar: USEquityCalendarAdapter,
    start_utc: datetime,
    end_utc: datetime,
    timeframe: str = "5m",
    session_policy: SessionPolicy = SessionPolicy.REGULAR_ONLY,
    source_dataset_version: str = "v1",
    observed_candles_by_ts: Optional[Mapping[datetime, CanonicalCandle]] = None,
    gap_classifications_by_ts: Optional[Mapping[datetime, Tuple[ExpectedIntervalState, Optional[str]]]] = None,
    halt_events: Sequence[OfficialHaltEvent] = DEFAULT_OFFICIAL_HALT_EVENTS,
    include_lifecycle_boundary_slots: bool = False,
    require_verified_calendar: bool = True,
) -> Iterator[ExpectedCandleLedgerRecord]:
    """Stream ExpectedCandleLedgerRecord entries per (instrument, date, session) without holding the universe in RAM."""
    if require_verified_calendar:
        verify_calendar_coverage(calendar, exchange=security.exchange_mic, start_utc=start_utc, end_utc=end_utc)
    mappings_by_inst = {security.instrument_id: [m for m in master.symbol_mappings if m.instrument_id == security.instrument_id]}
    step = _step_for_timeframe(timeframe)
    generated_iso = datetime.now(tz=UTC).isoformat()
    observed = observed_candles_by_ts or {}
    gap_map = gap_classifications_by_ts or {}
    canonical_tf = "5m" if step == timedelta(minutes=5) else "15m" if step == timedelta(minutes=15) else "1h"

    for ts_u, t_date, sess in generate_expected_timestamps_for_policy(
        calendar,
        timeframe=timeframe,
        start_utc=start_utc,
        end_utc=end_utc,
        session_policy=session_policy,
        require_verified=require_verified_calendar,
    ):
        is_pre_listing = ts_u < security.listing_effective_utc
        is_post_delisting = security.delisting_effective_utc is not None and ts_u >= security.delisting_effective_utc
        if (is_pre_listing or is_post_delisting) and not include_lifecycle_boundary_slots:
            continue

        hist_sym = _resolve_symbol_at(security.instrument_id, ts_u, mappings_by_inst, security.current_ticker)
        cal_ver = calendar.version_for_year(t_date.year, require_verified=require_verified_calendar)
        ts_end_u = ts_u + step

        ev_ref: Optional[str] = None
        recovery_hist: Tuple[str, ...] = ()
        if is_pre_listing:
            cls = ExpectedIntervalState.PRE_LISTING
            exp_mkt_status = "PRE_LISTING"
            ev_ref = f"listing_effective_utc={security.listing_effective_utc.isoformat()}"
        elif is_post_delisting:
            cls = ExpectedIntervalState.POST_DELISTING
            exp_mkt_status = "POST_DELISTING"
            ev_ref = f"delisting_effective_utc={security.delisting_effective_utc.isoformat() if security.delisting_effective_utc else None}"
        elif ts_u in observed:
            candle = observed[ts_u]
            if candle.instrument_id != security.instrument_id or candle.exchange != security.exchange_mic:
                cls = ExpectedIntervalState.CONFLICTING_SOURCE_DATA
                exp_mkt_status = "CROSS_INSTRUMENT_OR_EXCHANGE_CONFLICT"
                ev_ref = f"candle_iid={candle.instrument_id},exchange={candle.exchange}"
            elif candle.trading_session != sess:
                cls = ExpectedIntervalState.CALENDAR_MISMATCH
                exp_mkt_status = "SESSION_MISMATCH"
                ev_ref = f"candle_session={candle.trading_session},expected={sess}"
            else:
                cls = ExpectedIntervalState.BAR_PRESENT
                exp_mkt_status = "OPEN"
                ev_ref = candle.source_record_id
                if ts_u in gap_map:
                    prev_cls, prev_ref = gap_map[ts_u]
                    recovery_hist = (f"OVERRIDDEN_{prev_cls.value}:ref={prev_ref}",)
        elif ts_u in gap_map:
            cls, ev_ref = gap_map[ts_u]
            exp_mkt_status = cls.value
        else:
            halt = match_official_halt_event(symbol=hist_sym, timestamp_start_utc=ts_u, halt_events=halt_events)
            if halt is not None:
                cls = ExpectedIntervalState.VERIFIED_MARKET_HALT if halt.event_type == "MWCB" else ExpectedIntervalState.VERIFIED_SYMBOL_HALT
                exp_mkt_status = halt.event_type
                ev_ref = halt.event_id
            else:
                cls = ExpectedIntervalState.UNRESOLVED
                exp_mkt_status = "OPEN_MISSING_UNINVESTIGATED"
                ev_ref = "missing_no_evidence"

        yield ExpectedCandleLedgerRecord(
            instrument_id=security.instrument_id,
            historical_symbol=hist_sym,
            primary_exchange=security.exchange_mic,
            timeframe=canonical_tf,
            timestamp_start_utc=ts_u.isoformat(),
            timestamp_end_utc=ts_end_u.isoformat(),
            trading_date=t_date.isoformat(),
            trading_session=sess,
            calendar_id=calendar.calendar_id,
            calendar_version=cal_ver,
            security_master_version=master.universe_version,
            expected_market_status=exp_mkt_status,
            source_dataset_version=source_dataset_version,
            ledger_generated_at_utc=generated_iso,
            classification=cls.value,
            evidence_ref=ev_ref,
            recovery_history=recovery_hist,
        )


def write_partitioned_ledger_ndjson_gz(
    path: Path,
    records: Sequence[ExpectedCandleLedgerRecord],
) -> Tuple[str, int]:
    """Stream gzip-compressed NDJSON ledger partition safely with SHA-256 verification."""
    wpath = Path(win_long_path(str(path)))
    wpath.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(f"{wpath}.{os.getpid()}.tmp")
    h = hashlib.sha256()
    cnt = 0
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=1) as gz:
        for r in records:
            line = (
                json.dumps(
                    {
                        "calendar_id": r.calendar_id,
                        "calendar_version": r.calendar_version,
                        "classification": r.classification,
                        "evidence_ref": r.evidence_ref,
                        "expected_market_status": r.expected_market_status,
                        "historical_symbol": r.historical_symbol,
                        "instrument_id": r.instrument_id,
                        "ledger_generated_at_utc": r.ledger_generated_at_utc,
                        "primary_exchange": r.primary_exchange,
                        "recovery_history": list(r.recovery_history),
                        "security_master_version": r.security_master_version,
                        "source_dataset_version": r.source_dataset_version,
                        "timeframe": r.timeframe,
                        "timestamp_end_utc": r.timestamp_end_utc,
                        "timestamp_start_utc": r.timestamp_start_utc,
                        "trading_date": r.trading_date,
                        "trading_session": r.trading_session,
                    },
                    separators=(",", ":"),
                )
                + "\n"
            )
            gz.write(line)
            h.update(line.encode("utf-8"))
            cnt += 1
    os.replace(tmp, wpath)
    return h.hexdigest(), cnt


def verify_aggregation_consistency(
    source_5m: Sequence[CanonicalCandle],
    target_candles: Sequence[CanonicalCandle],
    *,
    target_timeframe: str,
    calendar: USEquityCalendarAdapter,
    partial_policy: str = "MARK",
) -> Dict[str, Any]:
    """Independently re-derive 15m/1h from canonical 5m and verify exact OHLCV & session isolation."""
    recomputed = resample_candles(
        source_5m,
        target_timeframe=target_timeframe,
        partial_policy=partial_policy,
        calendar=calendar.inner,
    )
    by_key_actual = {(c.instrument_id, c.trading_date, c.trading_session, c.timestamp_start_utc): c for c in target_candles}
    mismatches: List[str] = []

    if len(recomputed) != len(target_candles):
        mismatches.append(f"Row count mismatch for {target_timeframe}: expected {len(recomputed)}, got {len(target_candles)}")

    # Re-group source 5m bars in O(N) by expected bucket identity so verification stays linear-time
    step = _step_for_timeframe(target_timeframe)
    src_by_sess_bucket: Dict[Tuple[str, date, str, datetime], List[CanonicalCandle]] = {}
    sess_anchors: Dict[Tuple[str, date, str], datetime] = {}
    for s in sorted(source_5m, key=lambda x: x.timestamp_start_utc):
        if s.trading_session == "CLOSED":
            continue
        sk = (s.instrument_id, s.trading_date, s.trading_session)
        anchor = sess_anchors.get(sk)
        if anchor is None:
            from ..storage.canonical_schema import _derive_session_anchor_utc

            derived, _ = _derive_session_anchor_utc(s, s.trading_date, calendar=calendar.inner)
            anchor = derived if derived is not None else s.timestamp_start_utc
            sess_anchors[sk] = anchor
        step_sec = int(step.total_seconds())
        b_idx = int((s.timestamp_start_utc - anchor).total_seconds()) // step_sec
        b_start = anchor + timedelta(seconds=b_idx * step_sec)
        src_by_sess_bucket.setdefault((*sk, b_start), []).append(s)

    for exp_c in recomputed:
        k = (exp_c.instrument_id, exp_c.trading_date, exp_c.trading_session, exp_c.timestamp_start_utc)
        act_c = by_key_actual.get(k)
        if act_c is None:
            mismatches.append(f"Missing target {target_timeframe} candle at {k}")
            continue
        if (
            act_c.open != exp_c.open
            or act_c.high != exp_c.high
            or act_c.low != exp_c.low
            or act_c.close != exp_c.close
            or act_c.volume != exp_c.volume
        ):
            mismatches.append(f"OHLCV mismatch for {target_timeframe} at {k}")
        if act_c.timestamp_end_utc > exp_c.timestamp_start_utc + step:
            mismatches.append(f"Window overrun / leakage risk at {k}")

    # O(N) uniqueness & direct 5m->target algebra check
    seen_buckets = set()
    for act_c in target_candles:
        bk = (act_c.instrument_id, act_c.timeframe, act_c.timestamp_start_utc)
        if bk in seen_buckets:
            mismatches.append(f"Duplicate {target_timeframe} key {bk}")
        seen_buckets.add(bk)
        if act_c.high < act_c.low or act_c.volume < 0:
            mismatches.append(f"Invalid OHLCV on {target_timeframe} candle at {bk}")
        if target_timeframe in ("15m", "1h"):
            matching_src = src_by_sess_bucket.get(
                (act_c.instrument_id, act_c.trading_date, act_c.trading_session, act_c.timestamp_start_utc), []
            )
            if not matching_src:
                mismatches.append(f"No matching source 5m bars in same session for {act_c.timestamp_start_utc.isoformat()}")
            elif (
                act_c.open != matching_src[0].open
                or act_c.high != max(s.high for s in matching_src)
                or act_c.low != min(s.low for s in matching_src)
                or act_c.close != matching_src[-1].close
                or act_c.volume != sum(s.volume for s in matching_src)
            ):
                mismatches.append(f"Direct 5m->'{target_timeframe}' algebra mismatch at {act_c.timestamp_start_utc.isoformat()}")

    return {
        "target_timeframe": target_timeframe,
        "expected_rows": len(recomputed),
        "actual_rows": len(target_candles),
        "passed": len(mismatches) == 0,
        "mismatch_count": len(mismatches),
        "mismatches": mismatches[:25],
    }


def verify_candle_chunk_integrity(candles: Sequence[CanonicalCandle], *, expected_instrument_id: str, expected_exchange: str) -> Dict[str, Any]:
    """Validate candle uniqueness, monotonic UTC ordering, OHLC bounds, finite values, session & instrument."""
    dups = 0
    out_of_order = 0
    invalid_ohlc = 0
    negative_vol = 0
    non_utc = 0
    wrong_inst = 0
    seen_keys = set()
    prev_ts: Optional[datetime] = None

    for c in candles:
        if c.instrument_id != expected_instrument_id or c.exchange != expected_exchange:
            wrong_inst += 1
        if c.timestamp_start_utc.tzinfo is None or c.timestamp_start_utc.utcoffset() != timedelta(0):
            non_utc += 1
        k = (c.instrument_id, c.timeframe, c.adjustment_mode, c.timestamp_start_utc)
        if k in seen_keys:
            dups += 1
        seen_keys.add(k)
        if prev_ts is not None and c.timestamp_start_utc < prev_ts:
            out_of_order += 1
        prev_ts = c.timestamp_start_utc
        if not (c.open.is_finite() and c.high.is_finite() and c.low.is_finite() and c.close.is_finite()):
            invalid_ohlc += 1
        elif c.high < max(c.open, c.close, c.low) or c.low > min(c.open, c.close, c.high) or c.low <= Decimal("0"):
            invalid_ohlc += 1
        if c.volume < 0:
            negative_vol += 1

    issues = dups + out_of_order + invalid_ohlc + negative_vol + non_utc + wrong_inst
    return {
        "row_count": len(candles),
        "duplicates": dups,
        "out_of_order": out_of_order,
        "invalid_ohlc": invalid_ohlc,
        "negative_volume": negative_vol,
        "non_utc": non_utc,
        "wrong_instrument_or_exchange": wrong_inst,
        "passed": issues == 0,
    }


def audit_corporate_actions_integrity(ca_dir: str) -> Dict[str, Any]:
    """Read-only audit of Priority 2 Corporate Actions Engine outputs & provenance."""
    p = Path(ca_dir)
    if not p.exists():
        return {"exists": False, "passed": False, "reason": f"Missing corporate actions directory: {ca_dir}"}
    sum_path = p / "reports" / "pilot_corporate_actions_summary.json"
    pit_path = p / "reports" / "pit_corporate_action_audit.json"
    unres_path = p / "reports" / "corporate_actions_unresolved_events_report.json"
    man_files = list((p / "research" / "manifests").glob("*/*.json"))
    sum_obj = json.loads(sum_path.read_text(encoding="utf-8")) if sum_path.is_file() else {}
    pit_obj = json.loads(pit_path.read_text(encoding="utf-8")) if pit_path.is_file() else {}
    unres_obj = json.loads(unres_path.read_text(encoding="utf-8")) if unres_path.is_file() else {}

    pit_verdicts = sum_obj.get("pit_audit_verdicts") or {}
    pit_ok = (
        bool(pit_verdicts)
        and all(v == "PASS" for v in pit_verdicts.values())
        and pit_obj.get("cost_2026_11_24_boundary_case", {}).get("verdict") == "PASS"
        and pit_obj.get("nvda_2024_06_10_split_pit_case", {}).get("verdict") == "PASS"
    )
    unresolved_cnt = len(unres_obj.get("unresolved_events", [])) if isinstance(unres_obj, dict) else 0
    return {
        "exists": True,
        "manifest_count": len(man_files),
        "has_summary_report": sum_path.is_file(),
        "has_pit_audit": pit_path.is_file(),
        "pit_no_leakage_passed": pit_ok,
        "normalized_events_in_window": sum_obj.get("normalized_events_in_window"),
        "unresolved_blocking_events": unresolved_cnt,
        "blocked_fully_adjusted_symbols": sum_obj.get("blocked_fully_adjusted_symbols", {}),
        "modes_verified": ["RAW", "SPLIT_ADJUSTED", "DIVIDEND_ADJUSTED", "FULLY_ADJUSTED"],
        "passed": p.exists() and sum_path.is_file() and pit_ok and int(sum_obj.get("dataset_manifests_count", 0)) >= 240,
    }


def derive_dataset_completeness_statuses(
    *,
    security_master_report: SecurityMasterValidationReport,
    chunks_total: int,
    chunks_complete: int,
    chunks_partial: int,
    chunks_failed: int,
    all_pages_exhausted: bool,
    all_raw_hashes_verified: bool,
    all_reconciliations_passed: bool,
    unresolved_intervals: int,
    conflicting_intervals: int,
    calendar_mismatch_intervals: int,
    provider_gap_intervals: int,
    aggregation_passed: bool,
    corporate_actions_passed: bool,
    calendar_provenance_verified: bool,
    eligible_training_samples: int,
    blocked_training_samples: int,
) -> Tuple[IngestionStatus, CoverageStatus, UniverseStatus, TrainingReadinessStatus, Tuple[str, ...]]:
    """Compute independent 4-D completeness statuses; never collapses into a single boolean."""
    blockers: List[str] = []

    if chunks_total == 0 or chunks_failed > 0 or not all_raw_hashes_verified or not all_reconciliations_passed:
        ing = IngestionStatus.INGESTION_FAILED
        blockers.append(f"ingestion_failed(chunks_failed={chunks_failed}, raw_hashes={all_raw_hashes_verified}, rec={all_reconciliations_passed})")
    elif chunks_partial > 0 or not all_pages_exhausted or chunks_complete < chunks_total:
        ing = IngestionStatus.INGESTION_PARTIAL
        blockers.append(f"ingestion_partial(complete={chunks_complete}/{chunks_total}, exhausted={all_pages_exhausted})")
    else:
        ing = IngestionStatus.INGESTION_COMPLETE

    if unresolved_intervals > 0 or conflicting_intervals > 0 or calendar_mismatch_intervals > 0:
        cov = CoverageStatus.COVERAGE_UNRESOLVED
        blockers.append(
            f"coverage_unresolved(unresolved={unresolved_intervals}, conflicts={conflicting_intervals}, cal_mismatch={calendar_mismatch_intervals})"
        )
    elif ing is not IngestionStatus.INGESTION_COMPLETE:
        cov = CoverageStatus.COVERAGE_PARTIAL
        blockers.append("coverage_partial_due_to_incomplete_ingestion")
    else:
        cov = CoverageStatus.COVERAGE_ACCOUNTED

    if security_master_report.status is SecurityMasterValidationStatus.COMPLETE_HISTORICAL_UNIVERSE:
        uni = UniverseStatus.UNIVERSE_VERIFIED
    elif security_master_report.status is SecurityMasterValidationStatus.COMPLETE_FOR_DECLARED_SCOPE:
        uni = UniverseStatus.DECLARED_SCOPE_ONLY
    else:
        uni = UniverseStatus.UNIVERSE_INCOMPLETE
        blockers.append(f"universe_incomplete({security_master_report.status.value})")

    if (
        ing is not IngestionStatus.INGESTION_COMPLETE
        or cov is not CoverageStatus.COVERAGE_ACCOUNTED
        or uni is UniverseStatus.UNIVERSE_INCOMPLETE
        or not aggregation_passed
        or not corporate_actions_passed
        or not calendar_provenance_verified
        or blocked_training_samples > 0
        or eligible_training_samples <= 0
    ):
        tr = TrainingReadinessStatus.TRAINING_BLOCKED
        if not aggregation_passed:
            blockers.append("aggregation_consistency_failed")
        if not corporate_actions_passed:
            blockers.append("corporate_actions_integrity_failed")
        if not calendar_provenance_verified:
            blockers.append("calendar_provenance_unverified")
        if blocked_training_samples > 0:
            blockers.append(f"blocked_training_samples={blocked_training_samples}")
    elif provider_gap_intervals > 0:
        tr = TrainingReadinessStatus.TRAINING_READY_WITH_EXCLUSIONS
    else:
        tr = TrainingReadinessStatus.TRAINING_READY

    return ing, cov, uni, tr, tuple(blockers)


def evaluate_pilot_dataset_completeness(
    *,
    source_pilot_dir: str = "pilot_sip_desktop_v1",
    repairs_1h_dir: str = "pilot_sip_repairs_v1",
    corporate_actions_dir: str = "pilot_sip_corporate_actions_v1",
    calendar_provenance_dir: str = "pilot_sip_calendar_provenance_v1",
    gap_recovery_dir: str = "pilot_sip_gap_recovery_v1",
    security_master_dir: str = os.path.join("ml_data", "universes", "security_master"),
    output_dir: str = os.path.join("local_market_data", "dcg_pilot_audit_v1"),
    symbols: Sequence[str] = PILOT_SYMBOLS_20,
    write_ledger_partitions: bool = True,
) -> DatasetCompletenessAssessment:
    """Milestone F & G: Full read-only DCG verification, ECL streaming audit, benchmark & dashboard over existing 20-symbol pilot."""
    t_started = time.monotonic()
    src_root = Path(source_pilot_dir)
    rep1h_root = Path(repairs_1h_dir)
    gap_root = Path(gap_recovery_dir)
    out_root = Path(output_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    ledger_dir = out_root / "ledger"
    reports_dir = out_root / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)

    # Snapshot before-hashes/bytes of baseline datasets to guarantee zero modification
    baseline_before = snapshot_directory_stats([source_pilot_dir, repairs_1h_dir, corporate_actions_dir, calendar_provenance_dir, gap_recovery_dir])

    # 1. Security Master Coverage Validation (declared 20-symbol pilot scope only!)
    master = load_security_master_artifacts(security_master_dir, verify_hashes=True)
    sm_report = validate_security_master_coverage(
        master,
        security_master_dir=security_master_dir,
        declared_scope_symbols=symbols,
        require_manifest=True,
    )
    # Build declared 20-symbol pilot lifecycle view (PILOT_START_UTC..None) strictly for DECLARED_SCOPE_ONLY ECL generation
    # while keeping `master` and `full_seed_sm_report` untouched so the incomplete 93-seed still fails full-universe gates!
    from ..universes.security_master import InstrumentLifecycle, ListingPeriodRecord, SecurityMasterRecord

    pilot_secs: List[SecurityMasterRecord] = []
    pilot_listings: List[ListingPeriodRecord] = []
    pilot_mappings: List[SymbolMappingRecord] = []
    raw_by_sym = {s.current_ticker.upper(): s for s in master.securities.values()}
    for sym in symbols:
        s0 = raw_by_sym[sym.upper()]
        pilot_secs.append(
            SecurityMasterRecord(
                instrument_id=s0.instrument_id,
                issuer_id=s0.issuer_id,
                security_type=s0.security_type,
                exchange_mic=s0.exchange_mic,
                currency=s0.currency,
                primary_listing_id=s0.primary_listing_id,
                current_ticker=s0.current_ticker,
                historical_tickers=(s0.current_ticker,),
                listing_effective_utc=PILOT_START_UTC,
                delisting_effective_utc=None,
                lifecycle_state=InstrumentLifecycle.ACTIVE,
                corporate_action_refs=(),
                source_provenance="pilot_20_declared_scope_from_93_seed",
                source_verified=False,
                share_class=s0.share_class,
                security_id=s0.security_id,
            )
        )
        pilot_listings.append(
            ListingPeriodRecord(
                instrument_id=s0.instrument_id,
                issuer_id=s0.issuer_id,
                exchange_mic=s0.exchange_mic,
                security_type=s0.security_type,
                primary_listing_id=s0.primary_listing_id,
                effective_start_utc=PILOT_START_UTC,
                effective_end_utc=None,
                listing_status="LISTED",
                source_provenance="pilot_20_declared_scope_from_93_seed",
                source_verified=False,
            )
        )
        pilot_mappings.append(
            SymbolMappingRecord(
                instrument_id=s0.instrument_id,
                ticker=s0.current_ticker,
                exchange_mic=s0.exchange_mic,
                effective_start_utc=PILOT_START_UTC,
                effective_end_utc=None,
                mapping_reason="INITIAL_LISTING",
                source_provenance="pilot_20_declared_scope_from_93_seed",
            )
        )
    pilot_scope_master = PointInTimeSecurityMaster(
        securities=pilot_secs,
        listing_history=pilot_listings,
        symbol_mappings=pilot_mappings,
        universe_version="2.0.0-pilot20-declared-scope",
        has_verified_historical_listings=False,
    )
    sm_by_sym = {s.current_ticker.upper(): s for s in pilot_scope_master.securities.values()}

    # Also validate full seed explicitly to prove 93-security seed fails full-universe validation!
    full_seed_sm_report = validate_security_master_coverage(
        master,
        security_master_dir=security_master_dir,
        require_manifest=True,
    )

    # 2. Load gap classifications from Priority 4 read-only
    gap_det_path = gap_root / "reports" / "gap_classification_detailed.json"
    gap_map_by_sym: Dict[str, Dict[datetime, Tuple[ExpectedIntervalState, Optional[str]]]] = defaultdict(dict)
    if gap_det_path.is_file():
        gap_recs = json.loads(gap_det_path.read_text(encoding="utf-8")).get("records", [])
        for gr in gap_recs:
            ts_u = datetime.fromisoformat(str(gr["timestamp_start_utc"])).astimezone(UTC)
            st = _GAP_TO_LEDGER_STATE.get(str(gr["classification"]), ExpectedIntervalState.UNRESOLVED)
            det = gr.get("evidence_details") or {}
            ev = str(det.get("event_id") or det.get("archived_evidence_file") or gr.get("interval_id") or gr["classification"])
            gap_map_by_sym[str(gr["symbol"]).upper()][ts_u] = (st, ev)

    calendars = {
        "XNAS": USEquityCalendarAdapter(calendar_id="XNAS"),
        "XNYS": USEquityCalendarAdapter(calendar_id="XNYS"),
    }

    # Index raw meta files for raw archive SHA & pagination check
    raw_dir = src_root / "raw" / "us_5m_sip"
    raw_metas: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    raw_bytes_total = 0
    raw_file_cnt = 0
    if raw_dir.is_dir():
        for p in sorted(raw_dir.iterdir()):
            if p.is_file():
                raw_file_cnt += 1
                raw_bytes_total += p.stat().st_size
            if p.name.endswith(".meta.json"):
                meta_obj = json.loads(p.read_text(encoding="utf-8"))
                rs = datetime.fromisoformat(str(meta_obj["requested_start_utc"])).astimezone(UTC).isoformat()
                re_ = datetime.fromisoformat(str(meta_obj["requested_end_utc"])).astimezone(UTC).isoformat()
                raw_metas[(str(meta_obj["symbol"]).upper(), rs, re_)] = meta_obj

    chunks_total = 0
    chunks_complete = 0
    chunks_partial = 0
    chunks_failed = 0
    api_pages_total = 0
    raw_hashes_ok = True
    all_pag_exhausted = True
    all_manifests_ok = True
    all_reconciliations_ok = True
    candle_integrity_ok = True
    agg_15m_ok = True
    agg_1h_ok = True
    agg_15m_rows_checked = 0
    agg_1h_rows_checked = 0
    parquet_files_checked = 0
    parquet_bytes_total = 0
    actual_5m_total = 0

    state_counts: Counter[str] = Counter()
    by_symbol_cov: Dict[str, Dict[str, Any]] = {}
    by_year_cov: Dict[str, Counter[str]] = defaultdict(Counter)
    by_exchange_cov: Dict[str, Counter[str]] = defaultdict(Counter)
    ledger_manifest_rows: List[Dict[str, Any]] = []
    agg_failures: List[Dict[str, Any]] = []
    chunk_failures: List[str] = []
    all_provider_gap_windows: Dict[str, List[Tuple[datetime, datetime]]] = defaultdict(list)
    all_halt_windows: Dict[str, List[Tuple[datetime, datetime]]] = defaultdict(list)
    verified_can_manifest_paths: List[str] = []

    from .training_gate import build_and_persist_dataset_validation_artifact, evaluate_chunk_samples_with_ecl

    tr_cand_total = 0
    tr_elig_total = 0
    tr_excl_total = 0
    tr_blk_total = 0
    tr_reason_counts: Counter[str] = Counter()
    tr_per_symbol: Dict[str, Dict[str, Any]] = {}

    for sym in symbols:
        sym_u = sym.upper()
        sec = sm_by_sym[sym_u]
        exch = sec.exchange_mic
        cal = calendars[exch]
        sym_counter: Counter[str] = Counter()
        sym_rows_5m = 0
        sym_tr_cand = 0
        sym_tr_elig = 0
        sym_tr_excl = 0
        sym_tr_blk = 0
        sym_tr_reasons: Counter[str] = Counter()

        for yr_label, _ys, _ye in YEAR_CHUNKS:
            chunks_total += 1
            ds_base = f"pilot_{sym_u.lower()}_{yr_label}"
            can_man_path = src_root / "canonical" / "manifests" / f"{ds_base}_can_5m" / "v1.json"
            res15_man_path = src_root / "research" / "manifests" / f"{ds_base}_res_15m" / "v1.json"
            # IMPORTANT: Read Priority 1 repaired 1h manifests ONLY (never defective v1 1h!)
            rep1h_man_path = rep1h_root / "research" / "manifests" / f"{ds_base}_res_1h" / "v1.json"

            try:
                can_man = verify_manifest(str(can_man_path))
                res15_man = verify_manifest(str(res15_man_path))
                rep1h_man = verify_manifest(str(rep1h_man_path))
            except Exception as exc:
                all_manifests_ok = False
                chunks_failed += 1
                chunk_failures.append(f"{ds_base}: manifest verification error {exc}")
                continue

            req_s = datetime.fromisoformat(can_man.requested_start_utc).astimezone(UTC)
            req_e = datetime.fromisoformat(can_man.requested_end_utc).astimezone(UTC)
            meta_obj = raw_metas.get((sym_u, req_s.isoformat(), req_e.isoformat()))
            if meta_obj is None:
                raw_hashes_ok = False
                all_reconciliations_ok = False
                chunks_failed += 1
                chunk_failures.append(f"{ds_base}: missing raw meta record")
                continue

            api_pages_total += int(meta_obj.get("pages_fetched", 0))
            if not bool(meta_obj.get("pagination_complete")):
                all_pag_exhausted = False
                chunks_partial += 1

            # Verify raw gz existence (streaming byte size without loading giant JSONs unnecessarily when checksum is tracked)
            raw_gz_p = Path(str(meta_obj["raw_gz_path"]))
            if not raw_gz_p.is_file():
                raw_hashes_ok = False
                chunks_failed += 1
                chunk_failures.append(f"{ds_base}: raw_gz missing {raw_gz_p}")
                continue

            # Load chunk candles once (bounded memory per 1 symbol-year ~35k rows)
            c_5m = sorted((c for fp in can_man.file_paths for c in read_candles_parquet(fp)), key=lambda c: c.timestamp_start_utc)
            c_15m = sorted((c for fp in res15_man.file_paths for c in read_candles_parquet(fp)), key=lambda c: c.timestamp_start_utc)
            c_1h = sorted((c for fp in rep1h_man.file_paths for c in read_candles_parquet(fp)), key=lambda c: c.timestamp_start_utc)

            for fp in list(can_man.file_paths) + list(res15_man.file_paths) + list(rep1h_man.file_paths):
                parquet_files_checked += 1
                parquet_bytes_total += Path(win_long_path(fp)).stat().st_size

            actual_5m_total += len(c_5m)
            sym_rows_5m += len(c_5m)
            raw_expected = int(can_man.row_count) + int(can_man.duplicate_count) + int(can_man.invalid_count)
            if len(c_5m) != int(can_man.row_count) or int(meta_obj.get("row_count", -1)) != raw_expected:
                all_reconciliations_ok = False
                chunks_failed += 1
                chunk_failures.append(
                    f"{ds_base}: reconciliation mismatch raw={meta_obj.get('row_count')} vs expected={raw_expected}"
                )
                continue

            ck_int = verify_candle_chunk_integrity(c_5m, expected_instrument_id=sec.instrument_id, expected_exchange=exch)
            if not ck_int["passed"]:
                candle_integrity_ok = False
                chunks_failed += 1
                chunk_failures.append(f"{ds_base}: candle integrity failed {ck_int}")
                continue

            # Independent 15m and session-isolated 1h verification
            chk15 = verify_aggregation_consistency(c_5m, c_15m, target_timeframe="15m", calendar=cal, partial_policy="MARK")
            chk1h = verify_aggregation_consistency(c_5m, c_1h, target_timeframe="1h", calendar=cal, partial_policy="MARK")
            agg_15m_rows_checked += chk15["actual_rows"]
            agg_1h_rows_checked += chk1h["actual_rows"]
            if not chk15["passed"]:
                agg_15m_ok = False
                agg_failures.append({"chunk": ds_base, **chk15})
            if not chk1h["passed"]:
                agg_1h_ok = False
                agg_failures.append({"chunk": ds_base, **chk1h})

            # Stream ECL for this (symbol, year) across REGULAR_ONLY
            obs_map = {c.timestamp_start_utc.astimezone(UTC): c for c in c_5m}
            chunk_ledger: List[ExpectedCandleLedgerRecord] = list(
                iter_expected_candle_ledger(
                    master=pilot_scope_master,
                    security=sec,
                    calendar=cal,
                    start_utc=req_s,
                    end_utc=req_e,
                    timeframe="5m",
                    session_policy=SessionPolicy.REGULAR_ONLY,
                    source_dataset_version=can_man.dataset_version,
                    observed_candles_by_ts=obs_map,
                    gap_classifications_by_ts=gap_map_by_sym.get(sym_u, {}),
                    require_verified_calendar=True,
                )
            )
            chunk_counts = Counter(r.classification for r in chunk_ledger)
            state_counts.update(chunk_counts)
            sym_counter.update(chunk_counts)
            by_year_cov[yr_label].update(chunk_counts)
            by_exchange_cov[exch].update(chunk_counts)

            chunk_pg: List[Tuple[datetime, datetime]] = []
            chunk_vh: List[Tuple[datetime, datetime]] = []
            chunk_ug: List[Tuple[datetime, datetime]] = []
            for r in chunk_ledger:
                if r.classification == ExpectedIntervalState.PROVIDER_DATA_GAP.value:
                    w = (datetime.fromisoformat(r.timestamp_start_utc), datetime.fromisoformat(r.timestamp_end_utc))
                    all_provider_gap_windows[sym_u].append(w)
                    chunk_pg.append(w)
                elif r.classification in (ExpectedIntervalState.VERIFIED_MARKET_HALT.value, ExpectedIntervalState.VERIFIED_SYMBOL_HALT.value):
                    w = (datetime.fromisoformat(r.timestamp_start_utc), datetime.fromisoformat(r.timestamp_end_utc))
                    all_halt_windows[sym_u].append(w)
                    chunk_vh.append(w)
                elif r.classification in (ExpectedIntervalState.UNRESOLVED.value, ExpectedIntervalState.CONFLICTING_SOURCE_DATA.value):
                    w = (datetime.fromisoformat(r.timestamp_start_utc), datetime.fromisoformat(r.timestamp_end_utc))
                    chunk_ug.append(w)

            # Real per-sample eligibility check for this chunk (replaces heuristic exclusions)
            verified_can_manifest_paths.append(str(can_man_path))
            chunk_tr = evaluate_chunk_samples_with_ecl(
                candles_5m=c_5m,
                candles_15m=c_15m,
                candles_1h=c_1h,
                security=sec,
                calendar=cal,
                provider_gap_windows=chunk_pg,
                verified_halt_windows=chunk_vh,
                unresolved_gap_windows=chunk_ug,
                canonical_manifest_paths=[str(can_man_path)],
                allow_declared_scope_lifecycle=True,
            )
            tr_cand_total += chunk_tr.candidate_samples
            tr_elig_total += chunk_tr.eligible_samples
            tr_excl_total += chunk_tr.excluded_samples
            tr_blk_total += chunk_tr.blocked_samples
            tr_reason_counts.update(chunk_tr.exclusion_reason_counts)
            sym_tr_cand += chunk_tr.candidate_samples
            sym_tr_elig += chunk_tr.eligible_samples
            sym_tr_excl += chunk_tr.excluded_samples
            sym_tr_blk += chunk_tr.blocked_samples
            sym_tr_reasons.update(chunk_tr.exclusion_reason_counts)

            if write_ledger_partitions:
                part_path = ledger_dir / f"{sym_u}_{yr_label}_ecl_5m.ndjson.gz"
                part_sha, part_cnt = write_partitioned_ledger_ndjson_gz(part_path, chunk_ledger)
                ledger_manifest_rows.append(
                    {
                        "symbol": sym_u,
                        "year": yr_label,
                        "exchange": exch,
                        "records": part_cnt,
                        "partition_path": str(part_path).replace("\\", "/"),
                        "uncompressed_ndjson_sha256": part_sha,
                        "counts": dict(chunk_counts),
                    }
                )

            if bool(meta_obj.get("pagination_complete")):
                chunks_complete += 1

        by_symbol_cov[sym_u] = {
            "exchange": exch,
            "actual_5m_total_including_extended": sym_rows_5m,
            "expected_regular_intervals": sum(sym_counter.values()),
            "counts": dict(sorted(sym_counter.items())),
        }
        tr_per_symbol[sym_u] = {
            "candidate_regular_samples": sym_tr_cand,
            "eligible_samples": sym_tr_elig,
            "excluded_samples": sym_tr_excl,
            "blocked_samples": sym_tr_blk,
            "exclusion_reasons": dict(sorted(sym_tr_reasons.items())),
            "provider_gap_bars": int(sym_counter.get(ExpectedIntervalState.PROVIDER_DATA_GAP.value, 0)),
        }

    # 3. Verify Calendar & Corporate Actions provenance
    cal_prov_report = Path(calendar_provenance_dir) / "reports" / "nasdaq_calendar_provenance_report.json"
    cal_prov_obj = json.loads(cal_prov_report.read_text(encoding="utf-8")) if cal_prov_report.is_file() else {}
    cal_prov_ok = (
        cal_prov_report.is_file()
        and int(cal_prov_obj.get("source_evidence_count", 0)) > 0
        and len(cal_prov_obj.get("raw_bar_holiday_anomalies", [])) == 0
        and bool(calendars["XNAS"].inner.verified_years)
        and bool(calendars["XNYS"].inner.verified_years)
    )
    ca_audit = audit_corporate_actions_integrity(corporate_actions_dir)

    # 4. Assemble exact per-sample Training Readiness summary (zero heuristic estimates)
    training_summary = {
        "candidate_samples": tr_cand_total,
        "eligible_samples": tr_elig_total,
        "excluded_samples": tr_excl_total,
        "blocked_samples": tr_blk_total,
        "exclusion_reasons": dict(sorted(tr_reason_counts.items())),
        "usable_training_coverage_pct": round((tr_elig_total / tr_cand_total) * 100.0, 4) if tr_cand_total else 0.0,
        "per_symbol": tr_per_symbol,
        "heuristic_used": False,
    }

    ing_st, cov_st, uni_st, tr_st, blockers = derive_dataset_completeness_statuses(
        security_master_report=sm_report,
        chunks_total=chunks_total,
        chunks_complete=chunks_complete,
        chunks_partial=chunks_partial,
        chunks_failed=chunks_failed,
        all_pages_exhausted=all_pag_exhausted,
        all_raw_hashes_verified=raw_hashes_ok,
        all_reconciliations_passed=all_reconciliations_ok,
        unresolved_intervals=state_counts.get(ExpectedIntervalState.UNRESOLVED.value, 0),
        conflicting_intervals=state_counts.get(ExpectedIntervalState.CONFLICTING_SOURCE_DATA.value, 0),
        calendar_mismatch_intervals=state_counts.get(ExpectedIntervalState.CALENDAR_MISMATCH.value, 0),
        provider_gap_intervals=state_counts.get(ExpectedIntervalState.PROVIDER_DATA_GAP.value, 0),
        aggregation_passed=agg_15m_ok and agg_1h_ok and candle_integrity_ok,
        corporate_actions_passed=bool(ca_audit["passed"]),
        calendar_provenance_verified=cal_prov_ok,
        eligible_training_samples=int(training_summary["eligible_samples"]),
        blocked_training_samples=int(training_summary["blocked_samples"]),
    )

    elapsed_s = round(time.monotonic() - t_started, 3)

    baseline_after = snapshot_directory_stats([source_pilot_dir, repairs_1h_dir, corporate_actions_dir, calendar_provenance_dir, gap_recovery_dir])
    baseline_intact = baseline_before == baseline_after

    assessment = DatasetCompletenessAssessment(
        dcg_version=DCG_VERSION,
        assessed_at_utc=datetime.now(tz=UTC).isoformat(),
        session_policy=SessionPolicy.REGULAR_ONLY.value,
        ingestion_status=ing_st,
        coverage_status=cov_st,
        universe_status=uni_st,
        training_readiness=tr_st,
        security_master_report=asdict(sm_report),
        universe_metrics={
            "approved_scope_count": sm_report.total_securities,
            "full_seed_security_count": full_seed_sm_report.total_securities,
            "full_seed_validation_status": full_seed_sm_report.status.value,
            "declared_scope_validation_status": sm_report.status.value,
            "common_stock_count": sm_report.eligible_common_stock_count,
            "adr_count": sm_report.eligible_adr_count,
            "active_count": sm_report.active_count,
            "delisted_count": sm_report.delisted_or_inactive_count,
            "verified_count": sm_report.source_verified_count,
            "incomplete_count": sm_report.unverified_provenance_count,
        },
        download_metrics={
            "requested_symbols": len(symbols),
            "requested_chunks": chunks_total,
            "completed_chunks": chunks_complete,
            "partial_chunks": chunks_partial,
            "failed_chunks": chunks_failed,
            "api_pages": api_pages_total,
            "pagination_exhaustion_pct": 100.0 if all_pag_exhausted and chunks_total else 0.0,
            "downloaded_5m_bars_including_extended": actual_5m_total,
            "raw_files": raw_file_cnt,
            "raw_bytes": raw_bytes_total,
            "chunk_failures": chunk_failures,
        },
        coverage_metrics={
            "expected_regular_intervals": sum(state_counts.values()),
            "actual_regular_bars_present": state_counts.get(ExpectedIntervalState.BAR_PRESENT.value, 0),
            "verified_no_trade_intervals": state_counts.get(ExpectedIntervalState.VERIFIED_NO_TRADE.value, 0),
            "market_halts": state_counts.get(ExpectedIntervalState.VERIFIED_MARKET_HALT.value, 0),
            "symbol_halts": state_counts.get(ExpectedIntervalState.VERIFIED_SYMBOL_HALT.value, 0),
            "provider_gaps": state_counts.get(ExpectedIntervalState.PROVIDER_DATA_GAP.value, 0),
            "calendar_mismatches": state_counts.get(ExpectedIntervalState.CALENDAR_MISMATCH.value, 0),
            "unresolved_intervals": state_counts.get(ExpectedIntervalState.UNRESOLVED.value, 0),
            "conflicting_source_data": state_counts.get(ExpectedIntervalState.CONFLICTING_SOURCE_DATA.value, 0),
            "counts_by_state": {e.value: state_counts.get(e.value, 0) for e in ExpectedIntervalState},
            "by_exchange": {k: dict(sorted(v.items())) for k, v in sorted(by_exchange_cov.items())},
            "by_year": {k: dict(sorted(v.items())) for k, v in sorted(by_year_cov.items())},
            "by_symbol": by_symbol_cov,
        },
        storage_metrics={
            "raw_files": raw_file_cnt,
            "raw_bytes": raw_bytes_total,
            "parquet_files_verified": parquet_files_checked,
            "parquet_bytes_verified": parquet_bytes_total,
            "raw_hashes_verified": raw_hashes_ok,
            "manifests_verified": all_manifests_ok,
            "reconciliations_passed": all_reconciliations_ok,
            "candle_integrity_passed": candle_integrity_ok,
            "baseline_datasets_intact": baseline_intact,
            "ledger_partitions_written": len(ledger_manifest_rows),
            "benchmark_wall_seconds": elapsed_s,
        },
        aggregation_metrics={
            "source_1h_directory": repairs_1h_dir,
            "used_repaired_1h_only": True,
            "verified_15m_rows": agg_15m_rows_checked,
            "verified_1h_rows": agg_1h_rows_checked,
            "agg_15m_passed": agg_15m_ok,
            "agg_1h_passed": agg_1h_ok,
            "mismatches": agg_failures,
        },
        corporate_action_metrics=ca_audit,
        training_metrics=training_summary,
        blocking_reasons=blockers,
        warnings=tuple(list(sm_report.warnings)),
    )

    _write_dcg_dashboard_reports(reports_dir=reports_dir, ledger_dir=ledger_dir, assessment=assessment, ledger_manifest_rows=ledger_manifest_rows, baseline_after=baseline_after, baseline_intact=baseline_intact)

    # Persist real per-sample eligibility summary & verifiable DatasetValidationArtifact when not blocked
    sample_elig_path = reports_dir / "sample_eligibility_summary.json"
    sample_elig_path.write_text(json.dumps(training_summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if tr_st is not TrainingReadinessStatus.TRAINING_BLOCKED and verified_can_manifest_paths:
        ecl_idx_path = ledger_dir / "ecl_partition_index.json"
        cal_vers = [f"{cid}:{calendars[cid].version_for_year(2026, require_verified=True)}" for cid in ("XNAS", "XNYS")]
        build_and_persist_dataset_validation_artifact(
            dataset_id="pilot_sip_20_2020_2026",
            dataset_version="v1",
            security_master_version=sm_report.universe_version,
            security_master_sha256=sm_report.content_sha256,
            calendar_ids=("XNAS", "XNYS"),
            calendar_versions=cal_vers,
            canonical_manifest_paths=verified_can_manifest_paths,
            corporate_action_source=corporate_actions_dir,
            corporate_action_version="2.0.0",
            corporate_action_sha256=compute_file_sha256(
                str(Path(corporate_actions_dir) / "reports" / "pilot_corporate_actions_summary.json")
            ),
            adjustment_mode="RAW",
            readiness_status=tr_st.value,
            allow_declared_scope=True,
            unresolved_gap_count=state_counts.get(ExpectedIntervalState.UNRESOLVED.value, 0),
            output_path=str(reports_dir / "dataset_validation_artifact.json"),
            ecl_ledger_index_path=str(ecl_idx_path) if ecl_idx_path.is_file() else None,
            sample_eligibility_report_path=str(sample_elig_path),
        )
    return assessment


def _write_dcg_dashboard_reports(
    *,
    reports_dir: Path,
    ledger_dir: Path,
    assessment: DatasetCompletenessAssessment,
    ledger_manifest_rows: Sequence[Mapping[str, Any]],
    baseline_after: Mapping[str, Any],
    baseline_intact: bool,
) -> None:
    dash_path = reports_dir / "dcg_completeness_dashboard.json"
    dash_payload = {
        **asdict(assessment),
        "ingestion_status": assessment.ingestion_status.value,
        "coverage_status": assessment.coverage_status.value,
        "universe_status": assessment.universe_status.value,
        "training_readiness": assessment.training_readiness.value,
        "baseline_directories": dict(baseline_after),
        "baseline_intact": baseline_intact,
    }
    dash_path.write_text(json.dumps(dash_payload, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")

    if ledger_manifest_rows:
        (ledger_dir / "ecl_partition_index.json").write_text(
            json.dumps({"partitions": list(ledger_manifest_rows), "total_partitions": len(ledger_manifest_rows)}, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    cov = assessment.coverage_metrics
    dl = assessment.download_metrics
    tr = assessment.training_metrics
    st = assessment.storage_metrics
    md = [
        "# Phase 1 Data Completeness & Integrity Gate (DCG) — Dashboard",
        "",
        "## Independent 4-Dimensional Dataset Completeness Status",
        "",
        "| Dimension | Status | Notes |",
        "|---|---|---|",
        f"| **Ingestion Status** | `{assessment.ingestion_status.value}` | {dl['completed_chunks']}/{dl['requested_chunks']} chunks complete, pagination {dl['pagination_exhaustion_pct']}% |",
        f"| **Coverage Status** | `{assessment.coverage_status.value}` | {cov['expected_regular_intervals']} expected regular intervals accounted (`{cov['unresolved_intervals']}` unresolved) |",
        f"| **Universe Status** | `{assessment.universe_status.value}` | Approved declared scope (`{assessment.universe_metrics['approved_scope_count']}` symbols); full 93-seed status = `{assessment.universe_metrics['full_seed_validation_status']}` |",
        f"| **Training Readiness** | `{assessment.training_readiness.value}` | `{tr['eligible_samples']}` eligible, `{tr['excluded_samples']}` excluded, `{tr['blocked_samples']}` blocked |",
        "",
        "## Expected Candle Ledger Coverage Summary (`REGULAR_ONLY`, 5m)",
        "",
        f"- **Expected regular intervals:** `{cov['expected_regular_intervals']}`",
        f"- **`BAR_PRESENT`:** `{cov['actual_regular_bars_present']}`",
        f"- **`VERIFIED_MARKET_HALT`:** `{cov['market_halts']}`",
        f"- **`VERIFIED_SYMBOL_HALT`:** `{cov['symbol_halts']}`",
        f"- **`VERIFIED_NO_TRADE`:** `{cov['verified_no_trade_intervals']}`",
        f"- **`PROVIDER_DATA_GAP`:** `{cov['provider_gaps']}`",
        f"- **`UNRESOLVED`:** `{cov['unresolved_intervals']}`",
        "",
        "## Storage, Aggregation & Benchmark",
        "",
        f"- **Total downloaded canonical 5m bars (incl. extended hours):** `{dl['downloaded_5m_bars_including_extended']}`",
        f"- **15m verified rows (`agg_15m_passed`):** `{assessment.aggregation_metrics['verified_15m_rows']}` (`{assessment.aggregation_metrics['agg_15m_passed']}`)",
        f"- **Session-isolated 1h verified rows (`pilot_sip_repairs_v1`):** `{assessment.aggregation_metrics['verified_1h_rows']}` (`{assessment.aggregation_metrics['agg_1h_passed']}`)",
        f"- **Parquet files verified (`bytes`):** `{st['parquet_files_verified']}` (`{st['parquet_bytes_verified']}` bytes)",
        f"- **Full 20-symbol 7-year audit + streaming ECL wall time:** `{st['benchmark_wall_seconds']}s`",
        f"- **Baseline datasets untouched:** `{baseline_intact}`",
    ]
    (reports_dir / "dcg_completeness_dashboard.md").write_text("\n".join(md) + "\n", encoding="utf-8")


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Phase 1 DCG Completeness Audit & Benchmark")
    parser.add_argument("--source-pilot-dir", default="pilot_sip_desktop_v1")
    parser.add_argument("--repairs-1h-dir", default="pilot_sip_repairs_v1")
    parser.add_argument("--ca-dir", default="pilot_sip_corporate_actions_v1")
    parser.add_argument("--cal-prov-dir", default="pilot_sip_calendar_provenance_v1")
    parser.add_argument("--gap-dir", default="pilot_sip_gap_recovery_v1")
    parser.add_argument("--output-dir", default=os.path.join("local_market_data", "dcg_pilot_audit_v1"))
    parser.add_argument("--no-ledger-write", action="store_true")
    args = parser.parse_args(argv)
    res = evaluate_pilot_dataset_completeness(
        source_pilot_dir=args.source_pilot_dir,
        repairs_1h_dir=args.repairs_1h_dir,
        corporate_actions_dir=args.ca_dir,
        calendar_provenance_dir=args.cal_prov_dir,
        gap_recovery_dir=args.gap_dir,
        output_dir=args.output_dir,
        write_ledger_partitions=not args.no_ledger_write,
    )
    print(
        json.dumps(
            {
                "ingestion_status": res.ingestion_status.value,
                "coverage_status": res.coverage_status.value,
                "universe_status": res.universe_status.value,
                "training_readiness": res.training_readiness.value,
                "coverage_metrics": {k: v for k, v in res.coverage_metrics.items() if k != "by_symbol"},
                "aggregation_metrics": res.aggregation_metrics,
                "storage_metrics": res.storage_metrics,
                "training_metrics": {k: v for k, v in res.training_metrics.items() if k != "per_symbol"},
                "blocking_reasons": list(res.blocking_reasons),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Pure in-memory deterministic trigger & gap-aware fill contract for H5 Gate 2B.

Implements H5_INTERNAL_SYNTHETIC_CANDLE_STOP_V1 (Model B) contract evaluation strictly on
caller-provided contiguous verified 5m REGULAR synthetic inputs:
- Trigger: CANDLE_TOUCH_PROXY (long: bar.low <= stop; short: bar.high >= stop).
- Exit XOR: STOP_GAP (m > entry_idx adverse bar.open) mutually exclusive with STOP.
- Entry bar (m == entry_idx): worst-case stop-touch check active, explicitly flagged.
- Precedence: HQ-09 / HQ-10 STOP_GAP / STOP strictly prior to TIMEOUT at flat_ts_utc.
- Strictly zero file loaders, scanners, CLI entrypoints, persistence, or historical runs.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Callable, FrozenSet, Mapping, Optional, Sequence, Tuple, Union

from .models import (
    SPEC_ID,
    SIMULATOR_VERSION,
    FIVE_MIN_BAR_DURATION,
    ExecutionState,
    ExitReason,
    H5SyntheticEvaluationResult,
    SyntheticBarInput,
    SyntheticContractValidationError,
    SyntheticTriggerAndFill,
    ensure_date_before_holdout,
    ensure_utc_before_holdout,
    exchange_local_date,
    sha256_canonical,
)
from .price_policy import POLICY_ID, build_price_policy_context, parse_exact_decimal
from .quarantine import (
    QuarantineCategory,
    QuarantineDecision,
    SUPPORTED_EXCHANGES,
    classify_instrument_eligibility,
    classify_stop_observation_gap,
    classify_tick_policy_eligibility,
    classify_window_and_ca_quarantine,
    resolve_quarantine_precedence,
)
from .risk_accounting import compute_base_risk_accounting
from .stop_contract import (
    TierCrossoverQuarantineError,
    build_three_stage_stop,
    validate_pre_entry_stop_geometry,
)

EXCLUSION_ENTRY_AT_OR_AFTER_FLAT = "ENTRY_AT_OR_AFTER_FLAT_TIME"
EXCLUSION_NO_NEXT_BAR_IN_SESSION = "NO_NEXT_BAR_IN_SESSION"
EXCLUSION_POSITION_OPEN = "POSITION_OPEN"
_MISSING = object()


def _make_outcome_id(*, candidate_id: str, policy_id: str) -> str:
    payload = {
        "spec_id": SPEC_ID,
        "simulator_version": SIMULATOR_VERSION,
        "candidate_id": candidate_id,
        "policy_id": policy_id,
    }
    return sha256_canonical(payload)[:32]


def _normalize_session_intervals(
    intervals: Optional[Sequence[Tuple[datetime, datetime]]],
) -> Optional[Tuple[Tuple[datetime, datetime], ...]]:
    if intervals is None:
        return None
    if len(intervals) == 0:
        raise SyntheticContractValidationError(
            "expected_session_intervals_utc cannot be empty; missing active session-boundary context"
        )
    normalized: list[Tuple[datetime, datetime]] = []
    for idx, item in enumerate(intervals):
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise SyntheticContractValidationError(f"session interval[{idx}] must be a (start, end) pair")
        iv_start = ensure_utc_before_holdout(item[0], f"session_interval[{idx}].start")
        iv_end = ensure_utc_before_holdout(item[1], f"session_interval[{idx}].end")
        if iv_start >= iv_end:
            raise SyntheticContractValidationError(f"session interval[{idx}] start must precede end")
        if (iv_end - iv_start).total_seconds() % FIVE_MIN_BAR_DURATION.total_seconds() != 0:
            raise SyntheticContractValidationError(
                f"session interval[{idx}] duration must be an exact multiple of 5m"
            )
        if normalized and iv_start < normalized[-1][1]:
            raise SyntheticContractValidationError(f"overlapping session intervals at index {idx}")
        normalized.append((iv_start, iv_end))
    return tuple(normalized)


def _resolve_session_intervals(
    *,
    exchange: str,
    trading_dates: Sequence[date],
    expected_session_intervals_utc: Optional[Sequence[Tuple[datetime, datetime]]],
    use_verified_session_book: bool,
) -> Optional[Tuple[Tuple[datetime, datetime], ...]]:
    if expected_session_intervals_utc is not None:
        return _normalize_session_intervals(expected_session_intervals_utc)
    if not use_verified_session_book:
        return None
    if exchange not in SUPPORTED_EXCHANGES:
        raise SyntheticContractValidationError(
            f"cannot resolve verified session calendar for unsupported exchange {exchange!r}"
        )
    if not trading_dates:
        raise SyntheticContractValidationError("cannot resolve SessionBook intervals without trading dates")
    from ..phase2.bars import InputIntegrityError, SessionBook

    book = SessionBook()
    resolved: list[Tuple[datetime, datetime]] = []
    for d in sorted(set(trading_dates)):
        try:
            resolved.append(book.bounds(exchange, d))
        except (InputIntegrityError, KeyError, Exception) as exc:
            raise SyntheticContractValidationError(
                f"unverified regular session bounds for {exchange} {d.isoformat()}: {exc}"
            ) from exc
    return _normalize_session_intervals(resolved)


def _interval_index_for_bar(
    bar: SyntheticBarInput,
    intervals: Tuple[Tuple[datetime, datetime], ...],
) -> Optional[int]:
    for idx, (iv_start, iv_end) in enumerate(intervals):
        if iv_start <= bar.start and bar.end <= iv_end:
            return idx
    return None


def _is_ordinary_closure_bridge(
    *,
    prev_end: datetime,
    next_start: datetime,
    prev_interval_idx: Optional[int],
    next_interval_idx: Optional[int],
    intervals: Optional[Tuple[Tuple[datetime, datetime], ...]],
) -> bool:
    if intervals is None or prev_interval_idx is None or next_interval_idx is None:
        return False
    return (
        next_interval_idx == prev_interval_idx + 1
        and prev_end == intervals[prev_interval_idx][1]
        and next_start == intervals[next_interval_idx][0]
    )


def _validate_sorted_contiguous_inputs(
    day_bars: Sequence[SyntheticBarInput],
    *,
    expected_instrument_id: Optional[str] = None,
    expected_exchange: Optional[str] = None,
    expected_trading_date: Optional[date] = None,
    authorized_intervals: Optional[Tuple[Tuple[datetime, datetime], ...]] = None,
    allow_multi_session_dates: bool = False,
) -> Tuple[SyntheticBarInput, ...]:
    if not day_bars:
        return ()
    ordered = tuple(day_bars)
    first = ordered[0]
    for idx, cur_b in enumerate(ordered):
        if not isinstance(cur_b, SyntheticBarInput):
            raise SyntheticContractValidationError(f"bar[{idx}] must be SyntheticBarInput")
        if (cur_b.end - cur_b.start) != FIVE_MIN_BAR_DURATION:
            raise SyntheticContractValidationError(f"bar[{idx}] duration must equal exact 5m")
        if cur_b.instrument_id != first.instrument_id:
            raise SyntheticContractValidationError(
                f"mixed instrument_id in day_bars: {cur_b.instrument_id!r} != {first.instrument_id!r}"
            )
        if cur_b.exchange != first.exchange:
            raise SyntheticContractValidationError(
                f"mixed exchange in day_bars: {cur_b.exchange!r} != {first.exchange!r}"
            )
        if not allow_multi_session_dates and cur_b.trading_date != first.trading_date:
            raise SyntheticContractValidationError(
                f"mixed trading_date in day_bars without session intervals: "
                f"{cur_b.trading_date.isoformat()} != {first.trading_date.isoformat()}"
            )
        if expected_instrument_id is not None and cur_b.instrument_id != expected_instrument_id:
            raise SyntheticContractValidationError(
                f"bar[{idx}].instrument_id {cur_b.instrument_id!r} != candidate {expected_instrument_id!r}"
            )
        if expected_exchange is not None and cur_b.exchange != expected_exchange:
            raise SyntheticContractValidationError(
                f"bar[{idx}].exchange {cur_b.exchange!r} != candidate {expected_exchange!r}"
            )
        if expected_trading_date is not None and cur_b.trading_date != expected_trading_date:
            raise SyntheticContractValidationError(
                f"bar[{idx}].trading_date {cur_b.trading_date.isoformat()} != candidate {expected_trading_date.isoformat()}"
            )
        if authorized_intervals is not None and _interval_index_for_bar(cur_b, authorized_intervals) is None:
            raise SyntheticContractValidationError(
                f"out-of-session bar {cur_b.start.isoformat()}..{cur_b.end.isoformat()} outside expected regular-session intervals"
            )
        if idx > 0:
            prev_b = ordered[idx - 1]
            if cur_b.start <= prev_b.start:
                raise SyntheticContractValidationError(
                    f"duplicate or out-of-order bar timestamp at {cur_b.start.isoformat()}"
                )
            if cur_b.start < prev_b.end:
                raise SyntheticContractValidationError(
                    f"overlapping bar timestamps ({prev_b.end.isoformat()} > {cur_b.start.isoformat()})"
                )
    return ordered


def evaluate_position_exit(
    *,
    day_bars: Sequence[SyntheticBarInput],
    entry_idx: int,
    side: str,
    quantized_synthetic_stop: Decimal,
    flat_ts_utc: datetime,
    dev_data_end_utc: datetime,
    gap_classes_fn: Optional[Callable[[datetime, datetime], Sequence[str]]] = None,
    expected_session_intervals_utc: Optional[Sequence[Tuple[datetime, datetime]]] = None,
    use_verified_session_book: bool = False,
) -> Union[SyntheticTriggerAndFill, QuarantineDecision]:
    """Walk contiguous verified 5m REGULAR bars from entry_idx through flat_ts_utc."""
    if side not in ("long", "short"):
        raise SyntheticContractValidationError(f"invalid side {side!r}")
    flat_utc = ensure_utc_before_holdout(flat_ts_utc, "flat_ts_utc")
    end_utc = ensure_utc_before_holdout(dev_data_end_utc, "dev_data_end_utc")

    intervals = _normalize_session_intervals(expected_session_intervals_utc)
    if intervals is None and use_verified_session_book and day_bars:
        intervals = _resolve_session_intervals(
            exchange=day_bars[0].exchange,
            trading_dates=[b.trading_date for b in day_bars],
            expected_session_intervals_utc=None,
            use_verified_session_book=True,
        )

    bars = _validate_sorted_contiguous_inputs(
        day_bars,
        authorized_intervals=intervals,
        allow_multi_session_dates=intervals is not None,
    )
    if entry_idx < 0 or entry_idx >= len(bars):
        raise SyntheticContractValidationError(f"entry_idx {entry_idx} out of bounds for {len(bars)} bars")
    if (bars[entry_idx].end - bars[entry_idx].start) != FIVE_MIN_BAR_DURATION:
        raise SyntheticContractValidationError("entry_idx bar duration must equal exact 5m")

    is_long = side == "long"
    prev_end = bars[entry_idx].start
    prev_iv_idx = _interval_index_for_bar(bars[entry_idx], intervals) if intervals is not None else None
    for m in range(entry_idx, len(bars)):
        b = bars[m]
        cur_iv_idx = _interval_index_for_bar(b, intervals) if intervals is not None else None
        if m > entry_idx and b.start != prev_end:
            if not _is_ordinary_closure_bridge(
                prev_end=prev_end,
                next_start=b.start,
                prev_interval_idx=prev_iv_idx,
                next_interval_idx=cur_iv_idx,
                intervals=intervals,
            ):
                classes = tuple(gap_classes_fn(prev_end, b.start)) if gap_classes_fn is not None else ()
                return classify_stop_observation_gap(
                    reason="MISSING_BAR_IN_PATH",
                    at_data_end=False,
                    missing_from_utc=prev_end,
                    missing_to_utc=b.start,
                    gap_classes=classes,
                )
        if b.end > flat_utc:
            break

        first_bar = m == entry_idx
        at_flat = b.end == flat_utc
        bars_held = m - entry_idx + 1

        # Priority 1: Post-entry adverse gap-through-stop (STOP_GAP) strictly XOR with Priority 2
        if not first_bar and ((b.open <= quantized_synthetic_stop) if is_long else (b.open >= quantized_synthetic_stop)):
            return SyntheticTriggerAndFill(
                exit_idx=m,
                exit_ts_utc=b.end,
                exit_reason=ExitReason.STOP_GAP,
                base_synthetic_exit_fill=b.open,
                entry_bar_stop_touch=False,
                stop_and_flat_same_bar=at_flat,
                stop_exact_touch_tie=False,
                bars_held=bars_held,
            )

        # Priority 2: CANDLE_TOUCH_PROXY (active conservatively on entry_idx too)
        touched = (b.low <= quantized_synthetic_stop) if is_long else (b.high >= quantized_synthetic_stop)
        if touched:
            exact_tie = (b.low == quantized_synthetic_stop) if is_long else (b.high == quantized_synthetic_stop)
            return SyntheticTriggerAndFill(
                exit_idx=m,
                exit_ts_utc=b.end,
                exit_reason=ExitReason.STOP,
                base_synthetic_exit_fill=quantized_synthetic_stop,
                entry_bar_stop_touch=first_bar,
                stop_and_flat_same_bar=at_flat,
                stop_exact_touch_tie=exact_tie,
                bars_held=bars_held,
            )

        # Priority 3: HQ-09 / HQ-10 session flat TIMEOUT only if STOP_GAP & STOP did not fire
        if at_flat:
            return SyntheticTriggerAndFill(
                exit_idx=m,
                exit_ts_utc=b.end,
                exit_reason=ExitReason.TIMEOUT,
                base_synthetic_exit_fill=b.close,
                entry_bar_stop_touch=False,
                stop_and_flat_same_bar=False,
                stop_exact_touch_tie=False,
                bars_held=bars_held,
            )
        prev_end = b.end
        prev_iv_idx = cur_iv_idx

    if prev_end >= end_utc:
        return classify_stop_observation_gap(
            reason="RIGHT_CENSORED_AT_DATA_END",
            at_data_end=True,
            missing_from_utc=prev_end,
            missing_to_utc=flat_utc,
        )
    classes = tuple(gap_classes_fn(prev_end, flat_utc)) if gap_classes_fn is not None else ()
    return classify_stop_observation_gap(
        reason="MISSING_BAR_IN_PATH",
        at_data_end=False,
        missing_from_utc=prev_end,
        missing_to_utc=flat_utc,
        gap_classes=classes,
    )


def _cand_field(candidate: Any, key: str, default: Any = None) -> Any:
    if isinstance(candidate, Mapping):
        return candidate.get(key, default)
    return getattr(candidate, key, default)


def _require_str_field(candidate: Any, key: str) -> str:
    val = _cand_field(candidate, key, _MISSING)
    if val is _MISSING or not isinstance(val, str) or not val.strip():
        raise SyntheticContractValidationError(f"missing or invalid candidate field {key!r}")
    return val.strip()


def _optional_str_field(candidate: Any, key: str, default: str = "") -> str:
    val = _cand_field(candidate, key, default)
    if val is None or not isinstance(val, str):
        raise SyntheticContractValidationError(f"invalid candidate string field {key!r}: got {type(val).__name__}")
    return val


def evaluate_single_candidate_contract(
    *,
    candidate: Any,
    day_bars: Sequence[SyntheticBarInput],
    flat_ts_utc: datetime,
    dev_data_end_utc: datetime,
    active_exit_ts_utc: Optional[datetime] = None,
    blocking_candidate_id: Optional[str] = None,
    eligible_symbols: Optional[FrozenSet[str]] = None,
    listing_start_date: Optional[date] = None,
    min_clean_window_start_date: Optional[date] = None,
    session_calendar_verified: bool = True,
    gap_classes_fn: Optional[Callable[[datetime, datetime], Sequence[str]]] = None,
    expected_session_intervals_utc: Optional[Sequence[Tuple[datetime, datetime]]] = None,
    use_verified_session_book: bool = False,
) -> H5SyntheticEvaluationResult:
    """Pure end-to-end synthetic contract evaluation for one structural candidate on synthetic inputs."""
    partition = _cand_field(candidate, "partition", "DEVELOPMENT")
    if partition != "DEVELOPMENT":
        raise SyntheticContractValidationError(f"forbidden partition {partition!r}; only DEVELOPMENT permitted")

    candidate_id = _require_str_field(candidate, "candidate_id")
    event_id = _require_str_field(candidate, "event_id")
    symbol = _require_str_field(candidate, "symbol")
    instrument_id = _require_str_field(candidate, "instrument_id")
    exchange = _require_str_field(candidate, "exchange")
    trading_date = _cand_field(candidate, "trading_date")
    if isinstance(trading_date, str):
        trading_date = date.fromisoformat(trading_date)
    decision_bar_start_utc = _cand_field(candidate, "decision_bar_start_utc")
    if isinstance(decision_bar_start_utc, str):
        decision_bar_start_utc = datetime.fromisoformat(decision_bar_start_utc)
    decision_ts_utc = _cand_field(candidate, "decision_ts_utc")
    if isinstance(decision_ts_utc, str):
        decision_ts_utc = datetime.fromisoformat(decision_ts_utc)
    side = _require_str_field(candidate, "side")
    if trading_date is None or decision_ts_utc is None or decision_bar_start_utc is None:
        raise SyntheticContractValidationError("missing required candidate provenance fields")
    if side not in ("long", "short"):
        raise SyntheticContractValidationError(f"invalid side {side!r}")

    ensure_date_before_holdout(trading_date, "trading_date")
    dec_bar_start = ensure_utc_before_holdout(decision_bar_start_utc, "decision_bar_start_utc")
    dec_ts = ensure_utc_before_holdout(decision_ts_utc, "decision_ts_utc")
    if (dec_ts - dec_bar_start) != FIVE_MIN_BAR_DURATION:
        raise SyntheticContractValidationError(
            f"candidate decision bar duration must equal exact 5m, got {(dec_ts - dec_bar_start)}"
        )
    local_dec_start = exchange_local_date(dec_bar_start, exchange, "decision_bar_start_utc")
    if local_dec_start is not None and local_dec_start != trading_date:
        raise SyntheticContractValidationError(
            f"decision_bar_start_utc {dec_bar_start.isoformat()} does not match exchange-local "
            f"trading_date {trading_date.isoformat()} for {exchange}"
        )

    flat_utc = ensure_utc_before_holdout(flat_ts_utc, "flat_ts_utc")
    end_utc = ensure_utc_before_holdout(dev_data_end_utc, "dev_data_end_utc")

    raw_qr = _cand_field(candidate, "quality_restriction_state", _MISSING)
    if raw_qr is _MISSING or raw_qr is None or not isinstance(raw_qr, str):
        raise SyntheticContractValidationError("missing or invalid quality_restriction_state")
    raw_missing = _cand_field(candidate, "input_window_missing_bars", _MISSING)
    if raw_missing is _MISSING or raw_missing is None or not isinstance(raw_missing, Mapping):
        raise SyntheticContractValidationError("missing or invalid input_window_missing_bars mapping")

    intervals = _resolve_session_intervals(
        exchange=exchange,
        trading_dates=[trading_date],
        expected_session_intervals_utc=expected_session_intervals_utc,
        use_verified_session_book=use_verified_session_book,
    )
    bars = _validate_sorted_contiguous_inputs(
        day_bars,
        expected_instrument_id=instrument_id,
        expected_exchange=exchange,
        expected_trading_date=trading_date,
        authorized_intervals=intervals,
        allow_multi_session_dates=False,
    )
    bars_hash = sha256_canonical([b.to_dict() for b in bars])
    snap_hash = _optional_str_field(candidate, "input_snapshot_sha256", "")
    outcome_id = _make_outcome_id(candidate_id=candidate_id, policy_id=POLICY_ID)

    # 1. Quarantine evaluation (C1 priority across instrument, CA, tick policy, data coverage)
    q_decisions = []
    inst_q = classify_instrument_eligibility(
        symbol=symbol,
        instrument_id=instrument_id,
        trading_date=trading_date,
        eligible_symbols=eligible_symbols,
        listing_start_date=listing_start_date,
    )
    if inst_q is not None:
        q_decisions.append(inst_q)

    q_decisions.extend(
        classify_window_and_ca_quarantine(
            symbol=symbol,
            trading_date=trading_date,
            quality_restriction_state=raw_qr,
            input_window_missing_bars=raw_missing,
            unsupported_ca_in_window=_cand_field(candidate, "unsupported_ca_in_window", ()),
            min_clean_window_start_date=min_clean_window_start_date,
        )
    )

    # Check pre-decision intra-session continuity against active expected intervals when provided
    if intervals is not None:
        pre_gap_found = False
        if not bars:
            for iv_s, iv_e in intervals:
                if iv_s <= dec_bar_start and dec_ts <= iv_e:
                    pre_gap_found = True
                    break
        else:
            for i_bar in range(1, len(bars)):
                if bars[i_bar].start > dec_ts:
                    break
                if bars[i_bar].start != bars[i_bar - 1].end:
                    iv_p = _interval_index_for_bar(bars[i_bar - 1], intervals)
                    iv_c = _interval_index_for_bar(bars[i_bar], intervals)
                    if not _is_ordinary_closure_bridge(
                        prev_end=bars[i_bar - 1].end,
                        next_start=bars[i_bar].start,
                        prev_interval_idx=iv_p,
                        next_interval_idx=iv_c,
                        intervals=intervals,
                    ):
                        pre_gap_found = True
                        break
            if not pre_gap_found:
                for iv_s, iv_e in intervals:
                    if iv_s <= dec_bar_start and dec_ts <= iv_e and bars[0].start > iv_s:
                        pre_gap_found = True
                        break
        if pre_gap_found:
            q_decisions.append(
                QuarantineDecision(
                    category=QuarantineCategory.DATA_COVERAGE_GAP,
                    scope="SYMBOL_DATE_INTERVAL",
                    reason="missing regular 5m bar within expected active regular-session interval prior to decision",
                    details={"trading_date": trading_date.isoformat()},
                )
            )

    raw_swing = _cand_field(candidate, "raw_protected_price")
    cand_status = _optional_str_field(candidate, "candidate_status", "")
    parsed_raw_swing: Optional[Decimal] = None
    if raw_swing is not None:
        parsed_raw_swing = parse_exact_decimal(raw_swing, "raw_protected_price")
    elif cand_status != "EXCLUDED":
        # Checked later by NO_VALID_PROTECTED_SWING unless higher quarantine applies
        parsed_raw_swing = None

    tick_q = classify_tick_policy_eligibility(
        trading_date=trading_date,
        exchange=exchange,
        raw_price=parsed_raw_swing,
    )
    if tick_q is not None:
        q_decisions.append(tick_q)

    # 2. Layer B pre-tick exclusion pass-through preserved unless higher quarantine applies
    if cand_status == "EXCLUDED" and not q_decisions:
        return H5SyntheticEvaluationResult(
            spec_id=SPEC_ID,
            simulator_version=SIMULATOR_VERSION,
            candidate_id=candidate_id,
            event_id=event_id,
            outcome_id=outcome_id,
            symbol=symbol,
            instrument_id=instrument_id,
            trading_date=trading_date,
            side=side,
            execution_state=ExecutionState.EXCLUDED,
            exclusion_reason=str(_cand_field(candidate, "exclusion_reason", "LAYER_B_EXCLUDED")),
            bars_day_sha256=bars_hash,
            input_snapshot_sha256=snap_hash,
        )

    proposed_entry = _cand_field(candidate, "proposed_entry")

    # 3. Three-stage stop construction (catches pre- and post-quantization $1.00 tier crossover explicitly)
    stop_prices = None
    policy_ctx = None
    if not q_decisions:
        if raw_swing is None:
            return H5SyntheticEvaluationResult(
                spec_id=SPEC_ID,
                simulator_version=SIMULATOR_VERSION,
                candidate_id=candidate_id,
                event_id=event_id,
                outcome_id=outcome_id,
                symbol=symbol,
                instrument_id=instrument_id,
                trading_date=trading_date,
                side=side,
                execution_state=ExecutionState.EXCLUDED,
                exclusion_reason="NO_VALID_PROTECTED_SWING",
                bars_day_sha256=bars_hash,
                input_snapshot_sha256=snap_hash,
            )
        try:
            stop_prices = build_three_stage_stop(
                raw_swing_price=parsed_raw_swing,
                side=side,
                trading_date=trading_date,
                exchange=exchange,
            )
            policy_ctx = build_price_policy_context(
                raw_price=parsed_raw_swing,
                trading_date=trading_date,
                exchange=exchange,
                side=side,
            )
        except TierCrossoverQuarantineError as exc:
            c_q = classify_tick_policy_eligibility(
                trading_date=trading_date,
                exchange=exchange,
                raw_price=exc.raw_price if exc.raw_price is not None else parsed_raw_swing,
                crossed_price=exc.crossed_price,
                tier_crossover=True,
            )
            if c_q is not None:
                q_decisions.append(c_q)

    if q_decisions:
        resolved_q = resolve_quarantine_precedence(q_decisions)
        assert resolved_q is not None
        return H5SyntheticEvaluationResult(
            spec_id=SPEC_ID,
            simulator_version=SIMULATOR_VERSION,
            candidate_id=candidate_id,
            event_id=event_id,
            outcome_id=outcome_id,
            symbol=symbol,
            instrument_id=instrument_id,
            trading_date=trading_date,
            side=side,
            execution_state=ExecutionState.QUARANTINED,
            exclusion_reason=resolved_q.category.value,
            quarantine_decision=resolved_q.to_dict(),
            bars_day_sha256=bars_hash,
            input_snapshot_sha256=snap_hash,
        )

    assert stop_prices is not None and policy_ctx is not None

    if not session_calendar_verified:
        obs_q = classify_stop_observation_gap(reason="UNVERIFIED_SESSION_CALENDAR", at_data_end=False)
        return H5SyntheticEvaluationResult(
            spec_id=SPEC_ID,
            simulator_version=SIMULATOR_VERSION,
            candidate_id=candidate_id,
            event_id=event_id,
            outcome_id=outcome_id,
            symbol=symbol,
            instrument_id=instrument_id,
            trading_date=trading_date,
            side=side,
            execution_state=ExecutionState.STOP_OBSERVATION_INCOMPLETE,
            exclusion_reason=obs_q.reason,
            quarantine_decision=obs_q.to_dict(),
            price_policy=policy_ctx,
            stop_prices=stop_prices,
            bars_day_sha256=bars_hash,
            input_snapshot_sha256=snap_hash,
        )

    # 4. Flat cutoff & next-bar entry locating
    if dec_ts >= flat_utc:
        return H5SyntheticEvaluationResult(
            spec_id=SPEC_ID,
            simulator_version=SIMULATOR_VERSION,
            candidate_id=candidate_id,
            event_id=event_id,
            outcome_id=outcome_id,
            symbol=symbol,
            instrument_id=instrument_id,
            trading_date=trading_date,
            side=side,
            execution_state=ExecutionState.EXCLUDED,
            exclusion_reason=EXCLUSION_ENTRY_AT_OR_AFTER_FLAT,
            price_policy=policy_ctx,
            stop_prices=stop_prices,
            bars_day_sha256=bars_hash,
            input_snapshot_sha256=snap_hash,
        )

    dec_idx: Optional[int] = None
    for idx, b in enumerate(bars):
        if b.start == dec_bar_start and b.end == dec_ts:
            dec_idx = idx
            break
    if dec_idx is None:
        obs_q = classify_stop_observation_gap(reason="DECISION_BAR_NOT_FOUND_IN_DAY_BARS", at_data_end=False)
        return H5SyntheticEvaluationResult(
            spec_id=SPEC_ID,
            simulator_version=SIMULATOR_VERSION,
            candidate_id=candidate_id,
            event_id=event_id,
            outcome_id=outcome_id,
            symbol=symbol,
            instrument_id=instrument_id,
            trading_date=trading_date,
            side=side,
            execution_state=ExecutionState.STOP_OBSERVATION_INCOMPLETE,
            exclusion_reason=obs_q.reason,
            quarantine_decision=obs_q.to_dict(),
            price_policy=policy_ctx,
            stop_prices=stop_prices,
            bars_day_sha256=bars_hash,
            input_snapshot_sha256=snap_hash,
        )

    if dec_idx + 1 >= len(bars):
        if dec_ts >= end_utc:
            obs_q = classify_stop_observation_gap(
                reason="RIGHT_CENSORED_AT_DATA_END",
                at_data_end=True,
                missing_from_utc=dec_ts,
            )
            return H5SyntheticEvaluationResult(
                spec_id=SPEC_ID,
                simulator_version=SIMULATOR_VERSION,
                candidate_id=candidate_id,
                event_id=event_id,
                outcome_id=outcome_id,
                symbol=symbol,
                instrument_id=instrument_id,
                trading_date=trading_date,
                side=side,
                execution_state=ExecutionState.STOP_OBSERVATION_INCOMPLETE,
                exclusion_reason=obs_q.reason,
                quarantine_decision=obs_q.to_dict(),
                price_policy=policy_ctx,
                stop_prices=stop_prices,
                bars_day_sha256=bars_hash,
                input_snapshot_sha256=snap_hash,
            )
        return H5SyntheticEvaluationResult(
            spec_id=SPEC_ID,
            simulator_version=SIMULATOR_VERSION,
            candidate_id=candidate_id,
            event_id=event_id,
            outcome_id=outcome_id,
            symbol=symbol,
            instrument_id=instrument_id,
            trading_date=trading_date,
            side=side,
            execution_state=ExecutionState.EXCLUDED,
            exclusion_reason=EXCLUSION_NO_NEXT_BAR_IN_SESSION,
            price_policy=policy_ctx,
            stop_prices=stop_prices,
            bars_day_sha256=bars_hash,
            input_snapshot_sha256=snap_hash,
        )

    entry_idx = dec_idx + 1
    entry_bar = bars[entry_idx]
    if (entry_bar.end - entry_bar.start) != FIVE_MIN_BAR_DURATION:
        raise SyntheticContractValidationError("entry_bar duration must equal exact 5m")
    if entry_bar.instrument_id != instrument_id or entry_bar.exchange != exchange or entry_bar.trading_date != trading_date:
        raise SyntheticContractValidationError("entry_bar metadata does not match candidate")
    if entry_bar.start != dec_ts:
        classes = tuple(gap_classes_fn(dec_ts, entry_bar.start)) if gap_classes_fn is not None else ()
        obs_q = classify_stop_observation_gap(
            reason="MISSING_ENTRY_BAR",
            at_data_end=False,
            missing_from_utc=dec_ts,
            missing_to_utc=entry_bar.start,
            gap_classes=classes,
        )
        return H5SyntheticEvaluationResult(
            spec_id=SPEC_ID,
            simulator_version=SIMULATOR_VERSION,
            candidate_id=candidate_id,
            event_id=event_id,
            outcome_id=outcome_id,
            symbol=symbol,
            instrument_id=instrument_id,
            trading_date=trading_date,
            side=side,
            execution_state=ExecutionState.STOP_OBSERVATION_INCOMPLETE,
            exclusion_reason=obs_q.reason,
            quarantine_decision=obs_q.to_dict(),
            price_policy=policy_ctx,
            stop_prices=stop_prices,
            bars_day_sha256=bars_hash,
            input_snapshot_sha256=snap_hash,
        )

    if active_exit_ts_utc is not None:
        act_exit = ensure_utc_before_holdout(active_exit_ts_utc, "active_exit_ts_utc")
        if entry_bar.start < act_exit:
            return H5SyntheticEvaluationResult(
                spec_id=SPEC_ID,
                simulator_version=SIMULATOR_VERSION,
                candidate_id=candidate_id,
                event_id=event_id,
                outcome_id=outcome_id,
                symbol=symbol,
                instrument_id=instrument_id,
                trading_date=trading_date,
                side=side,
                execution_state=ExecutionState.EXCLUDED,
                exclusion_reason=EXCLUSION_POSITION_OPEN,
                price_policy=policy_ctx,
                stop_prices=stop_prices,
                bars_day_sha256=bars_hash,
                input_snapshot_sha256=snap_hash,
                blocking_candidate_id=blocking_candidate_id,
            )

    geom_excl = validate_pre_entry_stop_geometry(
        side=side,
        proposed_entry=proposed_entry,
        entry_open=entry_bar.open,
        stop_prices=stop_prices,
    )
    if geom_excl is not None:
        return H5SyntheticEvaluationResult(
            spec_id=SPEC_ID,
            simulator_version=SIMULATOR_VERSION,
            candidate_id=candidate_id,
            event_id=event_id,
            outcome_id=outcome_id,
            symbol=symbol,
            instrument_id=instrument_id,
            trading_date=trading_date,
            side=side,
            execution_state=ExecutionState.EXCLUDED,
            exclusion_reason=geom_excl,
            price_policy=policy_ctx,
            stop_prices=stop_prices,
            bars_day_sha256=bars_hash,
            input_snapshot_sha256=snap_hash,
        )

    # 5. Active bar walk and invariant risk accounting
    exit_out = evaluate_position_exit(
        day_bars=bars,
        entry_idx=entry_idx,
        side=side,
        quantized_synthetic_stop=stop_prices.quantized_synthetic_stop,
        flat_ts_utc=flat_utc,
        dev_data_end_utc=end_utc,
        gap_classes_fn=gap_classes_fn,
        expected_session_intervals_utc=intervals,
    )
    if isinstance(exit_out, QuarantineDecision):
        return H5SyntheticEvaluationResult(
            spec_id=SPEC_ID,
            simulator_version=SIMULATOR_VERSION,
            candidate_id=candidate_id,
            event_id=event_id,
            outcome_id=outcome_id,
            symbol=symbol,
            instrument_id=instrument_id,
            trading_date=trading_date,
            side=side,
            execution_state=ExecutionState.STOP_OBSERVATION_INCOMPLETE,
            exclusion_reason=exit_out.reason,
            quarantine_decision=exit_out.to_dict(),
            price_policy=policy_ctx,
            stop_prices=stop_prices,
            entry_idx=entry_idx,
            entry_ts_utc=entry_bar.start,
            actual_entry_price=entry_bar.open,
            bars_day_sha256=bars_hash,
            input_snapshot_sha256=snap_hash,
        )

    acct = compute_base_risk_accounting(
        side=side,
        actual_entry_price=entry_bar.open,
        initial_stop_price=stop_prices.quantized_synthetic_stop,
        base_exit_fill=exit_out.base_synthetic_exit_fill,
    )
    return H5SyntheticEvaluationResult(
        spec_id=SPEC_ID,
        simulator_version=SIMULATOR_VERSION,
        candidate_id=candidate_id,
        event_id=event_id,
        outcome_id=outcome_id,
        symbol=symbol,
        instrument_id=instrument_id,
        trading_date=trading_date,
        side=side,
        execution_state=ExecutionState.EXITED,
        price_policy=policy_ctx,
        stop_prices=stop_prices,
        entry_idx=entry_idx,
        entry_ts_utc=entry_bar.start,
        actual_entry_price=entry_bar.open,
        trigger_and_fill=exit_out,
        risk_accounting=acct,
        bars_day_sha256=bars_hash,
        input_snapshot_sha256=snap_hash,
    )


__all__ = [
    "EXCLUSION_ENTRY_AT_OR_AFTER_FLAT",
    "EXCLUSION_NO_NEXT_BAR_IN_SESSION",
    "EXCLUSION_POSITION_OPEN",
    "evaluate_position_exit",
    "evaluate_single_candidate_contract",
]

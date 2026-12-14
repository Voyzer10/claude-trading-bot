"""Run one frozen hypothesis over canonical bars and produce a deterministic report (+ optional evidence files).

Flow (fail closed at every step):
1. frozen spec verified and registered; strategy id/version must match;
2. input series checked: identity, timeframe/adjustment, exchange, universe membership, provenance (quality status,
   synthetic flag), completeness vs the verified calendar, evaluation window and the sealed 2026+ partition; bars on
   the session-open grid; and, for every session with bars, the session-flat bound must be a bar close (R1-05). This
   refuses e.g. 1h bars with a flat after 15:30 ET (6.5 h sessions), and any 1h series containing an early-close
   (13:00 ET) session unless the flat is 12:30 ET or earlier: a documented usability limit of the 1h timeframe;
3. time-major processing (F-01): for each global bar-start timestamp T (ascending), every symbol's bar starting at
   T is first made visible, then the strategy is asked for candidates (single-symbol: one deep copy per symbol;
   cross-sectional: one ``DecisionBatch`` per T). Nothing that starts after T is reachable by any strategy object;
4. admission at decision time T+step (F-02/F-03), in the frozen ``execution.tie_break_policy`` order (F-09):
   release reservations whose release time <= T+step; per candidate check universe, the symbol's reservation,
   decision-time execution checks (session, flat, tick, stop side and minimum distance at the signal close) and the
   portfolio cap counting every active reservation including those made earlier in the same batch; then reserve.
   Only then are the reserved candidates simulated. A reservation is released at: CLOSED -> exit time;
   CANCELLED_BEFORE_ENTRY -> the entry bar start (the decision time, so only later decisions can reuse it);
   ENTRY_UNRESOLVED / UNRESOLVED_AFTER_ENTRY -> the latest possible exit of that session under this model;
5. outcomes, gross and net metrics (completed trades only, nothing imputed), completeness, frozen acceptance,
   validation checks; every count must reconcile and the exposure cap is re-verified after the run;
6. every generated candidate gets exactly one deterministic decision record (F-11) in ``report.candidate_decisions``.

Strategies see immutable snapshots (M-02); ``DecisionBatch.latest`` holds only warm-up-eligible symbols (M-03).
Metrics are per-trade R only; there is no capital or risk-budget model (F-10), disclosed in ``report.limitations``.

run_id = sha256(spec hash, dataset fingerprint, harness/cost/execution versions, strategy id/version). The report has
no wall-clock values, so the same frozen spec on the same data yields a byte-identical report.
"""
from __future__ import annotations

import copy
import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .acceptance import Q, completeness_record, evaluate
from .data import (TIMEFRAME_STEP, BarSeries, CausalBarView, HarnessDataError, HoldoutDataError, VisibleHistory,
                   dataset_fingerprint, session_bounds_lookup)
from .execution import TradeOutcome, decision_time_check, latest_exit_bound_utc, simulate_candidate
from .metrics import r_metrics
from .registry import HypothesisRegistry
from .spec import COST_MODEL_VERSION, DEVELOPMENT_CUTOFF_UTC, EXECUTION_MODEL_ID, HARNESS_VERSION, FrozenSpec
from .splits import evaluation_bounds_utc, fold_id, fold_of, plan_folds
from .strategy import Candidate, CrossSectionalStrategy, DecisionBatch, Strategy

UNRESOLVED = ("ENTRY_UNRESOLVED", "UNRESOLVED_AFTER_ENTRY")
# F-09: implementations of the frozen tie-break policies (spec.TIE_BREAK_POLICIES). The key uses only the candidate's
# own decision-time identity, never performance, outcomes or later prices. One candidate per symbol per batch is
# enforced, so (symbol) is a total order within a batch.
TIE_BREAK_KEYS = {"SYMBOL_ASCENDING": lambda c: c.symbol}
LIMITATIONS = {
    "F-10_capital_model": "NOT MODELLED. Outcomes are per-trade R (gross and net) with outcome counts and a position-count "
                          "cap. No portfolio equity curve, compounded return, capital-based drawdown, CAGR or portfolio "
                          "risk-compliance claim may be derived from this report.",
    "partial_fills": "NOT MODELLED. All-or-none simplified fills; bar volume is not proof of queue priority or full size.",
}
REASON_TEXT = {
    "BEFORE_EVALUATION_START": "signal before the frozen evaluation window",
    "NOT_IN_UNIVERSE_AT_SIGNAL": "symbol not a universe member on the signal session",
    "POSITION_OPEN": "symbol already holds a reservation",
    "POSITION_STATE_UNKNOWN": "symbol holds an unresolved reservation",
    "MAX_CONCURRENT_POSITIONS": "portfolio position cap reached at decision time",
    "FIRST_BAR_OF_SESSION": "first bar of the session excluded by the spec",
    "NO_ENTRY_BAR_IN_SESSION": "no further bar in the session by the calendar",
    "ENTRY_AT_OR_AFTER_SESSION_FLAT": "entry bar would end after the session flat cutoff",
    "TICK_SIZE_UNKNOWN": "tick size unknown for symbol/date/price",
    "STOP_NOT_ON_TICK": "stop not on the tick grid",
    "STOP_INVALID_AFTER_ROUNDING": "stop invalid after tick rounding",
    "STOP_ON_WRONG_SIDE_AT_SIGNAL": "stop not on the protective side of the signal close",
    "STOP_DISTANCE_BELOW_MINIMUM_AT_SIGNAL": "stop closer than the frozen minimum at the signal close",
}


class HarnessRunError(RuntimeError):
    pass


def _json(o: Any) -> bytes:
    return json.dumps(o, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _check_inputs(frozen: FrozenSpec, series: Sequence[BarSeries], eval_end_excl: datetime) -> List[Dict[str, Any]]:
    spec = frozen.spec
    d = spec.data
    seen = set()
    completeness = []
    for s in series:
        if s.symbol in seen:
            raise HarnessRunError(f"duplicate series for {s.symbol}")
        seen.add(s.symbol)
        if (s.timeframe, s.adjustment) != (d.timeframe, d.adjustment):
            raise HarnessDataError(f"{s.symbol}: series {s.timeframe}/{s.adjustment} != spec {d.timeframe}/{d.adjustment}")
        if s.exchange not in spec.session.exchanges:
            raise HarnessDataError(f"{s.symbol}: exchange {s.exchange} not declared in the spec")
        if spec.universe.member(s.symbol) is None:
            raise HarnessDataError(f"{s.symbol}: not a member of universe {spec.universe.universe_id}")
        p = s.provenance
        if p.quality_status not in d.accepted_quality_statuses:
            raise HarnessDataError(f"{s.symbol}: provenance quality_status {p.quality_status!r} not accepted by the spec")
        if p.is_synthetic and not d.allow_synthetic:
            raise HarnessDataError(f"{s.symbol}: synthetic data refused by the spec")
        if s.bars and s.bars[-1].end_utc > eval_end_excl:
            raise HarnessDataError(f"{s.symbol}: data extends beyond the frozen evaluation window")
        if s.bars and s.bars[-1].end_utc > DEVELOPMENT_CUTOFF_UTC:
            raise HoldoutDataError(f"{s.symbol}: data reaches the sealed 2026+ partition")
        mf = s.missing_fraction()
        if mf > d.max_missing_bar_fraction:
            raise HarnessDataError(f"{s.symbol}: missing-bar fraction {mf:.6f} exceeds the frozen limit {d.max_missing_bar_fraction}")
        for b in s.bars:   # F-07: bars must lie on the session-open grid so the flat bound is exact
            if (b.start_utc - s.session_bounds(b.session_date)[0]) % s.step:
                raise HarnessDataError(f"{s.symbol} bar at {b.start_utc.isoformat()} is not aligned to the session-open grid")
        for sd in sorted({b.session_date for b in s.bars}):   # F-07 / R1-05: SESSION_FLAT must be able to fire
            bounds = s.session_bounds(sd)
            bound = latest_exit_bound_utc(bounds, spec, sd, s.step)
            if (bound - bounds[0]) % s.step or bound <= bounds[0]:
                raise HarnessDataError(
                    f"{s.symbol}: timeframe {s.timeframe} cannot reach the session-flat bound {bound.isoformat()} on "
                    f"{sd.isoformat()} (session {bounds[0].isoformat()}..{bounds[1].isoformat()}): it is not a bar close "
                    f"on the session-open grid; this (timeframe, session) combination is refused (fail closed)")
        sched = spec.execution.tick_schedule
        uncovered = sorted({b.session_date for b in s.bars if sched.rule_for(s.symbol, b.session_date, s.exchange) is None})
        if uncovered:
            raise HarnessDataError(f"{s.symbol}: tick-size schedule {sched.schedule_id} does not cover session "
                                   f"{uncovered[0].isoformat()} (tick size unknown; fail closed)")
        completeness.append({"symbol": s.symbol, "bars": len(s), "expected_bars": s.expected_bars,
                             "missing_bars": s.missing_bars, "missing_fraction": str(mf.quantize(Q)),
                             "zero_volume_bars": s.zero_volume_bars})
    return sorted(completeness, key=lambda c: c["symbol"])   # independent of input order (F-01)


def run_frozen_hypothesis(frozen: FrozenSpec, strategy: Strategy, series: Sequence[BarSeries], *,
                          registry: HypothesisRegistry, out_dir: Optional[Path] = None) -> Dict[str, Any]:
    registry.assert_runnable(frozen)
    spec = frozen.spec
    single, cross = isinstance(strategy, Strategy), isinstance(strategy, CrossSectionalStrategy)
    if single and cross:
        raise HarnessRunError("strategy implements both on_bar and on_batch; its mode is ambiguous")
    if not (single or cross):
        raise HarnessRunError("strategy does not implement the Strategy or CrossSectionalStrategy protocol")
    mode = "SINGLE_SYMBOL" if single else "CROSS_SECTIONAL"
    if (strategy.strategy_id, strategy.version) != (spec.strategy_id, spec.version):
        raise HarnessRunError("strategy id/version does not match the frozen spec")
    if not series:
        raise HarnessRunError("no input series")
    eval_start, eval_end_excl = evaluation_bounds_utc(spec.splits)
    completeness = _check_inputs(frozen, series, eval_end_excl)
    # OD-1 / OD-2 (R1-01): a run is a real-data run when the spec forbids synthetic data OR any supplied series is not
    # synthetic, whatever allow_synthetic says; it then needs every frozen contract, or fails closed.
    real_data = (not spec.data.allow_synthetic) or any(not s.provenance.is_synthetic for s in series)
    if real_data:
        missing = []
        if spec.acceptance.max_incomplete_outcome_rate is None:
            missing.append("acceptance.max_incomplete_outcome_rate")
        if not spec.execution.tick_schedule.is_verified_for_real_data():
            missing.append("execution.tick_schedule verified by a primary source")
        if missing:
            raise HarnessRunError(f"real-data run refused; frozen contract incomplete: {missing}")
    folds = plan_folds(spec.splits)
    data_fp = dataset_fingerprint(series)
    run_id = _sha(_json({"spec_sha256": frozen.sha256, "dataset_fingerprint": data_fp, "harness_version": HARNESS_VERSION,
                         "cost_model_version": COST_MODEL_VERSION, "execution_model": EXECUTION_MODEL_ID,
                         "strategy": [strategy.strategy_id, strategy.version]}))
    by_symbol = {s.symbol: s for s in series}
    view_sessions: Dict[Tuple[str, Any], Any] = {}   # R1-06 / R2-03: per (symbol, session) lookup, current session only

    # 3+4. time-major generation and decision-time admission (F-01, F-02, F-03)
    step = TIMEFRAME_STEP[spec.data.timeframe]
    syms = sorted(by_symbol)
    try:   # state ownership: the prototype is never called; each instance owns its symbol (or the run)
        owners = {sym: copy.deepcopy(strategy) for sym in syms} if mode == "SINGLE_SYMBOL" else {"*": copy.deepcopy(strategy)}
    except Exception as e:  # noqa: BLE001
        raise HarnessRunError(f"strategy instance could not be created by deep copy: {e!r}") from e
    visible: Dict[str, VisibleHistory] = {sym: VisibleHistory() for sym in syms}
    ptr = {sym: 0 for sym in syms}
    timestamps = sorted({b.start_utc for x in series for b in x.bars})
    warmup = spec.data.min_history_bars
    cap = spec.risk.max_concurrent_positions
    rejected: Counter = Counter()
    outcomes: List[TradeOutcome] = []
    reservations: Dict[str, Tuple[Optional[datetime], bool]] = {}   # symbol -> (release time, state unresolved)
    emitted_n = before_start = batches = max_reserved = 0
    tie_key = TIE_BREAK_KEYS[spec.execution.tie_break_policy]
    records: List[Dict[str, Any]] = []        # F-11: one working record per generated candidate (run-internal)
    rec_of: Dict[str, Dict[str, Any]] = {}
    final: Dict[str, MappingProxyType] = {}   # R1-14: frozen at its terminal state; nothing can change it afterwards

    def view_of(sym: str) -> CausalBarView:   # M-02: an immutable snapshot of what is visible now
        snap = visible[sym].snapshot()
        sd = snap[len(snap) - 1].session_date
        fn = view_sessions.get((sym, sd))
        if fn is None:
            fn = view_sessions[(sym, sd)] = session_bounds_lookup(by_symbol[sym], sd)
        return CausalBarView._over_visible(sym, snap, len(snap) - 1, fn)

    def finish(rec: Dict[str, Any], state: str, reason: str, **kw: Any) -> None:
        finish_record(final, rec, state, reason, **kw)

    for T in timestamps:
        in_batch = []
        for sym in syms:   # complete the batch before any strategy call
            bars_ = by_symbol[sym].bars
            k = ptr[sym]
            if k < len(bars_) and bars_[k].start_utc == T:
                visible[sym].append(bars_[k])
                ptr[sym] = k + 1
                in_batch.append(sym)
        decision_time = T + step
        views = {sym: view_of(sym) for sym in in_batch if len(visible[sym]) >= warmup}   # warm-up eligible only
        cands: List[Tuple[str, int, Candidate]] = []
        if mode == "SINGLE_SYMBOL":
            for sym in sorted(views):
                c = owners[sym].on_bar(views[sym], spec)
                if c is None:
                    continue
                if not isinstance(c, Candidate) or c.symbol != sym or not _is_decision_bar_utc(c.signal_bar_start_utc, T):
                    raise HarnessRunError(f"{sym}: candidate must be a Candidate for the current decision bar, with "
                                          f"signal_bar_start_utc in UTC (R2-01)")
                cands.append((sym, views[sym].index, c))
        elif views:
            batches += 1
            latest = {sym: view_of(sym) for sym in syms if len(visible[sym]) >= warmup}      # M-03: eligible only
            res = owners["*"].on_batch(DecisionBatch(T, decision_time, MappingProxyType(views), MappingProxyType(latest)), spec)
            if res is None or isinstance(res, (str, bytes)) or not isinstance(res, (list, tuple)):
                raise HarnessRunError("on_batch must return a list or tuple of Candidates")
            seen_syms = set()
            for c in res:
                if not isinstance(c, Candidate) or c.symbol not in views or not _is_decision_bar_utc(c.signal_bar_start_utc, T):
                    raise HarnessRunError("cross-sectional candidate must be a Candidate for a symbol of the current batch, "
                                          "with signal_bar_start_utc in UTC (R2-01)")
                if c.symbol in seen_syms:
                    raise HarnessRunError(f"{c.symbol}: more than one candidate in one batch")
                seen_syms.add(c.symbol)
                cands.append((c.symbol, views[c.symbol].index, c))
        cands.sort(key=lambda e: tie_key(e[2]))   # frozen tie-break policy (F-09)
        emitted_n += len(cands)
        for pos, (sym, i, c) in enumerate(cands):
            cid = "cand-" + _sha(_json([frozen.sha256, sym, T.isoformat()]))[:24]   # R2-01: from the decision bar T
            rec = {"candidate_id": cid, "candidate_sequence": len(records), "decision_batch_id": f"batch-{T.isoformat()}",
                   "tie_break_policy": spec.execution.tie_break_policy, "tie_break_position": pos,
                   "strategy_id": spec.strategy_id, "strategy_version": spec.version, "spec_sha256": frozen.sha256,
                   "execution_model_id": EXECUTION_MODEL_ID, "symbol": sym, "direction": c.direction,
                   "signal_bar_start_utc": T.isoformat(), "decision_time_utc": decision_time.isoformat(),
                   "warmup_eligible": True, "universe_member_at_signal": None, "capacity_at_decision": None,
                   "reservation_status": "NOT_RESERVED", "admission_status": "REJECTED", "simulation_status": "NOT_SIMULATED",
                   "slot_release_utc": None}
            records.append(rec)
            rec_of[cid] = rec
        if T < eval_start:
            before_start += len(cands)
            for rec in records[len(records) - len(cands):]:
                finish(rec, "REJECTED_BEFORE_EVALUATION_START", "BEFORE_EVALUATION_START")
            continue
        batch_recs = records[len(records) - len(cands):]
        for k in [k for k, (rel, _) in reservations.items() if rel is not None and rel <= decision_time]:
            del reservations[k]
        reserved_now: List[Tuple[str, int, Candidate, Dict[str, Any]]] = []
        for (sym, i, c), rec in zip(cands, batch_recs):   # phase A: decide with signal-time information only, reserve
            sig = by_symbol[sym].bars[i]
            member = spec.universe.is_member(sym, sig.session_date)
            rec["universe_member_at_signal"] = member
            rec["capacity_at_decision"] = {"active_reservations": len(reservations), "cap": cap}
            if not member:
                reason = "NOT_IN_UNIVERSE_AT_SIGNAL"
            elif sym in reservations:
                reason = "POSITION_STATE_UNKNOWN" if reservations[sym][1] else "POSITION_OPEN"
            else:
                reason, _stop = decision_time_check(sig, c, spec, by_symbol[sym].session_bounds(sig.session_date))
                if reason is None and cap is not None and len(reservations) >= cap:
                    reason = "MAX_CONCURRENT_POSITIONS"
            if reason is not None:
                rejected[reason] += 1
                finish(rec, "REJECTED_BEFORE_SIMULATION", reason)
                continue
            reservations[sym] = (None, False)
            rec.update(reservation_status="RESERVED", admission_status="ADMITTED")
            reserved_now.append((sym, i, c, rec))
        max_reserved = max(max_reserved, len(reservations))
        if cap is not None and len(reservations) > cap:
            raise HarnessRunError("exposure invariant violated: reservations exceed the portfolio cap")
        for sym, i, c, rec in reserved_now:   # phase B: simulate; the outcome only sets the release time
            s_ = by_symbol[sym]
            sig = s_.bars[i]
            o = simulate_candidate(s_, i, c, spec)
            if o.lifecycle == "CLOSED":
                release = o.exit_utc
            elif o.lifecycle == "CANCELLED_BEFORE_ENTRY":
                release = sig.end_utc
            else:
                release = latest_exit_bound_utc(s_.session_bounds(sig.session_date), spec, sig.session_date, step)
            f = fold_of(sig.end_utc, folds)
            o = replace(o, fold_id=None if f is None else fold_id(f), slot_release_utc=release, candidate_id=rec["candidate_id"])
            reservations[sym] = (release, o.lifecycle in UNRESOLVED)
            outcomes.append(o)
            rec["simulation_status"] = "SIMULATED"
            finish(rec, o.lifecycle, o.reason, slot_release_utc=release.isoformat())
    unresolved_open_at_end = sum(1 for rel, unk in reservations.values() if unk and rel is not None and rel > timestamps[-1] + step) \
        if timestamps else 0

    # post-hoc exposure verification over the recorded reservation intervals [signal close, release)
    events = []
    for o in outcomes:
        t0 = o.signal_bar_start_utc + step
        rel = o.slot_release_utc
        events.append((t0, 1))
        events.append((rel, 2 if rel == t0 else 0))
    active = peak = 0
    for t, kind in sorted(events, key=lambda e: (e[0], e[1])):
        active += 1 if kind == 1 else -1
        peak = max(peak, active)
    exposure_ok = cap is None or peak <= cap

    # 5. accounting, metrics, acceptance
    trades = [o for o in outcomes if o.status == "TRADE"]
    trades_by_exit = sorted(trades, key=lambda t: (t.exit_utc, t.symbol))  # type: ignore[arg-type,return-value]
    oos = [t for t in trades if t.fold_id is not None]
    oos_by_exit = [t for t in trades_by_exit if t.fold_id is not None]
    oos_outcomes = [o for o in outcomes if o.fold_id is not None]
    in_window = emitted_n - before_start
    exp_total = sum(x.expected_bars for x in series)
    miss_frac = Decimal(0) if exp_total == 0 else Decimal(sum(x.missing_bars for x in series)) / Decimal(exp_total)
    comp_all = completeness_record(outcomes, data_missing_fraction=miss_frac, data_missing_limit=spec.data.max_missing_bar_fraction)
    comp_oos = completeness_record(oos_outcomes, data_missing_fraction=miss_frac, data_missing_limit=spec.data.max_missing_bar_fraction)

    def comp_json(c: Dict[str, Any]) -> Dict[str, Any]:
        return {k: (None if v is None else str(v.quantize(Q))) if (isinstance(v, Decimal) or k.endswith("rate")) else v
                for k, v in c.items()}

    frozen_records = [final.get(r["candidate_id"]) for r in records]
    if any(r is None for r in frozen_records):
        raise HarnessRunError("a generated candidate has no terminal decision record")
    decision_summary = summarize_decisions(frozen_records)   # type: ignore[arg-type]
    accounting = {
        "candidates_emitted": emitted_n,
        "candidates_before_evaluation_start": before_start,
        "candidates_in_window": in_window,
        "rejected_before_simulation": dict(sorted(rejected.items())),
        "accepted_for_simulation": len(outcomes),
        "excluded_by_execution_model": dict(sorted(Counter(o.reason for o in outcomes if o.status == "EXCLUDED").items())),
        "incomplete": dict(sorted(Counter(o.reason for o in outcomes if o.status == "INCOMPLETE").items())),
        "executed_trades": len(trades),
        "executed_trades_oos_test_windows": len(oos),
        "lifecycle": dict(sorted(Counter(o.lifecycle for o in outcomes).items())),
        "completeness_all_evaluation": comp_json(comp_all),
        "completeness_oos_test_windows": comp_json(comp_oos),
        "unresolved_exposure_open_at_data_end": unresolved_open_at_end,
        "candidate_decision_summary": decision_summary,
    }
    recon = {
        **decision_record_identities(frozen_records, [o.to_dict() for o in outcomes],   # type: ignore[arg-type]
                                     rejected_counts=dict(rejected), emitted=emitted_n, before_start=before_start,
                                     lifecycle_counts=accounting["lifecycle"], executed_trades=len(trades)),
        "in_window == rejected + accepted": in_window == sum(rejected.values()) + len(outcomes),
        "accepted == executed + excluded + incomplete": len(outcomes) == len(trades)
        + sum(accounting["excluded_by_execution_model"].values()) + sum(accounting["incomplete"].values()),
        "emitted == before_start + in_window": emitted_n == before_start + in_window,
        "initiated == completed + incomplete": comp_all["initiated_trades"] == comp_all["completed_trades"] + comp_all["incomplete_trades"],
        "completed == executed": comp_all["completed_trades"] == len(trades),
        "reserved == initiated + entry_unresolved + cancelled": len(outcomes) == comp_all["initiated_trades"]
        + comp_all["entry_unresolved"] + comp_all["cancelled_before_entry"],
        "oos <= executed": len(oos) <= len(trades),
    }
    if not all(recon.values()):
        raise HarnessRunError(f"count reconciliation failed: {recon}")

    profiles = [c.profile_id for c in spec.costs]

    def perf(ts: Sequence[TradeOutcome]) -> Dict[str, Any]:
        return {"gross": r_metrics([t.gross_r for t in ts if t.gross_r is not None]),
                "net": {p: r_metrics([t.net(p) for t in ts]) for p in profiles},
                "mean_cost_r": {p: (None if not ts else str((sum((dict(t.cost_r)[p] for t in ts), Decimal(0)) / len(ts)).quantize(Q)))
                                for p in profiles}}

    acceptance = evaluate(oos, lambda t: None if t.fold_id is None else int(t.fold_id.split("-")[1]), len(folds), spec.acceptance,
                          completeness=comp_oos)
    acceptance["rule_version"] = spec.acceptance.rule_version
    by_year: Dict[str, List[Decimal]] = defaultdict(list)
    for t in trades:
        by_year[str(t.signal_bar_start_utc.year)].append(t.net(spec.acceptance.primary_cost_profile))
    diagnostics = {
        "exit_reasons": dict(sorted(Counter(t.reason for t in trades).items())),
        "trades_by_symbol": dict(sorted(Counter(t.symbol for t in trades).items())),
        "trades_by_fold": dict(sorted(Counter(t.fold_id for t in oos).items())),
        "incomplete_by_fold": dict(sorted(Counter(o.fold_id for o in oos_outcomes if o.lifecycle in UNRESOLVED).items())),
        "strategy_mode": mode,
        "cross_sectional_batches": batches,
        "portfolio_policy": {"tie_break": spec.execution.tie_break_policy, "tie_break_declared_in_frozen_spec": True,
                             "slot_reserved_at": "DECISION_TIME_SIGNAL_BAR_CLOSE",
                             "release": {"CLOSED": "exit_utc", "CANCELLED_BEFORE_ENTRY": "entry_bar_start",
                                         "ENTRY_UNRESOLVED": "latest_possible_session_exit",
                                         "UNRESOLVED_AFTER_ENTRY": "latest_possible_session_exit"},
                             "max_concurrent_reserved_observed": max_reserved, "max_concurrent_reserved_post_hoc": peak},
        "data_gaps": {"aggregate_missing_fraction": str(miss_frac.quantize(Q)),
                      "per_symbol": {x.symbol: {"missing_bars": x.missing_bars, "zero_volume_bars": x.zero_volume_bars,
                                                "unresolved_outcomes": dict(sorted(Counter(o.reason for o in outcomes
                                                                                           if o.symbol == x.symbol and o.lifecycle in UNRESOLVED).items()))}
                                     for x in sorted(series, key=lambda z: z.symbol)}},
        "metrics_population": "completed (CLOSED) trades only; unresolved outcomes carry no R and are gated by acceptance",
        "mean_net_r_primary_by_year_all_evaluation_trades": {
            y: {"n": len(v), "mean": str((sum(v, Decimal(0)) / len(v)).quantize(Q))} for y, v in sorted(by_year.items())},
    }
    frozen.verify()  # the spec must be unchanged after outcomes were produced
    max_end = max((s.bars[-1].end_utc for s in series if s.bars), default=None)
    validation_checks = [
        {"check": "spec_hash_verified_before_and_after_run", "pass": True},
        {"check": "strategy_identity_matches_spec", "pass": True},
        {"check": "series_identity_timeframe_adjustment_exchange", "pass": True},
        {"check": "timestamps_utc_and_in_verified_regular_sessions", "pass": True},
        {"check": "provenance_complete_and_quality_status_accepted", "pass": True},
        {"check": "synthetic_data_allowed_only_if_declared", "pass": True},
        {"check": "missing_bar_fraction_within_frozen_limit", "pass": True},
        {"check": "universe_membership_enforced", "pass": True},
        {"check": "data_within_evaluation_window", "pass": True},
        {"check": "sealed_2026_partition_not_accessed", "pass": max_end is None or max_end <= DEVELOPMENT_CUTOFF_UTC},
        {"check": "folds_chronological_embargoed_non_overlapping", "pass": True},
        {"check": "causal_view_no_lookahead", "pass": True},
        {"check": "time_major_batches_no_future_bar_visible", "pass": True},
        {"check": "slots_reserved_at_decision_time", "pass": True},
        {"check": "exposure_within_portfolio_cap_post_hoc", "pass": exposure_ok},
        {"check": "tick_schedule_covers_every_session", "pass": True},
        {"check": "bars_aligned_to_session_open_grid", "pass": True},
        {"check": "one_decision_record_per_candidate", "pass": True},
        {"check": "candidates_bound_to_decision_bar", "pass": True},
        {"check": "counts_reconcile", "pass": True, "detail": recon},
    ]
    if not all(c["pass"] for c in validation_checks):
        raise HarnessRunError("validation checks failed")
    report = {
        "report_type": "STRATEGY_HARNESS_RUN", "harness_version": HARNESS_VERSION, "execution_model_id": EXECUTION_MODEL_ID,
        "cost_model_version": COST_MODEL_VERSION, "run_id": run_id, "strategy_id": spec.strategy_id, "version": spec.version,
        "spec_sha256": frozen.sha256, "frozen_by": frozen.frozen_by, "spec": spec.canonical_dict(),
        "universe": {"universe_id": spec.universe.universe_id, "version": spec.universe.version,
                     "members": len(spec.universe.members), "source": spec.universe.source},
        "dataset_fingerprint": data_fp,
        "series": [{"symbol": s.symbol, "exchange": s.exchange, "bars": len(s), "fingerprint": s.fingerprint(),
                    "provenance": s.provenance.to_dict()} for s in sorted(series, key=lambda x: x.symbol)],
        "completeness": completeness,
        "evaluation_window_utc": [eval_start.isoformat(), eval_end_excl.isoformat()],
        "folds": [{"fold_id": fold_id(w.fold_index), **w.to_dict()} for w in folds],
        "accounting": accounting,
        "performance": {"all_evaluation_trades": perf(trades_by_exit), "oos_test_windows": perf(oos_by_exit)},
        "acceptance": acceptance, "diagnostics": diagnostics, "validation_checks": validation_checks,
        "execution_assumptions": spec.execution.disclosure(), "limitations": LIMITATIONS,
        "candidate_decisions": [_record_json(r) for r in frozen_records],
        "multiple_testing_disclosure": None,
        "boundaries": {"sealed_partition_from_utc": DEVELOPMENT_CUTOFF_UTC.isoformat(), "holdout_accessed": False,
                       "network": False, "training": False},
    }
    registry.record_run(frozen, run_id, acceptance["verdict"])
    report["multiple_testing_disclosure"] = registry.family_disclosure(spec.strategy_id)
    report["report_sha256"] = _sha(_json({k: v for k, v in report.items() if k != "report_sha256"}))
    if out_dir is not None:
        _write_evidence(Path(out_dir), report, outcomes)
    return report


TERMINAL_STATES = ("REJECTED_BEFORE_EVALUATION_START", "REJECTED_BEFORE_SIMULATION", "CLOSED", "CANCELLED_BEFORE_ENTRY",
                   "ENTRY_UNRESOLVED", "UNRESOLVED_AFTER_ENTRY")
_OUTCOME_STATUS = {"CLOSED": "TRADE", "CANCELLED_BEFORE_ENTRY": "EXCLUDED", "ENTRY_UNRESOLVED": "INCOMPLETE",
                   "UNRESOLVED_AFTER_ENTRY": "INCOMPLETE"}


def _is_decision_bar_utc(t: Any, T: datetime) -> bool:
    """R2-01: the candidate's signal time must be the decision bar's start, expressed in UTC (offset zero), so the
    record, the candidate id and the outcome all carry the same canonical timestamp."""
    return isinstance(t, datetime) and t.tzinfo is not None and t.utcoffset() == timedelta(0) and t == T


def finish_record(final: Dict[str, Any], rec: Dict[str, Any], state: str, reason: str, **kw: Any) -> None:
    """Give a working decision record its terminal state and freeze it (F-11, R1-14). A record can be finished once;
    a second attempt raises (R2-02)."""
    if state not in TERMINAL_STATES:
        raise HarnessRunError(f"unknown terminal state {state!r}")
    if rec["candidate_id"] in final:
        raise HarnessRunError(f"decision record {rec['candidate_id']} already has a terminal state")
    rec.update(terminal_state=state, reason_code=reason, reason_text=REASON_TEXT.get(reason, reason), **kw)
    final[rec["candidate_id"]] = _freeze_record(rec)


def _freeze_record(rec: Dict[str, Any]) -> MappingProxyType:
    """Read-only copy of a finished decision record (R1-14); nested values are frozen too."""
    def fz(v: Any) -> Any:
        return MappingProxyType({k: fz(x) for k, x in v.items()}) if isinstance(v, dict) else v
    return fz(dict(rec))


def _record_json(r: Any) -> Dict[str, Any]:
    return {k: (_record_json(v) if isinstance(v, MappingProxyType) else v) for k, v in r.items()}


def summarize_decisions(records: Sequence[Any]) -> Dict[str, Any]:
    """F-11 summary computed from the decision records only."""
    rec_counts = Counter(r["terminal_state"] for r in records)
    rec_reasons = Counter(r["reason_code"] for r in records if r["terminal_state"] == "REJECTED_BEFORE_SIMULATION")
    return {
        "total_candidates_generated": len(records),
        "admitted_candidates": sum(1 for r in records if r["admission_status"] == "ADMITTED"),
        "rejected_candidates": sum(1 for r in records if r["admission_status"] == "REJECTED"),
        "rejected_before_evaluation_start": rec_counts["REJECTED_BEFORE_EVALUATION_START"],
        "rejected_before_simulation": rec_counts["REJECTED_BEFORE_SIMULATION"],
        "rejected_for_portfolio_capacity": rec_reasons["MAX_CONCURRENT_POSITIONS"],
        "rejected_for_universe": rec_reasons["NOT_IN_UNIVERSE_AT_SIGNAL"],
        "reserved": sum(1 for r in records if r["reservation_status"] == "RESERVED"),
        "simulated": sum(1 for r in records if r["simulation_status"] == "SIMULATED"),
        "cancelled_before_entry": rec_counts["CANCELLED_BEFORE_ENTRY"], "entry_unresolved": rec_counts["ENTRY_UNRESOLVED"],
        "entries_resolved": rec_counts["CLOSED"] + rec_counts["UNRESOLVED_AFTER_ENTRY"],
        "trades_completed": rec_counts["CLOSED"], "trades_incomplete": rec_counts["UNRESOLVED_AFTER_ENTRY"],
        "terminal_states": dict(sorted(rec_counts.items())),
    }


def decision_record_identities(records: Sequence[Any], outcomes: Sequence[Dict[str, Any]], *,
                               rejected_counts: Dict[str, int], emitted: int, before_start: int,
                               lifecycle_counts: Dict[str, int], executed_trades: int) -> Dict[str, bool]:
    """F-11 reconciliation (R1-04). Records and outcomes are produced on different code paths (the record by the
    admission loop, the outcome by the execution model), so every identity below compares two independent sources:
    record counts against the run counters, and each record against its own outcome, joined by candidate_id."""
    ds = summarize_decisions(records)
    rec_counts = Counter(r["terminal_state"] for r in records)
    rec_reasons = Counter(r["reason_code"] for r in records if r["terminal_state"] == "REJECTED_BEFORE_SIMULATION")
    by_id = {r["candidate_id"]: r for r in records}
    out_by_id: Dict[str, Dict[str, Any]] = {}
    dup_outcome = False
    for o in outcomes:
        dup_outcome |= o.get("candidate_id") in out_by_id
        out_by_id[o.get("candidate_id")] = o   # type: ignore[index]
    admitted_ids = {r["candidate_id"] for r in records if r["admission_status"] == "ADMITTED"}

    def joined_ok(r: Any) -> bool:
        o = out_by_id.get(r["candidate_id"])
        if r["admission_status"] != "ADMITTED":
            return o is None and r["terminal_state"] in ("REJECTED_BEFORE_EVALUATION_START", "REJECTED_BEFORE_SIMULATION") \
                and r["reservation_status"] == "NOT_RESERVED" and r["simulation_status"] == "NOT_SIMULATED"
        return (o is not None and r["terminal_state"] == o["lifecycle"] and r["reason_code"] == o["reason"]
                and _OUTCOME_STATUS.get(r["terminal_state"]) == o["status"] and r["symbol"] == o["symbol"]
                and r["signal_bar_start_utc"] == o["signal_bar_start_utc"] and r["direction"] == o["direction"]
                and r["slot_release_utc"] == o["slot_release_utc"] and r["reservation_status"] == "RESERVED"
                and r["simulation_status"] == "SIMULATED")

    return {
        "records == emitted": len(records) == emitted,
        "candidate ids unique": len(by_id) == len(records),
        "candidate sequence is 0..n-1": [r["candidate_sequence"] for r in records] == list(range(len(records))),
        "every record terminal with a known state": all(r.get("terminal_state") in TERMINAL_STATES for r in records),
        "generated == admitted + rejected": ds["total_candidates_generated"] == ds["admitted_candidates"] + ds["rejected_candidates"],
        "rejected == before_start + before_simulation": ds["rejected_candidates"] == ds["rejected_before_evaluation_start"] + ds["rejected_before_simulation"],
        "record before_start == run before_start": ds["rejected_before_evaluation_start"] == before_start,
        "record rejection reasons == run rejection counters": dict(rec_reasons) == dict(rejected_counts),
        "one outcome per admitted record (ids)": not dup_outcome and set(out_by_id) == admitted_ids and len(outcomes) == len(admitted_ids),
        "each record matches its own outcome (state, reason, status, identity, release)": all(joined_ok(r) for r in records),
        "record lifecycle counts == outcome lifecycle accounting": {k: v for k, v in rec_counts.items() if k in _OUTCOME_STATUS}
        == {k: v for k, v in lifecycle_counts.items() if v},
        "record trades_completed == executed_trades": ds["trades_completed"] == executed_trades,
        "simulated == cancelled + entry_unresolved + entries_resolved": ds["simulated"] == ds["cancelled_before_entry"] + ds["entry_unresolved"] + ds["entries_resolved"],
    }


def _write_evidence(out_dir: Path, report: Dict[str, Any], outcomes: Sequence[TradeOutcome]) -> None:
    if out_dir.exists() and any(out_dir.iterdir()):
        raise HarnessRunError(f"{out_dir} is not empty; evidence directories are append-only")
    out_dir.mkdir(parents=True, exist_ok=True)
    files = {
        "report.json": json.dumps(report, sort_keys=True, indent=2).encode() + b"\n",
        "outcomes.jsonl": b"".join(_json(o.to_dict()) + b"\n" for o in outcomes),
    }
    for name, data in files.items():
        (out_dir / name).write_bytes(data)
    manifest = {"run_id": report["run_id"], "files": {n: {"sha256": _sha(d), "bytes": len(d)} for n, d in sorted(files.items())}}
    (out_dir / "manifest.json").write_bytes(json.dumps(manifest, sort_keys=True, indent=2).encode() + b"\n")

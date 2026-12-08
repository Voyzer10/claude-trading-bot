"""Run one frozen hypothesis over canonical bars and produce a deterministic report (+ optional evidence files).

Flow (fail closed at every step):
1. frozen spec verified and registered; strategy id/version must match;
2. input series checked: identity, timeframe/adjustment, exchange, universe membership, provenance (quality status,
   synthetic flag), completeness vs the verified calendar, evaluation window and the sealed 2026+ partition;
3. time-major processing (F-01): for each global bar-start timestamp T (ascending), every symbol's bar starting at
   T is first made visible, then the strategy is asked for candidates (single-symbol: one deep copy per symbol;
   cross-sectional: one ``DecisionBatch`` per T). Nothing that starts after T is reachable by any strategy object;
4. admission at decision time T+step (F-02/F-03), in a declared order (symbol ascending; finding F-09 open):
   release reservations whose release time <= T+step; per candidate check universe, the symbol's reservation,
   decision-time execution checks (session, flat, tick, stop side and minimum distance at the signal close) and the
   portfolio cap counting every active reservation including those made earlier in the same batch; then reserve.
   Only then are the reserved candidates simulated. A reservation is released at: CLOSED -> exit time;
   CANCELLED_BEFORE_ENTRY -> the entry bar start (the decision time, so only later decisions can reuse it);
   ENTRY_UNRESOLVED / UNRESOLVED_AFTER_ENTRY -> the latest possible exit of that session under this model;
5. outcomes, gross and net metrics (completed trades only, nothing imputed), completeness, frozen acceptance,
   validation checks; every count must reconcile and the exposure cap is re-verified after the run.

run_id = sha256(spec hash, dataset fingerprint, harness/cost/execution versions, strategy id/version). The report has
no wall-clock values, so the same frozen spec on the same data yields a byte-identical report.
"""
from __future__ import annotations

import copy
import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .acceptance import Q, completeness_record, evaluate
from .data import TIMEFRAME_STEP, BarSeries, CausalBarView, HarnessDataError, HoldoutDataError, dataset_fingerprint
from .execution import TradeOutcome, decision_time_check, latest_exit_bound_utc, simulate_candidate
from .metrics import r_metrics
from .registry import HypothesisRegistry
from .spec import COST_MODEL_VERSION, DEVELOPMENT_CUTOFF_UTC, EXECUTION_MODEL_ID, HARNESS_VERSION, FrozenSpec
from .splits import evaluation_bounds_utc, fold_id, fold_of, plan_folds
from .strategy import Candidate, CrossSectionalStrategy, DecisionBatch, Strategy

UNRESOLVED = ("ENTRY_UNRESOLVED", "UNRESOLVED_AFTER_ENTRY")
TIE_BREAK = "SYMBOL_ASCENDING"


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
        sched = spec.execution.tick_schedule
        uncovered = sorted({b.session_date for b in s.bars if sched.rule_for(s.symbol, b.session_date) is None})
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
    folds = plan_folds(spec.splits)
    data_fp = dataset_fingerprint(series)
    run_id = _sha(_json({"spec_sha256": frozen.sha256, "dataset_fingerprint": data_fp, "harness_version": HARNESS_VERSION,
                         "cost_model_version": COST_MODEL_VERSION, "execution_model": EXECUTION_MODEL_ID,
                         "strategy": [strategy.strategy_id, strategy.version]}))
    by_symbol = {s.symbol: s for s in series}

    # 3+4. time-major generation and decision-time admission (F-01, F-02, F-03)
    step = TIMEFRAME_STEP[spec.data.timeframe]
    syms = sorted(by_symbol)
    try:   # state ownership: the prototype is never called; each instance owns its symbol (or the run)
        owners = {sym: copy.deepcopy(strategy) for sym in syms} if mode == "SINGLE_SYMBOL" else {"*": copy.deepcopy(strategy)}
    except Exception as e:  # noqa: BLE001
        raise HarnessRunError(f"strategy instance could not be created by deep copy: {e!r}") from e
    visible: Dict[str, List[Any]] = {sym: [] for sym in syms}
    ptr = {sym: 0 for sym in syms}
    timestamps = sorted({b.start_utc for x in series for b in x.bars})
    warmup = spec.data.min_history_bars
    cap = spec.risk.max_concurrent_positions
    rejected: Counter = Counter()
    outcomes: List[TradeOutcome] = []
    reservations: Dict[str, Tuple[Optional[datetime], bool]] = {}   # symbol -> (release time, state unresolved)
    emitted_n = before_start = batches = max_reserved = 0

    def view_of(sym: str) -> CausalBarView:
        return CausalBarView._over_visible(sym, visible[sym], len(visible[sym]) - 1, by_symbol[sym].session_bounds)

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
        views = {sym: view_of(sym) for sym in in_batch if len(visible[sym]) >= warmup}
        cands: List[Tuple[str, int, Candidate]] = []
        if mode == "SINGLE_SYMBOL":
            for sym in sorted(views):
                c = owners[sym].on_bar(views[sym], spec)
                if c is None:
                    continue
                if not isinstance(c, Candidate) or c.symbol != sym or c.signal_bar_start_utc != T:
                    raise HarnessRunError(f"{sym}: candidate must be a Candidate for the current decision bar")
                cands.append((sym, views[sym].index, c))
        elif views:
            batches += 1
            latest = {sym: view_of(sym) for sym in syms if visible[sym]}
            res = owners["*"].on_batch(DecisionBatch(T, decision_time, MappingProxyType(views), MappingProxyType(latest)), spec)
            if res is None or isinstance(res, (str, bytes)) or not isinstance(res, (list, tuple)):
                raise HarnessRunError("on_batch must return a list or tuple of Candidates")
            seen_syms = set()
            for c in res:
                if not isinstance(c, Candidate) or c.symbol not in views or c.signal_bar_start_utc != T:
                    raise HarnessRunError("cross-sectional candidate must be a Candidate for a symbol of the current batch")
                if c.symbol in seen_syms:
                    raise HarnessRunError(f"{c.symbol}: more than one candidate in one batch")
                seen_syms.add(c.symbol)
                cands.append((c.symbol, views[c.symbol].index, c))
        cands.sort(key=lambda e: e[0])   # declared tie-break: symbol ascending (F-09 open)
        emitted_n += len(cands)
        if T < eval_start:
            before_start += len(cands)
            continue
        for k in [k for k, (rel, _) in reservations.items() if rel is not None and rel <= decision_time]:
            del reservations[k]
        reserved_now: List[Tuple[str, int, Candidate]] = []
        for sym, i, c in cands:   # phase A: decide with signal-time information only, reserve
            sig = visible[sym][i]
            if not spec.universe.is_member(sym, sig.session_date):
                rejected["NOT_IN_UNIVERSE_AT_SIGNAL"] += 1
                continue
            if sym in reservations:
                rejected["POSITION_STATE_UNKNOWN" if reservations[sym][1] else "POSITION_OPEN"] += 1
                continue
            reason, _stop = decision_time_check(sig, c, spec, by_symbol[sym].session_bounds(sig.session_date))
            if reason is not None:
                rejected[reason] += 1
                continue
            if cap is not None and len(reservations) >= cap:
                rejected["MAX_CONCURRENT_POSITIONS"] += 1
                continue
            reservations[sym] = (None, False)
            reserved_now.append((sym, i, c))
        max_reserved = max(max_reserved, len(reservations))
        if cap is not None and len(reservations) > cap:
            raise HarnessRunError("exposure invariant violated: reservations exceed the portfolio cap")
        for sym, i, c in reserved_now:   # phase B: simulate; the outcome only sets the release time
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
            o = replace(o, fold_id=None if f is None else fold_id(f), slot_release_utc=release)
            reservations[sym] = (release, o.lifecycle in UNRESOLVED)
            outcomes.append(o)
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
    }
    recon = {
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
        "portfolio_policy": {"tie_break": TIE_BREAK, "tie_break_declared_in_frozen_spec": False,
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

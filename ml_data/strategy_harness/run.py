"""Run one frozen hypothesis over canonical bars and produce a deterministic report (+ optional evidence files).

Flow (fail closed at every step):
1. frozen spec verified and registered; strategy id/version must match;
2. input series checked: identity, timeframe/adjustment, exchange, universe membership, provenance (quality status,
   synthetic flag), completeness vs the verified calendar, evaluation window and the sealed 2026+ partition;
3. the strategy is asked for candidates bar by bar through a CausalBarView (lookahead raises);
4. candidates are processed in global chronological order (signal time, symbol) so per-symbol and portfolio-wide
   position caps are applied exactly as they would be live;
5. outcomes, gross and net metrics, frozen acceptance, validation checks; every count must reconcile.

run_id = sha256(spec hash, dataset fingerprint, harness/cost/execution versions, strategy id/version). The report has
no wall-clock values, so the same frozen spec on the same data yields a byte-identical report.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .acceptance import Q, evaluate
from .data import BarSeries, CausalBarView, HarnessDataError, HoldoutDataError, dataset_fingerprint
from .execution import TradeOutcome, simulate_candidate
from .metrics import r_metrics
from .registry import HypothesisRegistry
from .spec import COST_MODEL_VERSION, DEVELOPMENT_CUTOFF_UTC, EXECUTION_MODEL_ID, HARNESS_VERSION, FrozenSpec
from .splits import evaluation_bounds_utc, fold_id, fold_of, plan_folds
from .strategy import Candidate, Strategy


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
        completeness.append({"symbol": s.symbol, "bars": len(s), "expected_bars": s.expected_bars,
                             "missing_bars": s.missing_bars, "missing_fraction": str(mf.quantize(Q)),
                             "zero_volume_bars": s.zero_volume_bars})
    return completeness


def run_frozen_hypothesis(frozen: FrozenSpec, strategy: Strategy, series: Sequence[BarSeries], *,
                          registry: HypothesisRegistry, out_dir: Optional[Path] = None) -> Dict[str, Any]:
    registry.assert_runnable(frozen)
    spec = frozen.spec
    if not isinstance(strategy, Strategy):
        raise HarnessRunError("strategy does not implement the Strategy protocol")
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

    # 3. candidate generation (causal); the strategy never sees positions, so generation is order-independent
    emitted: List[Tuple[datetime, str, int, Candidate]] = []
    warmup = spec.data.min_history_bars
    for s in sorted(series, key=lambda x: x.symbol):
        for i, bar in enumerate(s.bars):
            if i + 1 < warmup:
                continue
            cand = strategy.on_bar(CausalBarView(s, i), spec)
            if cand is None:
                continue
            if not isinstance(cand, Candidate) or cand.symbol != s.symbol or cand.signal_bar_start_utc != bar.start_utc:
                raise HarnessRunError(f"{s.symbol}: candidate must be a Candidate for the current decision bar")
            emitted.append((bar.start_utc, s.symbol, i, cand))
    emitted.sort(key=lambda e: (e[0], e[1]))

    # 4. global chronological processing with per-symbol and portfolio-wide caps
    rejected: Counter = Counter()
    outcomes: List[TradeOutcome] = []
    open_until: Dict[str, datetime] = {}        # symbol -> exit time of its open position
    unknown_session: Dict[str, Any] = {}        # symbol -> session date whose position state is unknown
    cap = spec.risk.max_concurrent_positions
    before_start = 0
    for t, sym, i, cand in emitted:
        if t < eval_start:
            before_start += 1
            continue
        s = by_symbol[sym]
        bar = s.bars[i]
        entry_time = bar.end_utc
        for k in [k for k, v in open_until.items() if v <= entry_time]:
            del open_until[k]
        if not spec.universe.is_member(sym, bar.session_date):
            rejected["NOT_IN_UNIVERSE_AT_SIGNAL"] += 1
            continue
        if sym in open_until:
            rejected["POSITION_OPEN"] += 1
            continue
        if unknown_session.get(sym) == bar.session_date:
            rejected["POSITION_STATE_UNKNOWN"] += 1
            continue
        if cap is not None and len(open_until) >= cap:
            rejected["MAX_CONCURRENT_POSITIONS"] += 1
            continue
        o = simulate_candidate(s, i, cand, spec)
        if o.entry_utc is not None and o.status == "TRADE":
            f = fold_of(o.entry_utc, folds)
            o = replace(o, fold_id=None if f is None else fold_id(f))
        outcomes.append(o)
        if o.status == "TRADE" and o.exit_utc is not None:
            open_until[sym] = o.exit_utc
        elif o.status == "INCOMPLETE" and o.entry_bar_index is not None:
            unknown_session[sym] = bar.session_date

    # 5. accounting, metrics, acceptance
    trades = [o for o in outcomes if o.status == "TRADE"]
    trades_by_exit = sorted(trades, key=lambda t: (t.exit_utc, t.symbol))  # type: ignore[arg-type,return-value]
    oos = [t for t in trades if t.fold_id is not None]
    oos_by_exit = [t for t in trades_by_exit if t.fold_id is not None]
    in_window = len(emitted) - before_start
    accounting = {
        "candidates_emitted": len(emitted),
        "candidates_before_evaluation_start": before_start,
        "candidates_in_window": in_window,
        "rejected_before_simulation": dict(sorted(rejected.items())),
        "accepted_for_simulation": len(outcomes),
        "excluded_by_execution_model": dict(sorted(Counter(o.reason for o in outcomes if o.status == "EXCLUDED").items())),
        "incomplete": dict(sorted(Counter(o.reason for o in outcomes if o.status == "INCOMPLETE").items())),
        "executed_trades": len(trades),
        "executed_trades_oos_test_windows": len(oos),
    }
    recon = {
        "in_window == rejected + accepted": in_window == sum(rejected.values()) + len(outcomes),
        "accepted == executed + excluded + incomplete": len(outcomes) == len(trades)
        + sum(accounting["excluded_by_execution_model"].values()) + sum(accounting["incomplete"].values()),
        "emitted == before_start + in_window": len(emitted) == before_start + in_window,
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

    acceptance = evaluate(oos, lambda t: None if t.fold_id is None else int(t.fold_id.split("-")[1]), len(folds), spec.acceptance)
    acceptance["rule_version"] = spec.acceptance.rule_version
    by_year: Dict[str, List[Decimal]] = defaultdict(list)
    for t in trades:
        by_year[str(t.signal_bar_start_utc.year)].append(t.net(spec.acceptance.primary_cost_profile))
    diagnostics = {
        "exit_reasons": dict(sorted(Counter(t.reason for t in trades).items())),
        "trades_by_symbol": dict(sorted(Counter(t.symbol for t in trades).items())),
        "trades_by_fold": dict(sorted(Counter(t.fold_id for t in oos).items())),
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

"""Run one frozen hypothesis over canonical bars and produce a deterministic report (+ optional evidence files).

run_id = sha256(spec hash, dataset fingerprint, harness version, execution model, strategy id/version). The report
contains no wall-clock values, so the same frozen spec on the same data yields a byte-identical report.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .acceptance import Q, evaluate
from .data import BarSeries, CausalBarView, HarnessDataError, dataset_fingerprint
from .execution import TradeOutcome, simulate_candidate
from .registry import HypothesisRegistry
from .spec import EXECUTION_MODEL_ID, HARNESS_VERSION, FrozenSpec
from .splits import evaluation_bounds_utc, fold_of, plan_folds
from .strategy import Candidate, Strategy


class HarnessRunError(RuntimeError):
    pass


def _json(o: Any) -> bytes:
    return json.dumps(o, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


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
    seen = set()
    for s in series:
        if s.symbol in seen:
            raise HarnessRunError(f"duplicate series for {s.symbol}")
        seen.add(s.symbol)
        if (s.timeframe, s.adjustment) != (spec.data.timeframe, spec.data.adjustment):
            raise HarnessDataError(f"{s.symbol}: series {s.timeframe}/{s.adjustment} != spec {spec.data.timeframe}/{spec.data.adjustment}")
        if s.exchange not in spec.session.exchanges:
            raise HarnessDataError(f"{s.symbol}: exchange {s.exchange} not declared in the spec")
        if s.bars and s.bars[-1].end_utc > eval_end_excl:
            raise HarnessDataError(f"{s.symbol}: data extends beyond the frozen evaluation window")
    folds = plan_folds(spec.splits)
    data_fp = dataset_fingerprint(series)
    run_id = _sha(_json({"spec_sha256": frozen.sha256, "dataset_fingerprint": data_fp, "harness_version": HARNESS_VERSION,
                         "execution_model": EXECUTION_MODEL_ID, "strategy": [strategy.strategy_id, strategy.version]}))

    outcomes: List[TradeOutcome] = []
    skipped: Counter = Counter()
    warmup = spec.data.min_history_bars
    for s in sorted(series, key=lambda x: x.symbol):
        busy_until = -1
        unknown_session = None
        for i, bar in enumerate(s.bars):
            if i + 1 < warmup:
                continue
            cand = strategy.on_bar(CausalBarView(s, i), spec)
            if cand is None:
                continue
            if not isinstance(cand, Candidate) or cand.symbol != s.symbol or cand.signal_bar_start_utc != bar.start_utc:
                raise HarnessRunError(f"{s.symbol}: candidate must be a Candidate for the current decision bar")
            if bar.start_utc < eval_start:
                skipped["BEFORE_EVALUATION_START"] += 1
                continue
            if i <= busy_until:
                skipped["POSITION_OPEN"] += 1
                continue
            if unknown_session == bar.session_date:
                skipped["POSITION_STATE_UNKNOWN"] += 1
                continue
            o = simulate_candidate(s, i, cand, spec)
            outcomes.append(o)
            if o.status == "TRADE" and o.exit_bar_index is not None:
                busy_until = o.exit_bar_index
            elif o.status == "INCOMPLETE" and o.entry_bar_index is not None:
                unknown_session = bar.session_date

    trades = [o for o in outcomes if o.status == "TRADE"]
    oos = [t for t in trades if t.entry_utc is not None and fold_of(t.entry_utc, folds) is not None]
    acceptance = evaluate(oos, lambda t: fold_of(t.entry_utc, folds), len(folds), spec.acceptance)  # type: ignore[arg-type]

    by_year: Dict[str, List[Decimal]] = defaultdict(list)
    for t in trades:
        by_year[str(t.signal_bar_start_utc.year)].append(t.net(spec.acceptance.primary_cost_profile))
    diagnostics = {
        "exit_reasons": dict(sorted(Counter(t.reason for t in trades).items())),
        "trades_by_symbol": dict(sorted(Counter(t.symbol for t in trades).items())),
        "mean_net_r_primary_by_year_all_evaluation_trades": {
            y: {"n": len(v), "mean": str((sum(v, Decimal(0)) / len(v)).quantize(Q))} for y, v in sorted(by_year.items())},
    }
    accounting = {
        "candidates_emitted_in_window": len(outcomes) + sum(v for k, v in skipped.items() if k != "BEFORE_EVALUATION_START"),
        "skipped": dict(sorted(skipped.items())),
        "simulated": len(outcomes),
        "by_status": dict(sorted(Counter(o.status for o in outcomes).items())),
        "excluded_by_reason": dict(sorted(Counter(o.reason for o in outcomes if o.status == "EXCLUDED").items())),
        "incomplete_by_reason": dict(sorted(Counter(o.reason for o in outcomes if o.status == "INCOMPLETE").items())),
        "trades_all_evaluation": len(trades),
        "trades_oos_test_windows": len(oos),
    }
    frozen.verify()  # the spec must be unchanged after outcomes were produced
    report = {
        "report_type": "STRATEGY_HARNESS_RUN", "harness_version": HARNESS_VERSION, "execution_model_id": EXECUTION_MODEL_ID,
        "run_id": run_id, "strategy_id": spec.strategy_id, "version": spec.version, "spec_sha256": frozen.sha256,
        "frozen_by": frozen.frozen_by, "spec": spec.canonical_dict(), "dataset_fingerprint": data_fp,
        "series": [{"symbol": s.symbol, "exchange": s.exchange, "bars": len(s), "fingerprint": s.fingerprint()}
                   for s in sorted(series, key=lambda x: x.symbol)],
        "evaluation_window_utc": [eval_start.isoformat(), eval_end_excl.isoformat()],
        "folds": [w.to_dict() for w in folds],
        "accounting": accounting, "acceptance": acceptance, "diagnostics": diagnostics,
        "multiple_testing_disclosure": None,
        "boundaries": {"sealed_partition_from_utc": "2026-01-01T00:00:00+00:00", "holdout_accessed": False,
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

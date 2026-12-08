"""H5 Gate 2C D1 bounded exploratory economics runner (owner_resolution_v3_10, RETROSPECTIVE / EXPLORATORY).

Scope is fixed by the approved v3_10 record (H5-GATE2C-D1-EXPLORATORY-AUTH-V1):

* every candidate is evaluated ONLY through :class:`Gate2COrchestrator` (R-03 verified session book forced on);
* read-only Phase 1 development 5m bars 2020-01-02..2025-12-31 for the frozen 93-symbol universe; 2026+ segments are
  never opened (same guard as the Gate 1 sufficiency runner);
* three synthetic cost profiles in bps per fill (P0 0, P1 2, P2 3), classified "Synthetic parameter", not empirical;
* the decision rule below is frozen before any outcome is seen and is not tunable;
* output is an aggregate report only: no candidate or outcome Parquet / JSONL inventory (Gate 2D not authorised).

This is NOT confirmatory inference: HQ-20C (N_required) and HQ-20E stay unresolved, and HQ-07 Option D stays
freeze-blocking. Clustered CIs are exploratory diagnostics only.
"""
from __future__ import annotations

import hashlib
import json
import math
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timezone
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from . import DEVELOPMENT_CUTOFF_UTC, HoldoutBoundaryViolation
from .gate2c_orchestrator import Gate2COrchestrator
from .models import ExecutionState, SyntheticBarInput

UTC = timezone.utc
NY = ZoneInfo("America/New_York")
D1_RUNNER_VERSION = "h5-gate2c-d1-runner-1.0.0"
D1_RESOLUTION_ID = "H5-GATE2C-D1-EXPLORATORY-AUTH-V1"
FLAT_LOCAL = dt_time(15, 55)
N_MIN_FLOOR = 100
Z_95 = 1.959963984540054  # two-sided 95% (one-sided alpha = 0.025)

# Synthetic cost profiles, bps per fill (entry fill and exit fill). Owner-approved in v3_10; not empirical.
COST_PROFILES_BPS: Dict[str, Decimal] = {"P0": Decimal("0"), "P1": Decimal("2"), "P2": Decimal("3")}

# Frozen decision rule (copied verbatim in meaning from the approved v3_10 record; thresholds are not tunable).
D1_DECISION_RULE = {
    "rejected_if_any": ["mean(gross_R) <= mean(cost_R) under P1", "mean(net_R) <= 0 under P1"],
    "promising_if_all": [
        "day-clustered and symbol-clustered 95% CI lower bound of net_R > 0 under P1 (exploratory)",
        "mean(net_R) >= +0.05R under P1",
        "mean(net_R) > 0 under P2",
        "HQ-20D folds: >= 5 eligible folds (>= 10 CLEAN trades each), positive >= ceil(2/3 * eligible)",
    ],
    "inconclusive": "neither REJECTED nor PROMISING, or n_CLEAN < N_min_floor = 100",
}
PROMISING_MIN_MEAN_NET_R_P1 = 0.05
FOLD_MIN_TRADES = 10
FOLD_MIN_ELIGIBLE = 5

CANONICAL_FOLDS_PATH = (
    Path(__file__).resolve().parents[2]
    / "local_market_data" / "phase2_simulation_v1" / "full_universe" / "walk_forward_v1" / "walk_forward_results.json"
)


# ---------------------------------------------------------------- pure helpers (unit tested)
def cost_r(entry: Decimal, exit_fill: Decimal, r_initial: Decimal, bps_per_fill: Decimal) -> Decimal:
    """Synthetic round-trip cost in R: bps/1e4 * (entry + exit) / R_initial (= pre-registration (entry+exit)*0.0002 at 2 bps)."""
    if r_initial <= 0:
        raise ValueError("r_initial must be > 0")
    with localcontext() as ctx:
        ctx.prec = 50
        return bps_per_fill / Decimal(10000) * (entry + exit_fill) / r_initial


def flat_ts_utc(day: date, session_close_utc: datetime) -> datetime:
    """HQ-09: forced flat at min(15:55 New York, regular close)."""
    f = datetime.combine(day, FLAT_LOCAL, tzinfo=NY).astimezone(UTC)
    return min(f, session_close_utc.astimezone(UTC))


def clustered_mean_ci(values: Sequence[float], clusters: Sequence[Any]) -> Dict[str, Any]:
    """Mean with a cluster-robust (CR1-style) standard error and normal 95% CI. Exploratory diagnostic only."""
    n = len(values)
    if n == 0:
        return {"n": 0, "clusters": 0, "mean": None, "se": None, "ci95_lo": None, "ci95_hi": None}
    mean = sum(values) / n
    sums: Dict[Any, float] = defaultdict(float)
    counts: Counter = Counter()
    for v, c in zip(values, clusters):
        sums[c] += v - mean
        counts[c] += 1
    g = len(sums)
    if g < 2:
        return {"n": n, "clusters": g, "mean": mean, "se": None, "ci95_lo": None, "ci95_hi": None}
    var = (g / (g - 1)) * sum(s * s for s in sums.values()) / (n * n)
    se = math.sqrt(var)
    return {"n": n, "clusters": g, "mean": mean, "se": se, "ci95_lo": mean - Z_95 * se, "ci95_hi": mean + Z_95 * se}


def load_canonical_fold_windows(path: Path = CANONICAL_FOLDS_PATH) -> Tuple[List[Tuple[int, datetime, datetime]], str]:
    raw = path.read_bytes()
    doc = json.loads(raw.decode("utf-8"))
    out = [(int(f["fold_index"]), datetime.fromisoformat(f["window"]["test_start"]), datetime.fromisoformat(f["window"]["test_end"]))
           for f in doc["folds"]]
    if len(out) != 6:
        raise ValueError(f"HQ-20D expects 6 canonical folds, found {len(out)}")
    return out, hashlib.sha256(raw).hexdigest()


def fold_of(ts: datetime, windows: Sequence[Tuple[int, datetime, datetime]]) -> Optional[int]:
    for i, s, e in windows:
        if s <= ts < e:
            return i
    return None


def fold_rule(per_fold: Mapping[int, Sequence[float]], fold_ids: Sequence[int]) -> Dict[str, Any]:
    rows, eligible, positive = [], 0, 0
    for i in fold_ids:
        vals = list(per_fold.get(i, ()))
        el = len(vals) >= FOLD_MIN_TRADES
        pos = el and (sum(vals) / len(vals)) > 0
        eligible += el
        positive += pos
        rows.append({"fold_index": i, "n_clean": len(vals), "eligible": el,
                     "mean_net_r": (sum(vals) / len(vals)) if vals else None, "positive": pos})
    need = math.ceil(2 * eligible / 3) if eligible else None
    ok = eligible >= FOLD_MIN_ELIGIBLE and need is not None and positive >= need
    return {"folds": rows, "eligible_folds": eligible, "positive_folds": positive, "positive_required": need, "passes": ok}


def decide(*, n_clean: int, mean_gross_p1: Optional[float], mean_cost_p1: Optional[float], mean_net_p1: Optional[float],
           mean_net_p2: Optional[float], ci_day_lo_p1: Optional[float], ci_sym_lo_p1: Optional[float],
           folds_pass: bool) -> Tuple[str, List[str]]:
    """Apply the frozen D1 rule. Returns (REJECTED|INCONCLUSIVE|PROMISING, reasons)."""
    reasons: List[str] = []
    if n_clean < N_MIN_FLOOR:
        return "INCONCLUSIVE", [f"n_CLEAN={n_clean} < N_min_floor={N_MIN_FLOOR}"]
    if mean_gross_p1 is not None and mean_cost_p1 is not None and mean_gross_p1 <= mean_cost_p1:
        reasons.append("mean(gross_R) <= mean(cost_R) under P1")
    if mean_net_p1 is not None and mean_net_p1 <= 0:
        reasons.append("mean(net_R) <= 0 under P1")
    if reasons:
        return "REJECTED", reasons
    checks = {
        "CI lo (day) > 0 under P1": ci_day_lo_p1 is not None and ci_day_lo_p1 > 0,
        "CI lo (symbol) > 0 under P1": ci_sym_lo_p1 is not None and ci_sym_lo_p1 > 0,
        "mean(net_R) >= +0.05R under P1": mean_net_p1 is not None and mean_net_p1 >= PROMISING_MIN_MEAN_NET_R_P1,
        "mean(net_R) > 0 under P2": mean_net_p2 is not None and mean_net_p2 > 0,
        "HQ-20D folds pass": bool(folds_pass),
    }
    if all(checks.values()):
        return "PROMISING", list(checks)
    return "INCONCLUSIVE", [f"not met: {k}" for k, v in checks.items() if not v]


def to_synthetic_bar(b: Any) -> SyntheticBarInput:
    return SyntheticBarInput(start=b.start, end=b.end, open=b.open, high=b.high, low=b.low, close=b.close,
                             volume=b.volume, trading_date=b.trading_date, exchange=b.exchange,
                             instrument_id=b.instrument_id, source_record_id=b.source_record_id)


# ---------------------------------------------------------------- per-symbol evaluation
@dataclass
class TradeRow:
    symbol: str
    trading_date: date
    entry_ts: datetime
    decision_ts: datetime
    exit_reason: str
    gross_r: float
    r_initial: Decimal
    entry: Decimal
    exit_fill: Decimal
    entry_bar_stop_touch: bool
    stop_and_flat_same_bar: bool
    bars_held: int


def evaluate_symbol(orch: Gate2COrchestrator, candidates: Sequence[Any], bars: Sequence[Any], *, sessions: Any,
                    gaps: Any, eligible_symbols: frozenset, min_clean_window_start_date: Optional[date],
                    listing_start_date: Optional[date]) -> Tuple[List[TradeRow], Counter, Counter]:
    """Evaluate one symbol's candidates in decision order with HQ-13 one-open-position-per-symbol."""
    by_date: Dict[date, List[Any]] = defaultdict(list)
    for b in bars:
        by_date[b.trading_date].append(b)
    syn_cache: Dict[date, List[SyntheticBarInput]] = {}
    end_utc = max(b.end for b in bars)
    if end_utc >= DEVELOPMENT_CUTOFF_UTC:
        raise HoldoutBoundaryViolation("development bars reach the 2026+ sealed partition")
    states: Counter = Counter()
    reasons: Counter = Counter()
    trades: List[TradeRow] = []
    active_exit: Optional[datetime] = None
    active_id: Optional[str] = None
    for c in sorted(candidates, key=lambda c: (c.decision_ts_utc, c.candidate_id)):
        d = c.trading_date
        if d not in syn_cache:
            syn_cache[d] = [to_synthetic_bar(b) for b in by_date[d]]
        _, close_utc = sessions.bounds(c.exchange, d)
        res = orch.evaluate_candidate(
            c,
            day_bars=syn_cache[d],
            flat_ts_utc=flat_ts_utc(d, close_utc),
            dev_data_end_utc=end_utc,
            active_exit_ts_utc=active_exit,
            blocking_candidate_id=active_id,
            eligible_symbols=eligible_symbols,
            listing_start_date=listing_start_date,
            min_clean_window_start_date=min_clean_window_start_date,
            gap_classes_fn=gaps.classes_between,
        )
        states[res.execution_state.value] += 1
        if res.execution_state is not ExecutionState.EXITED:
            reasons[f"{res.execution_state.value}:{res.exclusion_reason}"] += 1
            continue
        tf, ra = res.trigger_and_fill, res.risk_accounting
        active_exit, active_id = tf.exit_ts_utc, res.candidate_id
        trades.append(TradeRow(symbol=res.symbol, trading_date=d, entry_ts=res.entry_ts_utc, decision_ts=c.decision_ts_utc,
                               exit_reason=tf.exit_reason.value, gross_r=float(ra.gross_r), r_initial=ra.r_initial_per_share,
                               entry=ra.actual_entry_price, exit_fill=ra.base_exit_fill,
                               entry_bar_stop_touch=tf.entry_bar_stop_touch, stop_and_flat_same_bar=tf.stop_and_flat_same_bar,
                               bars_held=tf.bars_held))
    return trades, states, reasons


# ---------------------------------------------------------------- aggregation
def _r_bucket(entry: Decimal, r_initial: Decimal) -> str:
    bps = float(r_initial / entry * 10000)
    for hi, name in ((10, "<10bps"), (25, "10-25bps"), (50, "25-50bps"), (100, "50-100bps")):
        if bps < hi:
            return name
    return ">=100bps"


def aggregate(trades: Sequence[TradeRow], fold_windows: Sequence[Tuple[int, datetime, datetime]]) -> Dict[str, Any]:
    profiles: Dict[str, Any] = {}
    fold_ids = [i for i, _, _ in fold_windows]
    days = [t.trading_date.isoformat() for t in trades]
    syms = [t.symbol for t in trades]
    gross = [t.gross_r for t in trades]
    for pid, bps in COST_PROFILES_BPS.items():
        costs = [float(cost_r(t.entry, t.exit_fill, t.r_initial, bps)) for t in trades]
        net = [g - c for g, c in zip(gross, costs)]
        per_fold: Dict[int, List[float]] = defaultdict(list)
        for t, v in zip(trades, net):
            fi = fold_of(t.entry_ts, fold_windows)
            if fi is not None:
                per_fold[fi].append(v)
        by_year: Dict[str, List[float]] = defaultdict(list)
        by_sym: Dict[str, List[float]] = defaultdict(list)
        by_bucket: Dict[str, List[float]] = defaultdict(list)
        for t, v, c in zip(trades, net, costs):
            by_year[str(t.trading_date.year)].append(v)
            by_sym[t.symbol].append(v)
            by_bucket[_r_bucket(t.entry, t.r_initial)].append(c)
        profiles[pid] = {
            "bps_per_fill": str(bps),
            "n": len(net),
            "mean_gross_r": statistics.fmean(gross) if gross else None,
            "mean_cost_r": statistics.fmean(costs) if costs else None,
            "mean_net_r": statistics.fmean(net) if net else None,
            "sum_net_r": sum(net),
            "ci_day_clustered": clustered_mean_ci(net, days),
            "ci_symbol_clustered": clustered_mean_ci(net, syms),
            "folds_hq20d": fold_rule(per_fold, fold_ids),
            "by_year": {y: {"n": len(v), "mean_net_r": statistics.fmean(v), "sum_net_r": sum(v)} for y, v in sorted(by_year.items())},
            "by_symbol": {s: {"n": len(v), "mean_net_r": statistics.fmean(v), "sum_net_r": sum(v)} for s, v in sorted(by_sym.items())},
            "cost_r_by_r_initial_bucket": {b: {"n": len(v), "mean_cost_r": statistics.fmean(v)} for b, v in sorted(by_bucket.items())},
        }
    p1, p2 = profiles["P1"], profiles["P2"]
    verdict, why = decide(
        n_clean=len(trades), mean_gross_p1=p1["mean_gross_r"], mean_cost_p1=p1["mean_cost_r"], mean_net_p1=p1["mean_net_r"],
        mean_net_p2=p2["mean_net_r"], ci_day_lo_p1=p1["ci_day_clustered"]["ci95_lo"],
        ci_sym_lo_p1=p1["ci_symbol_clustered"]["ci95_lo"], folds_pass=p1["folds_hq20d"]["passes"])
    same_bar = Counter(t.decision_ts for t in trades)
    return {
        "n_clean": len(trades),
        "verdict": verdict,
        "verdict_reasons": why,
        "profiles": profiles,
        "payoff_classes": dict(Counter(t.exit_reason for t in trades)),
        "gross_r_by_payoff_class": {k: statistics.fmean([t.gross_r for t in trades if t.exit_reason == k])
                                    for k in sorted({t.exit_reason for t in trades})},
        "same_bar_clusters": {"decision_bars_with_trades": len(same_bar),
                              "decision_bars_with_2plus_trades": sum(1 for v in same_bar.values() if v >= 2),
                              "max_trades_same_decision_bar": max(same_bar.values()) if same_bar else 0},
        "entry_bar_stop_touch": sum(t.entry_bar_stop_touch for t in trades),
        "stop_and_flat_same_bar": sum(t.stop_and_flat_same_bar for t in trades),
        "mean_bars_held": statistics.fmean([t.bars_held for t in trades]) if trades else None,
    }


# ---------------------------------------------------------------- full run (read-only development data)
def run_d1(orch: Gate2COrchestrator, *, symbols: Optional[Sequence[str]] = None,
           log: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    if not orch.authorized:
        raise PermissionError("Gate 2C D1 requires an authorised Gate2COrchestrator")
    from ..phase2.bars import GapIndex, InputIntegrityError, SessionBook, load_regular_bars, sha256_file
    from .candidate_builder import build_symbol_pre_tick_candidates
    from .sufficiency import _dev_segments_only, _load_verified_dev_manifest

    loaded = _load_verified_dev_manifest()
    sym_map = loaded["content"]["symbols"]
    universe = frozenset(s.upper() for s in sym_map)
    targets = sorted(sym_map) if symbols is None else list(symbols)
    windows, folds_sha = load_canonical_fold_windows()
    sessions = SessionBook()
    bounds_cache: Dict[Any, Any] = {}
    cls_cache: Dict[str, Any] = {}
    all_trades: List[TradeRow] = []
    states: Counter = Counter()
    reasons: Counter = Counter()
    tot: Counter = Counter()
    sub_dollar = Counter()
    for idx, sym in enumerate(targets, 1):
        sinfo = sym_map[sym]
        cls_src = str(sinfo["classification_source"])
        if cls_src not in cls_cache:
            if sha256_file(Path(cls_src)) != sinfo["classification_sha256"]:
                raise InputIntegrityError(f"classification sha256 mismatch for {cls_src}")
            cls_cache[cls_src] = json.loads(Path(cls_src).read_text(encoding="utf-8"))["records"]
        gaps = GapIndex.from_classification(cls_cache[cls_src], sym)
        dev_segs, skipped = _dev_segments_only(sinfo["segments"])
        tot["segments_2026_skipped_unopened"] += skipped
        bars_raw, _ = load_regular_bars(dev_segs)
        bars = [b for b in bars_raw if b.trading_date < date(2026, 1, 1) and b.end < DEVELOPMENT_CUTOFF_UTC]
        if not bars:
            continue
        min_clean = date.fromisoformat(str(sinfo["min_clean_window_start_date"])) if sinfo.get("min_clean_window_start_date") else None
        listing = date.fromisoformat(str(sinfo["listing_start_date"])) if sinfo.get("listing_start_date") else None
        cands, _ = build_symbol_pre_tick_candidates(
            sym, bars, split_dates=[date.fromisoformat(d) for d in sinfo["split_ex_dates"]],
            unsupported_ca_dates=[date.fromisoformat(d) for d in sinfo["unsupported_ca_dates"]],
            min_clean_window_start_date=min_clean, sessions=sessions, gaps=gaps, bounds_cache=bounds_cache,
            allow_holdout=False, compute_snapshot_sha256=False)
        tot["candidates"] += len(cands)
        tot["dev_regular_bars"] += len(bars)
        for c in cands:
            px = [Decimal(c.proposed_entry)] + ([Decimal(c.raw_protected_price)] if c.raw_protected_price else [])
            if min(px) < 1:
                sub_dollar["candidates_with_sub_dollar_price"] += 1
        trades, st, rs = evaluate_symbol(orch, cands, bars, sessions=sessions, gaps=gaps, eligible_symbols=universe,
                                         min_clean_window_start_date=min_clean, listing_start_date=listing)
        all_trades.extend(trades)
        states.update(st)
        reasons.update(rs)
        if log:
            log(f"[{idx}/{len(targets)}] {sym}: cands={len(cands)} trades={len(trades)} states={dict(st)}")
    agg = aggregate(all_trades, windows)
    sub_dollar["tier_crossover_quarantine_UNVERIFIED_TICK_POLICY"] = sum(v for k, v in reasons.items() if "UNVERIFIED_TICK_POLICY" in k)
    return {
        "runner_version": D1_RUNNER_VERSION,
        "resolution_id": D1_RESOLUTION_ID,
        "label": "RETROSPECTIVE - EXPLORATORY (2020-2025 already observed; not validation, not confirmatory)",
        "contract_sha256": orch.contract.sha256,
        "authorization": {"record_path": orch._authorization.record_path, "record_sha256": orch._authorization.record_sha256},
        "decision_rule": D1_DECISION_RULE,
        "source_manifest": {"manifest_file_sha256": loaded["manifest_file_sha256"], "content_sha256": loaded["content_sha256"]},
        "canonical_folds": {"path": CANONICAL_FOLDS_PATH.as_posix(), "sha256": folds_sha,
                            "test_windows": [(i, s.isoformat(), e.isoformat()) for i, s, e in windows]},
        "universe": {"symbols_evaluated": len(targets), "survivorship_caveat": "fixed 93-equity WATCHLIST_LIMITED universe (HQ-19); survivorship bias not removed"},
        "totals": dict(tot),
        "execution_states": dict(states),
        "non_exited_reasons": dict(sorted(reasons.items())),
        "sub_dollar_and_tier_crossover": dict(sub_dollar),
        "results": agg,
        "non_claims": ["not broker-equivalent fills", "no queue/depth/spread realism", "costs are synthetic parameters",
                       "HQ-20C N_required not computed", "HQ-20E unpinned", "not a pre-registration freeze"],
    }


__all__ = ["COST_PROFILES_BPS", "D1_DECISION_RULE", "aggregate", "clustered_mean_ci", "cost_r", "decide", "flat_ts_utc",
           "fold_rule", "load_canonical_fold_windows", "run_d1"]

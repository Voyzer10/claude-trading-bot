"""Frozen acceptance evaluation: thresholds come only from the frozen spec, never from the outcomes.

Statistics use Decimal. The clustered standard error of a mean (clusters = session days or symbols) is
    se = sqrt(G/(G-1) * sum_g (sum_{i in g} (x_i - mean))^2) / n.
Verdicts: ACCEPTED, REJECTED, or INSUFFICIENT_EVIDENCE (too few trades or eligible folds to decide).

Completeness (F-05). Statistics use completed (CLOSED) trades only; no R is ever imputed for an unresolved outcome.
Instead the verdict is gated on completeness, with this precedence:
1. no frozen ``max_incomplete_outcome_rate`` (or no completeness record supplied) -> REJECTED, fail closed, with
   ``fail_closed_reasons`` (there is no default threshold);
2. too few completed trades or eligible folds -> INSUFFICIENT_EVIDENCE;
3. incomplete outcome rate above the frozen limit (or undefined), or data completeness outside the frozen limit ->
   INSUFFICIENT_EVIDENCE with ``data_sufficient_for_conclusion = False``: the completed trades are not a reliable
   sample, whatever their mean;
4. every criterion passes -> ACCEPTED; otherwise REJECTED.

incomplete_outcome_rate = (entry_unresolved + unresolved_after_entry) / (initiated + entry_unresolved), where
initiated = completed + unresolved_after_entry (trades with an evidenced fill). Undefined (None) when the
denominator is 0.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import ROUND_CEILING, Decimal
from typing import Any, Callable, Dict, List, Optional, Sequence

from .execution import TradeOutcome
from .spec import AcceptanceRule

Q = Decimal("0.00000001")


def _mean(xs: Sequence[Decimal]) -> Optional[Decimal]:
    return None if not xs else sum(xs, Decimal(0)) / len(xs)


def clustered_ci(xs: Sequence[Decimal], clusters: Sequence[Any], z: Decimal) -> Dict[str, Optional[str]]:
    n = len(xs)
    m = _mean(xs)
    if m is None:
        return {"n": "0", "clusters": "0", "mean": None, "se": None, "ci_lo": None, "ci_hi": None}
    sums: Dict[Any, Decimal] = defaultdict(Decimal)
    for x, g in zip(xs, clusters):
        sums[g] += x - m
    G = len(sums)
    if G < 2:
        return {"n": str(n), "clusters": str(G), "mean": str(m.quantize(Q)), "se": None, "ci_lo": None, "ci_hi": None}
    var = Decimal(G) / Decimal(G - 1) * sum((s * s for s in sums.values()), Decimal(0))
    se = var.sqrt() / n
    return {"n": str(n), "clusters": str(G), "mean": str(m.quantize(Q)), "se": str(se.quantize(Q)),
            "ci_lo": str((m - z * se).quantize(Q)), "ci_hi": str((m + z * se).quantize(Q))}


def completeness_record(outcomes: Sequence[TradeOutcome], *, data_missing_fraction: Decimal,
                        data_missing_limit: Decimal) -> Dict[str, Any]:
    """Counts and rates over reserved outcomes (simulated candidates) of one population, e.g. the OOS windows."""
    lc = [o.lifecycle for o in outcomes]
    completed = lc.count("CLOSED")
    unresolved = lc.count("UNRESOLVED_AFTER_ENTRY")
    entry_unresolved = lc.count("ENTRY_UNRESOLVED")
    initiated = completed + unresolved
    den_t, den_o = initiated, initiated + entry_unresolved
    return {
        "reserved_outcomes": len(outcomes),
        "initiated_trades": initiated,
        "completed_trades": completed,
        "incomplete_trades": unresolved,
        "entry_unresolved": entry_unresolved,
        "cancelled_before_entry": lc.count("CANCELLED_BEFORE_ENTRY"),
        "incomplete_trade_rate": None if den_t == 0 else Decimal(unresolved) / Decimal(den_t),
        "incomplete_outcome_rate": None if den_o == 0 else Decimal(unresolved + entry_unresolved) / Decimal(den_o),
        "data_missing_fraction": data_missing_fraction,
        "data_missing_limit": data_missing_limit,
    }


def _str_or_none(v: Optional[Decimal]) -> Optional[str]:
    return None if v is None else str(v.quantize(Q))


def evaluate(trades: Sequence[TradeOutcome], fold_of_trade: Callable[[TradeOutcome], Optional[int]], n_folds: int,
             rule: AcceptanceRule, *, completeness: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """``trades`` are TRADE (completed) outcomes inside the OOS test windows; ``completeness`` is a
    ``completeness_record`` over every reserved outcome of the same windows."""
    p, s = rule.primary_cost_profile, rule.stress_cost_profile
    xp = [t.net(p) for t in trades]
    xs = [t.net(s) for t in trades]
    days = [t.signal_bar_start_utc.date().isoformat() for t in trades]
    syms = [t.symbol for t in trades]
    stats = {
        "primary": {"by_day": clustered_ci(xp, days, rule.ci_z), "by_symbol": clustered_ci(xp, syms, rule.ci_z)},
        "stress": {"by_day": clustered_ci(xs, days, rule.ci_z)},
        "gross_mean_r": None if not trades else str(_mean([t.gross_r for t in trades if t.gross_r is not None]).quantize(Q)),  # type: ignore[union-attr]
    }
    per_fold: Dict[int, List[Decimal]] = {i: [] for i in range(n_folds)}
    for t, x in zip(trades, xp):
        f = fold_of_trade(t)
        if f is not None:
            per_fold[f].append(x)
    fold_rows = []
    for i in range(n_folds):
        v = per_fold[i]
        m = _mean(v)
        eligible = len(v) >= rule.fold_min_trades
        fold_rows.append({"fold": i, "trades": len(v), "eligible": eligible,
                          "mean_net_r_primary": None if m is None else str(m.quantize(Q)),
                          "positive": bool(eligible and m is not None and m > 0)})
    n_elig = sum(1 for r in fold_rows if r["eligible"])
    n_pos = sum(1 for r in fold_rows if r["positive"])
    need = int((Decimal(rule.fold_positive_numerator) * n_elig / Decimal(rule.fold_positive_denominator)).to_integral_value(rounding=ROUND_CEILING))

    def dec(v: Optional[str]) -> Optional[Decimal]:
        return None if v is None else Decimal(v)

    mp, ms = dec(stats["primary"]["by_day"]["mean"]), dec(stats["stress"]["by_day"]["mean"])
    lo_day, lo_sym = dec(stats["primary"]["by_day"]["ci_lo"]), dec(stats["primary"]["by_symbol"]["ci_lo"])
    criteria = [
        ("min_trades", len(trades) >= rule.min_trades),
        ("mean_net_r_primary", mp is not None and mp > rule.min_mean_net_r_primary),
        ("mean_net_r_stress", ms is not None and ms > rule.min_mean_net_r_stress),
        ("day_clustered_ci_lo_positive", (not rule.require_day_ci_lo_positive) or (lo_day is not None and lo_day > 0)),
        ("symbol_clustered_ci_lo_positive", (not rule.require_symbol_ci_lo_positive) or (lo_sym is not None and lo_sym > 0)),
        ("fold_min_eligible", n_elig >= rule.fold_min_eligible),
        ("fold_positive_fraction", n_elig >= rule.fold_min_eligible and n_pos >= need),
    ]
    limit = rule.max_incomplete_outcome_rate
    fail_closed: List[str] = []
    if limit is None:
        fail_closed.append("MAX_INCOMPLETE_OUTCOME_RATE_NOT_DECLARED_IN_FROZEN_SPEC")
    if completeness is None:
        fail_closed.append("COMPLETENESS_RECORD_NOT_SUPPLIED")
    rate = None if completeness is None else completeness["incomplete_outcome_rate"]
    rate_ok = limit is not None and rate is not None and rate <= limit
    data_ok = completeness is not None and completeness["data_missing_fraction"] <= completeness["data_missing_limit"]
    criteria += [
        ("incomplete_threshold_declared", limit is not None),
        ("incomplete_outcome_rate_within_frozen_limit", rate_ok),
        ("data_completeness_within_frozen_limit", data_ok),
    ]
    data_sufficient = rate_ok and data_ok
    if fail_closed:
        verdict = "REJECTED"
    elif len(trades) < rule.min_trades or n_elig < rule.fold_min_eligible:
        verdict = "INSUFFICIENT_EVIDENCE"
    elif not data_sufficient:
        verdict = "INSUFFICIENT_EVIDENCE"
    elif all(ok for _, ok in criteria):
        verdict = "ACCEPTED"
    else:
        verdict = "REJECTED"
    comp_out = None
    if completeness is not None:
        comp_out = {k: (_str_or_none(v) if isinstance(v, Decimal) or (v is None and k.endswith("rate")) else v)
                    for k, v in completeness.items()}
    return {"verdict": verdict, "criteria": [{"name": n, "pass": ok} for n, ok in criteria], "statistics": stats,
            "folds": fold_rows, "eligible_folds": n_elig, "positive_folds": n_pos, "positive_folds_required": need,
            "fail_closed_reasons": fail_closed, "data_sufficient_for_conclusion": data_sufficient,
            "max_incomplete_outcome_rate": None if limit is None else str(limit), "completeness": comp_out}

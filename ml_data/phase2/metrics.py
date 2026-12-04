"""Unfiltered V6 scanner baseline metrics over executed simulated outcomes (Decimal arithmetic, event-time ordered).

Executed = POSITIVE / NEGATIVE / NEUTRAL / TIMEOUT / AMBIGUOUS (AMBIGUOUS is resolved stop-first by the Phase 0 rule
and counts). INVALID_DATA / RIGHT_CENSORED / EXCLUDED / SEALED_HOLDOUT never enter expectancy. Win = net R > 0,
loss = net R < 0. Drawdown is the largest peak-to-trough fall of cumulative net R, ordered by label availability
(exit time), then decision time, then candidate id. Undefined values (profit factor without losses, averages of
empty sets) are None, never NaN or infinity.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal, localcontext
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from .execution import ALL_STATES, EXECUTED_STATES

NY = ZoneInfo("America/New_York")
ZERO = Decimal("0")
EXACT_PREC = 120   # every per-trade R value has <= 28 significant digits: sums at this precision are exact


def exact_sum(xs: Iterable[Any]) -> Decimal:
    """Exact, order-independent sum (a 28-digit context makes Decimal sums depend on the addition order)."""
    with localcontext() as ctx:
        ctx.prec = EXACT_PREC
        t = ZERO
        for x in xs:
            t += x if isinstance(x, Decimal) else Decimal(str(x))
        return t


def _d(x: Any) -> Decimal:
    return Decimal(str(x))


def event_order(outcomes: Iterable[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    return sorted(outcomes, key=lambda o: (o["label_available_ts_utc"], o["decision_ts_utc"], o["candidate_id"]))


def max_drawdown(rs: Sequence[Decimal]) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = EXACT_PREC
        peak = cum = dd = ZERO
        for r in rs:
            cum += r
            peak = max(peak, cum)
            dd = max(dd, peak - cum)
    return dd


def compute(outcomes: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Metrics of a set of outcome records (any states; only executed ones are traded)."""
    states = Counter(o["outcome_state"] for o in outcomes)
    ex = event_order([o for o in outcomes if o["outcome_state"] in EXECUTED_STATES])
    n = len(ex)
    net = [_d(o["net_r"]) for o in ex]
    gross = [_d(o["gross_r"]) for o in ex]
    wins = [r for r in net if r > 0]
    losses = [r for r in net if r < 0]
    sw, sl = exact_sum(wins), exact_sum(losses)

    def tot(k: str) -> Decimal:
        return exact_sum(_d(o[k]) for o in ex)

    def avg(xs: Sequence[Decimal]) -> Optional[Decimal]:
        return (exact_sum(xs) / len(xs)) if xs else None

    reasons = Counter(o.get("exit_reason") for o in ex)
    m: Dict[str, Any] = {
        "candidates": len(outcomes),
        "executed_trades": n,
        "excluded": states.get("EXCLUDED", 0),
        "invalid_data": states.get("INVALID_DATA", 0),
        "right_censored": states.get("RIGHT_CENSORED", 0),
        "sealed_holdout": states.get("SEALED_HOLDOUT", 0),
        "outcome_states": {s: states.get(s, 0) for s in ALL_STATES},
        "exit_reasons": dict(sorted(reasons.items())),
        "profitable_trades": len(wins),
        "losing_trades": len(losses),
        "zero_net_trades": n - len(wins) - len(losses),
        "timeout_trades": states.get("TIMEOUT", 0),
        "ambiguous_trades": states.get("AMBIGUOUS", 0),
        "gross_r": exact_sum(gross),
        "net_r": exact_sum(net),
        "gross_expectancy_r": avg(gross),
        "net_expectancy_r": avg(net),
        "avg_win_r": avg(wins),
        "avg_loss_r": avg(losses),
        "win_rate": (Decimal(len(wins)) / n) if n else None,
        "profit_factor": (sw / -sl) if sl < 0 else None,
        "max_drawdown_r": max_drawdown(net),
        "avg_holding_minutes": (Decimal(sum(o["holding_minutes"] for o in ex)) / n) if n else None,
        "avg_bars_held": (Decimal(sum(o["bars_held"] for o in ex)) / n) if n else None,
        "spread_cost_r": tot("spread_cost_r") if n else ZERO,
        "slippage_cost_r": tot("slippage_cost_r") if n else ZERO,
        "commission_r": tot("commission_r") if n else ZERO,
        "other_fees_r": tot("other_fees_r") if n else ZERO,
        "total_cost_r": tot("cost_r") if n else ZERO,
        "avg_cost_r_per_trade": (tot("cost_r") / n) if n else None,
    }
    return m


def session_bucket(decision_ts: str) -> str:
    t = datetime.fromisoformat(decision_ts).astimezone(NY)
    hm = (t.hour, t.minute)
    if hm <= (10, 30):
        return "OPEN_0930_1030"
    if hm <= (15, 0):
        return "MIDDAY_1030_1500"
    return "CLOSE_1500_1600"


def breakdown(outcomes: Sequence[Mapping[str, Any]], key: Callable[[Mapping[str, Any]], str]) -> Dict[str, Dict[str, Any]]:
    groups: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for o in outcomes:
        groups[key(o)].append(o)
    return {k: compute(v) for k, v in sorted(groups.items())}


def to_jsonable(m: Any) -> Any:
    if isinstance(m, Decimal):
        return str(m)
    if isinstance(m, dict):
        return {k: to_jsonable(v) for k, v in m.items()}
    if isinstance(m, (list, tuple)):
        return [to_jsonable(v) for v in m]
    return m


def mlflow_metrics(m: Mapping[str, Any], prefix: str = "") -> Dict[str, float]:
    """Finite numeric metrics only (None skipped; nested dicts flattened with '.')."""
    out: Dict[str, float] = {}
    for k, v in m.items():
        name = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(mlflow_metrics(v, name + "."))
        elif isinstance(v, bool) or v is None:
            continue
        elif isinstance(v, (int, Decimal)):
            f = float(v)
            if f == f and f not in (float("inf"), float("-inf")):
                out[name] = f
    return out

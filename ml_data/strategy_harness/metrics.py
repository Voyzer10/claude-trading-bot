"""Performance and risk metrics in R, computed separately for gross and for each net cost profile."""
from __future__ import annotations

from decimal import Decimal
from typing import Dict, Optional, Sequence

Q = Decimal("0.00000001")


def _s(v: Optional[Decimal]) -> Optional[str]:
    return None if v is None else str(v.quantize(Q))


def r_metrics(xs: Sequence[Decimal]) -> Dict[str, Optional[str]]:
    """``xs`` in chronological exit order. Drawdown is peak-to-trough of cumulative R (starting at 0)."""
    n = len(xs)
    if n == 0:
        return {"n": "0", "total_r": None, "mean_r": None, "win_rate": None, "avg_win_r": None, "avg_loss_r": None,
                "profit_factor": None, "max_drawdown_r": None, "max_consecutive_losses": "0"}
    wins = [x for x in xs if x > 0]
    losses = [x for x in xs if x < 0]
    total = sum(xs, Decimal(0))
    gross_win, gross_loss = sum(wins, Decimal(0)), -sum(losses, Decimal(0))
    cum = peak = mdd = Decimal(0)
    streak = best = 0
    for x in xs:
        cum += x
        peak = max(peak, cum)
        mdd = max(mdd, peak - cum)
        streak = streak + 1 if x < 0 else 0
        best = max(best, streak)
    return {"n": str(n), "total_r": _s(total), "mean_r": _s(total / n), "win_rate": _s(Decimal(len(wins)) / n),
            "avg_win_r": _s(gross_win / len(wins)) if wins else None,
            "avg_loss_r": _s(-gross_loss / len(losses)) if losses else None,
            "profit_factor": _s(gross_win / gross_loss) if gross_loss > 0 else None,
            "max_drawdown_r": _s(mdd), "max_consecutive_losses": str(best)}

"""Provider-independent strategy interface.

A strategy sees only a ``CausalBarView`` (bars up to and including the decision bar) and the frozen spec. It returns
at most one ``Candidate`` per decision bar with an explicit direction and initial stop; the harness owns entry,
exits, costs, accounting and acceptance, so a strategy cannot influence how its outcomes are measured.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Optional, Protocol, runtime_checkable

from .data import CausalBarView
from .spec import StrategySpec


class CandidateError(ValueError):
    pass


@dataclass(frozen=True)
class Candidate:
    symbol: str
    signal_bar_start_utc: datetime
    direction: str            # LONG | SHORT
    stop_price: Decimal
    reason: str

    def __post_init__(self) -> None:
        if self.direction not in ("LONG", "SHORT"):
            raise CandidateError("direction must be LONG or SHORT")
        if isinstance(self.stop_price, bool) or not isinstance(self.stop_price, Decimal) or not self.stop_price.is_finite() or self.stop_price <= 0:
            raise CandidateError("stop_price must be a positive finite Decimal")
        if not isinstance(self.reason, str) or not self.reason:
            raise CandidateError("reason is required")


@runtime_checkable
class Strategy(Protocol):
    strategy_id: str
    version: str

    def on_bar(self, view: CausalBarView, spec: StrategySpec) -> Optional[Candidate]: ...

"""Provider-independent strategy interface.

A strategy sees only causal views (bars up to and including the decision bar) and the frozen spec. It returns
candidates with an explicit direction and initial stop; the harness owns entry, exits, costs, accounting and
acceptance, so a strategy cannot influence how its outcomes are measured.

Two kinds (F-01 lifecycle and state ownership):

* ``Strategy`` (single-symbol): ``on_bar(view, spec)``. The harness deep-copies the supplied object once per symbol
  at the start of a run; each copy is called only for its own symbol, in time order, so per-symbol state never mixes
  symbols. The supplied prototype is never called or mutated.
* ``CrossSectionalStrategy``: ``on_batch(batch, spec)``. The harness deep-copies the object once per run and calls it
  once per global timestamp T with a ``DecisionBatch``: every symbol that has a bar starting at T (after warm-up),
  plus each symbol's latest visible bar. The batch is complete before the call, and nothing after T is visible.

An object implementing both is refused (its mode would be ambiguous).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Mapping, Optional, Protocol, Sequence, runtime_checkable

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


@dataclass(frozen=True)
class DecisionBatch:
    """Everything a cross-sectional strategy may use at global timestamp ``bar_start_utc``.

    ``views``: symbols with a decision bar starting exactly at ``bar_start_utc`` (warm-up met), in symbol order;
    candidates may be emitted only for these. ``latest``: the latest visible bar of every *decision-eligible* symbol,
    i.e. every symbol whose visible history already meets ``data.min_history_bars`` (M-03); its bar may be older if
    the symbol has no bar at this timestamp. A symbol still in warm-up appears in neither mapping, so no strategy path
    can bypass the warm-up contract. Both mappings are read-only and every view is an immutable snapshot (M-02).
    ``decision_time_utc`` is the decision bars' close.
    """
    bar_start_utc: datetime
    decision_time_utc: datetime
    views: Mapping[str, CausalBarView]
    latest: Mapping[str, CausalBarView]


@runtime_checkable
class CrossSectionalStrategy(Protocol):
    strategy_id: str
    version: str

    def on_batch(self, batch: DecisionBatch, spec: StrategySpec) -> Sequence[Candidate]: ...

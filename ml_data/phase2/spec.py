"""Frozen Phase 2 execution, cost and fold specification (owner decisions of 2026-12-03, recorded before any result).

The spec is built from code constants and then checked field by field against the owner decision record
(``manifests/PHASE2_OWNER_DECISIONS.v1.json``): a mismatch stops the run instead of silently using either value.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Mapping

from ..predictions.provenance import compute_cost_profile_sha256
from ..simulator.config import CostProfile

UTC = timezone.utc
SPEC_VERSION = "phase2-v6-exec-spec-1.0.0"
CANDIDATE_GENERATION_VERSION = "phase2-v6-candidates-1.0.0"
SIMULATOR_VERSION = "phase2-candidate-sim-1.0.0"
LABEL_CONTRACT_VERSION = "phase2-continuous-net-r-1.0.0 (Phase 0 label/execution contract 1.0.0 rules)"
OUTCOME_SOURCE_SIMULATED = "SIMULATED_HISTORICAL_SCANNER_CANDIDATE"
OUTCOME_SOURCE_COUNTERFACTUAL = "COUNTERFACTUAL_REJECTED_BY_EXECUTION_RULE"
SCANNER_STRATEGY = "scanner_v6 (CHoCH -> BOS -> sweep -> pattern -> 3-candle confirm; structural SL, opposing-pool TP)"
OWNER_DECISIONS_RECORD = "phase2-cohort1-owner-decisions-v1"

COHORT1 = ("AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "ADBE", "TSLA", "AVGO", "COST", "AMD", "JPM", "V", "MA", "UNH", "HD",
           "PG", "JNJ", "XOM", "WMT", "BAC")


class SpecError(ValueError):
    """The execution specification is missing, inconsistent or does not match the owner decision record."""


def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def sha256_json(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj)).hexdigest()


def approved_cost_profile() -> CostProfile:
    return CostProfile(profile_id="phase2-us-equity-cohort1", version="1.0.0", fee_bps=Decimal("0"),
                       fixed_fee_per_order=Decimal("0"), per_contract_fee=Decimal("0"), slippage_bps=Decimal("1"),
                       spread_half_bps=Decimal("1"), tax_bps=Decimal("0"),
                       description="Owner-approved 2026-12-03: spread_half 1 bps + slippage 1 bps per fill, "
                                   "commission 0, no regulatory fee; static spread (bars only, no quotes)")


@dataclass(frozen=True)
class FoldProtocol:
    split_strategy: str = "WALK_FORWARD_EXPANDING"
    train_window: timedelta = timedelta(days=730)
    val_window: timedelta = timedelta(days=182)
    test_window: timedelta = timedelta(days=182)
    step_size: timedelta = timedelta(days=182)
    embargo: timedelta = timedelta(days=1)
    final_holdout_start_utc: datetime = datetime(2026, 1, 1, tzinfo=UTC)

    def to_dict(self) -> Dict[str, Any]:
        return {"split_strategy": self.split_strategy, "train_window_days": self.train_window.days,
                "val_window_days": self.val_window.days, "test_window_days": self.test_window.days,
                "step_days": self.step_size.days, "embargo_days": self.embargo.days,
                "final_holdout_start_utc": self.final_holdout_start_utc.isoformat(),
                "holdout_policy": "SEALED_COUNT_ONLY"}


@dataclass(frozen=True)
class ExecutionSpec:
    cost_profile: CostProfile = field(default_factory=approved_cost_profile)
    entry_assumption: str = "NEXT_BAR_OPEN"
    adverse_gap_max_r: Decimal = Decimal("0.5")
    min_reward_risk: Decimal = Decimal("1.0")
    sl_buffer_ticks: int = 2
    tp_offset_ticks: int = 1
    tick: Decimal = Decimal("0.01")
    exit_policy: str = "FIXED_SL_TP"
    flat_by_ny: time = time(15, 55)
    same_session: bool = True
    intrabar_collision: str = "ADVERSE_STOP_FIRST"
    stop_gap_fill: str = "WORSE_OPEN"
    target_gap_fill: str = "TARGET_LEVEL"
    session_filter: str = "REGULAR"
    history_sessions: int = 4
    min_rows_for_scan: int = 35
    split_reset: bool = True
    timeframe: str = "5m"
    folds: FoldProtocol = field(default_factory=FoldProtocol)

    def __post_init__(self) -> None:
        p = self.cost_profile
        if p.spread_half_bps <= 0:
            raise SpecError("Phase 0 v1: static spread is mandatory when no dynamic spread evidence exists (bars only)")
        if self.entry_assumption != "NEXT_BAR_OPEN":
            raise SpecError("Phase 0 v1 supports NEXT_BAR_OPEN only")
        if self.intrabar_collision != "ADVERSE_STOP_FIRST" or self.stop_gap_fill != "WORSE_OPEN":
            raise SpecError("Phase 0 v1 requires adverse stop-first collision handling and worse-open stop gaps")
        if not self.same_session:
            raise SpecError("Phase 0 v1 requires same-session exits")
        if p.fixed_fee_per_order > 0 or p.per_contract_fee > 0:
            raise SpecError("fixed/per-contract fees need an approved order quantity (none approved)")

    @property
    def cost_profile_sha256(self) -> str:
        return compute_cost_profile_sha256(self.cost_profile)

    def to_dict(self) -> Dict[str, Any]:
        p = self.cost_profile
        return {
            "spec_version": SPEC_VERSION, "owner_decisions_record": OWNER_DECISIONS_RECORD,
            "candidate_generation_version": CANDIDATE_GENERATION_VERSION, "simulator_version": SIMULATOR_VERSION,
            "label_contract_version": LABEL_CONTRACT_VERSION,
            "cost_profile": {"profile_id": p.profile_id, "version": p.version, "fee_bps": str(p.fee_bps),
                             "fixed_fee_per_order": str(p.fixed_fee_per_order), "per_contract_fee": str(p.per_contract_fee),
                             "slippage_bps": str(p.slippage_bps), "spread_half_bps": str(p.spread_half_bps),
                             "tax_bps": str(p.tax_bps), "description": p.description},
            "cost_profile_sha256": self.cost_profile_sha256,
            "entry_assumption": self.entry_assumption, "adverse_gap_max_r": str(self.adverse_gap_max_r),
            "min_reward_risk": str(self.min_reward_risk), "sl_buffer_ticks": self.sl_buffer_ticks,
            "tp_offset_ticks": self.tp_offset_ticks, "tick": str(self.tick), "exit_policy": self.exit_policy,
            "flat_by_ny": self.flat_by_ny.strftime("%H:%M"), "same_session": self.same_session,
            "intrabar_collision": self.intrabar_collision, "stop_gap_fill": self.stop_gap_fill,
            "target_gap_fill": self.target_gap_fill, "session_filter": self.session_filter,
            "scanner_window": {"history_sessions": self.history_sessions, "min_rows_for_scan": self.min_rows_for_scan,
                               "split_reset": self.split_reset, "timeframe": self.timeframe,
                               "basis": "live auto_us.scan_setups input (Yahoo 5d, regular hours) via the bridge's "
                                        "stateless setups(rows, i): fresh scanner per trading day over the previous "
                                        "4 REGULAR sessions plus the current one"},
            "folds": self.folds.to_dict(),
            "higher_timeframe_context": "NOT_USED_BY_SCANNER_V6 (scanner_v6 consumes 5m bars only)",
            "quote_data": "UNAVAILABLE (Cohort 1 canonical v2 holds bars only); spread modelled by the static profile",
        }

    def sha256(self) -> str:
        return sha256_json(self.to_dict())


def verify_against_owner_record(spec: ExecutionSpec, record_path: Path) -> Dict[str, Any]:
    """Every approved value in the owner record must equal the spec; returns the parsed record."""
    rec = json.loads(Path(record_path).read_text(encoding="utf-8"))
    if rec.get("record") != OWNER_DECISIONS_RECORD or rec.get("recorded_before_any_simulation_result") is not True:
        raise SpecError(f"{record_path}: not the owner decision record {OWNER_DECISIONS_RECORD}")
    d = rec["decisions"]
    want: Mapping[str, Any] = d["D1_cost_profile"]["cost_profile"]
    got = spec.to_dict()["cost_profile"]
    diffs = [k for k, v in want.items() if str(got.get(k)) != str(v)]
    f = d["D3_walk_forward"]
    fd = spec.folds.to_dict()
    for k in ("split_strategy", "train_window_days", "val_window_days", "test_window_days", "step_days", "embargo_days",
              "final_holdout_start_utc"):
        if str(fd[k]) != str(f[k]):
            diffs.append(f"folds.{k}")
    if "0.5" not in d["D2_entry_exit_policy"]["adverse_gap_max_r"] or str(spec.adverse_gap_max_r) != "0.5":
        diffs.append("adverse_gap_max_r")
    if "15:55" not in d["D2_entry_exit_policy"]["timeout"] or spec.flat_by_ny != time(15, 55):
        diffs.append("flat_by_ny")
    if "FIXED_SL_TP" not in d["D2_entry_exit_policy"]["exit_policy"] or spec.exit_policy != "FIXED_SL_TP":
        diffs.append("exit_policy")
    if "min_reward_risk=1.0" not in d["D2_entry_exit_policy"]["level_revalidation"] or spec.min_reward_risk != Decimal("1.0"):
        diffs.append("min_reward_risk")
    if "split" not in d["D4_scanner_input"]["rule"] or not spec.split_reset or spec.session_filter != "REGULAR":
        diffs.append("scanner_input")
    if diffs:
        raise SpecError(f"execution spec differs from the owner decision record: {diffs}")
    return rec

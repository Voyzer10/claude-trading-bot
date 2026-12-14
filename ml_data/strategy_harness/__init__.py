"""B4 generic strategy research harness (free-first policy).

Frozen, versioned hypothesis specs; a provider-independent strategy interface over causal canonical bars; a declared
bar-level execution model; chronological walk-forward splits; frozen acceptance; deterministic reports. It performs
no network access, no training and refuses the sealed 2026+ partition and closed hypotheses (H5).
"""
from .acceptance import clustered_ci, completeness_record, evaluate
from .data import BarSeries, BarSnapshot, CausalBarView, DatasetProvenance, HarnessBar, HarnessDataError, HoldoutDataError, LookaheadError, dataset_fingerprint
from .execution import (
    LIFECYCLES,
    TradeOutcome,
    decision_time_check,
    latest_exit_bound_utc,
    min_stop_distance,
    prepare_stop,
    round_to_grid,
    simulate_candidate,
)
from .metrics import r_metrics
from .registry import HypothesisRegistry, RegistryError
from .run import HarnessRunError, run_frozen_hypothesis
from .spec import (
    CLOSED_HYPOTHESES,
    COST_MODEL_VERSION,
    EXECUTION_MODEL_ID,
    HARNESS_VERSION,
    AcceptanceRule,
    CostAssumption,
    CostClassification,
    DataRequirements,
    EntryRule,
    ExecutionConstraints,
    ExitRule,
    FrozenSpec,
    RiskRule,
    SessionRule,
    SizingRule,
    SpecValidationError,
    SplitPlan,
    StopRule,
    StrategySpec,
    TickBand,
    TickSizeRule,
    TickSizeSchedule,
    TickSource,
    UniverseMember,
    UniverseSpec,
    freeze_spec,
)
from .splits import SplitContractError, evaluation_bounds_utc, fold_id, fold_of, plan_folds, validate_fold_windows
from .strategy import Candidate, CandidateError, CrossSectionalStrategy, DecisionBatch, Strategy

__all__ = [
    "COST_MODEL_VERSION", "DatasetProvenance", "SplitContractError", "UniverseMember", "UniverseSpec", "fold_id", "r_metrics",
    "validate_fold_windows",
    "AcceptanceRule", "BarSeries", "CLOSED_HYPOTHESES", "Candidate", "CandidateError", "CausalBarView", "CostAssumption",
    "CostClassification", "DataRequirements", "EXECUTION_MODEL_ID", "EntryRule", "ExitRule", "FrozenSpec", "HARNESS_VERSION",
    "HarnessBar", "HarnessDataError", "HarnessRunError", "HoldoutDataError", "HypothesisRegistry", "LookaheadError",
    "RegistryError", "RiskRule", "SessionRule", "SizingRule", "SpecValidationError", "SplitPlan", "StopRule", "Strategy",
    "StrategySpec", "TradeOutcome", "clustered_ci", "dataset_fingerprint", "evaluate", "evaluation_bounds_utc", "fold_of",
    "freeze_spec", "plan_folds", "run_frozen_hypothesis", "simulate_candidate",
    # execution remediation (F-01..F-06)
    "LIFECYCLES", "CrossSectionalStrategy", "DecisionBatch", "ExecutionConstraints", "TickBand", "TickSizeRule",
    "TickSizeSchedule", "completeness_record", "decision_time_check", "latest_exit_bound_utc", "min_stop_distance",
    "prepare_stop",
    # execution remediation V2 (F-07..F-11, M-01..M-03, OD-1)
    "BarSnapshot", "TickSource", "round_to_grid",
]

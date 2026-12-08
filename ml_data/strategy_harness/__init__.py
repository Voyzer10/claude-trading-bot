"""B4 generic strategy research harness (free-first policy).

Frozen, versioned hypothesis specs; a provider-independent strategy interface over causal canonical bars; a declared
bar-level execution model; chronological walk-forward splits; frozen acceptance; deterministic reports. It performs
no network access, no training and refuses the sealed 2026+ partition and closed hypotheses (H5).
"""
from .acceptance import clustered_ci, evaluate
from .data import BarSeries, CausalBarView, DatasetProvenance, HarnessBar, HarnessDataError, HoldoutDataError, LookaheadError, dataset_fingerprint
from .execution import TradeOutcome, simulate_candidate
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
    ExitRule,
    FrozenSpec,
    RiskRule,
    SessionRule,
    SizingRule,
    SpecValidationError,
    SplitPlan,
    StopRule,
    StrategySpec,
    UniverseMember,
    UniverseSpec,
    freeze_spec,
)
from .splits import SplitContractError, evaluation_bounds_utc, fold_id, fold_of, plan_folds, validate_fold_windows
from .strategy import Candidate, CandidateError, Strategy

__all__ = [
    "COST_MODEL_VERSION", "DatasetProvenance", "SplitContractError", "UniverseMember", "UniverseSpec", "fold_id", "r_metrics",
    "validate_fold_windows",
    "AcceptanceRule", "BarSeries", "CLOSED_HYPOTHESES", "Candidate", "CandidateError", "CausalBarView", "CostAssumption",
    "CostClassification", "DataRequirements", "EXECUTION_MODEL_ID", "EntryRule", "ExitRule", "FrozenSpec", "HARNESS_VERSION",
    "HarnessBar", "HarnessDataError", "HarnessRunError", "HoldoutDataError", "HypothesisRegistry", "LookaheadError",
    "RegistryError", "RiskRule", "SessionRule", "SizingRule", "SpecValidationError", "SplitPlan", "StopRule", "Strategy",
    "StrategySpec", "TradeOutcome", "clustered_ci", "dataset_fingerprint", "evaluate", "evaluation_bounds_utc", "fold_of",
    "freeze_spec", "plan_folds", "run_frozen_hypothesis", "simulate_candidate",
]

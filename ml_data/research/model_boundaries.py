"""Workstream 2: Explicit Model Boundaries, Provenance, and Online-Learner Lifecycle Guard."""
from __future__ import annotations

from dataclasses import dataclass
import re
from datetime import datetime
from decimal import Decimal
from enum import Enum
from types import MappingProxyType
from typing import Any, Dict, FrozenSet, Mapping, Optional, Tuple

from ..predictions.prediction import (
    Direction,
    DirectionProbabilities,
    OutcomeProbabilities,
    Prediction,
    ProbabilityKind,
)
from ..charts.hashing import sha256_of_payload
from ..predictions.provenance import DecisionPolicyArtifact, ModelArtifact, VerificationStatus, verify_prediction_artifacts, verify_snapshot_provenance
from .exceptions import ModelBoundaryError
from .validation import AcceptanceDecision, LeakageAuditReport

MODEL_BOUNDARY_CONTRACT_VERSION = "1.0.0"


class ModelRole(str, Enum):
    NUMERICAL_MODEL = "NUMERICAL_MODEL"
    REGIME_MODEL = "REGIME_MODEL"
    VISION_MODEL = "VISION_MODEL"
    OUTCOME_MODEL = "OUTCOME_MODEL"
    FUSION_MODEL = "FUSION_MODEL"
    ONLINE_LEARNER = "ONLINE_LEARNER"


class ModelLifecycleState(str, Enum):
    RESEARCH_CANDIDATE = "RESEARCH_CANDIDATE"
    VALIDATED = "VALIDATED"
    APPROVED = "APPROVED"
    DEPRECATED = "DEPRECATED"
    REVOKED = "REVOKED"


VALID_LIFECYCLE_TRANSITIONS: Dict[ModelLifecycleState, FrozenSet[ModelLifecycleState]] = {
    ModelLifecycleState.RESEARCH_CANDIDATE: frozenset({ModelLifecycleState.VALIDATED, ModelLifecycleState.REVOKED}),
    ModelLifecycleState.VALIDATED: frozenset({ModelLifecycleState.APPROVED, ModelLifecycleState.DEPRECATED, ModelLifecycleState.REVOKED}),
    ModelLifecycleState.APPROVED: frozenset({ModelLifecycleState.DEPRECATED, ModelLifecycleState.REVOKED}),
    ModelLifecycleState.DEPRECATED: frozenset({ModelLifecycleState.REVOKED}),
    ModelLifecycleState.REVOKED: frozenset(),
}


def _probability_payload(value: Any) -> Dict[str, Any]:
    """Serialize the direction-probability contract into a stable digest payload."""
    return {
        "long": str(value.long), "short": str(value.short), "no_trade": str(value.no_trade),
        "kind": value.kind.value,
        "calibration": None if value.calibration is None else {
            "method": value.calibration.method,
            "method_version": value.calibration.method_version,
            "artifact_sha256": value.calibration.artifact_sha256,
        },
    }


@dataclass(frozen=True)
class NumericalModelOutput:
    """Enforceable output interface for NUMERICAL_MODEL."""

    direction_probabilities: DirectionProbabilities
    as_of_utc: datetime
    feature_snapshot_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.direction_probabilities, DirectionProbabilities):
            raise ModelBoundaryError("NumericalModelOutput.direction_probabilities must be DirectionProbabilities")
        if self.as_of_utc.tzinfo is None or self.as_of_utc.utcoffset() is None:
            raise ModelBoundaryError("NumericalModelOutput.as_of_utc must be timezone-aware UTC")
        if not self.feature_snapshot_id:
            raise ModelBoundaryError("NumericalModelOutput.feature_snapshot_id is required")

    @property
    def content_sha256(self) -> str:
        return sha256_of_payload({"direction_probabilities": _probability_payload(self.direction_probabilities),
                                  "as_of_utc": self.as_of_utc.isoformat(), "feature_snapshot_id": self.feature_snapshot_id})


@dataclass(frozen=True)
class RegimeStateDistribution:
    """Enforceable output interface for REGIME_MODEL."""

    trend_prob: Decimal
    range_prob: Decimal
    high_vol_prob: Decimal
    illiquid_prob: Decimal
    regime_label: str
    as_of_utc: datetime
    feature_snapshot_id: str

    def __post_init__(self) -> None:
        total = Decimal("0")
        for name in ("trend_prob", "range_prob", "high_vol_prob", "illiquid_prob"):
            v = getattr(self, name)
            if isinstance(v, (bool, float, int)) or not isinstance(v, Decimal) or not v.is_finite() or v < 0 or v > 1:
                raise ModelBoundaryError(f"RegimeStateDistribution.{name} must be a Decimal in [0, 1]")
            total += v
        if total != Decimal("1"):
            raise ModelBoundaryError(f"RegimeStateDistribution probabilities must sum to 1 (got {total})")
        if not self.regime_label or not self.regime_label.strip():
            raise ModelBoundaryError("RegimeStateDistribution.regime_label must be non-empty")
        if self.as_of_utc.tzinfo is None or self.as_of_utc.utcoffset() is None:
            raise ModelBoundaryError("RegimeStateDistribution.as_of_utc must be timezone-aware UTC")
        if not self.feature_snapshot_id:
            raise ModelBoundaryError("RegimeStateDistribution.feature_snapshot_id is required")

    @property
    def content_sha256(self) -> str:
        return sha256_of_payload({"trend_prob": str(self.trend_prob), "range_prob": str(self.range_prob),
                                  "high_vol_prob": str(self.high_vol_prob), "illiquid_prob": str(self.illiquid_prob),
                                  "regime_label": self.regime_label, "as_of_utc": self.as_of_utc.isoformat(),
                                  "feature_snapshot_id": self.feature_snapshot_id})


@dataclass(frozen=True)
class VisionModelOutput:
    """Enforceable output interface for VISION_MODEL."""

    chart_snapshot_ids: Tuple[str, ...]
    direction_logits: Tuple[Decimal, Decimal, Decimal]
    as_of_utc: datetime

    def __post_init__(self) -> None:
        if not self.chart_snapshot_ids:
            raise ModelBoundaryError("VisionModelOutput requires non-empty chart_snapshot_ids")
        if len(self.direction_logits) != 3:
            raise ModelBoundaryError("VisionModelOutput.direction_logits must have 3 Decimal entries")
        for v in self.direction_logits:
            if isinstance(v, (bool, float, int)) or not isinstance(v, Decimal) or not v.is_finite():
                raise ModelBoundaryError("VisionModelOutput.direction_logits must be finite Decimals")
        if self.as_of_utc.tzinfo is None or self.as_of_utc.utcoffset() is None:
            raise ModelBoundaryError("VisionModelOutput.as_of_utc must be timezone-aware UTC")

    @property
    def content_sha256(self) -> str:
        return sha256_of_payload({"chart_snapshot_ids": list(self.chart_snapshot_ids),
                                  "direction_logits": [str(v) for v in self.direction_logits],
                                  "as_of_utc": self.as_of_utc.isoformat()})


@dataclass(frozen=True)
class OutcomeModelOutput:
    """Enforceable output interface for OUTCOME_MODEL."""

    outcome_probabilities: OutcomeProbabilities
    expected_horizon_exit_move_per_unit: Decimal
    as_of_utc: datetime
    feature_snapshot_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.outcome_probabilities, OutcomeProbabilities):
            raise ModelBoundaryError("OutcomeModelOutput.outcome_probabilities must be OutcomeProbabilities")
        v = self.expected_horizon_exit_move_per_unit
        if isinstance(v, (bool, float, int)) or not isinstance(v, Decimal) or not v.is_finite():
            raise ModelBoundaryError("OutcomeModelOutput.expected_horizon_exit_move_per_unit must be a finite Decimal")
        if self.as_of_utc.tzinfo is None or self.as_of_utc.utcoffset() is None:
            raise ModelBoundaryError("OutcomeModelOutput.as_of_utc must be timezone-aware UTC")
        if not self.feature_snapshot_id:
            raise ModelBoundaryError("OutcomeModelOutput.feature_snapshot_id is required")

    @property
    def content_sha256(self) -> str:
        probs = self.outcome_probabilities
        return sha256_of_payload({
            "outcome_probabilities": {"target_first": str(probs.target_first), "stop_first": str(probs.stop_first),
                                      "horizon_exit": str(probs.horizon_exit), "kind": probs.kind.value,
                                      "calibration": None if probs.calibration is None else {
                                          "method": probs.calibration.method,
                                          "method_version": probs.calibration.method_version,
                                          "artifact_sha256": probs.calibration.artifact_sha256,
                                      }},
            "expected_horizon_exit_move_per_unit": str(self.expected_horizon_exit_move_per_unit),
            "as_of_utc": self.as_of_utc.isoformat(), "feature_snapshot_id": self.feature_snapshot_id,
        })


@dataclass(frozen=True)
class FusionModelOutput:
    """Fusion boundary output binding component outputs, decision policy, and final Prediction."""

    prediction_id: str
    decision_policy_id: str
    decision_policy_version: str
    decision_policy_artifact_sha256: str
    component_output_sha256: Mapping[str, str]
    direction_probabilities: DirectionProbabilities
    as_of_utc: datetime

    def __post_init__(self) -> None:
        required = {"NUMERICAL_MODEL", "REGIME_MODEL", "OUTCOME_MODEL"}
        if not required.issubset(self.component_output_sha256):
            raise ModelBoundaryError(f"FusionModelOutput must bind component outputs {sorted(required)}")
        if not self.prediction_id or not self.decision_policy_id or not self.decision_policy_version:
            raise ModelBoundaryError("FusionModelOutput prediction/policy identity fields are required")
        if not re.fullmatch(r"[0-9a-f]{64}", self.prediction_id):
            raise ModelBoundaryError("FusionModelOutput.prediction_id must be SHA-256")
        if not re.fullmatch(r"[0-9a-f]{64}", self.decision_policy_artifact_sha256):
            raise ModelBoundaryError("FusionModelOutput decision policy artifact digest must be SHA-256")
        frozen: Dict[str, str] = {}
        for role, digest in self.component_output_sha256.items():
            if not isinstance(role, str) or not role or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ModelBoundaryError("FusionModelOutput component output hashes must be lowercase SHA-256 values")
            frozen[role] = digest
        object.__setattr__(self, "component_output_sha256", MappingProxyType(frozen))
        if not isinstance(self.direction_probabilities, DirectionProbabilities):
            raise ModelBoundaryError("FusionModelOutput.direction_probabilities must be DirectionProbabilities")
        if self.as_of_utc.tzinfo is None or self.as_of_utc.utcoffset() is None:
            raise ModelBoundaryError("FusionModelOutput.as_of_utc must be timezone-aware UTC")


@dataclass(frozen=True)
class ManualApprovalRecord:
    """Typed human promotion sign-off record bound to exact candidate SHA and acceptance decision."""

    approval_id: str
    approver_id: str
    approved_at_utc: datetime
    candidate_model_id: str
    candidate_version: str
    candidate_artifact_sha256: str
    acceptance_decision_sha256: str
    rationale: str

    def __post_init__(self) -> None:
        for name in (
            "approval_id",
            "approver_id",
            "candidate_model_id",
            "candidate_version",
            "candidate_artifact_sha256",
            "acceptance_decision_sha256",
            "rationale",
        ):
            if not getattr(self, name) or not str(getattr(self, name)).strip():
                raise ModelBoundaryError(f"ManualApprovalRecord.{name} must be non-empty")
        if self.approved_at_utc.tzinfo is None or self.approved_at_utc.utcoffset() is None:
            raise ModelBoundaryError("ManualApprovalRecord.approved_at_utc must be timezone-aware UTC")


@dataclass(frozen=True)
class ModelBoundarySpec:
    role: ModelRole
    owner: str
    allowed_inputs: Tuple[str, ...]
    required_provenance: Tuple[str, ...]
    output_schema: str
    forbidden_actions: Tuple[str, ...]
    can_emit_order_intent: bool = False
    can_override_risk: bool = False
    can_mutate_approved_artifact: bool = False
    requires_chart_snapshots: bool = False


CANONICAL_MODEL_BOUNDARIES: Dict[ModelRole, ModelBoundarySpec] = {
    ModelRole.NUMERICAL_MODEL: ModelBoundarySpec(
        role=ModelRole.NUMERICAL_MODEL,
        owner="quant_tabular_research",
        allowed_inputs=("canonical_candles", "data_snapshot_ids", "feature_snapshot_id", "instrument_specification"),
        required_provenance=("model_id", "model_version", "model_artifact_sha256", "feature_set_id", "feature_snapshot_id"),
        output_schema="NumericalModelOutput(DirectionProbabilities)",
        forbidden_actions=("emit_order_intent", "override_risk", "access_future_bars", "mutate_approved_model"),
    ),
    ModelRole.REGIME_MODEL: ModelBoundarySpec(
        role=ModelRole.REGIME_MODEL,
        owner="quant_regime_research",
        allowed_inputs=("canonical_candles", "data_snapshot_ids", "feature_snapshot_id", "calendar_session"),
        required_provenance=("model_id", "model_version", "model_artifact_sha256", "feature_snapshot_id"),
        output_schema="RegimeStateDistribution(trend_prob, range_prob, high_vol_prob, illiquid_prob)",
        forbidden_actions=("emit_order_intent", "emit_trade_levels", "override_risk", "mutate_approved_model"),
    ),
    ModelRole.VISION_MODEL: ModelBoundarySpec(
        role=ModelRole.VISION_MODEL,
        owner="quant_vision_research",
        allowed_inputs=("chart_snapshot_ids", "chart_png_bytes", "chart_spec"),
        required_provenance=("model_id", "model_version", "model_artifact_sha256", "chart_snapshot_ids"),
        output_schema="VisionModelOutput(chart_snapshot_ids, direction_logits)",
        forbidden_actions=("emit_order_intent", "override_risk", "read_unhashed_images", "mutate_approved_model"),
        requires_chart_snapshots=True,
    ),
    ModelRole.OUTCOME_MODEL: ModelBoundarySpec(
        role=ModelRole.OUTCOME_MODEL,
        owner="quant_outcome_research",
        allowed_inputs=("entry_reference", "risk_levels", "horizon_spec", "feature_snapshot_id", "regime_state"),
        required_provenance=("model_id", "model_version", "model_artifact_sha256", "label_definition_id", "outcome_calibration"),
        output_schema="OutcomeModelOutput(OutcomeProbabilities, expected_horizon_exit_move_per_unit)",
        forbidden_actions=("emit_order_intent", "override_risk", "rewrite_cost_assumptions", "mutate_approved_model"),
    ),
    ModelRole.FUSION_MODEL: ModelBoundarySpec(
        role=ModelRole.FUSION_MODEL,
        owner="quant_fusion_research",
        allowed_inputs=("numerical_outputs", "regime_outputs", "vision_outputs", "outcome_outputs", "decision_policy"),
        required_provenance=("model_id", "model_version", "model_artifact_sha256", "decision_policy_id", "decision_policy_artifact_sha256"),
        output_schema="Prediction(v1.0.0)",
        forbidden_actions=("bypass_risk_assessment", "override_hard_controls", "rewrite_cost_profile", "mutate_approved_model"),
    ),
    ModelRole.ONLINE_LEARNER: ModelBoundarySpec(
        role=ModelRole.ONLINE_LEARNER,
        owner="ml_adaptation_research",
        allowed_inputs=("closed_label_records_past_available_at", "shadow_predictions"),
        required_provenance=("base_model_id", "base_model_version", "candidate_version", "candidate_sha256", "acceptance_decision", "leakage_audit"),
        output_schema="CandidateModelArtifact(lifecycle=RESEARCH_CANDIDATE)",
        forbidden_actions=(
            "in_place_weight_mutation",
            "auto_promote_to_approved",
            "bypass_walk_forward_validation",
            "override_risk",
        ),
    ),
}


@dataclass(frozen=True)
class OnlineUpdateProposal:
    """Controlled update lifecycle proposal produced by an ONLINE_LEARNER."""

    base_model_id: str
    base_model_version: str
    base_artifact_sha256: str
    base_lifecycle_state: ModelLifecycleState
    candidate_model_id: str
    candidate_version: str
    candidate_artifact_sha256: str
    current_lifecycle_state: ModelLifecycleState
    target_lifecycle_state: ModelLifecycleState
    label_cutoff_utc: datetime
    proposed_at_utc: datetime
    acceptance_decision: Optional[AcceptanceDecision] = None
    leakage_audit: Optional[LeakageAuditReport] = None
    manual_approval: Optional[ManualApprovalRecord] = None


def validate_model_boundary(
    role: ModelRole,
    prediction: Prediction,
    artifact: ModelArtifact,
    *,
    declared_artifact_role: ModelRole,
    artifact_resolver: Any,
    snapshot_resolver: Optional[Any] = None,
    numerical_output: Optional[NumericalModelOutput] = None,
    regime_output: Optional[RegimeStateDistribution] = None,
    vision_output: Optional[VisionModelOutput] = None,
    outcome_output: Optional[OutcomeModelOutput] = None,
    fusion_output: Optional[FusionModelOutput] = None,
    decision_policy_artifact: Optional[DecisionPolicyArtifact] = None,
) -> None:
    """Enforce role-specific inputs/outputs, role binding, and full Step 3 artifact/snapshot provenance."""
    spec = CANONICAL_MODEL_BOUNDARIES.get(role)
    if spec is None:
        raise ModelBoundaryError(f"Unknown model role: {role!r}")
    if declared_artifact_role is not role:
        raise ModelBoundaryError(f"ModelArtifact declared role {declared_artifact_role.value} != {role.value}")
    if spec.can_emit_order_intent or spec.can_override_risk or spec.can_mutate_approved_artifact:
        raise ModelBoundaryError(f"Invalid boundary configuration for {role.value}")
    if role is ModelRole.FUSION_MODEL:
        if artifact.model_id != prediction.model.model_id or artifact.model_version != prediction.model.model_version:
            raise ModelBoundaryError("FUSION ModelArtifact identity does not match Prediction.model")
        if artifact.artifact_sha256 != prediction.model.model_artifact_sha256:
            raise ModelBoundaryError("FUSION ModelArtifact SHA-256 does not match Prediction.model")
    elif role is not ModelRole.ONLINE_LEARNER:
        if artifact.available_at_utc > prediction.inference_at_utc:
            raise ModelBoundaryError("Component ModelArtifact was not available by prediction inference time")

    if artifact_resolver is None:
        raise ModelBoundaryError(f"{role.value} requires an authoritative PredictionArtifactResolver")
    art_res = verify_prediction_artifacts(prediction, artifact_resolver)
    if art_res.status is not VerificationStatus.VERIFIED:
        raise ModelBoundaryError(f"{role.value} artifact provenance failed verification: {art_res.issues}")
    if role is not ModelRole.FUSION_MODEL:
        resolved_component = artifact_resolver.resolve_model(artifact.model_id, artifact.model_version)
        if not isinstance(resolved_component, ModelArtifact) or resolved_component != artifact:
            raise ModelBoundaryError(f"{role.value} component ModelArtifact is not resolvable from the authoritative artifact store")

    if role is ModelRole.NUMERICAL_MODEL:
        if not isinstance(numerical_output, NumericalModelOutput):
            raise ModelBoundaryError("NUMERICAL_MODEL requires NumericalModelOutput")
        if numerical_output.as_of_utc > prediction.decision_timestamp_utc:
            raise ModelBoundaryError("NumericalModelOutput.as_of_utc exceeds decision_timestamp_utc")
        if numerical_output.feature_snapshot_id != prediction.model.feature_snapshot_id:
            raise ModelBoundaryError("NumericalModelOutput is not bound to Prediction.model.feature_snapshot_id")
    elif role is ModelRole.REGIME_MODEL:
        if not isinstance(regime_output, RegimeStateDistribution):
            raise ModelBoundaryError("REGIME_MODEL requires RegimeStateDistribution")
        if regime_output.as_of_utc > prediction.decision_timestamp_utc:
            raise ModelBoundaryError("RegimeStateDistribution.as_of_utc exceeds decision_timestamp_utc")
        if regime_output.feature_snapshot_id != prediction.model.feature_snapshot_id:
            raise ModelBoundaryError("RegimeStateDistribution is not bound to Prediction.model.feature_snapshot_id")
    elif role is ModelRole.VISION_MODEL:
        if not prediction.inputs.chart_snapshot_ids:
            raise ModelBoundaryError("VISION_MODEL requires non-empty Prediction.inputs.chart_snapshot_ids")
        if not isinstance(vision_output, VisionModelOutput):
            raise ModelBoundaryError("VISION_MODEL requires VisionModelOutput")
        if tuple(sorted(vision_output.chart_snapshot_ids)) != tuple(sorted(prediction.inputs.chart_snapshot_ids)):
            raise ModelBoundaryError("VisionModelOutput.chart_snapshot_ids must match Prediction.inputs.chart_snapshot_ids")
        if vision_output.as_of_utc > prediction.decision_timestamp_utc:
            raise ModelBoundaryError("VisionModelOutput.as_of_utc exceeds decision_timestamp_utc")
        if snapshot_resolver is None:
            raise ModelBoundaryError("VISION_MODEL requires an authoritative chart snapshot resolver")
        snap_res = verify_snapshot_provenance(prediction, snapshot_resolver)
        if snap_res.status is not VerificationStatus.VERIFIED:
            raise ModelBoundaryError(f"VISION_MODEL chart snapshot provenance failed: {snap_res.issues}")
    elif role is ModelRole.OUTCOME_MODEL:
        if not isinstance(outcome_output, OutcomeModelOutput):
            raise ModelBoundaryError("OUTCOME_MODEL requires OutcomeModelOutput")
        if outcome_output.as_of_utc > prediction.decision_timestamp_utc:
            raise ModelBoundaryError("OutcomeModelOutput.as_of_utc exceeds decision_timestamp_utc")
        if outcome_output.feature_snapshot_id != prediction.model.feature_snapshot_id:
            raise ModelBoundaryError("OutcomeModelOutput is not bound to Prediction.model.feature_snapshot_id")
        if outcome_output.outcome_probabilities != prediction.outcome_probabilities:
            raise ModelBoundaryError("OutcomeModelOutput probabilities do not match the final Prediction payload")
        if outcome_output.expected_horizon_exit_move_per_unit != prediction.expected_horizon_exit_move_per_unit:
            raise ModelBoundaryError("OutcomeModelOutput expected move does not match the final Prediction payload")
        if prediction.direction is not Direction.NO_TRADE and (
            prediction.outcome_probabilities is None or prediction.outcome_probabilities.kind is not ProbabilityKind.CALIBRATED
        ):
            raise ModelBoundaryError("OUTCOME_MODEL requires calibrated OutcomeProbabilities for directional predictions")
    elif role is ModelRole.FUSION_MODEL:
        if not isinstance(fusion_output, FusionModelOutput):
            raise ModelBoundaryError("FUSION_MODEL requires FusionModelOutput")
        if not isinstance(decision_policy_artifact, DecisionPolicyArtifact):
            raise ModelBoundaryError("FUSION_MODEL requires a resolved DecisionPolicyArtifact")
        if fusion_output.prediction_id != prediction.prediction_id:
            raise ModelBoundaryError("Fusion output is not bound to this exact Prediction ID")
        if (
            decision_policy_artifact.decision_policy_id != prediction.model.decision_policy_id
            or decision_policy_artifact.decision_policy_version != prediction.model.decision_policy_version
            or decision_policy_artifact.artifact_sha256 != prediction.model.decision_policy_artifact_sha256
            or fusion_output.decision_policy_id != decision_policy_artifact.decision_policy_id
            or fusion_output.decision_policy_version != decision_policy_artifact.decision_policy_version
            or fusion_output.decision_policy_artifact_sha256 != decision_policy_artifact.artifact_sha256
            or decision_policy_artifact.effective_from_utc > prediction.decision_timestamp_utc
        ):
            raise ModelBoundaryError("Fusion decision-policy artifact does not match the exact prediction policy provenance")
        if fusion_output.direction_probabilities != prediction.direction_probabilities:
            raise ModelBoundaryError("Fusion output probabilities do not match the final Prediction")
        if fusion_output.as_of_utc > prediction.decision_timestamp_utc:
            raise ModelBoundaryError("FusionModelOutput.as_of_utc exceeds decision_timestamp_utc")
        component_outputs = {
            "NUMERICAL_MODEL": numerical_output,
            "REGIME_MODEL": regime_output,
            "OUTCOME_MODEL": outcome_output,
        }
        for component_role, output in component_outputs.items():
            if output is None or fusion_output.component_output_sha256.get(component_role) != output.content_sha256:
                raise ModelBoundaryError(f"Fusion output is missing or mismatches {component_role} component output digest")
            if output.as_of_utc > prediction.decision_timestamp_utc:
                raise ModelBoundaryError(f"Fusion component {component_role} was computed after the prediction decision")
            if output.feature_snapshot_id != prediction.model.feature_snapshot_id:
                raise ModelBoundaryError(f"Fusion component {component_role} is bound to a different feature snapshot")
        if (
            outcome_output.outcome_probabilities != prediction.outcome_probabilities
            or outcome_output.expected_horizon_exit_move_per_unit != prediction.expected_horizon_exit_move_per_unit
        ):
            raise ModelBoundaryError("Fusion OutcomeModelOutput does not match Prediction outcome fields")
        if vision_output is not None:
            if fusion_output.component_output_sha256.get("VISION_MODEL") != vision_output.content_sha256:
                raise ModelBoundaryError("Fusion output Vision component digest does not match VisionModelOutput")
            if vision_output.as_of_utc > prediction.decision_timestamp_utc:
                raise ModelBoundaryError("Fusion VisionModelOutput was computed after the prediction decision")
            if tuple(sorted(vision_output.chart_snapshot_ids)) != tuple(sorted(prediction.inputs.chart_snapshot_ids)):
                raise ModelBoundaryError("Fusion VisionModelOutput chart snapshots do not match Prediction inputs")
            if snapshot_resolver is None:
                raise ModelBoundaryError("Fusion with Vision input requires an authoritative chart snapshot resolver")
            snap_res = verify_snapshot_provenance(prediction, snapshot_resolver)
            if snap_res.status is not VerificationStatus.VERIFIED:
                raise ModelBoundaryError(f"Fusion Vision snapshot provenance failed: {snap_res.issues}")
        elif "VISION_MODEL" in fusion_output.component_output_sha256:
            raise ModelBoundaryError("Fusion output references a Vision component that was not supplied")


def validate_online_update_guard(proposal: OnlineUpdateProposal) -> ModelLifecycleState:
    """Enforce lineage, valid lifecycle transitions, and candidate-bound validation/approval."""
    if proposal.base_lifecycle_state is ModelLifecycleState.REVOKED:
        raise ModelBoundaryError("Online update cannot be derived from a REVOKED base model")
    if proposal.candidate_version == proposal.base_model_version:
        raise ModelBoundaryError("Online update cannot reuse base_model_version (must create a new version)")
    if proposal.candidate_artifact_sha256 == proposal.base_artifact_sha256:
        raise ModelBoundaryError("Online update cannot reuse base_artifact_sha256")
    if proposal.label_cutoff_utc > proposal.proposed_at_utc:
        raise ModelBoundaryError("Online update label_cutoff_utc cannot exceed proposed_at_utc")

    allowed_targets = VALID_LIFECYCLE_TRANSITIONS.get(proposal.current_lifecycle_state, frozenset())
    if proposal.target_lifecycle_state is not proposal.current_lifecycle_state and proposal.target_lifecycle_state not in allowed_targets:
        raise ModelBoundaryError(
            f"Invalid lifecycle transition: {proposal.current_lifecycle_state.value} -> {proposal.target_lifecycle_state.value}"
        )

    if proposal.target_lifecycle_state in (ModelLifecycleState.VALIDATED, ModelLifecycleState.APPROVED):
        if not isinstance(proposal.leakage_audit, LeakageAuditReport) or not proposal.leakage_audit.passed:
            raise ModelBoundaryError("Candidate requires a verified passing LeakageAuditReport before VALIDATED/APPROVED")
        if (
            not isinstance(proposal.acceptance_decision, AcceptanceDecision)
            or not proposal.acceptance_decision.accepted
            or not proposal.acceptance_decision.integrity_valid
        ):
            raise ModelBoundaryError("Candidate requires an integrity-valid passing AcceptanceDecision before VALIDATED/APPROVED")
        dec = proposal.acceptance_decision
        if (
            dec.candidate_model_id != proposal.candidate_model_id
            or dec.candidate_version != proposal.candidate_version
            or dec.candidate_artifact_sha256 != proposal.candidate_artifact_sha256
            or dec.base_model_version != proposal.base_model_version
            or dec.leakage_audit_sha256 != proposal.leakage_audit.audit_sha256
        ):
            raise ModelBoundaryError("AcceptanceDecision is not bound to this exact candidate/base/audit lineage")

    if proposal.target_lifecycle_state is ModelLifecycleState.APPROVED:
        if not isinstance(proposal.manual_approval, ManualApprovalRecord):
            raise ModelBoundaryError("Candidate cannot be APPROVED without a typed ManualApprovalRecord")
        apr = proposal.manual_approval
        assert proposal.acceptance_decision is not None
        if (
            apr.candidate_model_id != proposal.candidate_model_id
            or apr.candidate_version != proposal.candidate_version
            or apr.candidate_artifact_sha256 != proposal.candidate_artifact_sha256
            or apr.acceptance_decision_sha256 != proposal.acceptance_decision.decision_sha256
        ):
            raise ModelBoundaryError("ManualApprovalRecord is not bound to this exact candidate SHA and AcceptanceDecision")
        if apr.approved_at_utc < proposal.proposed_at_utc:
            raise ModelBoundaryError("ManualApprovalRecord.approved_at_utc cannot precede proposal.proposed_at_utc")
        return ModelLifecycleState.APPROVED

    return proposal.target_lifecycle_state

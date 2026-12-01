"""Six enforceable ML model components conforming to Phase 0 ModelBoundary contracts."""
from __future__ import annotations

import hashlib
import json
import struct
import zlib
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Dict, List, Optional, Sequence, Tuple

from ..charts.png import validate_chart_png
from ..features.builder import FeatureSnapshot
from ..predictions.prediction import (
    CalibrationRef,
    DirectionProbabilities,
    OutcomeProbabilities,
    ProbabilityKind,
)
from ..predictions.provenance import DecisionPolicyArtifact
from ..research.exceptions import ModelBoundaryError
from ..research.model_boundaries import (
    FusionModelOutput,
    ModelLifecycleState,
    NumericalModelOutput,
    OnlineUpdateProposal,
    OutcomeModelOutput,
    RegimeStateDistribution,
    VisionModelOutput,
    validate_online_update_guard,
)
from .base import (
    SoftmaxLinearModel,
    probs_to_exact_decimal_quad,
    probs_to_exact_decimal_triple,
)

REGIME_LABELS: Tuple[str, ...] = ("TREND", "RANGE", "HIGH_VOL", "ILLIQUID")


def _extract_png_visual_features(png_bytes: bytes, *, width_px: int, height_px: int) -> List[float]:
    """Deterministically extract spatial RGB visual features from a validated 8-bit RGB PNG."""
    validate_chart_png(png_bytes, width_px=width_px, height_px=height_px)
    pos = 8
    idat_chunks: List[bytes] = []
    while pos < len(png_bytes):
        length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        ctype = png_bytes[pos + 4 : pos + 8]
        cdata = png_bytes[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IDAT":
            idat_chunks.append(cdata)
    raw = zlib.decompress(b"".join(idat_chunks))
    stride = 1 + width_px * 3
    green_left = 0
    green_right = 0
    red_left = 0
    red_right = 0
    bright_top = 0
    bright_bot = 0
    half_x = width_px // 2
    half_y = height_px // 2
    step_y = max(1, height_px // 40)
    step_x = max(1, width_px // 60)
    samples = 0
    for y in range(0, height_px, step_y):
        row_off = y * stride + 1
        for x in range(0, width_px, step_x):
            p = row_off + x * 3
            r, g, b = raw[p], raw[p + 1], raw[p + 2]
            samples += 1
            if g > r + 20 and g > b + 10:
                if x < half_x:
                    green_left += 1
                else:
                    green_right += 1
            elif r > g + 20 and r > b + 10:
                if x < half_x:
                    red_left += 1
                else:
                    red_right += 1
            if (r + g + b) > 300:
                if y < half_y:
                    bright_top += 1
                else:
                    bright_bot += 1
    denom = float(max(1, samples))
    return [
        green_left / denom,
        green_right / denom,
        red_left / denom,
        red_right / denom,
        (green_right - red_right) / denom,
        (bright_top - bright_bot) / denom,
    ]


class NumericalModel:
    """Component 1: Point-in-time numerical feature classifier -> NumericalModelOutput."""

    def __init__(self, core: SoftmaxLinearModel, calibration: Optional[CalibrationRef] = None) -> None:
        self.core = core
        self.calibration = calibration

    @classmethod
    def fit(
        cls,
        snapshots: Sequence[FeatureSnapshot],
        directions: Sequence[int],
        *,
        epochs: int = 80,
        lr: float = 0.15,
        temperature: float = 1.0,
        calibration: Optional[CalibrationRef] = None,
    ) -> "NumericalModel":
        dir_to_idx = {1: 0, -1: 1, 0: 2}
        X = [[float(v) for v in s.values] for s in snapshots]
        y = [dir_to_idx[d] for d in directions]
        core = SoftmaxLinearModel.fit(X, y, n_classes=3, epochs=epochs, lr=lr, temperature=temperature)
        return cls(core, calibration=calibration)

    def predict(self, snapshot: FeatureSnapshot) -> NumericalModelOutput:
        probs = self.core.predict_proba([float(v) for v in snapshot.values])
        p_long, p_short, p_flat = probs_to_exact_decimal_triple(probs)
        kind = ProbabilityKind.CALIBRATED if self.calibration is not None else ProbabilityKind.UNCALIBRATED_SCORE
        return NumericalModelOutput(
            direction_probabilities=DirectionProbabilities(
                long=p_long,
                short=p_short,
                no_trade=p_flat,
                kind=kind,
                calibration=self.calibration,
            ),
            as_of_utc=snapshot.as_of_utc,
            feature_snapshot_id=snapshot.feature_snapshot_id,
        )


class RegimeModel:
    """Component 2: Market regime classifier (TREND/RANGE/HIGH_VOL/ILLIQUID) -> RegimeStateDistribution.

    Note: default labels from `derive_regime_label` are WEAK_LABEL / HEURISTIC_DERIVED.
    """

    LABELING_KIND = "HEURISTIC_DERIVED_WEAK_LABEL"

    def __init__(self, core: SoftmaxLinearModel, *, labeling_kind: str = LABELING_KIND) -> None:
        self.core = core
        self.labeling_kind = labeling_kind

    @staticmethod
    def derive_regime_label(snapshot: FeatureSnapshot) -> int:
        """Heuristic weak-label rule derived from point-in-time volatility/volume/trend indicators."""
        d = snapshot.as_dict()
        rvol = float(d["realized_vol_12"])
        rel_vol = float(d["rel_volume_20"])
        ema_sp = abs(float(d["ema_9_21_spread"]))
        if rel_vol < 0.35:
            return 3  # ILLIQUID
        if rvol > 0.012:
            return 2  # HIGH_VOL
        if ema_sp > 0.0015:
            return 0  # TREND
        return 1      # RANGE

    @classmethod
    def fit(cls, snapshots: Sequence[FeatureSnapshot], labels: Optional[Sequence[int]] = None) -> "RegimeModel":
        X = [[float(v) for v in s.values] for s in snapshots]
        y = list(labels) if labels is not None else [cls.derive_regime_label(s) for s in snapshots]
        kind = "EXPLICIT_LABELS" if labels is not None else cls.LABELING_KIND
        core = SoftmaxLinearModel.fit(X, y, n_classes=4, epochs=60, lr=0.15)
        return cls(core, labeling_kind=kind)

    def predict(self, snapshot: FeatureSnapshot) -> RegimeStateDistribution:
        probs = self.core.predict_proba([float(v) for v in snapshot.values])
        p_tr, p_rg, p_hv, p_il = probs_to_exact_decimal_quad(probs)
        best_idx = max(range(4), key=lambda i: (p_tr, p_rg, p_hv, p_il)[i])
        return RegimeStateDistribution(
            trend_prob=p_tr,
            range_prob=p_rg,
            high_vol_prob=p_hv,
            illiquid_prob=p_il,
            regime_label=REGIME_LABELS[best_idx],
            as_of_utc=snapshot.as_of_utc,
            feature_snapshot_id=snapshot.feature_snapshot_id,
        )


class VisionModel:
    """Component 3: Standalone chart PNG spatial prototype classifier -> VisionModelOutput.

    Status: STANDALONE_PROTOTYPE_NOT_INTEGRATED in default numerical/tabular E2E training unless chart PNGs are supplied.
    """

    INTEGRATION_STATUS = "STANDALONE_PROTOTYPE_NOT_INTEGRATED"

    def __init__(self, core: SoftmaxLinearModel, *, width_px: int, height_px: int) -> None:
        self.core = core
        self.width_px = width_px
        self.height_px = height_px

    @classmethod
    def fit(
        cls,
        png_samples: Sequence[bytes],
        directions: Sequence[int],
        *,
        width_px: int = 1280,
        height_px: int = 720,
    ) -> "VisionModel":
        dir_to_idx = {1: 0, -1: 1, 0: 2}
        X = [_extract_png_visual_features(b, width_px=width_px, height_px=height_px) for b in png_samples]
        y = [dir_to_idx[d] for d in directions]
        core = SoftmaxLinearModel.fit(X, y, n_classes=3, epochs=60, lr=0.2)
        return cls(core, width_px=width_px, height_px=height_px)

    def predict(self, png_bytes: bytes, *, chart_snapshot_ids: Tuple[str, ...], as_of_utc: datetime) -> VisionModelOutput:
        feats = _extract_png_visual_features(png_bytes, width_px=self.width_px, height_px=self.height_px)
        logits = self.core.predict_logits(feats)
        dec_logits = (
            Decimal(f"{logits[0]:.6f}"),
            Decimal(f"{logits[1]:.6f}"),
            Decimal(f"{logits[2]:.6f}"),
        )
        return VisionModelOutput(
            chart_snapshot_ids=chart_snapshot_ids,
            direction_logits=dec_logits,
            as_of_utc=as_of_utc,
        )


class OutcomeModel:
    """Component 4: Trade outcome probability & horizon move estimator -> OutcomeModelOutput."""

    def __init__(
        self,
        core: SoftmaxLinearModel,
        mean_horizon_exit_move: Decimal,
        calibration: Optional[CalibrationRef] = None,
    ) -> None:
        self.core = core
        self.mean_horizon_exit_move = mean_horizon_exit_move
        self.calibration = calibration

    @classmethod
    def fit(
        cls,
        snapshots: Sequence[FeatureSnapshot],
        outcomes: Sequence[int],  # 0=target_first, 1=stop_first, 2=horizon_exit
        horizon_moves: Sequence[Decimal],
        *,
        calibration: Optional[CalibrationRef] = None,
    ) -> "OutcomeModel":
        X = [[float(v) for v in s.values] for s in snapshots]
        core = SoftmaxLinearModel.fit(X, outcomes, n_classes=3, epochs=70, lr=0.15)
        avg_move = (sum(horizon_moves, Decimal("0")) / Decimal(len(horizon_moves))) if horizon_moves else Decimal("0")
        return cls(core, mean_horizon_exit_move=avg_move.quantize(Decimal("0.000001")), calibration=calibration)

    def predict(self, snapshot: FeatureSnapshot) -> OutcomeModelOutput:
        probs = self.core.predict_proba([float(v) for v in snapshot.values])
        p_t, p_s, p_h = probs_to_exact_decimal_triple(probs)
        kind = ProbabilityKind.CALIBRATED if self.calibration is not None else ProbabilityKind.UNCALIBRATED_SCORE
        return OutcomeModelOutput(
            outcome_probabilities=OutcomeProbabilities(
                target_first=p_t,
                stop_first=p_s,
                horizon_exit=p_h,
                kind=kind,
                calibration=self.calibration,
            ),
            expected_horizon_exit_move_per_unit=self.mean_horizon_exit_move,
            as_of_utc=snapshot.as_of_utc,
            feature_snapshot_id=snapshot.feature_snapshot_id,
        )


class FusionModel:
    """Component 5: Fuses Numerical + Regime + Outcome (+ optional Vision) outputs bound to DecisionPolicyArtifact."""

    def __init__(self, core: SoftmaxLinearModel, calibration: Optional[CalibrationRef] = None) -> None:
        self.core = core
        self.calibration = calibration

    @staticmethod
    def _meta_features(
        num_out: NumericalModelOutput,
        reg_out: RegimeStateDistribution,
        out_out: OutcomeModelOutput,
        vis_out: Optional[VisionModelOutput] = None,
    ) -> List[float]:
        vl = [float(x) for x in vis_out.direction_logits] if vis_out is not None else [0.0, 0.0, 0.0]
        return [
            float(num_out.direction_probabilities.long),
            float(num_out.direction_probabilities.short),
            float(num_out.direction_probabilities.no_trade),
            float(reg_out.trend_prob),
            float(reg_out.range_prob),
            float(reg_out.high_vol_prob),
            float(reg_out.illiquid_prob),
            float(out_out.outcome_probabilities.target_first),
            float(out_out.outcome_probabilities.stop_first),
            float(out_out.outcome_probabilities.horizon_exit),
            vl[0],
            vl[1],
            vl[2],
        ]

    @classmethod
    def fit(
        cls,
        component_tuples: Sequence[Tuple[NumericalModelOutput, RegimeStateDistribution, OutcomeModelOutput, Optional[VisionModelOutput]]],
        directions: Sequence[int],
        *,
        calibration: Optional[CalibrationRef] = None,
    ) -> "FusionModel":
        dir_to_idx = {1: 0, -1: 1, 0: 2}
        X = [cls._meta_features(n, r, o, v) for n, r, o, v in component_tuples]
        y = [dir_to_idx[d] for d in directions]
        core = SoftmaxLinearModel.fit(X, y, n_classes=3, epochs=80, lr=0.2)
        return cls(core, calibration=calibration)

    def predict(
        self,
        *,
        prediction_id: str,
        policy_artifact: DecisionPolicyArtifact,
        num_out: NumericalModelOutput,
        reg_out: RegimeStateDistribution,
        out_out: OutcomeModelOutput,
        vis_out: Optional[VisionModelOutput] = None,
        as_of_utc: datetime,
    ) -> FusionModelOutput:
        feats = self._meta_features(num_out, reg_out, out_out, vis_out)
        probs = self.core.predict_proba(feats)
        p_long, p_short, p_flat = probs_to_exact_decimal_triple(probs)
        kind = ProbabilityKind.CALIBRATED if self.calibration is not None else ProbabilityKind.UNCALIBRATED_SCORE
        comp_hashes: Dict[str, str] = {
            "NUMERICAL_MODEL": num_out.content_sha256,
            "REGIME_MODEL": reg_out.content_sha256,
            "OUTCOME_MODEL": out_out.content_sha256,
        }
        if vis_out is not None:
            comp_hashes["VISION_MODEL"] = vis_out.content_sha256
        return FusionModelOutput(
            prediction_id=prediction_id,
            decision_policy_id=policy_artifact.decision_policy_id,
            decision_policy_version=policy_artifact.decision_policy_version,
            decision_policy_artifact_sha256=policy_artifact.artifact_sha256,
            component_output_sha256=comp_hashes,
            direction_probabilities=DirectionProbabilities(
                long=p_long,
                short=p_short,
                no_trade=p_flat,
                kind=kind,
                calibration=self.calibration,
            ),
            as_of_utc=as_of_utc,
        )


@dataclass(frozen=True)
class ControlledOnlineLearnerResult:
    candidate_model: SoftmaxLinearModel
    proposal: OnlineUpdateProposal
    candidate_sha256: str


class ControlledOnlineLearner:
    """Component 6: Bounded-step online update creating an unpromoted candidate proposal (never mutates approved weights)."""

    @staticmethod
    def propose_update(
        base_model: SoftmaxLinearModel,
        *,
        base_model_id: str = "numerical_model",
        base_model_version: str,
        base_artifact_sha256: str,
        candidate_version: Optional[str] = None,
        new_snapshots: Sequence[FeatureSnapshot],
        new_directions: Sequence[int],
        training_window_start_utc: datetime,
        training_window_end_utc: datetime,
        max_step_lr: float = 0.02,
        evaluation_cutoff_utc: Optional[datetime] = None,
        label_available_timestamps_utc: Optional[Sequence[datetime]] = None,
        ledger_path: Optional[str] = None,
    ) -> ControlledOnlineLearnerResult:
        if not new_snapshots or len(new_snapshots) != len(new_directions):
            raise ValueError("new_snapshots and new_directions must be non-empty and equal length")
        if evaluation_cutoff_utc is not None:
            if training_window_start_utc <= evaluation_cutoff_utc:
                raise ModelBoundaryError(
                    f"Online learning blocked: training_window_start_utc ({training_window_start_utc.isoformat()}) "
                    f"must strictly post-date evaluation_cutoff_utc ({evaluation_cutoff_utc.isoformat()})"
                )
            for snap in new_snapshots:
                if snap.as_of_utc <= evaluation_cutoff_utc:
                    raise ModelBoundaryError(
                        f"Online learning blocked: snapshot {snap.instrument_id}@{snap.as_of_utc.isoformat()} "
                        f"overlaps evaluation/holdout cutoff {evaluation_cutoff_utc.isoformat()}"
                    )
        if label_available_timestamps_utc is not None:
            if len(label_available_timestamps_utc) != len(new_snapshots):
                raise ValueError("label_available_timestamps_utc length must match new_snapshots")
            for avail in label_available_timestamps_utc:
                if avail > training_window_end_utc:
                    raise ModelBoundaryError(
                        f"Online learning label leakage: label_available_ts_utc {avail.isoformat()} > training_window_end_utc {training_window_end_utc.isoformat()}"
                    )
                if evaluation_cutoff_utc is not None and avail <= evaluation_cutoff_utc:
                    raise ModelBoundaryError(
                        f"Online learning blocked: label {avail.isoformat()} precedes/equals evaluation_cutoff_utc {evaluation_cutoff_utc.isoformat()}"
                    )
        dir_to_idx = {1: 0, -1: 1, 0: 2}
        # Clone weights so base_model is never mutated
        new_w = [list(row) for row in base_model.weights]
        new_b = list(base_model.biases)
        n = len(new_snapshots)
        for snap, d in zip(new_snapshots, new_directions):
            x = [float(v) for v in snap.values]
            xn = [(x[j] - base_model.means[j]) / base_model.stds[j] for j in range(base_model.n_features)]
            probs = base_model.predict_proba(x)
            target = dir_to_idx[d]
            for c in range(base_model.n_classes):
                err = probs[c] - (1.0 if c == target else 0.0)
                new_b[c] -= max_step_lr * (err / n)
                for j in range(base_model.n_features):
                    new_w[c][j] -= max_step_lr * ((err * xn[j]) / n + base_model.l2_reg * new_w[c][j])

        cand = SoftmaxLinearModel(
            n_features=base_model.n_features,
            n_classes=base_model.n_classes,
            means=list(base_model.means),
            stds=list(base_model.stds),
            weights=new_w,
            biases=new_b,
            temperature=base_model.temperature,
            l2_reg=base_model.l2_reg,
        )
        cand_sha = cand.content_sha256()
        cand_ver = candidate_version or f"{base_model_version}-online.1"
        proposal = OnlineUpdateProposal(
            base_model_id=base_model_id,
            base_model_version=base_model_version,
            base_artifact_sha256=base_artifact_sha256,
            base_lifecycle_state=ModelLifecycleState.APPROVED,
            candidate_model_id=base_model_id,
            candidate_version=cand_ver,
            candidate_artifact_sha256=cand_sha,
            current_lifecycle_state=ModelLifecycleState.RESEARCH_CANDIDATE,
            target_lifecycle_state=ModelLifecycleState.RESEARCH_CANDIDATE,
            label_cutoff_utc=training_window_end_utc,
            proposed_at_utc=training_window_end_utc,
        )
        validate_online_update_guard(proposal)
        res = ControlledOnlineLearnerResult(candidate_model=cand, proposal=proposal, candidate_sha256=cand_sha)
        if ledger_path is not None:
            import json as _json
            from pathlib import Path as _Path

            lp = _Path(ledger_path)
            lp.parent.mkdir(parents=True, exist_ok=True)
            entry = {
                "base_model_id": base_model_id,
                "base_model_version": base_model_version,
                "base_artifact_sha256": base_artifact_sha256,
                "candidate_version": cand_ver,
                "candidate_sha256": cand_sha,
                "sample_count": len(new_snapshots),
                "training_window_start_utc": training_window_start_utc.isoformat(),
                "training_window_end_utc": training_window_end_utc.isoformat(),
                "evaluation_cutoff_utc": evaluation_cutoff_utc.isoformat() if evaluation_cutoff_utc else None,
                "target_lifecycle_state": proposal.target_lifecycle_state.value,
            }
            with lp.open("a", encoding="utf-8") as fh:
                fh.write(_json.dumps(entry, sort_keys=True) + "\n")
        return res

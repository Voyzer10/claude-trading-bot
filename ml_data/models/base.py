"""Deterministic, CPU-friendly pure-Python multiclass classifier, calibration, and artifact provenance."""
from __future__ import annotations

import hashlib
import json
import math
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..predictions.prediction import CalibrationRef, ProbabilityKind
from ..predictions.provenance import ModelArtifact
from ..storage.parquet import win_long_path

QUANT_6 = Decimal("0.000001")


def _softmax(logits: Sequence[float], temperature: float = 1.0) -> List[float]:
    t = max(0.05, float(temperature))
    scaled = [x / t for x in logits]
    m = max(scaled)
    exps = [math.exp(min(50.0, max(-50.0, x - m))) for x in scaled]
    s = sum(exps) or 1.0
    return [e / s for e in exps]


def probs_to_exact_decimal_triple(probs: Sequence[float]) -> Tuple[Decimal, Decimal, Decimal]:
    """Quantize 3-class probabilities to 6 decimals summing to exact Decimal('1')."""
    if len(probs) != 3:
        raise ValueError(f"Expected 3 probabilities, got {len(probs)}")
    clamped = [max(0.0, min(1.0, float(p))) for p in probs]
    total = sum(clamped)
    if total <= 0.0:
        normed = [1.0 / 3.0, 1.0 / 3.0, 1.0 / 3.0]
    else:
        normed = [p / total for p in clamped]
    decs = [Decimal(f"{p:.6f}").quantize(QUANT_6) for p in normed]
    # Adjust largest entry so sum is exact Decimal("1")
    max_idx = max(range(3), key=lambda i: decs[i])
    other_sum = sum(decs[i] for i in range(3) if i != max_idx)
    decs[max_idx] = Decimal("1") - other_sum
    if decs[max_idx] < 0:
        return Decimal("0.333334"), Decimal("0.333333"), Decimal("0.333333")
    return decs[0], decs[1], decs[2]


def probs_to_exact_decimal_quad(probs: Sequence[float]) -> Tuple[Decimal, Decimal, Decimal, Decimal]:
    """Quantize 4-class probabilities to 6 decimals summing to exact Decimal('1')."""
    if len(probs) != 4:
        raise ValueError(f"Expected 4 probabilities, got {len(probs)}")
    clamped = [max(0.0, min(1.0, float(p))) for p in probs]
    total = sum(clamped) or 1.0
    decs = [Decimal(f"{(p / total):.6f}").quantize(QUANT_6) for p in clamped]
    max_idx = max(range(4), key=lambda i: decs[i])
    other_sum = sum(decs[i] for i in range(4) if i != max_idx)
    decs[max_idx] = Decimal("1") - other_sum
    return decs[0], decs[1], decs[2], decs[3]


@dataclass
class SoftmaxLinearModel:
    """Deterministic L2-regularized multinomial logistic regression with fitted standardization & temperature."""

    n_features: int
    n_classes: int
    means: List[float]
    stds: List[float]
    weights: List[List[float]]  # shape [n_classes][n_features]
    biases: List[float]         # shape [n_classes]
    temperature: float = 1.0
    l2_reg: float = 0.01

    @classmethod
    def fit(
        cls,
        X: Sequence[Sequence[float]],
        y: Sequence[int],
        *,
        n_classes: int = 3,
        epochs: int = 80,
        lr: float = 0.15,
        l2_reg: float = 0.01,
        temperature: float = 1.0,
    ) -> "SoftmaxLinearModel":
        if not X or len(X) != len(y):
            raise ValueError("X and y must be non-empty and equal length")
        n_samples = len(X)
        n_features = len(X[0])

        # Fit standardization strictly on training X
        means = [sum(row[j] for row in X) / n_samples for j in range(n_features)]
        stds: List[float] = []
        for j in range(n_features):
            var = sum((row[j] - means[j]) ** 2 for row in X) / n_samples
            s = math.sqrt(var)
            stds.append(s if s > 1e-8 else 1.0)

        X_norm = [[(row[j] - means[j]) / stds[j] for j in range(n_features)] for row in X]
        weights = [[0.0] * n_features for _ in range(n_classes)]
        biases = [0.0] * n_classes

        for _ in range(epochs):
            grad_w = [[0.0] * n_features for _ in range(n_classes)]
            grad_b = [0.0] * n_classes
            for row, cls_idx in zip(X_norm, y):
                logits = [
                    sum(weights[c][j] * row[j] for j in range(n_features)) + biases[c]
                    for c in range(n_classes)
                ]
                probs = _softmax(logits, temperature=1.0)
                for c in range(n_classes):
                    err = probs[c] - (1.0 if c == cls_idx else 0.0)
                    grad_b[c] += err / n_samples
                    for j in range(n_features):
                        grad_w[c][j] += (err * row[j]) / n_samples

            for c in range(n_classes):
                biases[c] -= lr * grad_b[c]
                for j in range(n_features):
                    weights[c][j] -= lr * (grad_w[c][j] + l2_reg * weights[c][j])

        return cls(
            n_features=n_features,
            n_classes=n_classes,
            means=means,
            stds=stds,
            weights=weights,
            biases=biases,
            temperature=temperature,
            l2_reg=l2_reg,
        )

    def predict_logits(self, x: Sequence[float]) -> List[float]:
        xn = [(float(x[j]) - self.means[j]) / self.stds[j] for j in range(self.n_features)]
        return [
            sum(self.weights[c][j] * xn[j] for j in range(self.n_features)) + self.biases[c]
            for c in range(self.n_classes)
        ]

    def predict_proba(self, x: Sequence[float]) -> List[float]:
        return _softmax(self.predict_logits(x), temperature=self.temperature)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "n_features": self.n_features,
            "n_classes": self.n_classes,
            "means": [round(v, 10) for v in self.means],
            "stds": [round(v, 10) for v in self.stds],
            "weights": [[round(w, 10) for w in row] for row in self.weights],
            "biases": [round(b, 10) for b in self.biases],
            "temperature": round(self.temperature, 6),
            "l2_reg": self.l2_reg,
        }

    @classmethod
    def from_dict(cls, doc: Dict[str, Any]) -> "SoftmaxLinearModel":
        return cls(
            n_features=int(doc["n_features"]),
            n_classes=int(doc["n_classes"]),
            means=[float(v) for v in doc["means"]],
            stds=[float(v) for v in doc["stds"]],
            weights=[[float(w) for w in row] for row in doc["weights"]],
            biases=[float(b) for b in doc["biases"]],
            temperature=float(doc.get("temperature", 1.0)),
            l2_reg=float(doc.get("l2_reg", 0.01)),
        )

    def content_sha256(self) -> str:
        return hashlib.sha256(
            json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()


CALIBRATION_STATUS_UNCALIBRATED = "UNCALIBRATED"
CALIBRATION_STATUS_CALIBRATED = "CALIBRATED"


@dataclass(frozen=True)
class TemperatureCalibrationResult:
    method: str
    temperature: float
    val_nll_before: float
    val_nll_after: float
    val_sample_count: int
    fitted_on_dataset_id: str
    fitted_until_utc: datetime
    available_at_utc: datetime


def _mean_nll(model: SoftmaxLinearModel, X: Sequence[Sequence[float]], y: Sequence[int], temperature: float) -> float:
    total = 0.0
    for row, cls_idx in zip(X, y):
        probs = _softmax(model.predict_logits(row), temperature=temperature)
        p = max(1e-12, min(1.0, float(probs[cls_idx])))
        total -= math.log(p)
    return total / max(1, len(y))


def fit_temperature_scaling(
    model: SoftmaxLinearModel,
    val_X: Sequence[Sequence[float]],
    val_y: Sequence[int],
    *,
    fitted_on_dataset_id: str,
    fitted_until_utc: datetime,
    available_at_utc: Optional[datetime] = None,
) -> Tuple[SoftmaxLinearModel, TemperatureCalibrationResult]:
    """Fit post-hoc temperature scaling strictly on a held-out validation split."""
    if not val_X or len(val_X) != len(val_y):
        raise ValueError("Validation X and y must be non-empty and equal length for temperature calibration")
    avail = (available_at_utc or fitted_until_utc).astimezone(timezone.utc)
    f_until = fitted_until_utc.astimezone(timezone.utc)
    if avail < f_until:
        raise ValueError("Calibrator available_at_utc cannot precede fitted_until_utc")

    base_nll = _mean_nll(model, val_X, val_y, temperature=1.0)
    candidates = [round(0.25 + 0.05 * i, 2) for i in range(56)]  # 0.25 .. 3.00
    best_t = 1.0
    best_nll = base_nll
    for t in candidates:
        nll = _mean_nll(model, val_X, val_y, temperature=t)
        if nll < best_nll - 1e-12:
            best_nll = nll
            best_t = t
    cal_model = SoftmaxLinearModel(
        n_features=model.n_features,
        n_classes=model.n_classes,
        means=list(model.means),
        stds=list(model.stds),
        weights=[list(r) for r in model.weights],
        biases=list(model.biases),
        temperature=best_t,
        l2_reg=model.l2_reg,
    )
    return cal_model, TemperatureCalibrationResult(
        method="temperature_scaling",
        temperature=best_t,
        val_nll_before=round(base_nll, 8),
        val_nll_after=round(best_nll, 8),
        val_sample_count=len(val_y),
        fitted_on_dataset_id=fitted_on_dataset_id,
        fitted_until_utc=f_until,
        available_at_utc=avail,
    )


def save_model_artifact(
    model: SoftmaxLinearModel,
    *,
    model_id: str,
    model_version: str,
    role: str,
    training_data_end_utc: datetime,
    trained_at_utc: datetime,
    available_at_utc: datetime,
    output_dir: str,
    dataset_id: str = "research_dataset",
    extra_metadata: Optional[Dict[str, Any]] = None,
    calibration_result: Optional[TemperatureCalibrationResult] = None,
) -> Tuple[str, ModelArtifact, CalibrationRef]:
    """Persist deterministic JSON model artifact and return (path, ModelArtifact, CalibrationRef)."""
    os.makedirs(win_long_path(output_dir), exist_ok=True)
    cal_status = CALIBRATION_STATUS_CALIBRATED if calibration_result is not None else CALIBRATION_STATUS_UNCALIBRATED
    payload: Dict[str, Any] = {
        "model_id": model_id,
        "model_version": model_version,
        "role": role,
        "calibration_status": cal_status,
        "training_data_end_utc": training_data_end_utc.astimezone(timezone.utc).isoformat(),
        "trained_at_utc": trained_at_utc.astimezone(timezone.utc).isoformat(),
        "available_at_utc": available_at_utc.astimezone(timezone.utc).isoformat(),
        "weights": model.to_dict(),
    }
    if calibration_result is not None:
        payload["calibration"] = {
            "method": calibration_result.method,
            "temperature": calibration_result.temperature,
            "val_nll_before": calibration_result.val_nll_before,
            "val_nll_after": calibration_result.val_nll_after,
            "val_sample_count": calibration_result.val_sample_count,
            "fitted_on_dataset_id": calibration_result.fitted_on_dataset_id,
            "fitted_until_utc": calibration_result.fitted_until_utc.isoformat(),
            "available_at_utc": calibration_result.available_at_utc.isoformat(),
        }
    if extra_metadata:
        payload["metadata"] = dict(extra_metadata)
    raw_bytes = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    sha = hashlib.sha256(raw_bytes).hexdigest()
    path = os.path.join(output_dir, f"{model_id}_{model_version}.json")
    with open(win_long_path(path), "wb") as fh:
        fh.write(raw_bytes)

    art = ModelArtifact(
        model_id=model_id,
        model_version=model_version,
        artifact_sha256=sha,
        training_data_end_utc=training_data_end_utc.astimezone(timezone.utc),
        trained_at_utc=trained_at_utc.astimezone(timezone.utc),
        available_at_utc=available_at_utc.astimezone(timezone.utc),
    )
    if calibration_result is not None:
        cal = CalibrationRef(
            method=calibration_result.method,
            method_version="1.0.0",
            artifact_sha256=sha,
            fitted_on_dataset_id=calibration_result.fitted_on_dataset_id,
            fitted_until_utc=calibration_result.fitted_until_utc.astimezone(timezone.utc),
            available_at_utc=calibration_result.available_at_utc.astimezone(timezone.utc),
        )
    else:
        cal = CalibrationRef(
            method=CALIBRATION_STATUS_UNCALIBRATED,
            method_version="0.0.0",
            artifact_sha256=sha,
            fitted_on_dataset_id=dataset_id,
            fitted_until_utc=training_data_end_utc.astimezone(timezone.utc),
            available_at_utc=available_at_utc.astimezone(timezone.utc),
        )
    return path, art, cal


def load_model_artifact(path: str, *, expected_sha256: Optional[str] = None) -> Tuple[SoftmaxLinearModel, ModelArtifact]:
    with open(win_long_path(path), "rb") as fh:
        raw_bytes = fh.read()
    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    if expected_sha256 is not None and actual_sha != expected_sha256:
        raise ValueError(f"Model artifact SHA mismatch at {path}: {actual_sha} != {expected_sha256}")
    doc = json.loads(raw_bytes.decode("utf-8"))
    model = SoftmaxLinearModel.from_dict(doc["weights"])
    art = ModelArtifact(
        model_id=doc["model_id"],
        model_version=doc["model_version"],
        artifact_sha256=actual_sha,
        training_data_end_utc=datetime.fromisoformat(doc["training_data_end_utc"]).astimezone(timezone.utc),
        trained_at_utc=datetime.fromisoformat(doc["trained_at_utc"]).astimezone(timezone.utc),
        available_at_utc=datetime.fromisoformat(doc["available_at_utc"]).astimezone(timezone.utc),
    )
    return model, art

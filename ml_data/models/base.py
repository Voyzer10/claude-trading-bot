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
) -> Tuple[str, ModelArtifact, CalibrationRef]:
    """Persist deterministic JSON model artifact and return (path, ModelArtifact, CalibrationMetadata)."""
    os.makedirs(win_long_path(output_dir), exist_ok=True)
    payload = {
        "model_id": model_id,
        "model_version": model_version,
        "role": role,
        "training_data_end_utc": training_data_end_utc.astimezone(timezone.utc).isoformat(),
        "trained_at_utc": trained_at_utc.astimezone(timezone.utc).isoformat(),
        "available_at_utc": available_at_utc.astimezone(timezone.utc).isoformat(),
        "weights": model.to_dict(),
    }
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
    cal = CalibrationRef(
        method="temperature_scaling",
        method_version="1.0.0",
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

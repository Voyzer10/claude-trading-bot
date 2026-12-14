"""Tracked model registry loader and pure-Python deterministic SoftmaxLinearModel scorer."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .config import CORE_23_FEATURES, ROOT_DIR

REGISTRY_DIR = Path(__file__).resolve().parent / "registry"


def _softmax(logits: Sequence[float], temperature: float = 1.0) -> List[float]:
    t = max(0.05, float(temperature))
    scaled = [float(x) / t for x in logits]
    m = max(scaled)
    exps = [math.exp(min(50.0, max(-50.0, x - m))) for x in scaled]
    total = sum(exps) or 1.0
    return [e / total for e in exps]


@dataclass(frozen=True)
class DeployedModel:
    model_id: str
    display_name: str
    model_type: str
    feature_names: tuple[str, ...]
    classes: tuple[int, ...]
    class_labels: tuple[str, ...]
    horizon_bars: int
    neutral_threshold_bps: float
    means: tuple[float, ...]
    stds: tuple[float, ...]
    weights: tuple[tuple[float, ...], ...]
    biases: tuple[float, ...]
    temperature: float
    registered_as_production_model: bool
    card: Dict[str, Any]

    def score_features(self, feature_map: Mapping[str, float]) -> Dict[str, Any]:
        """Score a validated 23-feature dictionary using exact training standardization."""
        if len(feature_map) < len(self.feature_names):
            missing = [n for n in self.feature_names if n not in feature_map]
            raise ValueError(f"Missing core features for inference: {missing}")

        z_vec: List[float] = []
        z_map: Dict[str, float] = {}
        for j, name in enumerate(self.feature_names):
            raw = feature_map.get(name)
            if raw is None or isinstance(raw, bool):
                raise ValueError(f"Feature {name!r} is missing")
            fval = float(raw)
            if not math.isfinite(fval):
                raise ValueError(f"Feature {name!r} is non-finite ({fval!r})")
            sd = self.stds[j] if self.stds[j] > 1e-12 else 1.0
            z = (fval - self.means[j]) / sd
            z_vec.append(z)
            z_map[name] = round(z, 4)

        logits = [
            sum(self.weights[c][j] * z_vec[j] for j in range(len(self.feature_names))) + self.biases[c]
            for c in range(len(self.classes))
        ]
        probs = _softmax(logits, temperature=self.temperature)
        # Registry class order: index 0 = UP (+1), index 1 = DOWN (-1), index 2 = NEUTRAL (0)
        p_up = float(probs[0])
        p_down = float(probs[1])
        p_neutral = float(probs[2])

        best_idx = max(range(len(probs)), key=lambda i: probs[i])
        pred_class = int(self.classes[best_idx])
        pred_label = str(self.class_labels[best_idx])
        confidence = float(probs[best_idx])
        move_prob = max(0.0, min(1.0, 1.0 - p_neutral))

        # Top weighted contributions (w_pred_class * z_j) for quick inspection
        contrib = [
            {"feature": self.feature_names[j], "contribution": round(self.weights[best_idx][j] * z_vec[j], 5)}
            for j in range(len(self.feature_names))
        ]
        contrib.sort(key=lambda item: abs(item["contribution"]), reverse=True)

        return {
            "p_up": round(p_up, 6),
            "p_down": round(p_down, 6),
            "p_neutral": round(p_neutral, 6),
            "move_prob": round(move_prob, 6),
            "pred_class": pred_class,
            "pred_label": pred_label,
            "confidence": round(confidence, 6),
            "z_scores": z_map,
            "top_drivers": contrib[:5],
        }


def list_registry_models(registry_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    rdir = registry_dir or REGISTRY_DIR
    idx_path = rdir / "index.json"
    idx = json.loads(idx_path.read_text(encoding="utf-8"))
    out: List[Dict[str, Any]] = []
    for mid in idx.get("models") or []:
        card_path = rdir / str(mid) / "model_card.json"
        if card_path.is_file():
            out.append(json.loads(card_path.read_text(encoding="utf-8")))
    return out


def available_model_ids(registry_dir: Optional[Path] = None) -> List[str]:
    rdir = registry_dir or REGISTRY_DIR
    idx = json.loads((rdir / "index.json").read_text(encoding="utf-8"))
    return [str(m) for m in (idx.get("models") or []) if (rdir / str(m) / "model.json").is_file()]


def load_deployed_model(model_id: Optional[str] = None, *, registry_dir: Optional[Path] = None) -> DeployedModel:
    rdir = registry_dir or REGISTRY_DIR
    idx = json.loads((rdir / "index.json").read_text(encoding="utf-8"))
    chosen = model_id or idx.get("default_model_id")
    model_path = rdir / str(chosen) / "model.json"
    card_path = rdir / str(chosen) / "model_card.json"
    if not model_path.is_file():
        raise FileNotFoundError(f"Model artifact missing for {chosen!r} at {model_path}")

    doc = json.loads(model_path.read_text(encoding="utf-8"))
    card = json.loads(card_path.read_text(encoding="utf-8")) if card_path.is_file() else {}

    fnames = tuple(doc["feature_names"])
    if fnames != CORE_23_FEATURES:
        raise ValueError(f"Model {chosen!r} feature contract mismatch: expected 23 core 5m features")
    classes = tuple(int(c) for c in doc["classes"])
    if classes != (1, -1, 0):
        raise ValueError(f"Model {chosen!r} classes mismatch: expected (1, -1, 0), got {classes}")

    return DeployedModel(
        model_id=str(doc["model_id"]),
        display_name=str(doc.get("display_name") or doc["model_id"]),
        model_type=str(doc.get("model_type") or "SoftmaxLinearModel"),
        feature_names=fnames,
        classes=classes,
        class_labels=tuple(str(x) for x in doc.get("class_labels") or ("UP", "DOWN", "NEUTRAL")),
        horizon_bars=int(doc.get("horizon_bars", 12)),
        neutral_threshold_bps=float(doc.get("neutral_threshold_bps", 10.0)),
        means=tuple(float(v) for v in doc["means"]),
        stds=tuple(float(v) for v in doc["stds"]),
        weights=tuple(tuple(float(w) for w in row) for row in doc["weights"]),
        biases=tuple(float(b) for b in doc["biases"]),
        temperature=float(doc.get("temperature", 1.0)),
        registered_as_production_model=bool(doc.get("registered_as_production_model", False)),
        card=card,
    )


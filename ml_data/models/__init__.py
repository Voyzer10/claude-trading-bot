"""Six ML components, calibration, benchmarks, and end-to-end walk-forward research pipeline."""
from __future__ import annotations

from .base import (
    CALIBRATION_STATUS_CALIBRATED,
    CALIBRATION_STATUS_UNCALIBRATED,
    SoftmaxLinearModel,
    TemperatureCalibrationResult,
    fit_temperature_scaling,
    load_model_artifact,
    probs_to_exact_decimal_quad,
    probs_to_exact_decimal_triple,
    save_model_artifact,
)
from .benchmarks import (
    SCANNER_V6_BENCHMARK_KIND,
    buy_and_hold_benchmark,
    momentum_ema_benchmark,
    scanner_v6_benchmark,
    scanner_v6_proxy_benchmark,
)
from .components import (
    ControlledOnlineLearner,
    ControlledOnlineLearnerResult,
    FusionModel,
    NumericalModel,
    OutcomeModel,
    RegimeModel,
    VisionModel,
)
from .pipeline_e2e import EndToEndMLReport, run_end_to_end_ml_research_pipeline

__all__ = [
    "CALIBRATION_STATUS_CALIBRATED",
    "CALIBRATION_STATUS_UNCALIBRATED",
    "ControlledOnlineLearner",
    "ControlledOnlineLearnerResult",
    "EndToEndMLReport",
    "FusionModel",
    "NumericalModel",
    "OutcomeModel",
    "RegimeModel",
    "SCANNER_V6_BENCHMARK_KIND",
    "SoftmaxLinearModel",
    "TemperatureCalibrationResult",
    "VisionModel",
    "buy_and_hold_benchmark",
    "fit_temperature_scaling",
    "load_model_artifact",
    "momentum_ema_benchmark",
    "probs_to_exact_decimal_quad",
    "probs_to_exact_decimal_triple",
    "run_end_to_end_ml_research_pipeline",
    "save_model_artifact",
    "scanner_v6_benchmark",
    "scanner_v6_proxy_benchmark",
]

"""Experiment tracking for V6 ML research (MLflow, local tracking server only).

Importing this package never imports MLflow: the adapter loads it lazily, so data-ingestion, trading and safety
modules are unaffected. See ``ml_data.experiments.mlflow_tracking`` and ``docs/MLFLOW_SETUP.md``.
"""
from __future__ import annotations

__all__ = ["mlflow_tracking", "lineage"]

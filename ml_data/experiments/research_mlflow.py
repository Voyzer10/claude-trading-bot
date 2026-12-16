"""Lazy MLflow access for the research report scripts (ml_data.research.*).

Repo rule: only ml_data.experiments imports mlflow, and importing core packages must not load it. The research
scripts call ``get_mlflow()`` only when the owner passes ``--mlflow-uri``; MLflow stays an optional extra.
"""
from __future__ import annotations

from typing import Any


def get_mlflow() -> Any:
    import mlflow  # optional extra: ml_data/requirements-mlflow.txt

    return mlflow

"""Gates for the MLflow test suite.

* Unit tests that need the optional ``mlflow`` package use ``needs_mlflow`` (skip when the extra is not installed).
* Tests marked ``mlflow_server`` start real local MLflow server processes. They run only when the extra is installed
  AND ``V6_MLFLOW_SERVER_TESTS=1`` (set by the ``ml_data_mlflow`` CI job), so the core suite never spawns servers.
"""
from __future__ import annotations

import importlib.util
import os

import pytest

HAS_MLFLOW = importlib.util.find_spec("mlflow") is not None
SERVER_TESTS = os.environ.get("V6_MLFLOW_SERVER_TESTS", "").strip() == "1"


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "mlflow_server: starts a real local MLflow server (needs V6_MLFLOW_SERVER_TESTS=1)")


def pytest_collection_modifyitems(config: pytest.Config, items: list) -> None:
    for item in items:
        if item.get_closest_marker("mlflow_server") is None:
            continue
        if not HAS_MLFLOW:
            item.add_marker(pytest.mark.skip(reason="optional MLflow extra not installed (ml_data/requirements-mlflow.txt)"))
        elif not SERVER_TESTS:
            item.add_marker(pytest.mark.skip(reason="real-server MLflow test; set V6_MLFLOW_SERVER_TESTS=1 to run"))

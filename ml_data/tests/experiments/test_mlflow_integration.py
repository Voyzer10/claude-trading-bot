"""Real local MLflow server integration test: start, log, retrieve, restart, verify persistence, stop.

Real-server test (marker ``mlflow_server``). Uses a temporary store and a free port, so the project's own store (local_market_data/mlflow_tracking) is untouched.
"""
from __future__ import annotations

import socket
import sys
from pathlib import Path

import pytest

from ml_data.experiments import mlflow_tracking as T

pytestmark = pytest.mark.mlflow_server  # gated in conftest.py: extra installed + V6_MLFLOW_SERVER_TESTS=1


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_local_server_smoke_persistence_and_localhost_binding(tmp_path: Path) -> None:
    port = _free_port()
    rep = T.run_managed_smoke(tmp_path / "store", port, tmp_path / "report.json")
    s = rep["smoke"]
    assert all(s["checks"].values()), s["checks"]
    assert rep["health_first_start"]["server_version"] == T.PINNED_MLFLOW_VERSION
    assert rep["listening_addresses"] in ([], ["127.0.0.1"]) and rep["non_loopback_reachable"] == []
    if rep["non_loopback_probe"] == "SKIPPED_OFFLINE_GUARD":
        # under the offline guard the bind address must be proven from the OS socket table instead
        if sys.platform.startswith("linux") or sys.platform == "win32":
            assert rep["listening_addresses"] == ["127.0.0.1"], rep
    else:
        assert rep["non_loopback_probe"] == "RAN"
    assert rep["ui_root_http_status"] == 200 and rep["ui_root_is_html"]
    a = rep["after_restart"]
    assert a["verification"]["complete"] and a["same_run_found"] and a["child_found"] and a["metrics_match"]
    assert a["verification"]["children"] == [s["child_run_id"]]
    assert {x["path"] for x in s["artifacts"]} == {"smoke/smoke_payload.json", "lineage/run_lineage.json"}
    assert rep["artifact_store"]["parquet_files"] == 0 and rep["artifact_store"]["bytes"] < 100_000
    assert (tmp_path / "store" / "mlflow.db").is_file() and rep["stray_cwd_stores"] == []
    assert not T.port_in_use(port) and rep["passed"]

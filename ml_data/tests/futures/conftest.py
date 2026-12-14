"""Phase 2.4 (R1-12): modules under test default to cwd-relative ``data/`` roots (raw envelopes and manifests).
Every test in this package runs inside its own temporary directory, so a test run never writes into the repository."""
import pytest


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

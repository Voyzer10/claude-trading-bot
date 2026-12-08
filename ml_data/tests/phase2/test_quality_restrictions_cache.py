"""Regression tests for once-validated quality-restrictions snapshot (P1 uncached hashing remediation)."""
from __future__ import annotations

import pytest

from ml_data.phase2 import quality_restrictions as QR


def test_prepare_registry_validates_once_and_supports_fast_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    cands = [
        {
            "candidate_id": "ok_1",
            "symbol": "AAPL",
            "trading_date": "2022-05-04",
            "decision_ts_utc": "2022-05-04T15:00:00+00:00",
            "partition": "DEVELOPMENT",
            "source_5m": {"window_start_date": "2022-04-28"},
            "input_window_missing_bars": {},
        },
        {
            "candidate_id": "bad_1",
            "symbol": "MSFT",
            "trading_date": "2022-05-04",
            "decision_ts_utc": "2022-05-04T16:00:00+00:00",
            "partition": "DEVELOPMENT",
            "source_5m": {"window_start_date": "2022-04-28"},
            "input_window_missing_bars": {"PROVIDER_DATA_GAP": 3},
        },
    ]
    reg = QR.build_registry(cands, source={"manifest": "p1-cache-test"})
    prepared = QR.prepare_registry(reg)
    assert isinstance(prepared, QR.ValidatedRegistry)

    calls = 0
    orig_sha = QR._sha

    def counted_sha(obj):
        nonlocal calls
        calls += 1
        return orig_sha(obj)

    monkeypatch.setattr(QR, "_sha", counted_sha)
    assert QR.ml_training_eligible("ok_1", prepared) is True
    assert QR.ml_training_eligible("bad_1", prepared) is False
    QR.assert_training_eligible(["ok_1"], prepared)
    with pytest.raises(QR.QualityRestrictionError):
        QR.assert_training_eligible(["ok_1", "bad_1"], prepared)
    assert calls == 0

    # Raw dict path still re-validates fail-closed on tamper.
    tampered = dict(reg)
    tampered["quarantined_candidate_ids"] = []
    with pytest.raises(QR.QualityRestrictionError):
        QR.prepare_registry(tampered)

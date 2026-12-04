"""Phase 1 R6: the cohort CA build lists only the cohort's own canonical-v2 source manifests.

Root cause covered: the final55 canonical root holds 54 canonical instruments, but its CA config has 52 (META is
identity-pending, QQQ is an ETF). The summary's ``source_manifests`` listed all 54, so ``per_symbol`` accounting
(config == built == sources) did not hold although META and QQQ were never read."""
from __future__ import annotations

import pytest

from ml_data.pipeline.cohort_corporate_actions import cohort_manifests

ROOT = {"AAPL": ["a/v2_aapl_2020_can_5m/v2.json"], "META": ["m/v2_meta_2020_can_5m/v2.json"],
        "QQQ": ["q/v2_qqq_2020_can_5m/v2.json", "q/v2_qqq_2021_can_5m/v2.json"]}


def test_only_cohort_symbols_are_kept() -> None:
    out = cohort_manifests(ROOT, ["AAPL"])
    assert out == {"AAPL": ["a/v2_aapl_2020_can_5m/v2.json"]}
    assert set(out) == {"AAPL"}


def test_segment_lists_are_copied_unchanged() -> None:
    out = cohort_manifests(ROOT, ["QQQ", "AAPL"])
    assert out["QQQ"] == ROOT["QQQ"] and out["QQQ"] is not ROOT["QQQ"]


def test_symbol_without_segments_is_refused() -> None:
    with pytest.raises(ValueError, match="no canonical-v2 segments"):
        cohort_manifests(ROOT, ["AAPL", "MSFT"])

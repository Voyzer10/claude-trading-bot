"""Task 4: lifecycle-aware segment plan and source-row disposition accounting (offline, synthetic)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from ml_data.pipeline import cohort_v2 as V
from ml_data.pipeline.pilot_sip import YEAR_CHUNKS

UTC = timezone.utc
B = datetime(2019, 12, 31, tzinfo=UTC)
SW = datetime(2025, 12, 9, 5, tzinfo=UTC)


def test_transfer_splits_only_the_transfer_year_and_segments_tile_the_window() -> None:
    segs = V.plan_segments("WMT", [("XNYS", B, SW), ("XNAS", SW, None)], YEAR_CHUNKS)
    assert len({s.chunk_id for s in segs}) == 7 and len(segs) == 8
    y25 = [s for s in segs if s.year == "2025"]
    assert [(s.index, s.exchange_mic, s.dataset_base) for s in y25] == [(0, "XNYS", "v2_wmt_2025"), (1, "XNAS", "v2_wmt_2025_s1")]
    assert y25[0].end_utc == y25[1].start_utc == SW
    assert all(s.dataset_base == f"v2_wmt_{s.year}" for s in segs if s.year != "2025")
    for (yr, ys, ye) in YEAR_CHUNKS:                                  # contiguous half-open cover of every year
        ss = sorted((s for s in segs if s.year == yr), key=lambda s: s.start_utc)
        assert ss[0].start_utc == ys and ss[-1].end_utc == ye
        assert all(a.end_utc == b.start_utc for a, b in zip(ss, ss[1:]))


def test_listing_after_the_boundary_has_no_pre_listing_chunks() -> None:
    lst = datetime(2020, 12, 8, tzinfo=UTC)
    segs = V.plan_segments("ABNB", [("XNAS", lst, None)], YEAR_CHUNKS)
    assert segs[0].chunk_id == "ABNB_2020" and segs[0].start_utc == lst and len(segs) == 7
    late = V.plan_segments("RIVN", [("XNAS", datetime(2021, 11, 8, tzinfo=UTC), None)], YEAR_CHUNKS)
    assert [s.year for s in late] == ["2021", "2022", "2023", "2024", "2025", "2026"]   # no 2020 chunk at all


def test_listing_history_gaps_are_refused() -> None:
    class LP:
        def __init__(self, s, e):
            self.instrument_id, self.source_verified, self.exchange_mic = "i", True, "XNYS"
            self.effective_start_utc, self.effective_end_utc = s, e

    class M:
        listing_history = [LP(B, SW), LP(datetime(2025, 12, 10, tzinfo=UTC), None)]

    with pytest.raises(ValueError, match="gap or overlap"):
        V.listing_periods(M(), "i")


def test_dispositions_account_for_every_source_row() -> None:
    segs = V.plan_segments("WMT", [("XNYS", B, SW), ("XNAS", SW, None)], YEAR_CHUNKS)
    y25 = [s for s in segs if s.year == "2025"]
    bars = [{"t": "2025-06-02T14:30:00Z"}, {"t": "2025-12-09T15:00:00Z"}, {"t": "2026-01-01T00:00:00Z"},
            {"t": "2025-07-03T21:00:00Z"}]
    recs = [{"rows": 1, "rejected_by_reason": {"SESSION_VIOLATION_CLOSED": 1, "OUT_OF_REQUESTED_WINDOW": 2}},
            {"rows": 1, "rejected_by_reason": {"OUT_OF_REQUESTED_WINDOW": 3}}]
    d = V._dispositions(bars, y25, recs)
    assert d["reconciled"] and (d["accepted"], d["rejected_in_window"], d["out_of_chunk_window"]) == (2, 1, 1)
    bad = [{"rows": 3, "rejected_by_reason": {}}, recs[1]]                  # more accepted rows than rows in the window
    assert not V._dispositions(bars, y25, bad)["reconciled"]

"""V6 scanner replay on real Cohort 1 AAPL bars (Jun-Oct 2020 with the 2020-08-31 4:1 split, and Mar-Aug 2021): determinism,
decision-time visibility (no future bars), split reset, unique ids. Skipped when the local data lake is absent."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from ml_data.phase2 import run as R
from ml_data.phase2.bars import GapIndex, SessionBook, date_index, load_regular_bars
from ml_data.phase2.scanner_replay import replay_symbol
from ml_data.phase2.spec import ExecutionSpec

SPEC = ExecutionSpec()
SPLIT = date(2020, 8, 31)
REGEN = R.REPO / R.COHORT_ROOT / "reports" / "regeneration_summary.json"

pytestmark = pytest.mark.skipif(not REGEN.exists(), reason="Cohort 1 canonical v2 data lake not present")


@pytest.fixture(scope="module")
def bars():
    import os

    old = os.getcwd()
    os.chdir(R.REPO)
    try:
        regen = json.loads(REGEN.read_text(encoding="utf-8"))
        segs = [s for c in regen["chunk_records"] if c["chunk_id"] in ("AAPL_2020", "AAPL_2021") for s in c["segments"]]
        allb, _ = load_regular_bars([{"manifest": s["canonical_manifest"], "manifest_sha256": s["canonical_manifest_sha256"]}
                                     for s in segs])
    finally:
        os.chdir(old)
    return [b for b in allb if date(2020, 6, 1) <= b.trading_date <= date(2020, 10, 30)
            or date(2021, 3, 15) <= b.trading_date <= date(2021, 8, 31)]


def _replay(bs):
    return replay_symbol("AAPL", bs, split_dates=[SPLIT], unsupported_ca_dates=[], spec=SPEC, sessions=SessionBook(),
                         gaps=GapIndex([]))


@pytest.fixture(scope="module")
def replayed(bars):
    return _replay(bars)


def test_replay_is_deterministic(bars, replayed) -> None:
    again = _replay(bars)
    assert json.dumps(again, sort_keys=True, default=str) == json.dumps(replayed, sort_keys=True, default=str)


def test_candidates_use_only_bars_up_to_the_decision_bar(bars, replayed) -> None:
    cands, _ = replayed
    assert len(cands) >= 5, "expected several V6 candidates in the two windows"
    dates, rng = date_index(bars)
    for c in cands:
        ws = dates.index(date.fromisoformat(c["source_5m"]["window_start_date"]))
        lo = rng[dates[ws]][0]
        k = next(i for i, b in enumerate(bars) if b.end.isoformat() == c["decision_ts_utc"])
        sub, _ = _replay(bars[lo:k + 1])        # nothing after the decision bar exists
        same = [x for x in sub if x["candidate_id"] == c["candidate_id"]]
        assert same == [c], c["candidate_id"]


def test_ids_unique_decisions_inside_their_session_and_split_reset(bars, replayed) -> None:
    cands, stats = replayed
    ids = [c["candidate_id"] for c in cands]
    assert len(ids) == len(set(ids))
    by_end = {b.end.isoformat(): b for b in bars}
    for c in cands:
        b = by_end[c["decision_ts_utc"]]
        assert b.trading_date.isoformat() == c["trading_date"]
        assert c["source_5m"]["window_rows"] >= SPEC.min_rows_for_scan
        assert c["partition"] == "DEVELOPMENT" and c["generation_status"] == "GENERATED"
        wsd = date.fromisoformat(c["source_5m"]["window_start_date"])
        if date.fromisoformat(c["trading_date"]) >= SPLIT:
            assert wsd >= SPLIT                      # no pre-split bar in a post-split window
        if c["source_5m"]["split_reset"]:
            assert wsd == SPLIT
    assert stats["split_reset_days"] >= 1
    assert stats["confirmed_setups"] == stats.get("candidates", 0) + stats["scanner_level_rejections"]


def test_window_is_live_equivalent(bars, replayed) -> None:
    cands, _ = replayed
    for c in cands:
        assert c["source_5m"]["window_sessions"] <= SPEC.history_sessions + 1
    assert Path(R.REPO / "scanner_v6_bridge.py").exists()


def test_stateless_bridge_setups_reproduce_every_candidate(bars, replayed) -> None:
    """The bridge's stateless setups(rows, i) (the live entry point) yields the same setup on the same window."""
    from decimal import Decimal

    import scanner_v6_bridge as V6B

    cands, _ = replayed
    dates, rng = date_index(bars)
    for c in cands:
        lo = rng[date.fromisoformat(c["source_5m"]["window_start_date"])][0]
        k = next(i for i, b in enumerate(bars) if b.end.isoformat() == c["decision_ts_utc"])
        rows = [b.scanner_row() for b in bars[lo:k + 1]]
        assert len(rows) == c["source_5m"]["window_rows"]
        got = V6B.setups(rows, len(rows) - 1, market="US", tick=Decimal("0.01"))
        # the stateless entry point labels its symbol "chart" inside the setup id
        m = [g for g in got if g["details"]["v6_setup_id"].replace(":chart:", ":AAPL:") == c["v6_setup_id"]]
        assert len(m) == 1 and m[0]["side"] == c["side"]
        assert Decimal(repr(m[0]["stop"])) == Decimal(c["stop_loss"])
        assert Decimal(repr(m[0]["target"])) == Decimal(c["take_profit"])

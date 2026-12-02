"""Task 2: identity, data, adjustment and training eligibility are separate; nothing unverified is trainable."""
from __future__ import annotations

from pathlib import Path

import pytest

from ml_data.universes import eligibility as E

V = {"status": "VERIFIED", "listing": {"basis": "ACTIVE_AT_BOUNDARY"}}
OK_ADJ = {"state": "ADJUSTMENT_ELIGIBLE"}


def test_training_requires_verified_identity_and_verified_data() -> None:
    s = E.instrument_state(symbol="A", instrument_id="i", asset_type="EQUITY", identity=V, data_verified=True,
                           data_note="", adjustment=OK_ADJ)
    assert s["training_state"] == "TRAINING_ELIGIBLE" and s["adjusted_series_training_eligible"]
    no_data = E.instrument_state(symbol="A", instrument_id="i", asset_type="EQUITY", identity=V, data_verified=False,
                                 data_note="not retrieved", adjustment=OK_ADJ)
    assert no_data["training_state"] == "NOT_ELIGIBLE" and no_data["reasons_not_eligible"] == ["data: not retrieved"]
    pend = E.instrument_state(symbol="META", instrument_id="i", asset_type="EQUITY",
                              identity={"status": "PENDING_EVIDENCE", "pending": ["TICKER_CHANGE date"]},
                              data_verified=True, data_note="", adjustment=OK_ADJ)
    assert pend["identity_state"] == "PENDING_EVIDENCE" and pend["training_state"] == "NOT_ELIGIBLE"
    restricted = E.instrument_state(symbol="T", instrument_id="i", asset_type="EQUITY", identity=V, data_verified=True,
                                    data_note="", adjustment={"state": "ADJUSTMENT_RESTRICTED", "detail": "WBD"})
    assert restricted["raw_series_training_eligible"] and not restricted["adjusted_series_training_eligible"]
    with pytest.raises(E.EligibilityError):
        E.instrument_state(symbol="A", instrument_id="i", asset_type="EQUITY", identity=V, data_verified=True, data_note="",
                           adjustment={"state": "FULLY_ADJUSTED_PLEASE"})


def test_listing_after_boundary_is_carried_not_backfilled() -> None:
    lst = {"basis": "LISTED_AFTER_BOUNDARY", "registration_date": "2020-12-08", "pre_listing_bars": "NONE_EXPECTED"}
    s = E.instrument_state(symbol="ABNB", instrument_id="i", asset_type="EQUITY", identity={**V, "listing": lst},
                           data_verified=False, data_note="x", adjustment=OK_ADJ)
    assert s["listing"]["pre_listing_bars"] == "NONE_EXPECTED"


V4 = Path("local_market_data/phase1_closure_v1/security_master_v4")
U = Path("local_market_data/phase1_closure_v1/universe_contract_v1")


@pytest.mark.skipif(not (V4 / "security_master_v4_manifest.json").is_file(), reason="security_master_v4 not present")
def test_real_universe_reconciles_95_and_excludes_sq() -> None:
    r = E.build(master_v4_dir=V4, equity_draft=U / "us_core_common_adr_v1.draft.json", etf_draft=U / "us_etf_benchmarks_v1.draft.json",
                data_verified={}, adjustment={})
    syms = [x["symbol"] for x in r["instruments"]]
    assert len(syms) == len(set(syms)) == 95 and "SQ" not in syms
    assert r["training_universe"] == []                                    # no verified data yet -> nothing trainable
    pend = {x["symbol"] for x in r["instruments"] if x["identity_state"] != "VERIFIED_IDENTITY"}
    assert pend == {"BLK", "META", "RTX", "QQQ"}

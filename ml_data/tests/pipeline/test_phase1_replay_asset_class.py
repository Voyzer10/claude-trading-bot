"""Phase 1 R6: replay_all replays each dataset with the asset class it was written with.

Root cause covered: replay_all v1 called replay_dataset without asset_class (default EQUITY), so every QQQ (ETF)
chunk of the final55 replay failed with CANONICAL_HASH_MISMATCH although its data was intact. The unit tests are
synthetic; the last test uses the local final55 QQQ archive when it exists (skipped elsewhere)."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from ml_data.pipeline import replay_all as RA

ETF_ID = "US:NASDAQ:ETF:QQQ#0f49f21cbdb6857464f9f609a1894186"
EQ_ID = "US:NASDAQ:EQUITY:AAPL#67004d96eaeaf24f2a7aa16221464a2c"


def _paths(ac: str, n: int = 2) -> list:
    return [f"E:\\root\\canonical\\feed=sip\\exchange=XNAS\\market=US\\asset_class={ac}\\trading_date=2020-01-0{i}"
            f"\\timeframe=5m\\part-{i}.parquet" for i in range(1, n + 1)]


def test_asset_class_comes_from_instrument_id_and_partitions() -> None:
    assert RA.manifest_asset_class([ETF_ID], _paths("ETF")) == "ETF"
    assert RA.manifest_asset_class([EQ_ID], _paths("EQUITY")) == "EQUITY"
    assert RA.manifest_asset_class([ETF_ID], [p.replace("\\", "/") for p in _paths("ETF")]) == "ETF"


@pytest.mark.parametrize("ids, paths, msg", [
    ([ETF_ID], _paths("EQUITY"), "disagrees"),                                   # the two records disagree
    ([EQ_ID], _paths("ETF"), "disagrees"),
    ([ETF_ID], _paths("ETF") + ["E:\\root\\canonical\\part-x.parquet"], "disagrees"),   # a partition without the segment
    (["US:NASDAQ:QQQ#abc"], _paths("ETF"), "market:exchange:asset_class:symbol"),  # malformed id
    ([ETF_ID, EQ_ID], _paths("ETF"), "exactly one"),
    ([], _paths("ETF"), "exactly one"),
])
def test_asset_class_refuses_disagreement_and_malformed_input(ids, paths, msg) -> None:
    with pytest.raises(ValueError, match=msg):
        RA.manifest_asset_class(ids, paths)


def test_unknown_asset_class_is_refused() -> None:
    with pytest.raises(ValueError):
        RA.manifest_asset_class(["US:NASDAQ:BOND:XYZ#abc"], _paths("BOND"))


ROOT = Path(__file__).resolve().parents[3] / "local_market_data" / "phase1_final55_v2"
QQQ_BASE = "v2_qqq_2020"


@pytest.mark.skipif(not (ROOT / "canonical" / "manifests" / f"{QQQ_BASE}_can_5m" / "v2.json").is_file(),
                    reason="needs the local final55 canonical-v2 archive")
def test_qqq_etf_chunk_replays_and_failed_evidence_is_not_reused(tmp_path: Path) -> None:
    from ml_data.pipeline.storage_layers import RawProviderArchive, replay_dataset
    from ml_data.storage.manifests import verify_manifest

    rules = RA.SESSION_RULE_CHOICES["current"]
    s, e = datetime.fromisoformat("2020-01-01T00:00:00+00:00"), datetime.fromisoformat("2021-01-01T00:00:00+00:00")
    ev_path = tmp_path / f"{QQQ_BASE}.json"
    ev = RA.replay_one_chunk(str(ROOT), "QQQ", "2020", s, e, rules, str(ev_path), False, base=QQQ_BASE, version="v2")
    assert (ev["manifest"], ev["replay"], ev["replay_detail"]) == ("VERIFIED", "VERIFIED", "MATCH"), ev

    # the v1 behaviour (EQUITY for an ETF dataset) does not reproduce the stored content: this is the defect
    man_p = ROOT / "canonical" / "manifests" / f"{QQQ_BASE}_can_5m" / "v2.json"
    man = verify_manifest(str(man_p))
    arch = RawProviderArchive(str(ROOT / "raw" / "us_5m_sip"))
    rec = arch.load_record(symbol="QQQ", instrument_id=man.instrument_ids[0], requested_start_utc=s, requested_end_utc=e)
    res = {tf: verify_manifest(str(ROOT / "research" / "manifests" / f"{QQQ_BASE}_res_{tf}" / "v2.json")) for tf in ("5m", "15m", "1h")}
    from ml_data.pipeline.corporate_actions import AdjustmentMode

    wrong = replay_dataset(raw_archive=arch, raw_record=rec, exchange="XNAS", asset_class="EQUITY",
                           expected_historical_tickers=("QQQ",), calendar=RA._calendar("XNAS", rules), expected_manifest=man,
                           feed="sip", adjustment_mode=AdjustmentMode.RAW, research_manifests=res, partial_policy="MARK",
                           manifest_path=str(man_p), require_verified_calendar=True)
    assert not wrong.reproducible and "CANONICAL_HASH_MISMATCH" in wrong.details

    # evidence with an unchanged fingerprint is reused only when it was VERIFIED
    ev_path.write_text(json.dumps({**ev, "replay": "FAILED", "replay_detail": "CANONICAL_HASH_MISMATCH:x!=y"}), encoding="utf-8")
    again = RA.replay_one_chunk(str(ROOT), "QQQ", "2020", s, e, rules, str(ev_path), False, base=QQQ_BASE, version="v2")
    assert not again.get("reused") and again["replay"] == "VERIFIED"
    ev_path.write_text(json.dumps(again), encoding="utf-8")
    reused = RA.replay_one_chunk(str(ROOT), "QQQ", "2020", s, e, rules, str(ev_path), False, base=QQQ_BASE, version="v2")
    assert reused.get("reused") is True and reused["replay"] == "VERIFIED"

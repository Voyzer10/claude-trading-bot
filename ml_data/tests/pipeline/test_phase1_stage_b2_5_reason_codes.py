"""Stage B2.5: evidence-gated PRIMARY_EXCHANGE_OPENING_PRINT_MISSING. Offline, synthetic inputs only."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Tuple

import pytest

from ml_data.pipeline import b2_5_reason_codes as B

UTC = timezone.utc
OPEN = datetime(2022, 3, 8, 14, 30, tzinfo=UTC)
SESSION = (OPEN, datetime(2022, 3, 8, 21, 0, tzinfo=UTC))
IID = "US:NYSE:EQUITY:CAT#x"


@dataclass
class Sec:
    instrument_id: str = IID
    current_ticker: str = "CAT"
    historical_tickers: Tuple[str, ...] = ("CAT",)
    exchange_mic: str = "XNYS"
    source_verified: bool = True
    identity_status: str = "VERIFIED_PERMANENT"
    source_provenance: str = "authority"


REC = {"symbol": "CAT", "exchange": "XNYS", "instrument_id": IID, "timestamp_start_utc": OPEN.isoformat(),
       "classification": "UNRESOLVED", "evidence_basis": "FULL_SESSION"}
WIN = {"kind": "FULL_SESSION", "pagination_complete": True, "error": None, "start_utc": SESSION[0].isoformat(),
       "end_utc": SESSION[1].isoformat()}
PRINTS = [{"x": "P", "c": ["Q"]}, {"x": "T", "c": ["Q"]}]


def _a(**kw: Any) -> B.Assessment:
    args: Dict[str, Any] = dict(record=REC, security=Sec(), archive_ok=True, window=WIN, session=SESSION,
                                trades_in_bar=PRINTS, eligible_in_bar=0, rules_status="NO_CONTEXT_BARS", halt_on_date=False)
    args.update(kw)
    return B.assess(**args)


def test_all_conditions_met_qualifies() -> None:
    assert _a().qualifies


@pytest.mark.parametrize("kw, failed", [
    ({"security": Sec(source_verified=False, identity_status="LEGACY_TICKER_SCOPED")}, "IDENTITY_VERIFIED"),
    ({"security": Sec(instrument_id="US:NYSE:EQUITY:CAT#other")}, "IDENTITY_VERIFIED"),
    ({"security": None}, "IDENTITY_VERIFIED"),
    ({"security": Sec(exchange_mic="XNAS")}, "PRIMARY_LISTING_NYSE"),
    ({"archive_ok": False}, "FULL_SESSION_COMPLETE"),
    ({"window": {**WIN, "pagination_complete": False}}, "FULL_SESSION_COMPLETE"),
    ({"window": {**WIN, "kind": "SLICE"}}, "FULL_SESSION_COMPLETE"),
    ({"record": {**REC, "timestamp_start_utc": "2022-03-08T14:35:00+00:00"}}, "OPENING_BAR"),
    ({"trades_in_bar": PRINTS + [{"x": "N", "c": ["O"]}]}, "NYSE_OPENING_PRINT_ABSENT"),
    ({"trades_in_bar": []}, "NYSE_OPENING_PRINT_ABSENT"),           # no prints: a provider gap, not this code
    ({"halt_on_date": True}, "NO_ALTERNATIVE_EVIDENCE"),
    ({"eligible_in_bar": 1}, "NO_ALTERNATIVE_EVIDENCE"),
    ({"rules_status": "PASSED"}, "NO_ALTERNATIVE_EVIDENCE"),
    ({"record": {**REC, "classification": "PROVIDER_DATA_GAP"}}, "CURRENTLY_UNRESOLVED"),
])
def test_each_condition_is_required(kw: Dict[str, Any], failed: str) -> None:
    a = _a(**kw)
    assert not a.qualifies and failed in a.to_json()["failed_conditions"]


def test_no_context_alone_never_assigns_the_code() -> None:
    a = _a(trades_in_bar=PRINTS + [{"x": "N", "c": ["Q"]}], rules_status="NO_CONTEXT_BARS")
    assert not a.qualifies                                         # NO_CONTEXT_BARS is not the evidence


def _input_dir(tmp: Path) -> Path:
    d = tmp / "v2"
    d.mkdir()
    recs = [dict(REC, interval_id="I", evidence_details={"reason": "generic"}),
            {"symbol": "KO", "timestamp_start_utc": OPEN.isoformat(), "classification": "PROVIDER_DATA_GAP",
             "evidence_basis": "FULL_SESSION", "evidence_details": {"reason": "x"}}]
    (d / "gap_classification_detailed.b2_2.json").write_text(json.dumps({"records": recs}), encoding="utf-8")
    (d / "gap_classification_summary.b2_2.json").write_text("{}", encoding="utf-8")
    (d / "B2_2_manifest.json").write_text("{}", encoding="utf-8")
    return d


def test_build_v3_refuses_unless_every_target_qualifies(tmp_path: Path) -> None:
    src = _input_dir(tmp_path)
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in src.iterdir()}
    with pytest.raises(PermissionError, match="IDENTITY_VERIFIED"):
        B.build_v3(input_dir=src, output_dir=tmp_path / "v3", assessments=[_a(security=Sec(source_verified=False))])
    assert not (tmp_path / "v3").exists()
    m = B.build_v3(input_dir=src, output_dir=tmp_path / "v3", assessments=[_a()])
    assert [c["symbol"] for c in m["changed_records"]] == ["CAT"]
    v3 = json.loads((tmp_path / "v3" / "gap_classification_detailed.b2_2.json").read_text(encoding="utf-8"))["records"]
    v2 = json.loads((src / "gap_classification_detailed.b2_2.json").read_text(encoding="utf-8"))["records"]
    assert v3[0]["evidence_details"]["reason_code"] == B.REASON_CODE and v3[0]["classification"] == "UNRESOLVED"
    assert {k: v for k, v in v3[0].items() if k != "evidence_details"} == {k: v for k, v in v2[0].items() if k != "evidence_details"}
    assert v3[1] == v2[1]                                          # unrelated record identical
    assert {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in src.iterdir()} == before
    with pytest.raises(FileExistsError):
        B.build_v3(input_dir=src, output_dir=tmp_path / "v3", assessments=[_a()])

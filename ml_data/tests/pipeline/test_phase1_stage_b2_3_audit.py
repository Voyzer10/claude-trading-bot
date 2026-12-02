"""Stage B2.3: read-only audit of full-session trade evidence. Local fixtures only (fake transport); no network."""
from __future__ import annotations

import gzip
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict

import pytest

from ml_data.pipeline import b2_2_reclassify as R
from ml_data.pipeline import b2_3_audit as A
from ml_data.pipeline import full_session_evidence as FS
from ml_data.pipeline import gap_recovery as GR

from .test_phase1_stage_b2_2_remediation import long_gap_run  # noqa: F401  (fixture)

UTC = timezone.utc


def _hashes(d: Path) -> Dict[str, str]:
    return {p.relative_to(d).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(d.rglob("*")) if p.is_file()}


@pytest.fixture()
def audited(long_gap_run: Dict[str, Any]) -> Dict[str, Any]:  # noqa: F811
    src, ev, tmp = long_gap_run["src"], long_gap_run["ev"], long_gap_run["tmp"]
    fs = tmp / "full_session"
    FS.run_full_session_retrieval(evidence_dir=str(ev), source_pilot_dir=str(src), output_dir=str(fs),
                                  client=long_gap_run["client"])
    b22 = tmp / "b22"
    R.reclassify(evidence_dir=str(ev), source_pilot_dir=str(src), output_dir=str(b22), corrections_spec=())
    return {**long_gap_run, "fs": fs, "b22": b22}


def _facts(a: Dict[str, Any]) -> Dict[str, Any]:
    with R.no_network() as att:
        f = A.build_facts(repo=a["tmp"], fs_dir=a["fs"], ev_dir=a["ev"], b1_dir=a["ev"], b22_dir=a["b22"],
                          source_pilot_dir=a["src"], halt_events=GR.DEFAULT_OFFICIAL_HALT_EVENTS,
                          protected_baseline=None, pre_snapshot=None, snapshot_root=None)
    assert att["connect_attempts"] == 0
    return f


def test_audit_reconciles_everything_and_writes_new_files_only(audited: Dict[str, Any]) -> None:
    before = {d: _hashes(audited[d]) for d in ("fs", "ev", "b22", "src")}
    f = _facts(audited)
    cv = f["coverage"]
    assert (cv["b2_long_intervals"], cv["expected_bars"], cv["classified_records"]) == (1, 20, 20)
    assert cv["archive_ids_equal_expected"] and cv["index_ids_equal_expected"] and cv["b1_equals_b2_long_intervals"]
    assert cv["duplicate_keys"] == cv["missing_keys"] == cv["unexpected_keys"] == []
    a = f["intervals"][0]["archive"]
    assert a["gz_sha256_ok"] and a["payload_sha256_ok"] and a["page_sha256_ok"] == a["pages"] == 1
    assert a["query_fingerprint_ok"] and a["interval_fingerprint_ok"] and a["problems"] == [] and a["repeated_page_tokens"] == 0
    assert f["requests"]["pages"] == f["requests"]["meta_requests_made"] == f["requests"]["index_requests_made_this_run"] == 1
    assert f["classification"]["mismatches"] == 0
    assert f["classification"]["reported"] == f["classification"]["expected"] == {"PROVIDER_DATA_GAP": 10, "VERIFIED_NO_TRADE": 10}
    assert f["classification"]["reported_basis"] == {"FULL_SESSION": 20}
    assert f["cross"]["slice_fingerprint_differs_all"]
    rec = f["b2_2_reconciliation"]
    assert rec["class_changes_vs_b2_2"] == 10              # B2.2 (slices only) had the long interval as provider gaps
    assert f["no_fabrication"]["candle_like_files"] == [] and f["no_fabrication"]["ohlc_fields_in_records"] == []
    assert f["integrity"]["b2_2_outputs_match_manifest"]
    written = A.write_outputs(f, audited["fs"] / "reports")
    assert set(written) == set(A.OUT_NAMES.values())
    after = {d: _hashes(audited[d]) for d in ("fs", "ev", "b22", "src")}
    assert {k: v for k, v in after["fs"].items() if k in before["fs"]} == before["fs"]
    assert set(after["fs"]) - set(before["fs"]) == {f"reports/{n}" for n in A.OUT_NAMES.values()}
    assert all(after[d] == before[d] for d in ("ev", "b22", "src"))
    with pytest.raises(FileExistsError):
        A.write_outputs(f, audited["fs"] / "reports")
    md = (audited["fs"] / "reports" / A.OUT_NAMES["audit"]).read_text(encoding="utf-8")
    assert "Phase 1 remains BLOCKED" in md and "mismatches 0" in md


def test_tampered_archive_and_duplicate_keys_are_reported(audited: Dict[str, Any]) -> None:
    gz = next((audited["fs"] / "trade_evidence").glob("*.v2.json.gz"))
    gz.write_bytes(gzip.compress(gzip.decompress(gz.read_bytes()) + b" ", mtime=0))
    cls_p = next((audited["fs"] / "reports").glob("full_session_bar_classification.*.json"))
    cls = json.loads(cls_p.read_text(encoding="utf-8"))
    cls["records"].append(cls["records"][0])
    cls_p.write_text(json.dumps(cls), encoding="utf-8")
    f = _facts(audited)
    a = f["intervals"][0]["archive"]
    assert not a["gz_sha256_ok"] and not a["payload_sha256_ok"]
    assert len(f["coverage"]["duplicate_keys"]) == 1


def test_bar_facts_half_open_dedup_and_conflicts() -> None:
    o = datetime(2024, 6, 12, 13, 30, tzinfo=UTC)
    c = o + timedelta(hours=6, minutes=30)

    def t(dt: datetime, i: int, p: float = 1.0, conds=("@",), frac: str = ".000000000") -> Dict[str, Any]:
        return {"t": dt.strftime("%Y-%m-%dT%H:%M:%S") + frac + "Z", "x": "N", "i": i, "p": p, "s": 100, "c": list(conds), "z": "A"}

    raw = [t(o, 1), t(o, 1), t(o + timedelta(seconds=5), 2), t(o + timedelta(seconds=5), 2, p=2.0),
           t(o + timedelta(minutes=5), 3, conds=("@", "I")), t(c, 4)]
    bars = [o.isoformat(), (o + timedelta(minutes=5)).isoformat(), (c - timedelta(minutes=5)).isoformat()]
    facts, tot = A.bar_facts(raw, (o, c), bars)
    assert (tot["outside_half_open"], tot["duplicates"], tot["conflicts"], tot["unique"]) == (1, 1, 1, 3)
    assert (facts[bars[0]]["raw_trades"], facts[bars[0]]["dedup_trades"], facts[bars[0]]["eligible_trades"]) == (4, 2, 2)
    assert facts[bars[1]]["eligible_trades"] == 0 and facts[bars[1]]["condition_histogram"] == {"@,I": 1}
    assert facts[bars[2]]["raw_trades"] == 0                                  # the close-boundary trade is outside


@pytest.mark.parametrize("facts, kw, expected", [
    ({"eligible_trades": 0, "dedup_trades": 0}, {"complete": False}, "UNRESOLVED"),
    ({"eligible_trades": 0, "dedup_trades": 0}, {}, "PROVIDER_DATA_GAP"),
    ({"eligible_trades": 1, "dedup_trades": 1}, {}, "NEEDS_REVIEW"),
    ({"eligible_trades": 0, "dedup_trades": 2}, {"rules_status": "PASSED"}, "VERIFIED_NO_TRADE"),
    ({"eligible_trades": 0, "dedup_trades": 2}, {"rules_status": "NO_CONTEXT_BARS"}, "UNRESOLVED"),
    ({"eligible_trades": 0, "dedup_trades": 0}, {"bars_requery_target_rows": 1}, "NEEDS_REVIEW"),
    ({"eligible_trades": 0, "dedup_trades": 0}, {"halt_on_date": True}, "NEEDS_REVIEW"),
])
def test_independent_expected_class(facts: Dict[str, Any], kw: Dict[str, Any], expected: str) -> None:
    args = {"rules_status": "PASSED", "bars_requery_target_rows": 0, "halt_on_date": False, "complete": True, **kw}
    assert A.expected_class(facts, **args)[0] == expected

"""Stage B2.4: read-only audit of the full-session merge. Local fixtures only (fake transport); no network."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict

import pytest

from ml_data.pipeline import b2_2_reclassify as R
from ml_data.pipeline import b2_4_audit as A
from ml_data.pipeline import full_session_evidence as FS

from .test_phase1_stage_b2_2_remediation import long_gap_run  # noqa: F401  (fixture)


@pytest.fixture()
def merged(long_gap_run: Dict[str, Any]) -> Dict[str, Any]:  # noqa: F811
    src, ev, tmp = long_gap_run["src"], long_gap_run["ev"], long_gap_run["tmp"]
    fs = tmp / "full_session"
    FS.run_full_session_retrieval(evidence_dir=str(ev), source_pilot_dir=str(src), output_dir=str(fs),
                                  client=long_gap_run["client"])
    recs = json.loads((ev / "reports/gap_classification_detailed.json").read_text(encoding="utf-8"))["records"]
    target = sorted(r["timestamp_start_utc"] for r in recs)[0]                # first bar of the long interval
    corr = ({**R.APPROVED_CORRECTIONS[0], "symbol": "AAPL", "timestamp_start_utc": target},)
    v1, v2 = tmp / "v1", tmp / "v2"
    R.reclassify(evidence_dir=str(ev), source_pilot_dir=str(src), output_dir=str(v1), corrections_spec=corr)
    R.reclassify(evidence_dir=str(ev), source_pilot_dir=str(src), output_dir=str(v2), full_session_dir=str(fs),
                 corrections_spec=corr)
    exp = {"fs_records": 20, "fs_intervals": 1, "fs_counts": None, "cat_ko": (("AAPL", target),),
           "mcd": ("AAPL", target), "bkng_unresolved": 0}
    return {**long_gap_run, "fs": fs, "v1": v1, "v2": v2, "target": target, "exp": exp}


def _run(m: Dict[str, Any], **exp: Any) -> Dict[str, str]:
    f = A.build_facts(v1_dir=m["v1"], v2_dir=m["v2"], fs_dir=m["fs"], ev_dir=m["ev"], expected={**m["exp"], **exp})
    return {c["check"].split(" ", 1)[0]: c["status"] for c in f["checks"]}


def test_merge_audit_passes_on_a_clean_merge(merged: Dict[str, Any]) -> None:
    before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for d in ("v1", "v2", "fs", "ev") for p in merged[d].rglob("*") if p.is_file()}
    with R.no_network() as att:
        st = _run(merged, fs_counts={"PROVIDER_DATA_GAP": 10, "VERIFIED_NO_TRADE": 9, "UNRESOLVED": 1})
    assert att["connect_attempts"] == 0
    assert {k: st[k] for k in ("1", "2", "4", "5a", "6", "7", "8")} == dict.fromkeys(("1", "2", "4", "5a", "6", "7", "8"), "PASS")
    assert st["3"] == "FAIL"                     # v1 classified the long interval from slices: classes differ by design here
    assert st["5b"] == "FAIL"                    # no PRIMARY_EXCHANGE_OPENING_PRINT_MISSING code exists in the classifier
    after = {p: hashlib.sha256(p.read_bytes()).hexdigest() for d in ("v1", "v2", "fs", "ev") for p in merged[d].rglob("*") if p.is_file()}
    assert after == before


def test_merge_audit_detects_class_changes_tampering_and_reason_codes(merged: Dict[str, Any]) -> None:
    p = merged["v2"] / "gap_classification_detailed.b2_2.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    for r in d["records"]:
        if r["timestamp_start_utc"] == merged["target"]:
            r["evidence_details"]["reason_code"] = A.REQUIRED_CAT_KO_REASON
        elif r["classification"] == "VERIFIED_NO_TRADE":
            r["classification"] = "PROVIDER_DATA_GAP"            # a silent class change
            break
    p.write_text(json.dumps(d), encoding="utf-8")
    st = _run(merged, fs_counts={"PROVIDER_DATA_GAP": 10, "VERIFIED_NO_TRADE": 9, "UNRESOLVED": 1})
    assert st["5b"] == "PASS"                    # the code is recognised when present
    assert st["1"] == "FAIL" and st["8"] == "FAIL"   # linkage to D4 broken; output no longer matches its manifest


def test_network_check_reports_its_limitation() -> None:
    c = A.network_check(v2_manifest={"network_requests": 0}, evidence_dirs_unchanged=True, audit_connect_attempts=0)
    assert c["status"] == "PASS" and "not a measurement" in c["detail"]["limitation"]
    assert A.network_check(v2_manifest={}, evidence_dirs_unchanged=False, audit_connect_attempts=0)["status"] == "FAIL"

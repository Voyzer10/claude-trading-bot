"""Phase 1 grouped network batch: offline archive verifier and exchange-directory CLI behaviour. No network."""
from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ml_data.pipeline import sec_archive_verify as V
from ml_data.pipeline import security_identity_evidence as SI

from .test_phase1_closure_identity_ca_semantics import CIK, FILINGS, _getter, _site


def _build(tmp: Path) -> Path:
    site = _site()
    arc = SI.EvidenceArchive(tmp / "arch", _getter(site, []), sleep=lambda s: None)
    SI.collect_cik_history(archive=arc, ciks=[CIK])
    return tmp / "arch"


def test_verifier_passes_on_a_complete_cik_archive(tmp_path: Path) -> None:
    arch = _build(tmp_path)
    r = V.verify(archive_dir=arch, manifest_path=None, ciks=[CIK], cover_symbols={CIK: "CAT"})
    assert r["status"] == "PASS" and r["pairs"] == r["expected_urls"] == 1 + 2 * len(FILINGS)
    assert r["cik_reports"][CIK]["selected_filings"] == len(FILINGS)


def test_verifier_fails_on_missing_unexpected_tampered_and_wrong_symbol(tmp_path: Path) -> None:
    arch = _build(tmp_path)
    assert V.verify(archive_dir=arch, manifest_path=None, ciks=[CIK], cover_symbols={CIK: "XOM"})["status"] == "FAIL"
    extra = SI.EvidenceArchive(arch, lambda u: (200, b'{"x": 1}', {}, u), sleep=lambda s: None)
    extra.get("https://data.sec.gov/submissions/CIK0000000001.json")
    r = V.verify(archive_dir=arch, manifest_path=None, ciks=[CIK])
    assert r["status"] == "FAIL" and len(r["unexpected"]) == 1
    meta = next(p for p in (arch / "raw").glob("*.meta.json") if "FilingSummary" in p.read_text(encoding="utf-8"))
    body = meta.with_name(meta.name.replace(".meta.json", ".bin"))
    body.write_bytes(body.read_bytes() + b" ")
    r = V.verify(archive_dir=arch, manifest_path=None, ciks=[CIK])
    assert any("hash or length mismatch" in p for p in r["problems"])
    body.unlink()
    r = V.verify(archive_dir=arch, manifest_path=None, ciks=[CIK])
    assert any("orphans" in p for p in r["problems"]) and r["status"] == "FAIL"


class _Resp(io.BytesIO):
    def __init__(self, body: bytes, url: str) -> None:
        super().__init__(body)
        self.status, self._url = 200, url
        self.headers = {"Content-Type": "text/plain"}

    def geturl(self) -> str:
        return self._url

    def __enter__(self) -> "_Resp":
        return self

    def __exit__(self, *a: Any) -> None:
        self.close()


def test_exchange_directory_cli_uses_a_generic_agent_and_reports_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.request

    site = _site()
    sent: List[Dict[str, str]] = []

    def fake_urlopen(req: Any, timeout: int = 60) -> _Resp:
        sent.append(dict(req.header_items()))
        return _Resp(site[req.full_url], req.full_url)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("SEC_USER_AGENT", "Someone someone@example.org")
    out = tmp_path / "dirs"
    assert SI.main(["--output-dir", str(out), "--exchange-directories-only"]) == 0
    assert len(sent) == 2 and all("example.org" not in h.get("User-agent", "") for h in sent)
    assert all(h.get("User-agent") == SI.EXCHANGE_DIRECTORY_USER_AGENT for h in sent)
    man = json.loads((out / "snapshot_manifest.json").read_text(encoding="utf-8"))
    assert man["status"] == "COMPLETE" and man["snapshot_type"] == "CURRENT_LISTING_SNAPSHOT_NOT_HISTORICAL"
    assert man["provides_historical_listings"] is False and all(r["sha256"] for r in man["retrieval"])
    assert SI.main(["--output-dir", str(out), "--exchange-directories-only"]) == 0 and len(sent) == 2   # resume: 0 requests
    assert len(list(out.glob("snapshot_manifest*.json"))) == 2                                         # never overwritten

    def not_found(req: Any, timeout: int = 60) -> Any:
        raise urllib.error.HTTPError(req.full_url, 404, "nf", {}, io.BytesIO(b"<html>404</html>"))   # type: ignore[arg-type]

    import urllib.error
    monkeypatch.setattr(urllib.request, "urlopen", not_found)
    assert SI.main(["--output-dir", str(tmp_path / "dirs2"), "--exchange-directories-only"]) == 2


def test_etf_collector_fetches_fund_map_ncen_and_boundary_prospectus(tmp_path: Path) -> None:
    cik = 1067839
    sub = {"name": "Invesco QQQ Trust, Series 1", "tickers": ["QQQ"], "filings": {"files": [], "recent": {
        "accessionNumber": ["0000-19-000001", "0000-20-000002", "0000-26-000003", "0000-18-000009"],
        "filingDate": ["2019-03-01", "2020-03-01", "2026-03-01", "2018-01-02"],
        "form": ["485BPOS", "N-CEN", "N-CEN", "N-CEN"], "reportDate": [""] * 4,
        "primaryDocument": ["d1.htm", "primary_doc.xml", "primary_doc.xml", "primary_doc.xml"]}}}
    base = f"https://www.sec.gov/Archives/edgar/data/{cik}/"
    site = {SI.SEC_MF_TICKERS_URL: b'{"fields": ["cik", "seriesId", "classId", "symbol"], "data": [[1067839, "S1", "C1", "QQQ"]]}',
            SI.SEC_SUBMISSIONS_URL.format(cik=cik): json.dumps(sub).encode(),
            base + "000020000002/primary_doc.xml": b"<edgarSubmission><x>QQQ</x></edgarSubmission>",
            base + "000026000003/primary_doc.xml": b"<edgarSubmission><x>QQQ</x></edgarSubmission>",
            base + "000019000001/d1.htm": b"<DOCUMENT>\n<TYPE>485BPOS\n<TEXT><html><body>QQQ Nasdaq</body></html></TEXT>\n</DOCUMENT>"}
    calls: List[str] = []
    arc = SI.EvidenceArchive(tmp_path / "etf", _getter(site, calls), sleep=lambda s: None)
    res = SI.collect_etf_evidence(archive=arc, ciks=[cik])
    t = res["trusts"]["0001067839"]
    assert res["mf_lookup"] and t["stage"] == "DONE" and len(t["documents"]) == 3              # 2 N-CEN in window + 1 prospectus
    assert base + "000018000009/primary_doc.xml" not in calls                                  # N-CEN before 2019 not fetched
    calls.clear()
    SI.collect_etf_evidence(archive=SI.EvidenceArchive(tmp_path / "etf", _getter(site, calls), sleep=lambda s: None), ciks=[cik])
    assert calls == []                                                                         # resume: nothing re-fetched

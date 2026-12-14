"""Type-aware validation of SEC / exchange responses before archiving. Offline fixtures only (fake HTTP)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Dict, List, Tuple

import pytest

from ml_data.pipeline import security_identity_evidence as SI

ARCH = "https://www.sec.gov/Archives/edgar/data/829224/000109581101500653/"
TXT_URL = ARCH + "v70697ae8-a12ga.txt"
FULL_URL = ARCH + "0001095811-01-500653.txt"
HTM_URL = ARCH + "form_8a.htm"
XML_URL = "https://www.sec.gov/Archives/edgar/data/70858/000087666120000053/primary_doc.xml"
EIGHT_A = SI.FORM_FAMILIES["8-A"]
FILLER = "Description of registrant's securities to be registered. " * 20

WRAPPED_TXT = (f"<DOCUMENT>\n<TYPE>8-A12G/A\n<SEQUENCE>1\n<FILENAME>v70697ae8-a12ga.txt\n<TEXT>\n"
               f"SECURITIES AND EXCHANGE COMMISSION\nWashington, D.C. 20549\nFORM 8-A/A\n{FILLER}\n</TEXT>\n</DOCUMENT>\n").encode()
PLAIN_TXT = f"                SECURITIES AND EXCHANGE COMMISSION\n                    FORM 8-A\n{FILLER}\n".encode()
SUBMISSION_TXT = (f"<SEC-DOCUMENT>0001095811-01-500653.txt : 20010820\n<SEC-HEADER>\nCONFORMED SUBMISSION TYPE: 8-A12G/A\n"
                  f"</SEC-HEADER>\n<DOCUMENT>\n<TYPE>8-A12G/A\n<TEXT>\nSECURITIES AND EXCHANGE COMMISSION\n{FILLER}\n"
                  f"</TEXT>\n</DOCUMENT>\n</SEC-DOCUMENT>\n").encode()
HTML_DOC = (f"<DOCUMENT>\n<TYPE>8-A12B\n<TEXT>\n<html><body><p>SECURITIES AND EXCHANGE COMMISSION FORM 8-A</p>"
            f"<p>{FILLER}</p></body></html>\n</TEXT>\n</DOCUMENT>").encode()
XML_DOC = b'<?xml version="1.0"?><edgarSubmission><formData><issuerName>X</issuerName></formData></edgarSubmission>'
DIR_LISTING = (b"<!DOCTYPE html><html><head><title>Index of /Archives/edgar/data/829224/000109581101500653</title></head>"
               b"<body><table><tr><td>v70697ae8-a12ga.txt</td></tr></table></body></html>")
ERROR_PAGE = (b"<!DOCTYPE html><html><head><title>SEC.gov | Request Rate Threshold Exceeded</title></head>"
              b"<body>Your Request Originates from an Undeclared Automated Tool</body></html>")


def ok(url: str, body: bytes, ctype=None, forms=None) -> Dict:
    return SI.validate_response(url, body, ctype, forms)


def bad(url: str, body: bytes, match: str, ctype=None, forms=None) -> None:
    with pytest.raises(SI.ResponseValidationError, match=match):
        SI.validate_response(url, body, ctype, forms)


def test_root_cause_direct_txt_is_not_an_exchange_directory() -> None:
    assert SI.classify_url(TXT_URL) == SI.KIND_SEC_TEXT
    assert SI.classify_url(SI.DIRECTORY_URLS[0]) == SI.KIND_EXCHANGE_DIRECTORY
    assert ok(TXT_URL, WRAPPED_TXT, "text/plain", EIGHT_A)["edgar_type"] == "8-A12G/A"


def test_valid_documents_of_each_kind() -> None:
    assert ok(FULL_URL, SUBMISSION_TXT, "text/plain", EIGHT_A)["edgar_type"] == "8-A12G/A"     # primary submission text
    assert ok(TXT_URL, PLAIN_TXT, "text/plain", EIGHT_A)["document_kind"] == SI.KIND_SEC_TEXT  # no wrapper, no header
    assert ok(HTM_URL, HTML_DOC, "text/html", EIGHT_A)["edgar_type"] == "8-A12B"
    assert ok(XML_URL, XML_DOC, "text/xml")["document_kind"] == SI.KIND_SEC_XML


def test_wrong_content_type_with_valid_content_is_accepted_and_noted() -> None:
    info = ok(TXT_URL, PLAIN_TXT, "text/html; charset=utf-8", EIGHT_A)
    assert info["content_type_note"].startswith("served as HTML")


@pytest.mark.parametrize("body, match", [
    (DIR_LISTING, "directory listing"),
    (ERROR_PAGE, "error page"),
    (b"", "empty body"),
    (b"   \n  ", "empty body"),
    (WRAPPED_TXT[:-40], "truncated"),
    (SUBMISSION_TXT.replace(b"</SEC-DOCUMENT>", b""), "truncated"),
    (b"<html><body>not a filing</body></html>", "HTML page"),
    (b"\x00\x01\x02" * 200, "binary"),
    (b"Just some unrelated text without the statement. " * 10, "not recognisable"),
    (WRAPPED_TXT.replace(b"<TYPE>8-A12G/A", b"<TYPE>10-K"), "not the expected"),
])
def test_invalid_bodies_for_a_direct_txt_url_are_rejected(body: bytes, match: str) -> None:
    bad(TXT_URL, body, match, "text/plain", EIGHT_A)


def test_other_kinds_keep_strict_checks() -> None:
    bad(HTM_URL, HTML_DOC[:-30], "truncated|not closed", "text/html", EIGHT_A)
    bad(HTM_URL, DIR_LISTING, "directory listing")
    bad(XML_URL, b"<edgarSubmission><unclosed>", "not well-formed XML")
    bad("https://data.sec.gov/submissions/CIK0000829224.json", b"<html>oops</html>", "not JSON")
    bad(SI.DIRECTORY_URLS[0], b"Symbol|Security Name\nAAPL|Apple\n", "trailer")
    bad(SI.DIRECTORY_URLS[0], PLAIN_TXT, "header missing")
    bad("https://example.org/unknown/file.bin", b"data", "cannot be established")


def test_expected_forms_come_from_manifest_category() -> None:
    assert SI.expected_forms_for_item({"category": "LATEST_FORM_8A_BODY"}) == EIGHT_A
    assert SI.expected_forms_for_item({"category": "EXCHANGE_TRANSFER_FORM25"}) == SI.FORM_FAMILIES["DELISTING"]
    assert SI.expected_forms_for_item({"category": "MISSING_XBRL_COVER"}) is None


# ------------------------------------------------------------------ archive behaviour: status, provenance, resume
def _server(site: Dict[str, Tuple[int, bytes, str]], calls: List[str]):
    def get(url: str):
        calls.append(url)
        st, body, ct = site[url]
        return st, body, {"content-type": ct}, url
    return get


ITEMS = [{"symbol": "QCOM", "category": "LATEST_FORM_8A_BODY", "cik": "804328", "accessionNumber": "a-1",
          "document": "a13037e8va12gza.htm", "url": HTM_URL},
         {"symbol": "SBUX", "category": "LATEST_FORM_8A_BODY", "cik": "829224", "accessionNumber": "0001095811-01-500653",
          "document": "v70697ae8-a12ga.txt", "url": TXT_URL}]


def test_http_error_statuses_and_error_bodies(tmp_path: Path) -> None:
    calls: List[str] = []
    arc = SI.EvidenceArchive(tmp_path / "a", _server({TXT_URL: (403, ERROR_PAGE, "text/html")}, calls), sleep=lambda s: None)
    with pytest.raises(RuntimeError, match="HTTP 403"):
        arc.get(TXT_URL)
    assert not list((tmp_path / "a" / "raw").glob("*"))                                 # 403: nothing recorded
    arc404 = SI.EvidenceArchive(tmp_path / "b", _server({TXT_URL: (404, ERROR_PAGE, "text/html")}, calls), sleep=lambda s: None)
    assert arc404.get(TXT_URL) is None                                                 # 404 recorded as a non-200 answer
    meta = json.loads(next((tmp_path / "b" / "raw").glob("*.meta.json")).read_text(encoding="utf-8"))
    assert meta["status"] == 404 and "validation" not in meta and arc404.cached(TXT_URL) is None
    arc200 = SI.EvidenceArchive(tmp_path / "c", _server({TXT_URL: (200, ERROR_PAGE, "text/html")}, calls), sleep=lambda s: None)
    with pytest.raises(SI.ResponseValidationError, match="error page"):
        arc200.get(TXT_URL)
    assert not list((tmp_path / "c" / "raw").glob("*"))


def test_resume_after_a_rejected_response_without_overwriting(tmp_path: Path) -> None:
    out = tmp_path / "supp"
    calls: List[str] = []
    site = {HTM_URL: (200, HTML_DOC, "text/html"), TXT_URL: (200, DIR_LISTING, "text/html")}    # 2nd answer invalid
    arc = SI.EvidenceArchive(out, _server(site, calls), sleep=lambda s: None)
    res0 = SI.collect_urls(archive=arc, urls=[HTM_URL, TXT_URL], items=ITEMS)          # failure isolated, not aborted
    bad = next(i for i in res0["items"] if i["url"] == TXT_URL)
    assert bad["state"] == "FAILED_VALIDATION" and "directory listing" in bad["error"] and res0["unresolved"] == [TXT_URL]
    first = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (out / "raw").iterdir()}
    assert len(first) == 2 and not arc.cached(TXT_URL)                                  # only the valid one archived
    calls2: List[str] = []
    site[TXT_URL] = (200, WRAPPED_TXT, "text/plain")
    arc2 = SI.EvidenceArchive(out, _server(site, calls2), sleep=lambda s: None)
    res = SI.collect_urls(archive=arc2, urls=[HTM_URL, TXT_URL], items=ITEMS)
    assert calls2 == [TXT_URL] and res["requests_made_this_run"] == 1 and all(i["ok"] for i in res["items"])
    after = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (out / "raw").iterdir()}
    assert {k: v for k, v in after.items() if k in first} == first                      # no overwrite
    meta = json.loads(arc2._paths(TXT_URL)[1].read_text(encoding="utf-8"))
    assert meta["source_item"]["accessionNumber"] == "0001095811-01-500653"
    assert meta["source_item"]["document"] == "v70697ae8-a12ga.txt" and meta["validation"]["edgar_type"] == "8-A12G/A"
    assert arc2._paths(TXT_URL)[0].read_bytes() == WRAPPED_TXT                          # bytes unchanged


def test_tampered_archive_entry_is_refused_not_overwritten(tmp_path: Path) -> None:
    calls: List[str] = []
    arc = SI.EvidenceArchive(tmp_path / "t", _server({TXT_URL: (200, WRAPPED_TXT, "text/plain")}, calls), sleep=lambda s: None)
    arc.expected_forms[TXT_URL] = EIGHT_A
    arc.get(TXT_URL)
    body_p = arc._paths(TXT_URL)[0]
    body_p.write_bytes(WRAPPED_TXT + b"x")
    with pytest.raises(RuntimeError, match="hash check"):
        arc.get(TXT_URL)
    assert body_p.read_bytes() == WRAPPED_TXT + b"x" and len(calls) == 1

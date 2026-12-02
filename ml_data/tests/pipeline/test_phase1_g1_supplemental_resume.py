"""G1 supplemental SEC retrieval: integrity vs structural validation, bounded retry, failure isolation and resume.

Mocked HTTP only: no network."""
from __future__ import annotations

import gzip
import io
import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from ml_data.pipeline import security_identity_evidence as SI

BASE = "https://www.sec.gov/Archives/edgar/data/1707925/000165495423013831/"
LIN25 = BASE + "lin_25.htm"
OTHER = "https://www.sec.gov/Archives/edgar/data/320193/000032019323000001/aapl_25.htm"
BAD = "https://www.sec.gov/Archives/edgar/data/1/000000000123000001/missing_25.htm"
ITEMS = [{"url": u, "category": "FORM25_BODY"} for u in (LIN25, OTHER, BAD)]

_BODY_TEXT = (b"FORM 25 NOTIFICATION OF REMOVAL FROM LISTING AND/OR REGISTRATION UNDER SECTION 12(b) OF THE SECURITIES "
              b"EXCHANGE ACT OF 1934 Linde plc New York Stock Exchange (Exact name of Issuer as specified in its charter, and "
              b"name of Exchange where security is listed and/or registered) Ordinary shares, nominal value EUR 0.001 per share "
              b"(Description of class of securities) Please place an X in the box to designate the rule provision relied upon "
              b"to strike the class of securities from listing and registration. ") * 3
# legacy HTML: complete EDGAR container, but the HTML body never writes </html>
LEGACY = b"<DOCUMENT>\n<TYPE>25\n<SEQUENCE>1\n<TEXT>\n<html><body><p>" + _BODY_TEXT + b"</p></body>\n</TEXT>\n</DOCUMENT>\n"
COMPLETE = b"<DOCUMENT>\n<TYPE>25\n<TEXT>\n<html><body>" + _BODY_TEXT + b"</body></html>\n</TEXT>\n</DOCUMENT>\n"
TRUNCATED = COMPLETE[: len(COMPLETE) // 2]


def _arc(root: Path, script: Dict[str, List[Tuple[int, bytes, Dict[str, str]]]], calls: List[str]) -> SI.EvidenceArchive:
    """A getter that replays a scripted sequence of answers per URL (last answer repeats)."""
    pos: Dict[str, int] = {}

    def get(url: str) -> Tuple[int, bytes, Dict[str, str], str]:
        calls.append(url)
        seq = script.get(url) or [(404, b"", {})]
        i = min(pos.get(url, 0), len(seq) - 1)
        pos[url] = i + 1
        st, body, h = seq[i]
        return st, body, dict(h), url

    return SI.EvidenceArchive(root, get, sleep=lambda s: None, log=lambda m: None)


def _snapshot(root: Path) -> Dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted((root / "raw").glob("*"))}


# --- validation -------------------------------------------------------------------------------------------------

def test_truly_truncated_html_is_rejected() -> None:
    with pytest.raises(SI.ResponseValidationError, match="truncated") as e:
        SI.validate_response(LIN25, TRUNCATED, "text/html", ("25",), True)
    assert e.value.retryable
    bare = b"<html><body>FORM 25 " + _BODY_TEXT                                   # no wrapper, no </html>
    with pytest.raises(SI.ResponseValidationError, match="completeness not established"):
        SI.validate_response(LIN25, bare, "text/html", ("25",), None)        # transport length unknown


def test_missing_closing_tags_accepted_only_with_integrity_and_content() -> None:
    info = SI.validate_response(LIN25, LEGACY, "text/html", ("25",), True)
    assert info["edgar_type"] == "25" and info["structural_warnings"] == ["HTML_CLOSING_TAG_MISSING_INSIDE_CLOSED_EDGAR_WRAPPER"]
    assert SI.validate_response(LIN25, COMPLETE, "text/html", ("25",), True)["structural_warnings"] == []
    hollow = b"<DOCUMENT>\n<TYPE>25\n<TEXT>\n<html><body>x</body>\n</TEXT>\n</DOCUMENT>\n"
    with pytest.raises(SI.ResponseValidationError, match="substantive"):
        SI.validate_response(LIN25, hollow, "text/html", ("25",), True)
    with pytest.raises(SI.ResponseValidationError, match="not the expected"):    # expected-form check still enforced
        SI.validate_response(LIN25, LEGACY.replace(b"<TYPE>25", b"<TYPE>8-K"), "text/html", ("25",), True)
    with pytest.raises(SI.ResponseValidationError, match="error page"):           # anti-error-page check still enforced
        SI.validate_response(LIN25, b"<html><body>Request Rate Threshold Exceeded</body></html>", "text/html", ("25",), True)
    bare = b"<html><body>FORM 25 " + _BODY_TEXT
    ok = SI.validate_response(LIN25, bare, "text/html", ("25",), True)            # no wrapper: verified length + form
    assert ok["structural_warnings"] == ["HTML_CLOSING_TAG_MISSING_TRANSPORT_VERIFIED"]


def test_declared_length_mismatch_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.request

    gz = gzip.compress(COMPLETE)

    class R(io.BytesIO):
        status = 200

        def __init__(self, body: bytes, cl: int) -> None:
            super().__init__(body)
            self.headers = {"Content-Type": "text/html", "Content-Encoding": "gzip", "Content-Length": str(cl)}

        def geturl(self) -> str:
            return LIN25

        def __enter__(self) -> "R":
            return self

        def __exit__(self, *a: Any) -> None:
            self.close()

    answers = [R(gz[:-40], len(gz)), R(gz, len(gz))]     # first: cut transfer; Content-Length is the *compressed* size
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=60: answers.pop(0))
    g = SI.urllib_getter("Tester tester@example.org")
    st, body, h, _ = g(LIN25)
    assert h["x-transport-complete"] == "false"
    with pytest.raises(SI.ResponseValidationError, match="Content-Length"):
        SI.validate_response(LIN25, body, h.get("content-type"), ("25",), False)
    st, body, h, _ = g(LIN25)
    assert body == COMPLETE and h["x-transport-complete"] == "true"               # compressed bytes == declared length


# --- retry, isolation, resume ---------------------------------------------------------------------------------

def test_transient_failure_then_successful_retry(tmp_path: Path) -> None:
    calls: List[str] = []
    logs: List[str] = []
    arc = _arc(tmp_path / "a", {LIN25: [(200, TRUNCATED, {}), (200, COMPLETE, {"x-transport-complete": "true"})]}, calls)
    arc.log = logs.append
    arc.expected_forms[LIN25] = ("25",)
    assert arc.get(LIN25) == COMPLETE and calls == [LIN25, LIN25]
    assert any("retry 1/" in m for m in logs)
    meta = json.loads(next((tmp_path / "a" / "raw").glob("*.meta.json")).read_text(encoding="utf-8"))
    assert meta["validation"]["transport_complete"] is True


def test_retry_is_bounded(tmp_path: Path) -> None:
    calls: List[str] = []
    arc = _arc(tmp_path / "a", {LIN25: [(200, TRUNCATED, {})]}, calls)
    with pytest.raises(SI.ResponseValidationError):
        arc.get(LIN25)
    assert len(calls) == 1 + SI.MAX_RETRIES and not list((tmp_path / "a" / "raw").glob("*"))   # nothing archived


def test_permanently_invalid_url_recorded_and_collection_continues(tmp_path: Path) -> None:
    calls: List[str] = []
    script = {LIN25: [(200, TRUNCATED, {})], OTHER: [(200, COMPLETE, {})]}
    res = SI.collect_urls(archive=_arc(tmp_path / "a", script, calls), urls=[i["url"] for i in ITEMS], items=ITEMS)
    st = {r["url"]: r["state"] for r in res["items"]}
    assert st == {LIN25: "FAILED_VALIDATION", OTHER: "ARCHIVED_THIS_RUN", BAD: "FAILED_HTTP_404"}
    assert set(res["unresolved"]) == {LIN25, BAD}
    assert "truncated" in next(r["error"] for r in res["items"] if r["url"] == LIN25)


def test_resume_does_not_redownload_or_overwrite(tmp_path: Path) -> None:
    calls: List[str] = []
    script = {LIN25: [(200, TRUNCATED, {})], OTHER: [(200, COMPLETE, {})]}
    urls = [i["url"] for i in ITEMS]
    SI.collect_urls(archive=_arc(tmp_path / "a", script, calls), urls=urls, items=ITEMS)
    before = _snapshot(tmp_path / "a")
    calls.clear()
    script2 = {LIN25: [(200, LEGACY, {"x-transport-complete": "true"})], OTHER: [(200, b"DIFFERENT", {})]}
    res = SI.collect_urls(archive=_arc(tmp_path / "a", script2, calls), urls=urls, items=ITEMS)
    assert calls == [LIN25]                                                       # only the failed URL is retried
    st = {r["url"]: r["state"] for r in res["items"]}
    assert st == {LIN25: "ARCHIVED_THIS_RUN", OTHER: "REUSED_VERIFIED", BAD: "FAILED_HTTP_404"}
    after = _snapshot(tmp_path / "a")
    assert all(after[k] == v for k, v in before.items())                          # earlier records byte-identical
    assert len(after) == len(before) + 2                                          # + LIN .bin / .meta.json only
    lin = next(r for r in res["items"] if r["url"] == LIN25)
    assert lin["structural_warnings"] == ["HTML_CLOSING_TAG_MISSING_INSIDE_CLOSED_EDGAR_WRAPPER"]


def test_resume_revalidates_hashes_and_metadata(tmp_path: Path) -> None:
    calls: List[str] = []
    urls = [OTHER, LIN25]
    SI.collect_urls(archive=_arc(tmp_path / "a", {OTHER: [(200, COMPLETE, {})], LIN25: [(200, COMPLETE, {})]}, calls),
                    urls=urls, items=ITEMS)
    arc = _arc(tmp_path / "a", {}, calls)
    body_p, meta_p = arc._paths(OTHER)
    body_p.write_bytes(body_p.read_bytes() + b" ")                                # damaged body
    lin_body, lin_meta = arc._paths(LIN25)
    m = json.loads(lin_meta.read_text(encoding="utf-8"))
    m["bytes"] = m["bytes"] + 1                                                   # metadata inconsistent with body
    lin_meta.write_text(json.dumps(m), encoding="utf-8")
    tampered = _snapshot(tmp_path / "a")
    calls.clear()
    res = SI.collect_urls(archive=arc, urls=urls, items=ITEMS)
    assert {r["state"] for r in res["items"]} == {"FAILED_ARCHIVE_INTEGRITY"} and calls == []   # no silent re-fetch
    assert _snapshot(tmp_path / "a") == tampered                                  # reported, never overwritten
    # a record that still hashes correctly is re-validated against the current content rules
    good = _arc(tmp_path / "b", {OTHER: [(200, COMPLETE, {})]}, calls)
    SI.collect_urls(archive=good, urls=[OTHER], items=ITEMS)
    res = SI.collect_urls(archive=_arc(tmp_path / "b", {}, calls), urls=[OTHER],
                          items=[{"url": OTHER, "category": "8A_REGISTRATION"}])  # now expected as 8-A, archived is 25
    assert res["items"][0]["state"] == "FAILED_REVALIDATION"


def test_final_status_non_zero_when_urls_unresolved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.error
    import urllib.request

    pages = {OTHER: COMPLETE}

    class R(io.BytesIO):
        status = 200

        def __init__(self, url: str) -> None:
            super().__init__(pages[url])
            self.headers, self._u = {"Content-Type": "text/html", "Content-Length": str(len(pages[url]))}, url

        def geturl(self) -> str:
            return self._u

        def __enter__(self) -> "R":
            return self

        def __exit__(self, *a: Any) -> None:
            self.close()

    def urlopen(req: Any, timeout: int = 60) -> R:
        if req.full_url not in pages:
            raise urllib.error.HTTPError(req.full_url, 404, "nf", {}, io.BytesIO(b""))  # type: ignore[arg-type]
        return R(req.full_url)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setenv("SEC_USER_AGENT", "Tester tester@example.org")
    uf = tmp_path / "urls.json"
    uf.write_text(json.dumps({"items": [ITEMS[1], ITEMS[2]]}), encoding="utf-8")
    out = tmp_path / "out"
    assert SI.main(["--output-dir", str(out), "--urls-file", str(uf)]) == 3       # BAD unresolved
    status = json.loads(next(out.glob("collection_status.*.json")).read_text(encoding="utf-8"))
    assert status["status"] == "INCOMPLETE" and status["urls"]["unresolved"] == [BAD]
    uf.write_text(json.dumps({"items": [ITEMS[1]]}), encoding="utf-8")
    assert SI.main(["--output-dir", str(out), "--urls-file", str(uf)]) == 0       # all resolved (reused)
    assert len(list(out.glob("collection_status.*.json"))) == 2                    # per-run record, none overwritten

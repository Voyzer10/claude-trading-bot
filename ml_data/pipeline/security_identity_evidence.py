"""Phase 1 decision 1: resumable SEC / exchange evidence for historical security identity, and its adjudication.

Evidence hierarchy (approved): SEC EDGAR anchors the ISSUER (CIK, submissions, names); the SECURITY / LISTING is
evidenced by issuer filings that state it (XBRL cover pages of periodic reports: Trading Symbol, Security Exchange
Name, Title of 12(b) Security; Forms 8-A / 25 for registrations and delistings) and by a dated official exchange
symbol-directory snapshot. company_tickers_exchange.json is used only to look up the CIK, never as listing proof.

Point-in-time contract: a security is VERIFIED only if
  ISSUER_CIK        the CIK's submissions associate the ticker with the issuer;
  BOUNDARY_PRE      a periodic report filed on/before 2019-12-31 states the ticker on the expected exchange;
  BOUNDARY_POST     the first periodic report filed from 2020-01-01 states the same;
  NO_DELISTING      no Form 25 / 25-NSE / 15-12B filed between those two reports;
  CONTINUITY        every annual report filed 2020-01-01..2026-11-27 states the ticker on that exchange (any change is
                    a transition and fails verification until adjudicated);
  SECURITY_CLASS    the 12(b) title for the ticker is a common / ordinary / capital stock or ADS class;
  CURRENT_LISTING   the dated official directory snapshot lists the ticker on that exchange;
  MASTER_MIC        the security master's exchange MIC matches the evidence.
An exact IPO / listing date is not required and is reported as UNKNOWN unless a Form 8-A states a registration date.

Fetching is foreground and resumable: every URL is archived once (raw bytes + meta with source, final URL, status,
retrieval time, SHA-256); a re-run verifies archived hashes and makes no request for them. SEC fair access: a declared
User-Agent (from the SEC_USER_AGENT environment variable, never hard-coded) and at most 5 requests / second.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

UTC = timezone.utc
EVIDENCE_VERSION = "security-identity-evidence-v1"
SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
SEC_MF_TICKERS_URL = "https://www.sec.gov/files/company_tickers_mf.json"      # fund / ETF: CIK, series id, class id
ETF_EVIDENCE_FORMS = ("N-CEN",)                                                # annual census report (listing + ticker)
ETF_PROSPECTUS_FORMS = ("485BPOS", "497", "497K", "S-6", "485APOS")
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
SEC_SUBMISSIONS_FILE_URL = "https://data.sec.gov/submissions/{name}"
SEC_ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{file}"
DIRECTORY_URLS = ("https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt",
                  "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt")
BOUNDARY = date(2019, 12, 31)
WINDOW_END = date(2026, 11, 27)
PRE_BOUNDARY_FROM = date(2019, 6, 15)      # XBRL cover-page tagging (dei:TradingSymbol) applies from mid-2019
PERIODIC_FORMS = ("10-K", "10-Q", "20-F", "40-F")
ANNUAL_FORMS = ("10-K", "20-F", "40-F")
DELISTING_FORMS = ("25", "25-NSE", "15-12B")
REGISTRATION_FORMS = ("8-A12B", "8-A12G")
EXCHANGE_DIRECTORY_USER_AGENT = "TradingBotPhase1Research/1.0 (exchange symbol directory snapshot)"
MIN_INTERVAL_S = 0.2                        # <= 5 requests / second (SEC fair-access limit is 10)
RETRY_STATUSES = (429, 500, 502, 503, 504)
MAX_RETRIES = 3                             # then stop; a re-run resumes from the verified archive
BACKOFF_S = (5.0, 15.0, 45.0)
MAX_FILINGS_PER_ISSUER = 9                  # 1 pre-boundary + 1 post-boundary + up to 7 annual reports (distinct URLs)
EXCHANGE_NAMES = {"XNYS": ("nyse", "new york stock exchange"), "XNAS": ("nasdaq",)}
OTHERLISTED_CODE_TO_MIC = {"N": "XNYS", "A": "XASE", "P": "ARCX", "Z": "BATS", "V": "IEXG"}
CLASS_OK = ("common", "ordinary", "capital stock", "american depositary",
            "subordinate voting shares")   # Shopify's listed common-equity class (Class A subordinate voting shares)


# ------------------------------------------------------------------------------------------------ archive / http
def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


class EvidenceArchive:
    """URL -> archived bytes + meta. ``get`` returns verified archived bytes or fetches once."""

    def __init__(self, root: Path, http_get: Optional[Callable[[str], Tuple[int, bytes, Dict[str, str], str]]] = None,
                 *, offline: bool = False, log: Optional[Callable[[str], None]] = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> None:
        if any(p.lower().startswith("pilot_sip_") for p in root.resolve().parts):
            raise ValueError("refusing to write inside a pilot_sip_* directory")
        self.root, self.http_get, self.offline, self.log = root, http_get, offline, log
        self.sleep, self.clock, self._last = sleep, clock, None
        self.requests = 0
        self.expected_forms: Dict[str, Tuple[str, ...]] = {}   # url -> expected EDGAR form family (from a manifest)
        self.source_items: Dict[str, Dict[str, Any]] = {}       # url -> manifest item (accession, document, ...)
        if not offline:                                    # an offline archive (dry-run / adjudication) creates nothing
            (root / "raw").mkdir(parents=True, exist_ok=True)

    def _paths(self, url: str) -> Tuple[Path, Path]:
        k = _sha(url.encode("utf-8"))[:32]
        return self.root / "raw" / f"{k}.bin", self.root / "raw" / f"{k}.meta.json"

    def cached(self, url: str) -> Optional[bytes]:
        body_p, meta_p = self._paths(url)
        if not (body_p.is_file() and meta_p.is_file()):
            return None
        meta = json.loads(meta_p.read_text(encoding="utf-8"))
        data = body_p.read_bytes()
        if meta.get("url") != url or _sha(data) != meta.get("sha256") or ("bytes" in meta and meta["bytes"] != len(data)):
            raise ArchiveIntegrityError(f"archived evidence for {url} fails its hash check (sha256 / bytes / url): "
                                        "refusing to use or overwrite it")
        return data if int(meta.get("status", 0)) == 200 else None

    def get(self, url: str) -> Optional[bytes]:
        """Verified bytes (archived or freshly fetched), or None if the source answered non-200 (recorded)."""
        data = self.cached(url)
        if data is not None:
            return data
        body_p, meta_p = self._paths(url)
        if meta_p.is_file():                                   # a recorded non-200 answer: not retried silently
            return None
        if self.offline or self.http_get is None:
            raise LookupError(f"not archived and offline: {url}")
        if self._last is not None:
            wait = MIN_INTERVAL_S - (self.clock() - self._last)
            if wait > 0:
                self.sleep(wait)
        attempt = 0
        while True:
            status, body, headers, final_url = self.http_get(url)
            self._last = self.clock()
            self.requests += 1
            if status in RETRY_STATUSES and attempt < MAX_RETRIES:
                ra = headers.get("retry-after")
                wait = float(ra) if ra and str(ra).isdigit() else BACKOFF_S[attempt]
                if self.log:
                    self.log(f"[identity] HTTP {status} {url}: backing off {wait:.0f}s (retry {attempt + 1}/{MAX_RETRIES})")
                self.sleep(wait)
                attempt += 1
                continue
            break
        if status == 403 or status in RETRY_STATUSES:
            raise RuntimeError(f"HTTP {status} from {url}: stopping (fair access / availability); re-run later to resume")
        validation: Optional[Dict[str, Any]] = None
        vattempt = 0
        while status == 200:
            tc = {"true": True, "false": False}.get(str(headers.get("x-transport-complete", "")).lower())
            try:
                validation = validate_response(url, body, headers.get("content-type"), self.expected_forms.get(url), tc)
                break
            except ResponseValidationError as e:
                if not e.retryable or vattempt >= MAX_RETRIES:
                    raise
                if self.log:
                    self.log(f"[identity] {e} -> retry {vattempt + 1}/{MAX_RETRIES} after {BACKOFF_S[vattempt]:.0f}s")
                self.sleep(BACKOFF_S[vattempt])
                vattempt += 1
                status, body, headers, final_url = self.http_get(url)
                self._last = self.clock()
                self.requests += 1
        if status == 403 or status in RETRY_STATUSES:
            raise RuntimeError(f"HTTP {status} from {url} on a validation retry: stopping; re-run later to resume")
        tmp = body_p.with_name(body_p.name + ".tmp")
        tmp.write_bytes(body)
        os.replace(tmp, body_p)
        meta = {"url": url, "final_url": final_url, "status": status, "retrieved_at_utc": datetime.now(UTC).isoformat(),
                "sha256": _sha(body), "bytes": len(body), "content_type": headers.get("content-type"),
                "evidence_version": EVIDENCE_VERSION}
        if validation is not None:
            meta["validation"] = validation
        src = self.source_items.get(url)
        if src:
            meta["source_item"] = {k: src.get(k) for k in ("symbol", "category", "cik", "accessionNumber", "document")}
        meta_p.write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")   # written last
        if self.log:
            self.log(f"[identity] GET {status} {len(body):>9} B  {url}  (requests this run: {self.requests})")
        return body if status == 200 else None

    def index(self) -> List[Dict[str, Any]]:
        return [json.loads(p.read_text(encoding="utf-8")) for p in sorted((self.root / "raw").glob("*.meta.json"))]


class ArchiveIntegrityError(RuntimeError):
    """An archived record whose bytes no longer match its metadata; it is reported, never re-fetched or overwritten."""


class ResponseValidationError(RuntimeError):
    """A 200 answer whose body is not the document its URL promises; it is never archived. ``retryable``: the failure
    can be transient (truncation, transport length mismatch, rate-limit page), so the URL may be fetched again."""

    def __init__(self, msg: str, retryable: bool = False) -> None:
        super().__init__(msg)
        self.retryable = retryable


KIND_EXCHANGE_DIRECTORY = "EXCHANGE_DIRECTORY"
KIND_SEC_JSON = "SEC_JSON"
KIND_SEC_XML = "SEC_XML"
KIND_SEC_HTML = "SEC_FILING_DOCUMENT_HTML"
KIND_SEC_TEXT = "SEC_FILING_DOCUMENT_TEXT"
KIND_UNKNOWN = "UNKNOWN"
_ERROR_PAGE_MARKERS = (b"request rate threshold exceeded", b"undeclared automated tool", b"page not found",
                       b"access denied", b"404 not found", b"403 forbidden", b"your request has been blocked")
_DIRECTORY_LISTING = re.compile(rb"<title>\s*(index of /|edgar filing index|directory listing)", re.I)
# expected form families by supplemental-manifest category (from the accession / document metadata)
FORM_FAMILIES = {"8-A": ("8-A",), "DELISTING": ("25", "25-NSE", "15-12B", "15-12G", "15-15D")}


def expected_forms_for_item(item: Mapping[str, Any]) -> Optional[Tuple[str, ...]]:
    cat = str(item.get("category") or "").upper()
    if "8A" in cat.replace("-", ""):
        return FORM_FAMILIES["8-A"]
    if "DELISTING" in cat or "FORM25" in cat:
        return FORM_FAMILIES["DELISTING"]
    return None


def classify_url(url: str) -> str:
    name = url.rsplit("/", 1)[-1].lower()
    if url in DIRECTORY_URLS:
        return KIND_EXCHANGE_DIRECTORY
    if name.endswith(".json"):
        return KIND_SEC_JSON
    if name.endswith(".xml"):
        return KIND_SEC_XML
    if "sec.gov/archives/edgar/data/" in url.lower():
        if name.endswith((".htm", ".html")):
            return KIND_SEC_HTML
        if name.endswith(".txt"):
            return KIND_SEC_TEXT
    return KIND_UNKNOWN


def _edgar_type(body: bytes) -> Optional[str]:
    m = re.search(rb"<TYPE>\s*([^\r\n<]+)", body[:4096])
    return m.group(1).decode("ascii", "replace").strip() if m else None


def validate_response(url: str, body: bytes, content_type: Optional[str] = None,
                      expected_forms: Optional[Sequence[str]] = None,
                      transport_complete: Optional[bool] = None) -> Dict[str, Any]:
    """Type-aware validation of a 200 body; returns the checks passed or raises ResponseValidationError.

    Content type is recorded and cross-checked but never decisive on its own."""
    kind = classify_url(url)
    info: Dict[str, Any] = {"document_kind": kind, "content_type": content_type, "transport_complete": transport_complete,
                            "structural_warnings": []}

    def fail(why: str, retryable: bool = False) -> None:
        raise ResponseValidationError(f"invalid response body from {url} ({kind}): {why}; nothing archived", retryable)

    if transport_complete is False:
        fail("received byte count differs from the declared Content-Length: transport truncation", retryable=True)

    stripped = body.strip()
    if not stripped:
        fail("empty body")
    low_head = stripped[:20000].lower()
    if kind == KIND_UNKNOWN:
        fail("expected document format cannot be established from the URL; left unresolved")
    if kind != KIND_SEC_JSON and any(m in low_head for m in _ERROR_PAGE_MARKERS) and b"<document>" not in low_head[:64]:
        fail("SEC / server error page returned with HTTP 200", retryable=True)
    if kind == KIND_EXCHANGE_DIRECTORY:
        lines = [ln for ln in stripped.split(b"\n") if ln.strip()]
        if b"|" not in lines[0] or b"symbol" not in lines[0].lower():
            fail("exchange directory header missing")
        if not lines[-1].startswith(b"File Creation Time"):
            fail("exchange directory trailer (File Creation Time) missing: truncated")
        return info
    if kind == KIND_SEC_JSON:
        try:
            obj = json.loads(body)
        except ValueError as e:
            fail(f"not JSON: {e}")
        if not isinstance(obj, (dict, list)):
            fail("JSON is not an object or array")
        return info
    if kind == KIND_SEC_XML:
        try:
            ET.fromstring(body)
        except ET.ParseError as e:
            fail(f"not well-formed XML: {e}")
        return info
    # SEC filing documents (.htm / .html / .txt under /Archives/edgar/data/)
    if _DIRECTORY_LISTING.search(low_head):
        fail("EDGAR directory listing returned for a direct document URL")
    if stripped.startswith(b"<DOCUMENT>") or stripped.startswith(b"<SEC-DOCUMENT>"):
        closing = b"</SEC-DOCUMENT>" if stripped.startswith(b"<SEC-DOCUMENT>") else b"</DOCUMENT>"
        if closing not in stripped[-4096:]:
            fail(f"EDGAR wrapper not closed ({closing.decode()} missing): truncated", retryable=True)
        form = _edgar_type(stripped)
        if not form:
            fail("EDGAR wrapper without <TYPE>")
        info["edgar_type"] = form
        if expected_forms and not any(form.upper().startswith(f.upper()) for f in expected_forms):
            fail(f"document type {form!r} is not the expected {list(expected_forms)}")
        if kind == KIND_SEC_HTML and b"</html>" not in stripped[-8192:].lower():
            # The EDGAR container is closed (checked above), so the transfer is complete; a legacy HTML body without
            # </html> is a structural imperfection, accepted only with substantive, expected content.
            text_len = len(re.sub(rb"<[^>]+>|\s+", b"", stripped))
            if text_len < 500:
                fail("HTML body without </html> and without substantive content", retryable=True)
            info["structural_warnings"].append("HTML_CLOSING_TAG_MISSING_INSIDE_CLOSED_EDGAR_WRAPPER")
        return info
    if kind == KIND_SEC_HTML:
        if b"<html" not in low_head:
            fail("not an HTML document")
        if b"</html>" not in stripped[-8192:].lower():
            # no EDGAR wrapper to prove completeness: only a verified transport length plus the expected form statement
            # can establish that the missing closing tag is structural, not truncation
            if not (transport_complete is True and expected_forms
                    and any(re.search(rb"form\s+" + re.escape(f.lower().encode()) + rb"(?![\w-])", low_head) for f in expected_forms)):
                fail("HTML document not closed (</html> missing) and completeness not established", retryable=True)
            info["structural_warnings"].append("HTML_CLOSING_TAG_MISSING_TRANSPORT_VERIFIED")
        if expected_forms and not any(f.lower().encode() in low_head for f in expected_forms):
            fail(f"expected form {list(expected_forms)} not stated in the document")
        return info
    # plain-text filing document without an EDGAR wrapper
    if low_head.startswith((b"<!doctype html", b"<html")):
        fail("HTML page returned for a plain-text filing document")
    if b"\x00" in body:
        fail("binary content in a text document")
    sample = stripped[:20000]
    printable = sum(1 for b_ in sample if 32 <= b_ < 127 or b_ in (9, 10, 12, 13)) / max(len(sample), 1)
    if printable < 0.95 or len(stripped) < 200:
        fail("not a plausible plain-text filing (too short or not text)")
    if b"securities and exchange commission" not in low_head:
        fail("not recognisable as an SEC filing (no 'Securities and Exchange Commission' statement)")
    if expected_forms and not any(("form " + f).lower().encode() in low_head or f.lower().encode() in low_head
                                  for f in expected_forms):
        fail(f"expected form {list(expected_forms)} not stated in the document")
    if content_type and "html" in content_type.lower():
        info["content_type_note"] = "served as HTML; body validated as plain text"
    return info


def _validate_body(url: str, body: bytes) -> None:
    """Back-compatible wrapper (no expected form)."""
    validate_response(url, body)


def urllib_getter(user_agent: str) -> Callable[[str], Tuple[int, bytes, Dict[str, str], str]]:
    import urllib.error
    import urllib.request

    if not re.search(r"\S+@\S+\.\S+", user_agent or ""):
        raise ValueError("SEC_USER_AGENT must declare a contact, e.g. 'Organisation Name contact@example.org'")

    def get(url: str) -> Tuple[int, bytes, Dict[str, str], str]:
        req = urllib.request.Request(url, headers={"User-Agent": user_agent, "Accept-Encoding": "gzip"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                hdrs = {k.lower(): v for k, v in r.headers.items()}
                cl = hdrs.get("content-length")
                hdrs["x-transport-complete"] = "unknown" if not (cl and cl.isdigit()) else str(int(cl) == len(raw)).lower()
                hdrs["x-received-encoded-bytes"] = str(len(raw))
                body = raw
                if (hdrs.get("content-encoding") or "").lower() == "gzip":
                    try:
                        body = gzip.decompress(raw)
                    except (OSError, EOFError):
                        hdrs["x-transport-complete"] = "false"          # a cut gzip stream is a truncated transfer
                return r.status, body, hdrs, r.geturl()
        except urllib.error.HTTPError as e:
            return e.code, e.read() or b"", {k.lower(): v for k, v in (e.headers or {}).items()}, url
    return get


# ------------------------------------------------------------------------------------------------ parsing
_TITLE_LABELS = frozenset({
    "title of 12(b) security",
    "title of each class",
    "security 12b title",
    "security 12(b) title",
})
_SYMBOL_LABELS = frozenset({
    "trading symbol",
    "trading symbol(s)",
    "entity trading symbol",      # label variant of dei:TradingSymbol used on some FY2019 covers (e.g. AT&T)
    "entity stock trading symbol",  # label variant used on Thermo Fisher covers (FY2019-FY2024)
})
_EXCHANGE_LABELS = frozenset({
    "security exchange name",
    "name of exchange on which security is registered",
    "name of each exchange on which registered",
})
_REGISTRANT_LABELS = frozenset({
    "entity registrant name",
})


class _TableParser(HTMLParser):
    """HTML table extractor using explicit stacks for nested tables, colspan alignment, nested tags, and whitespace."""

    def __init__(self) -> None:
        super().__init__()
        self.tables: List[List[List[str]]] = []
        self.rows: List[List[str]] = []
        self._tbl_stack: List[List[List[str]]] = []
        self._row_stack: List[Tuple[List[str], Optional[List[List[str]]]]] = []
        self._cell: Optional[List[str]] = None
        self._colspan: int = 1

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        t = tag.lower()
        if t == "table":
            self._tbl_stack.append([])
        elif t == "tr":
            cur_tbl = self._tbl_stack[-1] if self._tbl_stack else None
            self._row_stack.append(([], cur_tbl))
        elif t in ("td", "th") and self._row_stack:
            self._cell = []
            self._colspan = 1
            for k, v in attrs:
                if k.lower() == "colspan" and str(v).isdigit():
                    self._colspan = max(1, int(v))

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("td", "th") and self._row_stack and self._cell is not None:
            cur_row = self._row_stack[-1][0]
            cur_row.append(" ".join("".join(self._cell).split()))
            for _ in range(self._colspan - 1):
                cur_row.append("")
            self._cell = None
        elif t == "tr" and self._row_stack:
            cur_row, owner_tbl = self._row_stack.pop()
            self.rows.append(cur_row)
            if owner_tbl is not None:
                owner_tbl.append(cur_row)
        elif t == "table" and self._tbl_stack:
            finished = self._tbl_stack.pop()
            # Keep only top-level report tables (nested tables append their own rows already or are footnote blocks)
            if not self._tbl_stack and finished:
                self.tables.append(finished)

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)


def _norm_label(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().rstrip(":").lower())


def _is_axis_heading(label: str, vals: Sequence[str]) -> bool:
    if any(v for v in vals):
        return False
    low = label.lower()
    if low in ("entity information [line items]", "document and entity information [line items]",
               "entity listings [line items]", "cover page."):
        return False
    return bool(low)


def _axis_tokens(section_name: str) -> Tuple[str, ...]:
    if not section_name:
        return ()
    parts = [re.sub(r"\s*\[(member|domain)\]\s*", "", p.strip().lower()).strip()
             for p in section_name.split("|")]
    return tuple(p for p in parts if p)


def parse_cover_records(html: bytes) -> Dict[str, Any]:
    """Order-independent DEI cover parser returning registrants, raw paired securities, and missing-field diagnostics."""
    p = _TableParser()
    p.feed(html.decode("utf-8", errors="replace"))

    registrants: List[str] = []
    securities: List[Dict[str, Optional[str]]] = []
    tables = p.tables or ([p.rows] if p.rows else [])

    for tbl in tables:
        # Ignore EDGAR authRefData tooltip definition tables
        if any(len(r) >= 2 and _norm_label(r[0]) in ("name", "namespace prefix", "data type") for r in tbl[:4]):
            continue

        title_rows: List[List[str]] = []
        sym_rows: List[List[str]] = []
        exch_rows: List[List[str]] = []
        seq: List[Tuple[str, List[str], str]] = []
        section = ""

        for r in tbl:
            if not r or not r[0].strip():
                continue
            lbl = _norm_label(r[0])
            vals = [v.strip() for v in r[1:]]
            if lbl in _REGISTRANT_LABELS:
                for v in vals:
                    if v and v not in registrants:
                        registrants.append(v)
            elif lbl in _TITLE_LABELS:
                title_rows.append(vals)
                seq.append(("title", vals, section))
            elif lbl in _SYMBOL_LABELS:
                sym_rows.append(vals)
                seq.append(("symbol", vals, section))
            elif lbl in _EXCHANGE_LABELS:
                exch_rows.append(vals)
                seq.append(("exchange", vals, section))
            elif _is_axis_heading(r[0].strip(), vals):
                section = r[0].strip()

        if not seq:
            continue

        # Case A: wide multi-column DEI table (1 row per DEI concept, multiple columns for classes/notes)
        multi_col = any(sum(1 for v in vs if v) > 1 or len(vs) > 1 for _, vs, _ in seq)
        if len(title_rows) <= 1 and len(sym_rows) <= 1 and len(exch_rows) <= 1 and multi_col:
            t_vals = title_rows[0] if title_rows else []
            s_vals = sym_rows[0] if sym_rows else []
            e_vals = exch_rows[0] if exch_rows else []
            m = max(len(t_vals), len(s_vals), len(e_vals))
            for i in range(m):
                tv = t_vals[i] if i < len(t_vals) else ""
                sv = s_vals[i] if i < len(s_vals) else ""
                ev = e_vals[i] if i < len(e_vals) else ""
                if tv or sv or ev:
                    securities.append({
                        "title": tv or None,
                        "symbol": sv or None,
                        "exchange": ev or None,
                        "section": None,
                    })
            continue

        # Case B: vertical / section-oriented DEI table (values may appear in any row order; notes may precede/follow equity)
        blocks: List[Dict[str, Optional[str]]] = []
        cur: Dict[str, Optional[str]] = {}
        cur_sec: Optional[str] = None
        for kind, vals, sec in seq:
            val = next((v for v in vals if v), None)
            if cur and ((sec and cur_sec and sec != cur_sec) or (kind in cur and cur.get(kind) != val)):
                blocks.append(cur)
                cur = {}
            cur_sec = sec or cur_sec
            if val is not None:
                cur[kind] = val
            if sec and "section" not in cur:
                cur["section"] = sec
        if cur:
            blocks.append(cur)

        # Link separate exchange-axis sections (e.g. "NEW YORK STOCK EXCHANGE, INC. | Common Stock") strictly via matching XBRL axis member tokens
        exch_by_token: Dict[str, str] = {}
        for b in blocks:
            if b.get("exchange") and not b.get("title") and not b.get("symbol"):
                for tok in _axis_tokens(b.get("section") or ""):
                    if tok not in ("new york stock exchange, inc.", "the nasdaq stock market llc", "nasdaq"):
                        exch_by_token.setdefault(tok, str(b["exchange"]))

        for b in blocks:
            if not b.get("title") and not b.get("symbol"):
                # Pure exchange-axis footer block used for cross-axis lookup only if matched above; keep if unmatched so nothing is lost
                if b.get("exchange") and not any(tok in exch_by_token for tok in _axis_tokens(b.get("section") or "")):
                    securities.append({
                        "title": None,
                        "symbol": None,
                        "exchange": b.get("exchange"),
                        "section": b.get("section"),
                    })
                continue
            exch = b.get("exchange")
            if exch is None and b.get("section"):
                for tok in _axis_tokens(str(b["section"])):
                    if tok in exch_by_token:
                        exch = exch_by_token[tok]
                        break
            securities.append({
                "title": b.get("title"),
                "symbol": b.get("symbol"),
                "exchange": exch,
                "section": b.get("section"),
            })

    return {"registrants": registrants, "securities": securities}


def parse_cover(html: bytes) -> Dict[str, Any]:
    """XBRL cover report (R file) -> normalized DEI field lists plus aligned ``securities`` records."""
    parsed = parse_cover_records(html)
    recs = parsed["securities"]
    out: Dict[str, Any] = {
        "securities": recs,
        "trading symbol": [r["symbol"] or "" for r in recs],
        "security exchange name": [r["exchange"] or "" for r in recs],
        "title of 12(b) security": [r["title"] or "" for r in recs],
        "entity registrant name": parsed["registrants"],
    }
    return out


def cover_report_file(filing_summary_xml: bytes) -> Optional[str]:
    """Identify the XBRL cover / Document & Entity Information HTML filename from FilingSummary.xml metadata."""
    root = ET.fromstring(filing_summary_xml)
    reports = list(root.iter("Report"))
    exclude_tokens = ("uncategorized", "audit information", "auditor information", "parenthetical", "statements")

    def _matches_dei(rep: ET.Element) -> bool:
        fn = (rep.findtext("HtmlFileName") or "").strip()
        if not fn.lower().endswith((".htm", ".html")) or fn.lower() == "r9999.htm":
            return False
        sn = (rep.findtext("ShortName") or "").strip().lower()
        ln = (rep.findtext("LongName") or "").strip().lower()
        role = (rep.findtext("Role") or "").strip().lower()
        if any(tok in sn or tok in ln for tok in exclude_tokens):
            return False
        words = set(re.findall(r"[a-z0-9]+", f"{sn} {ln}"))
        return (
            "cover" in words
            or "cover" in sn
            or {"document", "entity", "information"}.issubset(words)
            or "documententityinformation" in role
            or "documentandentityinformation" in role
        )

    # First pass: MenuCategory explicitly tagged Cover
    for rep in reports:
        if (rep.findtext("MenuCategory") or "").strip().lower() == "cover" and _matches_dei(rep):
            return (rep.findtext("HtmlFileName") or "").strip()
    # Second pass: metadata match when MenuCategory is absent (e.g. minimal XML fixtures)
    for rep in reports:
        if not (rep.findtext("MenuCategory") or "").strip() and _matches_dei(rep):
            return (rep.findtext("HtmlFileName") or "").strip()
    return None


def submissions_filings(sub: Mapping[str, Any], extra: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for block in [sub.get("filings", {}).get("recent", {})] + list(extra):
        n = len(block.get("form") or [])
        for i in range(n):
            out.append({k: (block.get(k) or [None] * n)[i] for k in ("accessionNumber", "filingDate", "form", "reportDate",
                                                                     "primaryDocument")})
    return sorted(out, key=lambda f: (f["filingDate"] or "", f["accessionNumber"] or ""))


def select_filings(filings: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    d = lambda f: date.fromisoformat(f["filingDate"])
    per = [f for f in filings if f["form"] in PERIODIC_FORMS]
    pre = [f for f in per if PRE_BOUNDARY_FROM <= d(f) <= BOUNDARY]
    post = [f for f in per if d(f) > BOUNDARY]
    annual = [f for f in filings if f["form"] in ANNUAL_FORMS and BOUNDARY < d(f) <= WINDOW_END]
    return {"pre": pre[-1] if pre else None, "post": post[0] if post else None, "annual": annual,
            "delistings": [f for f in filings if f["form"] in DELISTING_FORMS],
            "registrations": [f for f in filings if f["form"] in REGISTRATION_FORMS]}


def parse_directories(nasdaq_txt: Optional[bytes], other_txt: Optional[bytes]) -> Dict[str, Dict[str, str]]:
    out: Dict[str, Dict[str, str]] = {}
    if nasdaq_txt:
        lines = nasdaq_txt.decode("utf-8", errors="replace").splitlines()
        hdr = lines[0].split("|")
        for ln in lines[1:]:
            v = dict(zip(hdr, ln.split("|")))
            if v.get("Symbol") and not ln.startswith("File Creation Time"):
                out[v["Symbol"]] = {"mic": "XNAS", "name": v.get("Security Name", ""), "etf": v.get("ETF", ""),
                                    "test_issue": v.get("Test Issue", "")}
    if other_txt:
        lines = other_txt.decode("utf-8", errors="replace").splitlines()
        hdr = lines[0].split("|")
        for ln in lines[1:]:
            v = dict(zip(hdr, ln.split("|")))
            sym = v.get("ACT Symbol") or v.get("NASDAQ Symbol")
            if sym and not ln.startswith("File Creation Time"):
                out[sym] = {"mic": OTHERLISTED_CODE_TO_MIC.get(v.get("Exchange", ""), v.get("Exchange", "")),
                            "name": v.get("Security Name", ""), "etf": v.get("ETF", ""), "test_issue": v.get("Test Issue", "")}
    return out


# ------------------------------------------------------------------------------------------------ collection
def _acc(f: Mapping[str, Any]) -> str:
    return str(f["accessionNumber"]).replace("-", "")


def collect(*, archive: EvidenceArchive, symbols: Sequence[str], exchange_directories: bool = True) -> Dict[str, Any]:
    """Fetch (or reuse) every evidence item needed by ``adjudicate``; resumable. ``exchange_directories=False``
    collects SEC evidence only (the exchange directory snapshot is a separate, later step)."""
    status: Dict[str, Any] = {}
    tick = archive.get(SEC_TICKERS_URL)
    lookup = json.loads(tick) if tick else {"fields": [], "data": []}
    rows = [dict(zip(lookup["fields"], r)) for r in lookup["data"]]
    if exchange_directories:
        for u in DIRECTORY_URLS:
            archive.get(u)
    for sym in symbols:
        hits = [r for r in rows if str(r.get("ticker", "")).upper() == sym]
        if len(hits) != 1:
            status[sym] = {"stage": "CIK_LOOKUP", "error": f"{len(hits)} lookup rows"}
            continue
        cik = int(hits[0]["cik"])
        sub_b = archive.get(SEC_SUBMISSIONS_URL.format(cik=cik))
        if sub_b is None:
            status[sym] = {"stage": "SUBMISSIONS", "error": "not available"}
            continue
        sub = json.loads(sub_b)
        extra = []
        for fobj in sub.get("filings", {}).get("files") or []:
            b = archive.get(SEC_SUBMISSIONS_FILE_URL.format(name=fobj["name"]))
            if b:
                extra.append(json.loads(b))
        sel = select_filings(submissions_filings(sub, extra))
        for f in [x for x in [sel["pre"], sel["post"]] + sel["annual"] if x]:
            fs = archive.get(SEC_ARCHIVE_URL.format(cik=cik, acc=_acc(f), file="FilingSummary.xml"))
            rf = cover_report_file(fs) if fs else None
            if rf:
                archive.get(SEC_ARCHIVE_URL.format(cik=cik, acc=_acc(f), file=rf))
        status[sym] = {"stage": "DONE", "cik": cik}
    return {"symbols": status, "requests_made_this_run": archive.requests}


# ------------------------------------------------------------------------------------------------ adjudication
def _cover_for(archive: EvidenceArchive, cik: int, f: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    if not f:
        return None
    fs = archive.cached(SEC_ARCHIVE_URL.format(cik=cik, acc=_acc(f), file="FilingSummary.xml"))
    rf = cover_report_file(fs) if fs else None
    html = archive.cached(SEC_ARCHIVE_URL.format(cik=cik, acc=_acc(f), file=rf)) if rf else None
    if html is None:
        return {"filing": dict(f), "filing_accession": f.get("accessionNumber"), "cover_file": rf, "cover": None}
    c = parse_cover(html)
    recs = c.get("securities") or []
    return {
        "filing": dict(f),
        "filing_accession": f.get("accessionNumber"),
        "cover_file": rf,
        "cover_sha256": _sha(html),
        "securities": recs,
        "trading_symbols": c.get("trading symbol", []),
        "exchanges": c.get("security exchange name", []),
        "titles": c.get("title of 12(b) security", []),
        "registrant": (c.get("entity registrant name") or [None])[0],
    }


def _matching_cover_records(cov: Mapping[str, Any], sym: str) -> List[Dict[str, Optional[str]]]:
    recs = cov.get("securities")
    if isinstance(recs, list) and recs:
        hits = [r for r in recs if (r.get("symbol") or "").strip().upper() == sym]
        if not hits:
            return []
        # a class registered on several exchanges is printed as one symbol row plus continuation rows that repeat the
        # title with an empty symbol (e.g. 3M FY2025: "MMM | CHX" then " | NYSE"): those rows belong to the same class
        titles = {str(r.get("title") or "").strip().lower() for r in hits if r.get("title")}
        hits = hits + [{**r, "symbol": sym} for r in recs
                       if not (r.get("symbol") or "").strip() and str(r.get("title") or "").strip().lower() in titles]
        # Prefer records with an equity title when an issuer shares a symbol between common equity and notes
        eq_hits = [r for r in hits if r.get("title") and any(k in str(r["title"]).lower() for k in CLASS_OK)]
        if eq_hits:
            return eq_hits
        complete_hits = [r for r in hits if r.get("title") or r.get("exchange")]
        return complete_hits or hits
    syms = [s.strip().upper() for s in (cov.get("trading_symbols") or [])]
    if sym not in syms:
        return []
    i = syms.index(sym)
    exs = cov.get("exchanges") or []
    tls = cov.get("titles") or []
    return [{
        "symbol": syms[i],
        "exchange": exs[i] if i < len(exs) else (exs[0] if exs else None),
        "title": tls[i] if i < len(tls) else None,
    }]


def _states(cov: Optional[Mapping[str, Any]], sym: str, mic: str) -> Tuple[bool, str]:
    if not cov or cov.get("trading_symbols") is None:
        return False, "cover page not available"
    hits = _matching_cover_records(cov, sym)
    if not hits:
        syms = [s.strip().upper() for s in cov["trading_symbols"] if s and s.strip()]
        return False, f"ticker not on cover (symbols {syms})"
    # The class may be registered on several exchanges (one cover row each, e.g. NYSE + NYSE Chicago): the check
    # passes when any equity row for the ticker names the expected exchange; missing exchange != mismatch.
    named = [(r.get("exchange") or "").strip().lower() for r in hits]
    if not any(named):
        return False, "missing exchange field on cover"
    if not any(any(n in ex for n in EXCHANGE_NAMES.get(mic, ())) for ex in named if ex):
        return False, f"exchange on cover {next(ex for ex in named if ex)!r} is not {mic}"
    return True, "ok"


def adjudicate_symbol(*, archive: EvidenceArchive, sym: str, master: Optional[Any], lookup_rows: Sequence[Mapping[str, Any]],
                      directory: Mapping[str, Mapping[str, str]]) -> Dict[str, Any]:
    checks: Dict[str, Dict[str, Any]] = {}
    mic = getattr(master, "exchange_mic", None)
    hits = [r for r in lookup_rows if str(r.get("ticker", "")).upper() == sym]
    res: Dict[str, Any] = {"symbol": sym, "master_instrument_id": getattr(master, "instrument_id", None), "master_mic": mic}
    if len(hits) != 1:
        checks["ISSUER_CIK"] = {"ok": False, "detail": f"{len(hits)} CIK lookup rows"}
        return {**res, "status": "UNVERIFIED", "checks": checks, "failed": ["ISSUER_CIK"]}
    cik = int(hits[0]["cik"])
    sub_b = archive.cached(SEC_SUBMISSIONS_URL.format(cik=cik))
    sub = json.loads(sub_b) if sub_b else {}
    extra = [json.loads(b) for fobj in (sub.get("filings", {}).get("files") or [])
             if (b := archive.cached(SEC_SUBMISSIONS_FILE_URL.format(name=fobj["name"]))) is not None]
    sel = select_filings(submissions_filings(sub, extra)) if sub else {"pre": None, "post": None, "annual": [], "delistings": [], "registrations": []}
    res.update({"cik": cik, "issuer_name": sub.get("name"), "former_names": sub.get("formerNames"),
                "submissions_tickers": sub.get("tickers"), "submissions_exchanges": sub.get("exchanges")})
    checks["ISSUER_CIK"] = {"ok": bool(sub) and sym in [t.upper() for t in (sub.get("tickers") or [])], "cik": cik}
    pre, post = _cover_for(archive, cik, sel["pre"]), _cover_for(archive, cik, sel["post"])
    ok, why = _states(pre, sym, str(mic))
    checks["BOUNDARY_PRE"] = {"ok": ok, "detail": why, "evidence": pre}
    ok, why = _states(post, sym, str(mic))
    checks["BOUNDARY_POST"] = {"ok": ok, "detail": why, "evidence": post}
    lo = (sel["pre"] or {}).get("filingDate") or "0000"
    hi = (sel["post"] or {}).get("filingDate") or "9999"
    between = [f for f in sel["delistings"] if lo <= f["filingDate"] <= hi]
    checks["NO_DELISTING"] = {"ok": not between, "delisting_filings_between": between,
                              "delisting_filings_all": sel["delistings"]}
    annual = [_cover_for(archive, cik, f) for f in sel["annual"]]
    gaps = [(a["filing"]["filingDate"], _states(a, sym, str(mic))[1]) for a in annual if not _states(a, sym, str(mic))[0]]
    checks["CONTINUITY"] = {"ok": bool(annual) and not gaps, "annual_reports": len(annual), "transitions_or_gaps": gaps,
                            "annual_years": [a["filing"]["filingDate"][:4] for a in annual]}
    titles: List[str] = []
    for a in [pre, post] + annual:
        if a and a.get("trading_symbols"):
            for rec in _matching_cover_records(a, sym):
                if rec.get("title"):
                    titles.append(str(rec["title"]))
    checks["SECURITY_CLASS"] = {"ok": bool(titles) and all(any(k in t.lower() for k in CLASS_OK) for t in titles),
                                "titles": sorted(set(titles))}
    dirent = directory.get(sym)
    checks["CURRENT_LISTING"] = {"ok": bool(dirent) and dirent.get("mic") == mic and dirent.get("test_issue") != "Y",
                                 "directory_entry": dirent}
    checks["MASTER_MIC"] = {"ok": mic in EXCHANGE_NAMES, "master_mic": mic}
    failed = [k for k, v in checks.items() if not v["ok"]]
    regs = sel["registrations"]
    return {**res, "status": "VERIFIED" if not failed else "UNVERIFIED", "failed": failed, "checks": checks,
            "listing_date": "UNKNOWN (not required: active on 2019-12-31 is evidenced by the boundary checks)",
            "registration_filings": regs,
            "point_in_time_inclusion": "FROM_2020-01-01" if not failed else "UNDETERMINED"}


def adjudicate(*, archive: EvidenceArchive, symbols: Sequence[str], security_master: Any) -> Dict[str, Any]:
    tick = archive.cached(SEC_TICKERS_URL)
    lookup = json.loads(tick) if tick else {"fields": [], "data": []}
    rows = [dict(zip(lookup["fields"], r)) for r in lookup["data"]]
    directory = parse_directories(archive.cached(DIRECTORY_URLS[0]), archive.cached(DIRECTORY_URLS[1]))
    by_t = {s.current_ticker.upper(): s for s in security_master.securities.values()}
    out = {s: adjudicate_symbol(archive=archive, sym=s, master=by_t.get(s), lookup_rows=rows, directory=directory)
           for s in symbols}
    return {"evidence_version": EVIDENCE_VERSION, "generated_at_utc": datetime.now(UTC).isoformat(),
            "lookup_sha256": _sha(tick) if tick else None, "directory_entries": len(directory),
            "counts": {k: sum(1 for v in out.values() if v["status"] == k) for k in ("VERIFIED", "UNVERIFIED")},
            "securities": out}


def render_report(adj: Mapping[str, Any]) -> str:
    L = ["# Security identity adjudication", "", f"`{adj['evidence_version']}` generated {adj['generated_at_utc']}. "
         f"VERIFIED {adj['counts']['VERIFIED']}, UNVERIFIED {adj['counts']['UNVERIFIED']}. A security is VERIFIED only "
         "if every check passes; SEC lookup data alone never verifies a listing.", "",
         "| Symbol | CIK | Status | Failed checks | Pre-boundary filing | Post-boundary filing | Annual reports | Delistings |",
         "|---|---|---|---|---|---|---|---|"]
    for s, v in adj["securities"].items():
        c = v["checks"]
        f = lambda k: ((c.get(k) or {}).get("evidence") or {}).get("filing", {}) if c.get(k) else {}
        L.append(f"| {s} | {v.get('cik')} | **{v['status']}** | {', '.join(v['failed']) or '-'} | "
                 f"{f('BOUNDARY_PRE').get('form', '')} {f('BOUNDARY_PRE').get('filingDate', '')} | "
                 f"{f('BOUNDARY_POST').get('form', '')} {f('BOUNDARY_POST').get('filingDate', '')} | "
                 f"{(c.get('CONTINUITY') or {}).get('annual_reports', 0)} | "
                 f"{len((c.get('NO_DELISTING') or {}).get('delisting_filings_all') or [])} |")
    return "\n".join(L) + "\n"


def pilot_manifest(cohorts: Sequence[str]) -> Dict[str, Any]:
    """The approved pilot securities: ``pilot_sip.PILOT_COHORTS`` (cohort 2 cross-checked against its on-disk
    pilot_cohort.json when present)."""
    from .pilot_sip import PILOT_COHORTS

    members: List[Dict[str, str]] = []
    for c in cohorts:
        for sym in PILOT_COHORTS[c].symbols:
            members.append({"symbol": sym.upper(), "cohort": c})
    syms = [m["symbol"] for m in members]
    if len(set(syms)) != len(syms):
        raise ValueError("duplicate symbols across cohorts")
    on_disk = Path("pilot_sip_cohort2_v1") / "pilot_cohort.json"
    check = None
    if "cohort2" in cohorts and on_disk.is_file():
        disk = [s.upper() for s in json.loads(on_disk.read_text(encoding="utf-8"))["symbols"]]
        check = {"file": on_disk.as_posix(), "sha256": _sha(on_disk.read_bytes()),
                 "matches_code_manifest": disk == [m["symbol"] for m in members if m["cohort"] == "cohort2"]}
    return {"source": "ml_data.pipeline.pilot_sip.PILOT_COHORTS", "cohorts": list(cohorts), "members": members,
            "cohort2_on_disk_check": check, "content_sha256": _sha(json.dumps(members, sort_keys=True).encode())}


def plan(*, archive: EvidenceArchive, manifest: Mapping[str, Any], security_master: Any,
         exchange_directories: bool) -> Dict[str, Any]:
    """Offline dry-run: what is archived, what is missing, request bounds. Never fetches."""
    by_t = {s.current_ticker.upper(): s for s in security_master.securities.values()}
    tick = archive.cached(SEC_TICKERS_URL)
    rows = []
    if tick:
        lk = json.loads(tick)
        rows = [dict(zip(lk["fields"], r)) for r in lk["data"]]
    out, need_sub, need_fil = [], 0, 0
    for m in manifest["members"]:
        sym = m["symbol"]
        sec = by_t.get(sym)
        hits = [r for r in rows if str(r.get("ticker", "")).upper() == sym]
        if not tick:
            cik_status, cik = "NOT_YET_RETRIEVED (lookup file not archived)", None
        elif len(hits) == 1:
            cik_status, cik = "LOOKUP_ASSOCIATION_ONLY (not identity proof)", int(hits[0]["cik"])
        else:
            cik_status, cik = f"UNRESOLVED ({len(hits)} lookup rows)", None
        sub_cached = cik is not None and archive.cached(SEC_SUBMISSIONS_URL.format(cik=cik)) is not None
        need_sub += 0 if sub_cached else 1
        need_fil += MAX_FILINGS_PER_ISSUER * 2
        out.append({"symbol": sym, "cohort": m["cohort"], "exchange_mic": getattr(sec, "exchange_mic", None),
                    "instrument_id": getattr(sec, "instrument_id", None),
                    "security_type": str(getattr(getattr(sec, "security_type", None), "value", None)),
                    "master_source_verified": getattr(sec, "source_verified", None),
                    "master_identity_status": getattr(sec, "identity_status", None),
                    "cik": cik, "cik_status": cik_status, "submissions_archived": sub_cached,
                    "evidence_still_required": ["CIK lookup association", "issuer submissions (+ older filing index files)",
                                                "pre-boundary periodic report cover page (filed 2019-06-15..2019-12-31)",
                                                "first post-boundary periodic report cover page",
                                                "annual report cover pages filed 2020-01-01..2026-11-27",
                                                "Form 8-A / 25 / 25-NSE / 15-12B filing metadata"]
                                               + (["exchange directory snapshot"] if exchange_directories else
                                                  ["exchange directory snapshot (separate later step)"])})
    archived = archive.index()
    fixed = (0 if tick else 1) + (0 if not exchange_directories else
                                  sum(1 for u in DIRECTORY_URLS if archive.cached(u) is None))
    return {"output_dir": archive.root.as_posix(), "fresh": not archived, "archived_items": len(archived),
            "manifest": {k: v for k, v in manifest.items() if k != "members"}, "securities": out,
            "unresolved_cik": [x["symbol"] for x in out if x["cik"] is None],
            "request_estimate": {
                "fixed": fixed, "submissions": need_sub,
                "older_filing_index_files": "0..~2 per issuer, known only after submissions are read",
                "filing_summary_and_cover_page_upper_bound": need_fil,
                "upper_bound_excluding_older_index_files": fixed + need_sub + need_fil,
                "rate": f"<= {1 / MIN_INTERVAL_S:.0f} requests/second",
                "minimum_wall_time_minutes_at_upper_bound": round((fixed + need_sub + need_fil) * MIN_INTERVAL_S / 60, 1)},
            "required_environment": {"SEC_USER_AGENT": "declared requester, e.g. '<Organisation> <contact-email>'",
                                     "PYTHONDONTWRITEBYTECODE": "1 (optional)"},
            "resume": "re-run the same command: archived items are hash-verified and never re-requested; a corrupted "
                      "archive item stops the run instead of being overwritten"}


def collect_urls(*, archive: EvidenceArchive, urls: Sequence[str],
                 items: Optional[Sequence[Mapping[str, Any]]] = None) -> Dict[str, Any]:
    """Resumable hash-archived retrieval for explicit supplemental SEC or exchange URLs. ``items`` (manifest entries)
    give each URL its expected form family and source accession / document for validation and provenance."""
    for it in items or []:
        u = str(it["url"])
        ef = expected_forms_for_item(it)
        if ef:
            archive.expected_forms[u] = ef
        archive.source_items[u] = dict(it)
    results = []
    for u in urls:
        _, meta_p = archive._paths(u)
        before = archive.requests
        reused = meta_p.is_file()
        state, err = None, None
        try:
            body = archive.get(u)                       # archived records are hash-verified; never re-downloaded
        except ResponseValidationError as e:            # isolate: record and continue with independent URLs
            body, state, err = None, "FAILED_VALIDATION", str(e)
        except ArchiveIntegrityError as e:               # tampered / damaged record: left in place for review
            body, state, err = None, "FAILED_ARCHIVE_INTEGRITY", str(e)
        meta = json.loads(meta_p.read_text(encoding="utf-8")) if meta_p.is_file() else {}
        if state is None:
            if body is None:
                state = f"FAILED_HTTP_{meta.get('status')}" if meta else "FAILED"
            elif reused:
                try:                                    # re-validate archived content with the current rules
                    validate_response(u, body, meta.get("content_type"), archive.expected_forms.get(u))
                    state = "REUSED_VERIFIED"
                except ResponseValidationError as e:
                    state, err = "FAILED_REVALIDATION", str(e)
            else:
                state = "ARCHIVED_THIS_RUN"
        results.append({"url": u, "ok": state in ("REUSED_VERIFIED", "ARCHIVED_THIS_RUN"), "state": state, "error": err,
                        "attempt_requests": archive.requests - before, "status": meta.get("status"),
                        "sha256": meta.get("sha256"), "bytes": meta.get("bytes"),
                        "retrieved_at_utc": meta.get("retrieved_at_utc"),
                        "structural_warnings": (meta.get("validation") or {}).get("structural_warnings") or []})
    from collections import Counter as _C

    return {"items": results, "requests_made_this_run": archive.requests,
            "state_counts": dict(_C(r["state"] for r in results)),
            "unresolved": [r["url"] for r in results if not r["ok"]]}


def collect_cik_history(*, archive: EvidenceArchive, ciks: Sequence[int]) -> Dict[str, Any]:
    """Resumable hash-archived collection of submissions (+ overflow + periodic covers) by explicit predecessor CIK."""
    out: Dict[str, Any] = {}
    for cik in ciks:
        sub_b = archive.get(SEC_SUBMISSIONS_URL.format(cik=int(cik)))
        if sub_b is None:
            out[f"{int(cik):010d}"] = {"stage": "SUBMISSIONS", "error": "not available"}
            continue
        sub = json.loads(sub_b)
        extra = []
        for fobj in sub.get("filings", {}).get("files") or []:
            b = archive.get(SEC_SUBMISSIONS_FILE_URL.format(name=fobj["name"]))
            if b:
                extra.append(json.loads(b))
        sel = select_filings(submissions_filings(sub, extra))
        covers = []
        for f in [x for x in [sel["pre"], sel["post"]] + sel["annual"] if x]:
            fs = archive.get(SEC_ARCHIVE_URL.format(cik=int(cik), acc=_acc(f), file="FilingSummary.xml"))
            rf = cover_report_file(fs) if fs else None
            if rf:
                archive.get(SEC_ARCHIVE_URL.format(cik=int(cik), acc=_acc(f), file=rf))
            covers.append({"accessionNumber": f["accessionNumber"], "form": f["form"],
                           "filingDate": f["filingDate"], "cover_file": rf})
        out[f"{int(cik):010d}"] = {"stage": "DONE", "name": sub.get("name"), "covers": covers}
    return {"ciks": out, "requests_made_this_run": archive.requests}


def collect_etf_evidence(*, archive: EvidenceArchive, ciks: Sequence[int]) -> Dict[str, Any]:
    """ETF trust evidence (never the operating-company path): the SEC fund ticker map (series / class), each trust's
    submissions (+ overflow), the primary XML of every N-CEN filed 2019-01-01..2026-11-27 and the last prospectus
    filed on/before 2019-12-31 (boundary existence). Resumable through the archive."""
    out: Dict[str, Any] = {"mf_lookup": archive.get(SEC_MF_TICKERS_URL) is not None, "trusts": {}}
    for cik in ciks:
        sub_b = archive.get(SEC_SUBMISSIONS_URL.format(cik=int(cik)))
        if sub_b is None:
            out["trusts"][f"{int(cik):010d}"] = {"stage": "SUBMISSIONS", "error": "not available"}
            continue
        sub = json.loads(sub_b)
        extra = []
        for fobj in sub.get("filings", {}).get("files") or []:
            b = archive.get(SEC_SUBMISSIONS_FILE_URL.format(name=fobj["name"]))
            if b:
                extra.append(json.loads(b))
        filings = submissions_filings(sub, extra)
        ncen = [f for f in filings if f["form"] in ETF_EVIDENCE_FORMS and "2019-01-01" <= (f["filingDate"] or "") <= WINDOW_END.isoformat()]
        pros = [f for f in filings if f["form"] in ETF_PROSPECTUS_FORMS and (f["filingDate"] or "") <= BOUNDARY.isoformat()
                and f.get("primaryDocument")]
        got, failed = [], []
        docs = [(f, "primary_doc.xml") for f in ncen] + ([(pros[-1], pros[-1]["primaryDocument"])] if pros else [])
        for f, name in docs:
            u = SEC_ARCHIVE_URL.format(cik=int(cik), acc=_acc(f), file=name)
            try:
                ok = archive.get(u) is not None
            except ResponseValidationError as e:
                ok = False
                failed.append({"url": u, "error": str(e)})
            rec = {"form": f["form"], "filingDate": f["filingDate"], "accessionNumber": f["accessionNumber"], "document": name,
                   "url": u, "ok": ok}
            got.append(rec)
            if not ok and not any(x["url"] == u for x in failed):
                failed.append({"url": u, "error": "non-200 answer recorded"})
        out["trusts"][f"{int(cik):010d}"] = {"stage": "DONE" if not failed else "INCOMPLETE", "name": sub.get("name"),
                                              "tickers": sub.get("tickers"), "documents": got, "failed": failed}
    out["requests_made_this_run"] = archive.requests
    return out


def collect_exchange_directory_snapshot(*, archive: EvidenceArchive, urls: Sequence[str] = DIRECTORY_URLS) -> Dict[str, Any]:
    """Archive dated current official exchange directory snapshots (never represents historical 2019-12-31 listing)."""
    res = collect_urls(archive=archive, urls=urls)
    parsed = parse_directories(archive.cached(DIRECTORY_URLS[0]), archive.cached(DIRECTORY_URLS[1])) if len(urls) >= 2 else {}
    return {
        **res,
        "snapshot_type": "CURRENT_LISTING_SNAPSHOT_NOT_HISTORICAL",
        "provides_historical_listings": False,
        "parsed_symbol_count": len(parsed),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Security identity evidence: SEC + exchange directory (foreground, resumable)")
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--cohorts", nargs="+", default=["cohort1", "cohort2"], choices=("cohort1", "cohort2"),
                    help="approved pilot cohorts (pilot_sip.PILOT_COHORTS); default both = 40 securities")
    ap.add_argument("--symbols", nargs="*", default=None, help="explicit subset instead of --cohorts")
    ap.add_argument("--stage", choices=("collect", "adjudicate", "all"), default="all")
    ap.add_argument("--offline", action="store_true", help="never fetch; adjudicate from the archive only")
    ap.add_argument("--plan", action="store_true", help="offline dry-run: print the retrieval plan; no request, no write")
    ap.add_argument("--no-exchange-directories", action="store_true", help="collect SEC evidence only")
    ap.add_argument("--urls-file", default=None, help="JSON list/manifest of explicit supplemental SEC/exchange URLs to archive")
    ap.add_argument("--extra-ciks", nargs="*", type=int, default=None, help="explicit predecessor/successor CIKs to collect submissions+covers")
    ap.add_argument("--exchange-directories-only", action="store_true", help="collect dated current Nasdaq/NYSE symbol directories only")
    ap.add_argument("--etf-ciks", nargs="*", type=int, default=None,
                    help="ETF trust CIKs: fund ticker map, submissions, N-CEN XMLs and the last pre-boundary prospectus")
    ap.add_argument("--symbols-from-manifest", default=None,
                    help="JSON manifest with 'members' [{symbol, ...}]: retrieve these securities instead of the pilot cohorts")
    a = ap.parse_args(argv)
    from ..universes.security_master import load_security_master_artifacts
    from .b2_2_reclassify import no_network

    if a.symbols_from_manifest:
        src = json.loads(Path(a.symbols_from_manifest).read_text(encoding="utf-8"))
        members = [{"symbol": str(m["symbol"]).upper(), "cohort": str(m.get("group") or "manifest")} for m in src["members"]]
        man = {"source": Path(a.symbols_from_manifest).as_posix(), "cohorts": sorted({m["cohort"] for m in members}),
               "members": members, "cohort2_on_disk_check": None,
               "content_sha256": _sha(json.dumps(members, sort_keys=True).encode())}
    else:
        man = pilot_manifest(a.cohorts)
    syms = [s.upper() for s in a.symbols] if a.symbols else [m["symbol"] for m in man["members"]]
    out = Path(a.output_dir)
    master = load_security_master_artifacts("ml_data/universes/security_master", verify_hashes=True)
    if a.plan:
        with no_network() as att:
            arc = EvidenceArchive(out, None, offline=True)     # offline: creates no directory, makes no request
            p_ = plan(archive=arc, manifest={**man, "members": [m for m in man["members"] if m["symbol"] in syms]},
                      security_master=master, exchange_directories=not a.no_exchange_directories)
        p_["network_connect_attempts"] = att["connect_attempts"]
        p_["sec_user_agent_configured"] = bool(re.search(r"\S+@\S+\.\S+", os.environ.get("SEC_USER_AGENT", "")))
        print(json.dumps(p_, indent=2, sort_keys=True, default=str))
        return 0
    getter = None
    if (a.stage in ("collect", "all") or a.urls_file or a.extra_ciks or a.etf_ciks or a.exchange_directories_only) and not a.offline:
        sec_needed = bool(a.urls_file or a.extra_ciks or a.etf_ciks or not a.exchange_directories_only)
        ua = os.environ.get("SEC_USER_AGENT", "")
        if sec_needed:
            getter = urllib_getter(ua)
        else:
            # Exchange directories are not SEC resources: never send the SEC_USER_AGENT contact (personal email) there.
            import urllib.error
            import urllib.request
            hdr_ua = EXCHANGE_DIRECTORY_USER_AGENT

            def _dir_get(url: str) -> Tuple[int, bytes, Dict[str, str], str]:
                req = urllib.request.Request(url, headers={"User-Agent": hdr_ua, "Accept-Encoding": "gzip"})
                try:
                    with urllib.request.urlopen(req, timeout=60) as r:
                        body = r.read()
                        if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
                            body = gzip.decompress(body)
                        return r.status, body, {k.lower(): v for k, v in r.headers.items()}, r.geturl()
                except urllib.error.HTTPError as e:
                    return e.code, e.read() or b"", {k.lower(): v for k, v in (e.headers or {}).items()}, url

            getter = _dir_get
    archive = EvidenceArchive(out, getter, offline=a.offline or getter is None, log=print)
    if a.exchange_directories_only:
        snap = collect_exchange_directory_snapshot(archive=archive)
        snap["retrieval"] = [{k: i.get(k) for k in ("url", "ok", "status", "sha256", "bytes", "retrieved_at_utc")}
                             for i in snap.get("items", [])]
        snap["not_historical_listing_proof"] = ("Current snapshot only: never evidence of listing on 2019-12-31 or of "
                                                "any past membership.")
        all_ok = bool(snap.get("items")) and all(i.get("ok") for i in snap["items"])
        snap["status"] = "COMPLETE" if all_ok else "INCOMPLETE"
        mp = out / "snapshot_manifest.json"
        if mp.exists():                                        # never overwrite an earlier snapshot record
            mp = out / f"snapshot_manifest.{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
        if not a.offline:
            mp.write_text(json.dumps(snap, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
        print(json.dumps({k: snap[k] for k in ("status", "snapshot_type", "provides_historical_listings", "parsed_symbol_count",
                                               "requests_made_this_run", "retrieval")}, indent=2, default=str))
        if not all_ok:
            print("EXCHANGE DIRECTORY SNAPSHOT INCOMPLETE: a directory was not retrieved as a valid 200 response "
                  "(a recorded non-200 answer is not retried in this directory; use a new --output-dir).")
        return 0 if all_ok else 2
    if a.urls_file or a.extra_ciks or a.etf_ciks:
        summary: Dict[str, Any] = {}
        unresolved: List[str] = []
        if a.etf_ciks:                                   # ETF trust records: kept apart from common-equity items
            try:
                summary["etf"] = collect_etf_evidence(archive=archive, ciks=a.etf_ciks)
            except ResponseValidationError as e:
                summary["etf"] = {"stage": "FAILED_VALIDATION", "error": str(e)}
            etf: Dict[str, Any] = summary["etf"]
            if etf.get("stage") == "FAILED_VALIDATION" or not etf.get("mf_lookup"):
                unresolved.append("ETF:" + str(etf.get("error") or "fund ticker map"))
            for k, t in (etf.get("trusts") or {}).items():
                if t.get("stage") != "DONE":
                    unresolved.append(f"ETF:{k}:{t.get('stage')}")
        if a.urls_file:
            raw_u = json.loads(Path(a.urls_file).read_text(encoding="utf-8"))
            raw_items = (raw_u.get("items") or []) if isinstance(raw_u, dict) else (raw_u if isinstance(raw_u, list) else [])
            url_list = [str(x["url"]) if isinstance(x, dict) else str(x) for x in raw_items]
            summary["urls"] = collect_urls(archive=archive, urls=url_list,
                                           items=[x for x in raw_items if isinstance(x, dict)])
            unresolved += summary["urls"]["unresolved"]
        if a.extra_ciks:
            summary["extra_ciks"] = collect_cik_history(archive=archive, ciks=a.extra_ciks)
        summary["unresolved_count"] = len(unresolved)
        summary["status"] = "COMPLETE" if not unresolved else "INCOMPLETE"
        if not a.offline:                                # per-run status record; a new file each run, never overwritten
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            (out / f"collection_status.{stamp}.json").write_text(
                json.dumps({"run_at_utc": stamp, **summary}, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
        print(json.dumps(summary, indent=2, sort_keys=True, default=str))
        if unresolved:
            print(f"COLLECTION INCOMPLETE: {len(unresolved)} unresolved item(s); re-run the same command to retry them "
                  "(archived records are re-verified, never re-downloaded).")
        return 0 if not unresolved else 3
    if a.stage in ("collect", "all"):
        manifest_path = out / "retrieval_manifest.json"
        if not manifest_path.exists():
            manifest_path.write_text(json.dumps({**man, "symbols": syms, "evidence_version": EVIDENCE_VERSION,
                                                 "exchange_directories": not a.no_exchange_directories},
                                                indent=2, sort_keys=True) + "\n", encoding="utf-8")
        else:
            prev = json.loads(manifest_path.read_text(encoding="utf-8"))
            if prev.get("symbols") != syms or prev.get("content_sha256") != man["content_sha256"]:
                raise SystemExit("output dir belongs to a different retrieval manifest; use a new --output-dir")
        res = collect(archive=archive, symbols=syms, exchange_directories=not a.no_exchange_directories)
        not_done = {k: v for k, v in res["symbols"].items() if v["stage"] != "DONE"}
        print(json.dumps({"requests_made_this_run": res["requests_made_this_run"], "symbols_done": len(syms) - len(not_done),
                          "not_done": not_done}, indent=2))
    if a.stage in ("adjudicate", "all"):
        adj = adjudicate(archive=archive, symbols=syms, security_master=master)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        d = out / "adjudication"
        d.mkdir(exist_ok=True)
        (d / f"identity_adjudication.{stamp}.json").write_text(json.dumps(adj, indent=2, sort_keys=True, default=str) + "\n",
                                                              encoding="utf-8")
        (d / f"IDENTITY_ADJUDICATION_REPORT.{stamp}.md").write_text(render_report(adj), encoding="utf-8")
        (d / f"evidence_index.{stamp}.json").write_text(json.dumps(archive.index(), indent=2, sort_keys=True) + "\n",
                                                       encoding="utf-8")
        print(json.dumps(adj["counts"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

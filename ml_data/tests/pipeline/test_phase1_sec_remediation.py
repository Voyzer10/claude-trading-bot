"""Phase 1 SEC Identity Evidence remediation tests: order-independent DEI cover parser, FilingSummary selection,
missing-field distinction, and offline supplemental retrieval helpers. Zero network calls."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ml_data.pipeline import security_identity_evidence as SI
from ml_data.pipeline.b2_2_reclassify import no_network


def test_cover_parser_handles_all_six_real_world_dei_patterns_and_xom() -> None:
    # 1. TSLA: "Security 12b Title" label variant + nested tags/whitespace
    tsla_html = (
        "<table>"
        "<tr><td><span>Entity\xa0Registrant\xa0Name</span></td><td><b>Tesla, Inc.</b></td></tr>"
        "<tr><td>Trading Symbol</td><td>TSLA</td></tr>"
        "<tr><td>Security 12b Title</td><td>Common stock</td></tr>"
        "<tr><td>Security Exchange Name</td><td>NASDAQ</td></tr>"
        "</table>"
    ).encode("utf-8")
    p_tsla = SI.parse_cover_records(tsla_html)
    assert p_tsla["registrants"] == ["Tesla, Inc."]
    assert p_tsla["securities"] == [{"title": "Common stock", "symbol": "TSLA", "exchange": "NASDAQ", "section": None}]
    assert SI._states({"trading_symbols": ["TSLA"], "securities": p_tsla["securities"]}, "TSLA", "XNAS") == (True, "ok")

    # 2. PG: entity-level Trading Symbol PG ahead of 14 Notes blocks + Common Stock [Member] + cross-axis Exchange section
    pg_html = (
        "<table>"
        "<tr><td>Entity Registrant Name</td><td>PROCTER &amp; GAMBLE CO</td></tr>"
        "<tr><td>Trading Symbol</td><td>PG</td></tr>"
        "<tr><td>1.875% due 2038 [Domain]</td><td></td></tr>"
        "<tr><td>Entity Information [Line Items]</td><td></td></tr>"
        "<tr><td>Title of 12(b) Security</td><td>1.875% Notes due 2038</td></tr>"
        "<tr><td>Trading Symbol</td><td>PG38</td></tr>"
        "<tr><td>Common Stock [Member]</td><td></td></tr>"
        "<tr><td>Entity Information [Line Items]</td><td></td></tr>"
        "<tr><td>Title of 12(b) Security</td><td>Common Stock, without Par Value</td></tr>"
        "<tr><td>Trading Symbol</td><td>PG</td></tr>"
        "<tr><td>NEW YORK STOCK EXCHANGE, INC. [Member] | Common Stock [Member]</td><td></td></tr>"
        "<tr><td>Entity Information [Line Items]</td><td></td></tr>"
        "<tr><td>Security Exchange Name</td><td>NYSE</td></tr>"
        "</table>"
    ).encode("utf-8")
    p_pg = SI.parse_cover_records(pg_html)
    pg_hits = SI._matching_cover_records({"trading_symbols": ["PG"], "securities": p_pg["securities"]}, "PG")
    assert pg_hits and pg_hits[0]["title"] == "Common Stock, without Par Value"
    assert pg_hits[0]["exchange"] == "NYSE"
    assert SI._states({"trading_symbols": ["PG"], "securities": p_pg["securities"]}, "PG", "XNYS") == (True, "ok")

    # 3. CME: "Title of each class", "Name of each exchange on which registered", AND nested table around Documents Ref
    cme_nested = (
        "<table>"
        "<tr><td>Entity Registrant Name</td><td>CME GROUP INC.</td></tr>"
        "<tr><td>Title of 12(b) Security</td><td>Class A Common Stock $0.01 par value</td></tr>"
        "<tr><td>Security Exchange Name</td><td>NASDAQ</td></tr>"
        "<tr><td><table><tr><td>Documents</td><td>Proxy Statement</td></tr></table></td><td></td></tr>"
        "<tr><td>Trading Symbol</td><td>CME</td></tr>"
        "</table>"
    ).encode("utf-8")
    p_cme = SI.parse_cover_records(cme_nested)
    assert p_cme["securities"][0] == {
        "title": "Class A Common Stock $0.01 par value",
        "symbol": "CME",
        "exchange": "NASDAQ",
        "section": None,
    }

    # 4. ISRG: "Trading Symbol(s)"
    isrg_html = (
        "<table><tr><td>Title of each class</td><td>Common Stock, par value $0.001 per share</td></tr>"
        "<tr><td>Trading Symbol(s)</td><td>ISRG</td></tr>"
        "<tr><td>Security Exchange Name</td><td>NASDAQ</td></tr></table>"
    ).encode("utf-8")
    assert SI.parse_cover_records(isrg_html)["securities"][0]["symbol"] == "ISRG"

    # 5. PEP: Notes preceding Common stock + "Name of Exchange on which Security is Registered"
    pep_html = (
        "<table>"
        "<tr><td>Notes [Member]</td><td></td></tr>"
        "<tr><td>Title of 12(b) Security</td><td>1.125% Senior Notes Due 2031</td></tr>"
        "<tr><td>Trading Symbol</td><td>PEP31</td></tr>"
        "<tr><td>Name of Exchange on which Security is Registered</td><td>NASDAQ</td></tr>"
        "<tr><td>Common stock [Member]</td><td></td></tr>"
        "<tr><td>Title of 12(b) Security</td><td>Common Stock, par value 1-2/3 cents per share</td></tr>"
        "<tr><td>Trading Symbol</td><td>PEP</td></tr>"
        "<tr><td>Name of Exchange on which Security is Registered</td><td>NASDAQ</td></tr>"
        "</table>"
    ).encode("utf-8")
    pep_hits = SI._matching_cover_records(
        {"trading_symbols": ["PEP"], "securities": SI.parse_cover_records(pep_html)["securities"]}, "PEP"
    )
    assert pep_hits[0]["title"] == "Common Stock, par value 1-2/3 cents per share"
    assert pep_hits[0]["exchange"] == "NASDAQ"

    # 6. UPS: "Title of Each Class" + "Name of Each Exchange on Which Registered" + Class B listed
    ups_html = (
        "<table>"
        "<tr><td>Title of Each Class</td><td>Class B common stock, par value $0.01 per share</td></tr>"
        "<tr><td>Trading Symbol</td><td>UPS</td></tr>"
        "<tr><td>Name of Each Exchange on Which Registered</td><td>NYSE</td></tr>"
        "</table>"
    ).encode("utf-8")
    assert SI.parse_cover_records(ups_html)["securities"][0]["title"] == "Class B common stock, par value $0.01 per share"
    assert SI.parse_cover_records(ups_html)["securities"][0]["exchange"] == "NYSE"

    # 7. XOM: "Security 12(b) Title" + dual registrants
    xom_html = (
        "<table>"
        "<tr><td>Entity Registrant Name</td><td>Exxon Mobil Corporation</td></tr>"
        "<tr><td>Entity Registrant Name</td><td>ExxonMobil Holdings Corporation</td></tr>"
        "<tr><td>Security 12(b) Title</td><td>Common Stock, without par value</td></tr>"
        "<tr><td>Trading Symbol</td><td>XOM</td></tr>"
        "<tr><td>Security Exchange Name</td><td>NYSE</td></tr>"
        "</table>"
    ).encode("utf-8")
    p_xom = SI.parse_cover_records(xom_html)
    assert p_xom["registrants"] == ["Exxon Mobil Corporation", "ExxonMobil Holdings Corporation"]
    assert p_xom["securities"][0]["title"] == "Common Stock, without par value"


def test_cover_parser_distinguishes_missing_fields_and_never_infers_exchange_from_ticker() -> None:
    missing_exch = (
        "<table><tr><td>Title of 12(b) Security</td><td>Common Stock</td></tr>"
        "<tr><td>Trading Symbol</td><td>AAPL</td></tr></table>"
    ).encode("utf-8")
    parsed = SI.parse_cover_records(missing_exch)
    assert parsed["securities"] == [{"title": "Common Stock", "symbol": "AAPL", "exchange": None, "section": None}]
    ok, why = SI._states({"trading_symbols": ["AAPL"], "securities": parsed["securities"]}, "AAPL", "XNAS")
    assert not ok and "missing exchange" in why


def test_cover_report_file_handles_att_document_entity_information_and_ignores_audit_or_uncategorized() -> None:
    att_fs = (
        b"<FilingSummary><MyReports>"
        b"<Report><HtmlFileName>R1.htm</HtmlFileName><ShortName>Audit Information</ShortName><MenuCategory>Cover</MenuCategory></Report>"
        b"<Report><HtmlFileName>R2.htm</HtmlFileName><ShortName>Document Entity Information</ShortName>"
        b"<LongName>000090 - Document - Document Entity Information</LongName>"
        b"<Role>http://att.com/role/DocumentDocumentEntityInformation</Role><MenuCategory>Cover</MenuCategory></Report>"
        b"<Report><HtmlFileName>R9999.htm</HtmlFileName><ShortName>Uncategorized Items</ShortName><MenuCategory>Cover</MenuCategory></Report>"
        b"</MyReports></FilingSummary>"
    )
    assert SI.cover_report_file(att_fs) == "R2.htm"


def test_supplemental_collection_helpers_offline_fake_http_and_exchange_snapshot_marking(tmp_path: Path) -> None:
    calls: List[str] = []
    u1 = "https://www.sec.gov/Archives/edgar/data/732717/000156276220000064/R1.htm"
    site: Dict[str, bytes] = {
        u1: b"<html><body>Cover</body></html>",
        SI.DIRECTORY_URLS[0]: b"Symbol|Security Name|ETF|Test Issue\nAAPL|Apple|N|N\nFile Creation Time: 1201202618:00|||\n",
        SI.DIRECTORY_URLS[1]: b"ACT Symbol|Security Name|Exchange|ETF|Test Issue\nWMT|Walmart|N|N|N\n"
                              b"File Creation Time: 1201202618:00||||\n",
    }

    def _get(url: str):
        calls.append(url)
        return (200, site[url], {"content-type": "text/html"}, url) if url in site else (404, b"", {}, url)

    arc = SI.EvidenceArchive(tmp_path / "supp", _get, sleep=lambda _s: None)
    r1 = SI.collect_urls(archive=arc, urls=[u1])
    assert r1["requests_made_this_run"] == 1 and r1["items"][0]["ok"]
    arc2 = SI.EvidenceArchive(tmp_path / "supp", _get, sleep=lambda _s: None)
    r2 = SI.collect_urls(archive=arc2, urls=[u1])
    assert r2["requests_made_this_run"] == 0 and len(calls) == 1

    dir_arc = SI.EvidenceArchive(tmp_path / "dir_snap", _get, sleep=lambda _s: None)
    snap = SI.collect_exchange_directory_snapshot(archive=dir_arc)
    assert snap["snapshot_type"] == "CURRENT_LISTING_SNAPSHOT_NOT_HISTORICAL"
    assert snap["provides_historical_listings"] is False
    assert snap["parsed_symbol_count"] == 2


def test_regression_across_all_321_archived_covers_and_322_filing_summaries_when_present() -> None:
    ev_dir = Path("local_market_data/phase1_closure_v1/security_identity_evidence_v1")
    raw_dir = ev_dir / "raw"
    if not (ev_dir / "retrieval_manifest.json").is_file() or not raw_dir.is_dir():
        pytest.skip("local SEC evidence archive not present")

    with no_network() as att:
        arc = SI.EvidenceArchive(ev_dir, None, offline=True)
        man = json.loads((ev_dir / "retrieval_manifest.json").read_text(encoding="utf-8"))
        tick = json.loads(arc.cached(SI.SEC_TICKERS_URL) or b"{}")
        rows = [dict(zip(tick["fields"], r)) for r in tick["data"]]
        checked_fs = 0
        checked_cov = 0
        for sym in man["symbols"]:
            cik = int(next(r["cik"] for r in rows if r["ticker"].upper() == sym))
            sub = json.loads(arc.cached(SI.SEC_SUBMISSIONS_URL.format(cik=cik)) or b"{}")
            extra = [
                json.loads(arc.cached(SI.SEC_SUBMISSIONS_FILE_URL.format(name=f["name"])) or b"{}")
                for f in (sub.get("filings", {}).get("files") or [])
            ]
            sel = SI.select_filings(SI.submissions_filings(sub, extra))
            seen = set()
            for f in [x for x in [sel["pre"], sel["post"]] + sel["annual"] if x]:
                acc = f["accessionNumber"]
                if acc in seen:
                    continue
                seen.add(acc)
                fs = arc.cached(SI.SEC_ARCHIVE_URL.format(cik=cik, acc=acc.replace("-", ""), file="FilingSummary.xml"))
                assert fs is not None
                checked_fs += 1
                rf = SI.cover_report_file(fs)
                assert rf is not None and rf != "R9999.htm", (sym, acc, rf)
                if sym == "T" and acc == "0001562762-20-000064":
                    assert rf == "R1.htm"
                    continue
                cov = SI._cover_for(arc, cik, f)
                assert cov is not None and cov.get("cover_file") == rf
                hits = SI._matching_cover_records(cov, sym)
                assert hits and hits[0].get("title") and hits[0].get("exchange"), (sym, acc, hits)
                checked_cov += 1
        assert att["connect_attempts"] == 0
        assert checked_fs == 322
        assert checked_cov == 321

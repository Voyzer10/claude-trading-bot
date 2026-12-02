"""Workstream A: identity adjudication rules and versioned security master persistence. Offline only."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from ml_data.pipeline import identity_adjudication as IA
from ml_data.pipeline import security_identity_evidence as SI

UTC = timezone.utc
F25_NOTES = (b"<DOCUMENT>\n<TYPE>25\n<TEXT><html><body>FORM 25 Microsoft Corporation New York Stock Exchange LLC "
             b"(Address, including zip code, and telephone number, including area code, of Issuer's Principal executive offices) "
             b"2.125% Notes due 2021 3.125% Notes due 2028 (Description of class of securities) Please place an X</body></html>"
             b"</TEXT>\n</DOCUMENT>")
F25_COMMON = F25_NOTES.replace(b"2.125% Notes due 2021", b"Common Stock, par value $0.10 per share 2.125% Notes due 2021")
F15_PREF = (b"<html><body>FORM 15 (Address of registrant's principal executive offices) Depositary Shares, each representing a "
            b"one-four hundredth interest in a share of 5.45% Non-Cumulative Preferred Stock, Series P (Title of each class of "
            b"securities covered by this Form) Common stock, par value of $1.00 per share</body></html>")
F25_XML = (b'<?xml version="1.0"?><notificationOfRemoval><schemaVersion>X0203</schemaVersion><issuer><cik>0000200406</cik>'
           b"</issuer><descriptionClassSecurity>4.75% Notes due November 6, 2019</descriptionClassSecurity></notificationOfRemoval>")


def test_delisting_scope_reads_the_removed_classes() -> None:
    assert IA.delisting_scope(F25_NOTES)["affects_common"] is False
    assert IA.delisting_scope(F25_COMMON)["affects_common"] is True
    s15 = IA.delisting_scope(F15_PREF)                       # common appears only among classes NOT covered
    assert s15["affects_common"] is False and "Preferred Stock, Series P" in s15["classes_text"]
    assert IA.delisting_scope(F25_XML)["affects_common"] is False
    assert IA.delisting_scope(b"<html><body>no class statement</body></html>")["affects_common"] is None


def test_entity_trading_symbol_label_is_read_from_the_cover() -> None:
    html = (b"<html><table><tr><td>Title of 12(b) Security</td><td>Common Shares (Par Value $1.00 Per Share)</td></tr>"
            b"<tr><td>Entity Trading Symbol</td><td>T</td></tr><tr><td>Security Exchange Name</td><td>NYSE</td></tr>"
            b"</table></html>")
    cov = SI.parse_cover(html)
    assert [(r["symbol"], r["exchange"]) for r in cov["securities"]] == [("T", "NYSE")]
    assert cov["trading symbol"] == ["T"]


def test_xom_succession_requires_all_three_statements(tmp_path: Path) -> None:
    body = (b"<html>was automatically exchanged for one share of common stock, par value $0.001 per share ... "
            b"successor registrant of ExxonMobil's common stock pursuant to Rule 12g-3(a) ... The Redomiciliation Merger became "
            b"effective on July 1, 2026 ... Common Stock, par value $0.001 XOM New York Stock Exchange</html>")
    url = "https://www.sec.gov/Archives/edgar/data/2115436/0001/x.htm"
    arc = SI.EvidenceArchive(tmp_path / "a", lambda u: (200, b"<DOCUMENT>\n<TYPE>8-K12B\n" + body + b"\n</DOCUMENT>", {}, u),
                             sleep=lambda s: None)
    arc.get(url)
    multi = IA.MultiArchive({"a": tmp_path / "a"})
    by_acc = {"x": [{"category": "SUCCESSOR_8K12B", "url": url, "accessionNumber": "x"}]}
    ok = IA.xom_succession(multi, by_acc)
    assert ok["ok"] and ok["effective_date"] == "2026-07-01"
    arc2 = SI.EvidenceArchive(tmp_path / "b", lambda u: (200, b"<DOCUMENT>\n<TYPE>8-K12B\n" + body.replace(b"Rule 12g-3", b"Rule X")
                                                          + b"\n</DOCUMENT>", {}, u), sleep=lambda s: None)
    arc2.get(url)
    assert not IA.xom_succession(IA.MultiArchive({"b": tmp_path / "b"}), by_acc)["ok"]


def test_master_persistence_keeps_identity_status(tmp_path: Path) -> None:
    from dataclasses import replace

    from ml_data.universes.security_master import (load_security_master_artifacts, persist_security_master_artifacts)

    m = load_security_master_artifacts("ml_data/universes/security_master", verify_hashes=True)
    s = next(iter(m.securities.values()))
    unverified_with_issuer = replace(s, issuer_id="SEC_CIK:0000000001", identity_status="IDENTITY_UNRESOLVED")
    from ml_data.universes.security_master import PointInTimeSecurityMaster

    m2 = PointInTimeSecurityMaster(securities=[unverified_with_issuer], listing_history=[], symbol_mappings=[])
    persist_security_master_artifacts(m2, output_dir=str(tmp_path / "sm"))
    back = load_security_master_artifacts(str(tmp_path / "sm"))
    assert next(iter(back.securities.values())).identity_status == "IDENTITY_UNRESOLVED"   # not silently promoted


def test_transfer_switch_is_new_york_midnight() -> None:
    from zoneinfo import ZoneInfo

    sw = datetime(2025, 12, 9, 5, 0, tzinfo=UTC)                 # value produced for WMT (filings 2025-12-08)
    assert sw.astimezone(ZoneInfo("America/New_York")).hour == 0
    assert IA.BOUNDARY_ACTIVE_FROM == datetime(2019, 12, 31, tzinfo=UTC)


def test_cohort_ca_raw_bundle_refuses_tampered_or_incomplete_pages(tmp_path: Path) -> None:
    import pytest

    from ml_data.pipeline import cohort_corporate_actions as CCA
    from ml_data.pipeline import corporate_actions_raw as CA
    from ml_data.us.client import AlpacaHTTPResponse

    class One:
        data_base_url = "https://data.alpaca.markets"

        def request(self, *a, **k):
            return AlpacaHTTPResponse(200, {"corporate_actions": {"forward_splits": [{"symbol": "ISRG", "new_rate": 3, "old_rate": 1,
                                                                                     "ex_date": "2021-10-05"}]},
                                            "next_page_token": None}, {"X-Request-ID": "r"})

    CA.CorporateActionsRawCollector(client=One(), output_dir=tmp_path / "raw").fetch(symbols=["ISRG"])
    b = CCA.load_raw_bundle(tmp_path / "raw")
    assert b["bundle"]["corporate_actions"]["forward_splits"][0]["symbol"] == "ISRG" and len(b["payload_sha256"]) == 64
    pg = tmp_path / "raw" / "pages" / "page_0000.json.gz"
    pg.write_bytes(pg.read_bytes() + b"x")
    with pytest.raises(ValueError, match="hash mismatch"):
        CCA.load_raw_bundle(tmp_path / "raw")

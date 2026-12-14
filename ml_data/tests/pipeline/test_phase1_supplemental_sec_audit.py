"""Read-only supplemental SEC archive audit: content identification rules. Offline fixtures only."""
from __future__ import annotations

from ml_data.pipeline import supplemental_sec_audit as A

FORM25 = b"""<?xml version="1.0"?><notificationOfRemoval><schemaVersion>X0203</schemaVersion>
<exchange><cik>0000876661</cik><entityName>NEW YORK STOCK EXCHANGE LLC</entityName></exchange>
<issuer><cik>0000070858</cik><entityName>BANK OF AMERICA CORP /DE/</entityName></issuer>
<descriptionClassSecurity>Depositary Shares ... Non-Cumulative Preferred Stock, Series Y</descriptionClassSecurity>
<signatureData><signatureDate>2020-01-27</signatureDate></signatureData></notificationOfRemoval>"""


def _item(cat: str, cik: str = "70858", sym: str = "BAC") -> dict:
    return {"category": cat, "cik": cik, "symbol": sym}


def test_form25_xml_is_recognised_by_schema_and_issuer() -> None:
    f = A.form25_xml(FORM25)
    assert f is not None and f["issuer_cik"] == "0000070858" and f["affects_common_stock"] is False
    ok = A.check_content(_item("BETWEEN_BOUNDARY_DELISTING_BODY"), FORM25)
    assert ok["ok"] and ok["form"].startswith("25 (XML notificationOfRemoval")
    assert not A.check_content(_item("BETWEEN_BOUNDARY_DELISTING_BODY", cik="19617"), FORM25)["ok"]   # other issuer
    assert A.form25_xml(b"<FilingSummary/>") is None


def test_category_rules_check_the_actual_form() -> None:
    doc = lambda t: f"<DOCUMENT>\n<TYPE>{t}\n<TEXT>\n<html></html>\n</TEXT>\n</DOCUMENT>".encode()
    assert A.check_content(_item("LATEST_FORM_8A_BODY"), doc("8-A12G/A"))["ok"]
    assert not A.check_content(_item("LATEST_FORM_8A_BODY"), doc("10-K"))["ok"]
    assert A.check_content(_item("SUCCESSOR_8K12B"), doc("8-K12B"))["ok"]
    assert A.check_content(_item("EXCHANGE_TRANSFER_FORM25"), doc("25"))["ok"]
    cover = (b"<DOCUMENT>\n<TYPE>XML\n<TEXT>\n<html><table><tr><td>Trading Symbol</td><td>T</td></tr></table></html>"
             b"\n</TEXT>\n</DOCUMENT>")
    assert A.check_content(_item("MISSING_XBRL_COVER", sym="T"), cover)["ok"]
    assert not A.check_content(_item("MISSING_XBRL_COVER", sym="XOM"), cover)["ok"]
    assert not A.check_content(_item("SOMETHING_NEW"), doc("8-A12B"))["ok"]                      # unmapped: not passed

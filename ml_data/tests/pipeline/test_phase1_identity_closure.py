"""Task 1 identity closure: resolution rules, refusal cases and parser fixes. Offline, synthetic evidence only."""
from __future__ import annotations

from typing import Any, Dict, List

from ml_data.pipeline import identity_adjudication as IA
from ml_data.pipeline import identity_closure as IC
from ml_data.pipeline import security_identity_evidence as SI

F25_LIN = (b"<html><body>FORM 25 NOTIFICATION OF REMOVAL Linde plc New York Stock Exchange (Exact name of registrant as "
           b"specified in its charter, and name of Exchange where security is listed and/or registered) Ireland "
           b"(Address, including zip code, and telephone number, including area code, of Issuer's principal executive offices) "
           b"Ordinary Shares (EUR 0.001 nominal value per share) (Description of class of securities) Please place</body>")
F25_NOTES = F25_LIN.replace(b"Ordinary Shares (EUR 0.001 nominal value per share)", b"1.000% Notes due 2027")
F8A_LIN = (b"<html>FORM 8-A Securities to be registered pursuant to Section 12(b) of the Act: Title of each class to be so "
           b"registered Name of each exchange on which to be so registered Ordinary Shares The Nasdaq Stock Market LLC "
           b"(EUR 0.001 nominal value per share) If this form relates to the registration</html>")
F8A_ABNB = (b"<html>Title of each class to be so registered Name of each exchange on which each class is to be registered "
            b"Class A common stock, $0.0001 par value per share The Nasdaq Stock Market LLC If this form relates</html>")


def test_form25_and_8a_parsers_cover_registrant_and_so_registered_variants() -> None:
    p = IC.parse_form25(F25_LIN)
    assert p["mic"] == "XNYS" and p["affects_common"] is True
    assert IC.parse_form25(F25_NOTES)["affects_common"] is False
    assert IC.parse_registration(F8A_LIN) == {**IC.parse_registration(F8A_LIN), "common_class": True, "mic": "XNAS"}
    r = IC.parse_registration(F8A_ABNB)
    assert r["common_class"] and r["mic"] == "XNAS"


def test_ordinary_and_subordinate_voting_shares_count_as_common_equity_removal() -> None:
    assert IA.delisting_scope(F25_LIN)["affects_common"] is True
    shop = F25_LIN.replace(b"Ordinary Shares (EUR 0.001 nominal value per share)", b"Class A Subordinate Voting Shares")
    assert IA.delisting_scope(shop)["affects_common"] is True
    assert IA.delisting_scope(F25_NOTES)["affects_common"] is False


def test_g1_form25_category_is_read_by_the_delisting_resolver() -> None:
    assert IA._is_delisting_item({"category": "FORM25_BODY"}) and IA._is_delisting_item({"category": "DELISTING_BODY"})
    assert not IA._is_delisting_item({"category": "FORM8A12B_BODY"})


def test_cover_rows_entity_stock_label_and_multi_exchange_continuation() -> None:
    html = (b"<html><table><tr><td>Title of 12(b) Security</td><td>Common Stock, $1.00 par value</td></tr>"
            b"<tr><td>Entity Stock Trading Symbol</td><td>TMO</td></tr><tr><td>Security Exchange Name</td><td>NYSE</td></tr>"
            b"</table></html>")
    assert [r["symbol"] for r in SI.parse_cover(html)["securities"]] == ["TMO"]
    cov = {"trading_symbols": ["MMM"], "securities": [
        {"title": "Common Stock, Par Value $.01 Per Share", "symbol": "MMM", "exchange": "CHX"},
        {"title": "Common Stock, Par Value $.01 Per Share", "symbol": None, "exchange": "NYSE"},
        {"title": "1.500% Notes due 2026", "symbol": "MMM26", "exchange": "NYSE"}]}
    assert SI._states(cov, "MMM", "XNYS") == (True, "ok")
    only_chx = {**cov, "securities": cov["securities"][:1]}
    assert SI._states(only_chx, "MMM", "XNYS")[0] is False          # a contradicting exchange is never accepted
    assert SI._states({**cov, "securities": [{"title": "Common Stock", "symbol": "MMM", "exchange": None}]},
                      "MMM", "XNYS") == (False, "missing exchange field on cover")


class FakeMulti:
    def __init__(self, bodies: Dict[str, bytes]) -> None:
        self.bodies = bodies

    def cached(self, url: str) -> Any:
        return self.bodies.get(url)


def _ev(items: List[Dict[str, Any]], bodies: Dict[str, bytes]) -> IC.Evidence:
    return IC.Evidence(FakeMulti(bodies), items)  # type: ignore[arg-type]


def test_transfer_requires_a_common_removal_and_a_registration_within_five_days() -> None:
    items = [{"symbol": "LIN", "category": "FORM25_BODY", "form": "25", "filingDate": "2023-11-06", "url": "u25", "accessionNumber": "a"},
             {"symbol": "LIN", "category": "FORM8A12B_BODY", "form": "8-A12B", "filingDate": "2023-11-06", "url": "u8", "accessionNumber": "b"}]
    tr = IC.find_transfer(_ev(items, {"u25": F25_LIN, "u8": F8A_LIN}), "LIN")
    assert tr and (tr["old_mic"], tr["new_mic"]) == ("XNYS", "XNAS")
    assert tr["effective_switch_utc"] == "2023-11-07T05:00:00+00:00"           # New York midnight after the filings
    assert IC.find_transfer(_ev(items, {"u25": F25_NOTES, "u8": F8A_LIN}), "LIN") is None   # notes removal: no transfer
    far = [dict(items[0]), {**items[1], "filingDate": "2023-12-20"}]
    assert IC.find_transfer(_ev(far, {"u25": F25_LIN, "u8": F8A_LIN}), "LIN") is None       # not paired
    assert IC.find_transfer(_ev(items, {"u25": F25_LIN}), "LIN") is None                    # body missing: no inference
    tl = IC.Timeline("XNAS", tr)
    from datetime import date
    assert tl.at(date(2019, 12, 31)) == "XNYS" and tl.at(date(2023, 11, 7)) == "XNAS" and tl.current == "XNAS"


def _etf_multi(ncen: Dict[str, str], types: Dict[str, str]) -> Any:
    import json

    sub = {"name": "T", "tickers": ["QQQ"], "filings": {"files": [], "recent": {
        "accessionNumber": [f"0000-{i:02d}-000001" for i in range(len(ncen))], "filingDate": list(ncen),
        "form": ["N-CEN"] * len(ncen), "reportDate": [""] * len(ncen), "primaryDocument": ["primary_doc.xml"] * len(ncen)}}}
    bodies = {SI.SEC_SUBMISSIONS_URL.format(cik=1067839): json.dumps(sub).encode()}
    for i, (d, sym) in enumerate(ncen.items()):
        listing = f'<securityExchange fundExchange="XNAS" fundsTickerSymbol="{sym}"/>' if sym else ""
        bodies[SI.SEC_ARCHIVE_URL.format(cik=1067839, acc=f"0000{i:02d}000001", file="primary_doc.xml")] = (
            f"<edgarSubmission><investmentCompanyType>{types[d]}</investmentCompanyType>{listing}</edgarSubmission>").encode()
    return FakeMulti(bodies)


def test_etf_structure_change_is_pending_not_verified_and_listing_gaps_fail() -> None:
    d = {"QQQ": {"mic": "XNAS", "etf": "Y", "test_issue": "N"}}
    ok = IC.adjudicate_etf(sym="QQQ", cik=1067839, multi=_etf_multi({"2019-12-01": "QQQ", "2020-12-01": "QQQ"},
                                                                    {"2019-12-01": "S-6", "2020-12-01": "S-6"}), directory=d)
    assert ok["status"] == "VERIFIED" and ok["listing_mic"] == "XNAS"
    conv = IC.adjudicate_etf(sym="QQQ", cik=1067839, multi=_etf_multi({"2019-12-01": "QQQ", "2026-03-03": ""},
                                                                      {"2019-12-01": "S-6", "2026-03-03": "N-1A"}), directory=d)
    assert conv["status"] == "PENDING_EVIDENCE" and conv["pending"]
    gap = IC.adjudicate_etf(sym="QQQ", cik=1067839, multi=_etf_multi({"2019-12-01": "QQQ", "2021-12-01": ""},
                                                                     {"2019-12-01": "S-6", "2021-12-01": "S-6"}), directory=d)
    assert gap["status"] == "UNVERIFIED" and "CONTINUITY" in gap["failed"]


# ---------------------------------------------------------------- v4.1 (post-batch closure) regressions
UTX_8K = ("Item 2.01. Completion of Acquisition or Disposition of Assets. Completion of the Merger On April 3, 2020, "
          "following the completion of the Distributions and pursuant to the terms of the Merger Agreement, Merger Sub "
          "merged with and into Raytheon. At the effective time of the Merger, the Company changed its name to Raytheon "
          "Technologies Corporation and its ticker symbol to “RTX” and continues to trade on the New York Stock Exchange.")
FB_8K = ("On October 28, 2021, the Company announced that its Class A common stock is expected to begin trading under "
         "the ticker symbol “MVRS” on December 1, 2021.")


def test_ticker_change_date_from_changed_ticker_symbol_statement() -> None:
    assert IC.stated_ticker_change_date(UTX_8K, "RTX") == "2020-04-03"
    assert IC.stated_ticker_change_date(FB_8K, "META") is None                    # a different ticker is never used
    assert IC.stated_ticker_change_date(UTX_8K.replace("On April 3, 2020, ", ""), "RTX") is None   # no stated date
    began = "Our common stock began trading under the symbol “ABC” on the NYSE on May 2, 2022."
    assert IC.stated_ticker_change_date(began, "ABC") == "2022-05-02"
    meta_8k = ("On May 31, 2022, Meta Platforms, Inc. issued a press release announcing that its Class A common stock "
               "will begin trading on The Nasdaq Global Select Market under the new ticker symbol 'META' prior to "
               "market open on June 9, 2022.")
    assert IC.stated_ticker_change_date(meta_8k, "META") == "2022-06-09"
    assert IC.ny_midnight(__import__("datetime").date(2020, 4, 3)).isoformat() == "2020-04-03T04:00:00+00:00"


def test_no_control_characters_in_pipeline_sources() -> None:
    """A heredoc once turned a regex ``\b`` into a literal backspace (BLK same-symbol check silently failed)."""
    import pathlib
    import re as _re

    root = pathlib.Path(IC.__file__).resolve().parents[1]
    bad = [str(p) for p in root.rglob("*.py") if _re.search(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]", p.read_bytes())]
    assert bad == []


PROSPECTUS = (b"<html>Fund Principal U.S. Listing Exchange Ticker Invesco QQQ Trust, Series 1 The Nasdaq Stock Market LLC QQQ "
              b"Effective after market close on December 19, 2025, the Fund was reclassified as an open-end management "
              b"investment company (the Reclassification). Prior to the Reclassification, the Fund operated as a unit "
              b"investment trust (UIT).</html>")
PROXY = (b"<html>Shareholders of the Trust are being asked to approve amendments to the Trust's Governing Instruments. "
         b"The Trust will continue to operate as an ETF and will continue to seek to track the Index.</html>")


def _etf_items(pros_url: str = "https://www.sec.gov/Archives/edgar/data/1067839/p/x.htm") -> List[Dict[str, Any]]:
    return [{"symbol": "QQQ", "category": "ETF_POST_CONVERSION_PROSPECTUS", "form": "485BPOS", "filingDate": "2025-12-19",
             "url": pros_url},
            {"symbol": "QQQ", "category": "ETF_STRUCTURE_CHANGE_PROXY", "form": "DEF 14A", "filingDate": "2025-08-18",
             "url": "https://www.sec.gov/Archives/edgar/data/1067839/q/y.htm"}]


def test_etf_reclassification_requires_trust_prospectus_listing_and_proxy() -> None:
    items = _etf_items()
    bodies = {items[0]["url"]: PROSPECTUS, items[1]["url"]: PROXY}
    r = IC.etf_reclassification(_ev(items, bodies), "QQQ", 1067839, ["XNAS"])
    assert r["ok"] and r["effective_date"] == "2025-12-19" and r["timing"] == "after market close"
    assert r["post_change_listing"]["mic"] == "XNAS"
    assert not IC.etf_reclassification(_ev(items, bodies), "QQQ", 1067839, ["ARCX"])["ok"]       # listing must not move
    assert not IC.etf_reclassification(_ev(items, {items[0]["url"]: PROSPECTUS}), "QQQ", 1067839, ["XNAS"])["ok"]  # no proxy
    other = _etf_items("https://www.sec.gov/Archives/edgar/data/999/p/x.htm")              # another registrant's document
    assert not IC.etf_reclassification(_ev(other, {other[0]["url"]: PROSPECTUS, other[1]["url"]: PROXY}),
                                       "QQQ", 1067839, ["XNAS"])["ok"]
    d = {"QQQ": {"mic": "XNAS", "etf": "Y", "test_issue": "N"}}
    multi = _etf_multi({"2019-12-01": "QQQ", "2026-03-03": ""}, {"2019-12-01": "S-6", "2026-03-03": "N-1A"})
    multi.bodies.update(bodies)
    conv = IC.adjudicate_etf(sym="QQQ", cik=1067839, multi=multi, directory=d, ev=_ev(items, bodies))
    assert conv["status"] == "VERIFIED" and conv["checks"]["STRUCTURE"]["resolution"] == "STRUCTURE_RECLASSIFICATION"


def _pred_multi(name: str, removals: List[str]) -> Any:
    import json

    cov = {"pre": "2019-11-08", "post": "2020-02-28"}
    sub = {"name": name, "formerNames": [{"name": "Old Name, Inc."}], "filings": {"files": [], "recent": {
        "accessionNumber": ["0000000000-19-000001", "0000000000-20-000002", *[f"0000000000-24-00000{i}" for i in range(len(removals))]],
        "filingDate": [cov["pre"], cov["post"], *removals], "form": ["10-Q", "10-K", *(["25-NSE"] * len(removals))],
        "reportDate": ["", "", *([""] * len(removals))], "primaryDocument": ["a.htm", "b.htm", *(["x.xml"] * len(removals))]}}}
    return FakeMulti({SI.SEC_SUBMISSIONS_URL.format(cik=1364742): json.dumps(sub).encode()})


def test_predecessor_issuer_evidence_is_named_covered_and_removal_bounded(monkeypatch: Any) -> None:
    good_cover = {"filing": {"filingDate": "2019-11-08"}, "trading_symbols": ["BLK"],
                  "securities": [{"title": "Common Stock, $.01 par value", "symbol": "BLK", "exchange": "NYSE"}]}

    def fake_cover(_multi: Any, _cik: int, f: Any) -> Any:
        return None if f is None else {**good_cover, "filing": dict(f)}

    monkeypatch.setattr(SI, "_cover_for", fake_cover)
    k8 = "https://www.sec.gov/Archives/edgar/data/2012383/0001/k.htm"
    succ = {"url": k8, "effective_date": "2024-10-01"}
    text = b"<html>BlackRock Finance, Inc. (formerly known as BlackRock, Inc.) (Old BlackRock)</html>"
    m = _pred_multi("BlackRock Finance, Inc.", ["2024-09-23", "2024-10-02"])
    m.bodies[k8] = text
    p = IC.predecessor_evidence(multi=m, ev=_ev([], m.bodies), sym="BLK", succession=succ, candidates=[1364742], mic="XNYS")
    assert p and p["ok"] and len(p["succession_removals"]) == 2
    m2 = _pred_multi("BlackRock Finance, Inc.", ["2022-05-02"])               # a removal years before the succession
    m2.bodies[k8] = text
    assert not IC.predecessor_evidence(multi=m2, ev=_ev([], m2.bodies), sym="BLK", succession=succ,
                                       candidates=[1364742], mic="XNYS")["ok"]
    m3 = _pred_multi("Unrelated Corp", [])                                     # not the issuer the 8-K12B names
    m3.bodies[k8] = text
    assert IC.predecessor_evidence(multi=m3, ev=_ev([], m3.bodies), sym="BLK", succession=succ,
                                   candidates=[1364742], mic="XNYS") is None
    assert not IC.predecessor_evidence(multi=m, ev=_ev([], m.bodies), sym="BLK", succession=succ, candidates=[1364742],
                                       mic="XNAS")["ok"]                     # covers on another exchange never pass

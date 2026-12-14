"""Phase 1 closure stage: cancel-aware eligibility (decision 2), 93+2 universe contract (decision 3), raw corporate-action
collector (decision 4), SEC / exchange identity evidence (decision 1). Offline: fake HTTP / fake clients only."""
from __future__ import annotations

import gzip
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from ml_data.pipeline import corporate_actions_raw as CA
from ml_data.pipeline import security_identity_evidence as SI
from ml_data.pipeline import trade_evidence as TE
from ml_data.universes import universe_contract as UC
from ml_data.us.client import AlpacaHTTPResponse

UTC = timezone.utc
BAR = timedelta(minutes=5)


# ================================================================== decision 2: cancel-aware eligibility
def _tr(t: datetime, p: str, u: Optional[str] = None, c=("@",), i: int = 1) -> Dict[str, Any]:
    d = {"t": t.strftime("%Y-%m-%dT%H:%M:%S") + ".000000001Z", "p": float(p), "s": 100, "c": list(c), "i": i, "x": "D", "z": "C"}
    if u:
        d["u"] = u
    return d


def test_eligibility_semantics_v2_excludes_only_withdrawn_prints() -> None:
    t = datetime(2023, 4, 14, 18, 55, tzinfo=UTC)
    assert TE._eligible(_tr(t, "1", "canceled")) and not TE._eligible(_tr(t, "1", "canceled"), TE.ELIGIBILITY_SEMANTICS_V2)
    assert not TE._eligible(_tr(t, "1", "incorrect"), TE.ELIGIBILITY_SEMANTICS_V2)
    assert TE._eligible(_tr(t, "1", "corrected"), TE.ELIGIBILITY_SEMANTICS_V2)          # the valid corrected record
    assert not TE._eligible(_tr(t, "1", None, c=("@", "I")), TE.ELIGIBILITY_SEMANTICS_V2)
    with pytest.raises(ValueError):
        TE._eligible(_tr(t, "1"), "eligibility-v9")


def _window(trades: List[Dict[str, Any]], start: datetime, end: datetime) -> Dict[str, Any]:
    body = {"trades": {"BKNG": trades}, "next_page_token": None}
    return {"kind": "FULL_WINDOW", "start": start, "end": end, "covers": [], "pagination_complete": True, "error": None,
            "pages": [{"body": body, "body_sha256": "x"}]}


def test_cancel_aware_validation_fixes_a_canceled_extreme_and_keeps_raw_counts() -> None:
    ctx_bar = datetime(2023, 4, 14, 18, 55, tzinfo=UTC)
    miss = ctx_bar + BAR * 2
    itv = {"interval_id": "I", "symbol": "BKNG", "timestamps_utc": [miss.isoformat()]}
    trades = [_tr(ctx_bar + timedelta(seconds=10), "2646.46", i=1), _tr(ctx_bar + timedelta(seconds=20), "2643.39", i=2),
              _tr(ctx_bar + timedelta(seconds=30), "2647.88", "canceled", i=3),                     # withdrawn high
              _tr(miss + timedelta(seconds=5), "2645.00", c=("@", "I"), i=4),
              _tr(miss + timedelta(seconds=9), "2645.10", "canceled", c=("@", "I"), i=5)]
    w = _window(trades, ctx_bar, miss + BAR)
    w["covers"] = [miss.isoformat()]
    ctx = {ctx_bar.isoformat(): {"high": D("2646.46"), "low": D("2643.39")}}
    a1 = TE.analyze_evidence(itv, [w], ctx)
    a2 = TE.analyze_evidence(itv, [w], ctx, eligibility_semantics=TE.ELIGIBILITY_SEMANTICS_V2)
    assert a1["rules_validation"]["status"] == "FAILED" and a2["rules_validation"]["status"] == "PASSED"
    pb = a2["per_bar"][miss.isoformat()]
    assert pb["total_trades"] == 2 and pb["ohlc_eligible_count"] == 0                     # raw prints kept
    assert pb["update_status_counts"] == {"<NONE>": 1, "canceled": 1} and pb["withdrawn_prints_excluded"] == 1   # counted even if also condition-ineligible
    assert a2["rules_validation"]["eligibility_semantics"] == TE.ELIGIBILITY_SEMANTICS_V2
    assert a2["missing_bar_trade_conditions"]["update_status_histogram"] == {"<NONE>": 1, "canceled": 1}
    assert "update_status_counts" not in a1["per_bar"][miss.isoformat()]                    # v1 output unchanged in shape


# ================================================================== decision 3: universe contract
def _cand(extra: Optional[List[Dict[str, Any]]] = None) -> Tuple[Dict[str, Any], Dict[str, str]]:
    mem = [{"symbol": f"S{i:02d}", "instrument_id": f"ID{i}", "asset_type": "EQUITY"} for i in range(93)]
    mem += [{"symbol": "QQQ", "instrument_id": "IDQ", "asset_type": "ETF"}, {"symbol": "SPY", "instrument_id": "IDS", "asset_type": "ETF"}]
    mem += extra or []
    return {"universe_id": "c", "universe_version": "1", "members": mem, "exclusions": [{"symbol": "SQ"}]}, \
        {f"ID{i}": "COMMON_STOCK" for i in range(93)}


def test_universe_split_93_plus_2_and_approval_gate() -> None:
    cand, types = _cand()
    eq, et = UC.split_candidate_universe(cand, types)
    assert (eq["member_count"], et["member_count"]) == (93, 2)
    assert eq["status"] == et["status"] == "DRAFT_PENDING_IDENTITY_VERIFICATION"
    assert et["policy"]["instrument_type"] == "ETF" and eq["policy"]["instrument_type"] == "common_adr"
    assert eq["candidate_exclusions"] == [{"symbol": "SQ"}]
    with pytest.raises(UC.UniverseContractError, match="without VERIFIED"):
        UC.approve_after_identity(eq, {m["symbol"]: {"status": "VERIFIED"} for m in eq["members"][:-1]})
    ok = UC.approve_after_identity(et, {"QQQ": {"status": "VERIFIED"}, "SPY": {"status": "VERIFIED"}})
    assert ok["status"] == "APPROVED"


@pytest.mark.parametrize("mutate, msg", [
    (lambda c, t: c["members"].append(dict(c["members"][0])), "duplicate"),
    (lambda c, t: t.__setitem__("IDQ", "COMMON_STOCK"), "ETF present in the common-stock security master"),
    (lambda c, t: t.__setitem__("ID0", "ETF"), "not in"),
])
def test_universe_contract_rejects_conflicts(mutate: Any, msg: str) -> None:
    cand, types = _cand()
    mutate(cand, types)
    with pytest.raises(UC.UniverseContractError, match=msg):
        UC.split_candidate_universe(cand, types)


# ================================================================== decision 4: raw corporate-action collector
class FakeCA:
    data_base_url = "https://data.alpaca.markets"

    def __init__(self, pages: List[Dict[str, Any]], fail_at: Optional[int] = None) -> None:
        self.pages, self.fail_at, self.calls = pages, fail_at, []

    def request(self, target: str, path: str, *, method: str, params: Dict[str, Any]) -> AlpacaHTTPResponse:
        assert (target, path, method) == ("data", "/v1/corporate-actions", "GET")
        self.calls.append(dict(params))
        i = int(params.get("page_token") or 0)
        if self.fail_at is not None and i == self.fail_at:
            raise RuntimeError("HTTP 500")
        return AlpacaHTTPResponse(200, self.pages[i], {"X-Request-ID": f"r{i}"})


PAGES = [{"corporate_actions": {"forward_splits": [{"symbol": "ISRG", "new_rate": 3, "old_rate": 1, "ex_date": "2021-10-05"}]},
          "next_page_token": "1"},
         {"corporate_actions": {"cash_dividends": [{"symbol": "KO", "rate": None, "ex_date": "2024-03-14"}],
                                "mystery_events": [{"symbol": "X"}]}, "next_page_token": None}]


def test_ca_collector_pages_hashes_interruption_resume_and_audit(tmp_path: Path) -> None:
    out = tmp_path / "ca"
    with pytest.raises(RuntimeError):
        CA.CorporateActionsRawCollector(client=FakeCA(PAGES, fail_at=1), output_dir=out).fetch(symbols=["ISRG", "KO"])
    assert not (out / "fetch_meta.json").exists() and (out / "checkpoint.json").is_file()
    c2 = FakeCA(PAGES)
    m = CA.CorporateActionsRawCollector(client=c2, output_dir=out).fetch(symbols=["ISRG", "KO"])
    assert m["status"] == "COMPLETE" and m["requests_made_this_run"] == 1 and c2.calls[0]["page_token"] == "1"
    assert m["request_params"]["data_quality"] == "all" and len(m["pages"]) == 2
    assert m["counts_by_group"] == {"cash_dividends": 1, "forward_splits": 1, "mystery_events": 1}
    assert [r["group"] for r in m["unknown_group_records"]] == ["mystery_events"]
    assert m["incomplete_records"][0]["missing_fields"] == ["rate"]
    pg = json.loads(gzip.decompress((out / "pages" / "page_0000.json.gz").read_bytes()))
    assert pg["request_id"] == "r0" and pg["request_params"]["symbols"] == "ISRG,KO"
    c3 = FakeCA(PAGES)
    assert CA.CorporateActionsRawCollector(client=c3, output_dir=out).fetch(symbols=["ISRG", "KO"])["requests_made_this_run"] == 0
    assert c3.calls == []
    (out / "pages" / "page_0001.json.gz").write_bytes(gzip.compress(b"{}"))
    with pytest.raises(RuntimeError, match="hash mismatch"):
        CA.CorporateActionsRawCollector(client=c3, output_dir=out).fetch(symbols=["ISRG", "KO"])
    with pytest.raises(RuntimeError, match="different request fingerprint"):
        CA.CorporateActionsRawCollector(client=c3, output_dir=out).fetch(symbols=["KO"])


def test_ca_collector_repeated_token_is_incomplete_and_pilot_dirs_refused(tmp_path: Path) -> None:
    loop = [{"corporate_actions": {}, "next_page_token": "1"}, {"corporate_actions": {}, "next_page_token": "1"}]
    m = CA.CorporateActionsRawCollector(client=FakeCA(loop), output_dir=tmp_path / "x").fetch(symbols=["KO"])
    assert m["status"] == "INCOMPLETE_REPEATED_PAGE_TOKEN" and not (tmp_path / "x" / "fetch_meta.json").exists()
    with pytest.raises(ValueError):
        CA.CorporateActionsRawCollector(client=FakeCA(loop), output_dir=tmp_path / "pilot_sip_y")


def test_ca_pipeline_refuses_unverified_cohort_mapping() -> None:
    from ml_data.pipeline import corporate_actions_ingestion as CI

    with pytest.raises(PermissionError, match="without verified"):
        CI.run_pilot_corporate_actions(symbols=["BKNG", "ISRG"], output_dir="local_market_data/_never_written",
                                       dotenv_path="__no_such_env__")


# ================================================================== decision 1: SEC / exchange identity evidence
CIK = 18230


def _sub(filings: List[Tuple[str, str, str]], tickers=("CAT",), exchanges=("NYSE",)) -> bytes:
    return json.dumps({"name": "CATERPILLAR INC", "tickers": list(tickers), "exchanges": list(exchanges), "formerNames": [],
                       "filings": {"recent": {"accessionNumber": [a for a, _, _ in filings], "filingDate": [d for _, d, _ in filings],
                                              "form": [f for _, _, f in filings], "reportDate": [""] * len(filings),
                                              "primaryDocument": ["x.htm"] * len(filings)}, "files": []}}).encode()


def _cover(sym: str = "CAT", ex: str = "NYSE", title: str = "Common Stock ($1.00 par value)") -> bytes:
    return (f"<html><body><table><tr><td>Trading Symbol</td><td>{sym}</td></tr><tr><td>Security Exchange Name</td><td>{ex}</td></tr>"
            f"<tr><td>Title of 12(b) Security</td><td>{title}</td></tr></table></body></html>").encode()


FS = b"<FilingSummary><MyReports><Report><ShortName>Cover</ShortName><HtmlFileName>R1.htm</HtmlFileName></Report></MyReports></FilingSummary>"
FILINGS = [("0000018230-19-000100", "2019-11-01", "10-Q"), ("0000018230-20-000010", "2020-02-14", "10-K")] + \
          [(f"0000018230-{y % 100:02d}-000010", f"20{y % 100:02d}-02-14", "10-K") for y in range(2021, 2027)]


def _site(filings=FILINGS, cover_overrides: Optional[Dict[str, bytes]] = None) -> Dict[str, bytes]:
    site = {SI.SEC_TICKERS_URL: json.dumps({"fields": ["cik", "name", "ticker", "exchange"],
                                            "data": [[CIK, "CATERPILLAR INC", "CAT", "NYSE"]]}).encode(),
            SI.SEC_SUBMISSIONS_URL.format(cik=CIK): _sub(filings),
            SI.DIRECTORY_URLS[0]: b"Symbol|Security Name|ETF|Test Issue\nAAPL|Apple|N|N\nFile Creation Time: 1201202618:00|||\n",
            SI.DIRECTORY_URLS[1]: b"ACT Symbol|Security Name|Exchange|ETF|Test Issue\nCAT|Caterpillar|N|N|N\n"
                                  b"File Creation Time: 1201202618:00||||\n"}
    for a, _d, _f in filings:
        acc = a.replace("-", "")
        site[SI.SEC_ARCHIVE_URL.format(cik=CIK, acc=acc, file="FilingSummary.xml")] = FS
        site[SI.SEC_ARCHIVE_URL.format(cik=CIK, acc=acc, file="R1.htm")] = (cover_overrides or {}).get(a, _cover())
    return site


def _getter(site: Dict[str, bytes], calls: List[str]):
    def get(url: str):
        calls.append(url)
        return (200, site[url], {}, url) if url in site else (404, b"", {}, url)
    return get


@dataclass
class Sec:
    current_ticker: str = "CAT"
    exchange_mic: str = "XNYS"
    instrument_id: str = "US:NYSE:EQUITY:CAT#x"


class Master:
    securities = {"US:NYSE:EQUITY:CAT#x": Sec()}


def _run(tmp: Path, site: Dict[str, bytes]) -> Tuple[Dict[str, Any], List[str]]:
    calls: List[str] = []
    arc = SI.EvidenceArchive(tmp / "ev", _getter(site, calls), sleep=lambda s: None)
    SI.collect(archive=arc, symbols=["CAT"])
    return SI.adjudicate(archive=arc, symbols=["CAT"], security_master=Master())["securities"]["CAT"], calls


def test_identity_verified_only_with_the_full_evidence_chain(tmp_path: Path) -> None:
    v, calls = _run(tmp_path, _site())
    assert v["status"] == "VERIFIED" and v["failed"] == [] and v["cik"] == CIK
    assert v["checks"]["CONTINUITY"]["annual_reports"] == 7 and v["listing_date"].startswith("UNKNOWN")
    calls2: List[str] = []
    arc = SI.EvidenceArchive(tmp_path / "ev", _getter(_site(), calls2), sleep=lambda s: None)
    SI.collect(archive=arc, symbols=["CAT"])
    assert calls2 == []                                                    # resume: every item archived and verified


@pytest.mark.parametrize("mutate, failed", [
    (lambda f, c: c.update({"0000018230-19-000100": _cover(sym="CATX")}), "BOUNDARY_PRE"),
    (lambda f, c: f.append(("0000018230-19-000999", "2019-12-15", "25-NSE")), "NO_DELISTING"),
    (lambda f, c: c.update({"0000018230-23-000010": _cover(ex="Nasdaq")}), "CONTINUITY"),
    (lambda f, c: c.update({"0000018230-20-000010": _cover(title="Preferred Stock")}), "SECURITY_CLASS"),
])
def test_identity_failures_stay_unverified(tmp_path: Path, mutate: Any, failed: str) -> None:
    filings, covers = list(FILINGS), {}
    mutate(filings, covers)
    v, _ = _run(tmp_path, _site(sorted(filings, key=lambda x: x[1]), covers))
    assert v["status"] == "UNVERIFIED" and failed in v["failed"]


def test_identity_lookup_alone_never_verifies(tmp_path: Path) -> None:
    site = _site()
    site.pop(SI.SEC_SUBMISSIONS_URL.format(cik=CIK))
    v, _ = _run(tmp_path, site)
    assert v["status"] == "UNVERIFIED" and "ISSUER_CIK" in v["failed"]


def test_archive_tamper_rate_limit_user_agent_and_throttling(tmp_path: Path) -> None:
    waits: List[float] = []
    now = [0.0]
    arc = SI.EvidenceArchive(tmp_path / "a", _getter({"u1.json": b"[1]", "u2.json": b"[2]"}, []), sleep=waits.append, clock=lambda: now[0])
    arc.get("u1.json")
    arc.get("u2.json")
    assert waits and abs(waits[0] - SI.MIN_INTERVAL_S) < 1e-9                # <= 5 requests / second
    body_p, _m = arc._paths("u1.json")
    body_p.write_bytes(b"tampered")
    with pytest.raises(RuntimeError, match="hash check"):
        arc.get("u1.json")
    with pytest.raises(ValueError, match="SEC_USER_AGENT"):
        SI.urllib_getter("python-urllib")
    busy = SI.EvidenceArchive(tmp_path / "b", lambda u: (429, b"", {}, u), sleep=lambda s: None)
    with pytest.raises(RuntimeError, match="HTTP 429"):
        busy.get("u3")
    assert busy.cached("u3") is None and not list((tmp_path / "b" / "raw").glob("*.meta.json"))   # not recorded: retried later
    with pytest.raises(LookupError):
        SI.EvidenceArchive(tmp_path / "c", None, offline=True).get("u4")


# ------------------------------------------------------------------ SEC retrieval preflight (dry-run, backoff, validation)
def test_plan_dry_run_is_offline_and_creates_nothing(tmp_path: Path) -> None:
    from ml_data.pipeline.b2_2_reclassify import no_network

    out = tmp_path / "fresh"
    with no_network() as att:
        arc = SI.EvidenceArchive(out, None, offline=True)
        p = SI.plan(archive=arc, manifest=SI.pilot_manifest(["cohort1", "cohort2"]), security_master=Master(),
                    exchange_directories=False)
    assert att["connect_attempts"] == 0 and not out.exists()
    assert len(p["securities"]) == 40 and p["fresh"] and len(p["unresolved_cik"]) == 40   # no CIK invented
    assert all(s["cik"] is None and s["cik_status"].startswith("NOT_YET_RETRIEVED") for s in p["securities"])
    assert p["request_estimate"]["fixed"] == 1 and p["request_estimate"]["submissions"] == 40


def test_backoff_then_success_and_invalid_bodies_are_never_archived(tmp_path: Path) -> None:
    answers = [(503, b"", {}, "u.json"), (429, b"", {"retry-after": "7"}, "u.json"), (200, b'{"ok": 1}', {}, "u.json")]
    waits: List[float] = []
    arc = SI.EvidenceArchive(tmp_path / "a", lambda u: answers.pop(0), sleep=waits.append)
    assert arc.get("u.json") == b'{"ok": 1}' and waits[:2] == [SI.BACKOFF_S[0], 7.0] and arc.requests == 3
    bad = SI.EvidenceArchive(tmp_path / "b", lambda u: (200, b"<html>truncated", {}, u), sleep=lambda s: None)
    with pytest.raises(RuntimeError, match="invalid response body"):
        bad.get("x.json")
    assert not list((tmp_path / "b" / "raw").glob("*"))


def test_collect_without_exchange_directories(tmp_path: Path) -> None:
    calls: List[str] = []
    arc = SI.EvidenceArchive(tmp_path / "ev", _getter(_site(), calls), sleep=lambda s: None)
    SI.collect(archive=arc, symbols=["CAT"], exchange_directories=False)
    assert not any(u in calls for u in SI.DIRECTORY_URLS) and SI.SEC_TICKERS_URL in calls

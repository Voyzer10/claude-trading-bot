"""Stage B2.2: approved remediation (D1 MWCB edges, D2 corrections, D3 regular-only context, D4 full-session
evidence, D5 cohort-neutral reports). Local fixtures only (fake clients / transports); no network."""
from __future__ import annotations

import gzip
import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest

from ml_data.calendars.us_equity import USEquityCalendarAdapter
from ml_data.pipeline import b2_2_reclassify as R
from ml_data.pipeline import full_session_evidence as FS
from ml_data.pipeline import gap_recovery as GR
from ml_data.pipeline import gap_reports as REP
from ml_data.pipeline import mwcb_reopening as M
from ml_data.pipeline import trade_evidence as TE
from ml_data.pipeline.b2_1_audit import foreign_tickers
from ml_data.us.client import AlpacaHTTPResponse

from .test_phase1_stage_b_d1_trade_evidence import CTX, ROOT, T0, FakeClient, _classify, _ctx_trades, _odd, _trade, _z

UTC = timezone.utc
BAR = timedelta(minutes=5)
NS = 1_000_000_000
EVENTS = {e.trading_date: e for e in GR.DEFAULT_OFFICIAL_HALT_EVENTS if e.event_type == "MWCB"}


def _ns(dt: datetime) -> int:
    return int(dt.timestamp()) * NS + dt.microsecond * 1000


def _tr(dt: datetime, conds: Sequence[str], x: str = "N", s: int = 100, i: int = 1) -> Dict[str, Any]:
    return {"t": _z(dt, f".{dt.microsecond:06d}000"), "ns": _ns(dt), "x": x, "p": 100.0, "s": s, "c": list(conds), "i": i,
            "window_index": 0, "page_index": 0, "page_sha256": "h"}


# ================================================================== D1: exact MWCB windows and reopening extensions
def test_event_windows_keep_exact_official_seconds() -> None:
    ev16 = M.event_window(EVENTS["2020-03-16"])
    assert ev16.trigger_utc == datetime(2020, 3, 16, 13, 30, 1, tzinfo=UTC)          # 09:30:01 ET, not rounded
    assert ev16.resume_utc == datetime(2020, 3, 16, 13, 45, 1, tzinfo=UTC)
    assert ev16.reopen_bound_utc == ev16.resume_utc + timedelta(minutes=15)
    o = {t: M.bar_overlap(datetime(2020, 3, 16, 13, t, tzinfo=UTC), ev16) for t in (25, 30, 35, 40, 45, 50)}
    assert [(o[t]["relation"], o[t]["overlap_seconds"]) for t in (25, 30, 35, 40, 45, 50)] == [
        ("NONE", 0), ("PARTIAL", 299), ("FULL", 300), ("FULL", 300), ("PARTIAL", 1), ("NONE", 0)]
    ev09 = M.event_window(EVENTS["2020-03-09"])
    assert M.bar_overlap(datetime(2020, 3, 9, 13, 45, tzinfo=UTC), ev09)["overlap_seconds"] == 253   # 09:45:00-09:49:13
    assert M.bar_overlap(datetime(2020, 3, 9, 13, 30, tzinfo=UTC), ev09)["overlap_seconds"] == 47    # 09:34:13-09:35:00


def _record(sym: str, exch: str, ts: datetime, date: str) -> Dict[str, Any]:
    venue = "NYSE" if exch == "XNYS" else "NASDAQ"
    return {"symbol": sym, "exchange": exch, "instrument_id": f"US:{venue}:EQUITY:{sym}#abc", "interval_id": "I1",
            "timestamp_start_utc": ts.isoformat(), "trading_date": date}


def _summary(trades_in_bar: int, eligible: int = 0, validated: bool = True, complete: bool = True) -> Dict[str, Any]:
    return {"covered_by_own_window": True, "total_trades": trades_in_bar, "ohlc_eligible_count": eligible,
            "eligibility_rules_validated": validated, "eligibility_rules_status": "PASSED" if validated else "FAILED",
            "probe_windows": [{"pagination_complete": complete}]}


META = {"symbol": "CRM", "interval_id": "I1", "raw_gz_path": "x/I1.v2.json.gz", "raw_gz_sha256": "g",
        "raw_payload_sha256": "p", "query_fingerprint": "q"}


def _eval(trades: List[Dict[str, Any]], bar: datetime, *, sym: str = "CRM", exch: str = "XNYS",
          date: str = "2020-03-09", summary: Optional[Dict[str, Any]] = None, meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    b0, b1 = _ns(bar), _ns(bar + BAR)
    in_bar = [t for t in trades if b0 <= t["ns"] < b1]
    return M.evaluate_edge_bar(record=_record(sym, exch, bar, date),
                               bar_summary=summary or _summary(len(in_bar), sum(TE._eligible(t) for t in in_bar)),
                               trades=sorted(trades, key=lambda t: t["ns"]), archive_meta=meta or {**META, "symbol": sym},
                               evidence_symbol=sym, ev=M.event_window(EVENTS[date]), is_eligible=TE._eligible)


PRE = datetime(2020, 3, 9, 13, 34, 12, tzinfo=UTC)                 # last print before the 09:34:13 trigger
REOPEN = datetime(2020, 3, 9, 13, 55, 42, 75000, tzinfo=UTC)       # CRM's NYSE re-opening print (condition 5)


def test_partial_overlap_bar_with_no_prints_is_promoted() -> None:
    d = _eval([_tr(PRE, []), _tr(REOPEN, ["5"])], datetime(2020, 3, 9, 13, 45, tzinfo=UTC))
    assert d["promoted"] and d["window_type"] == M.WINDOW_GLOBAL_PARTIAL and d["overlap"]["overlap_seconds"] == 253


def test_partial_overlap_with_an_eligible_print_is_not_promoted() -> None:
    d = _eval([_tr(PRE, []), _tr(datetime(2020, 3, 9, 13, 49, 30, tzinfo=UTC), []), _tr(REOPEN, ["5"])],
              datetime(2020, 3, 9, 13, 45, tzinfo=UTC))
    assert not d["promoted"] and "OHLC_ELIGIBLE_PRINTS_IN_BAR" in d["reasons"]


def test_excluded_prints_need_validated_rules() -> None:
    odd = [_tr(PRE, []), _tr(datetime(2020, 3, 9, 13, 46, tzinfo=UTC), ["I"], s=5), _tr(REOPEN, ["5"])]
    bar = datetime(2020, 3, 9, 13, 45, tzinfo=UTC)
    assert _eval(odd, bar)["promoted"]                                     # all ineligible, rules validated
    d = _eval(odd, bar, summary=_summary(1, 0, validated=False))
    assert not d["promoted"] and any(r.startswith("INELIGIBLE_PRINTS_BUT_RULES_NOT_VALIDATED") for r in d["reasons"])


def test_symbol_reopening_extension_needs_a_condition_5_primary_print() -> None:
    bar = datetime(2020, 3, 9, 13, 50, tzinfo=UTC)                       # after the 09:49:13 resume, no halt overlap
    d = _eval([_tr(PRE, []), _tr(REOPEN, ["5"])], bar)
    assert d["promoted"] and d["window_type"] == M.WINDOW_SYMBOL_EXTENSION
    assert d["symbol_reopening"]["x"] == "N" and d["symbol_reopening"]["c"] == ["5"]


def test_missing_reopening_print_is_not_promoted() -> None:
    bar = datetime(2020, 3, 9, 13, 50, tzinfo=UTC)
    d = _eval([_tr(PRE, []), _tr(REOPEN, [])], bar)                       # later first trade, but no condition 5
    assert not d["promoted"] and "NO_CONDITION_5_REOPENING_PRINT_WITHIN_DOCUMENTED_BOUND" in d["reasons"]


@pytest.mark.parametrize("trades, reason", [
    ([_tr(REOPEN, ["5"], x="P")], "CONDITION_5_PRINT_NOT_FROM_PRIMARY_EXCHANGE(x=P)"),
    ([_tr(datetime(2020, 3, 9, 14, 5, tzinfo=UTC), ["5"])], "NO_CONDITION_5_REOPENING_PRINT_WITHIN_DOCUMENTED_BOUND"),
    ([_tr(datetime(2020, 3, 9, 13, 55, 10, tzinfo=UTC), [], x="P"), _tr(REOPEN, ["5"])],
     "OHLC_ELIGIBLE_PRINT_BEFORE_REOPENING_PRINT"),
])
def test_unrelated_first_prints_never_create_a_halt(trades: List[Dict[str, Any]], reason: str) -> None:
    d = _eval([_tr(PRE, [])] + trades, datetime(2020, 3, 9, 13, 50, tzinfo=UTC))
    assert not d["promoted"] and reason in d["reasons"]


def test_bar_ending_after_the_reopening_print_and_identity_problems_are_refused() -> None:
    early = datetime(2020, 3, 9, 13, 52, 30, tzinfo=UTC)
    d = _eval([_tr(PRE, []), _tr(early, ["5"])], datetime(2020, 3, 9, 13, 50, tzinfo=UTC))
    assert not d["promoted"]                                               # the 5-print lies inside the bar itself
    d = _eval([_tr(PRE, []), _tr(REOPEN, ["5"])], datetime(2020, 3, 9, 13, 45, tzinfo=UTC), meta={**META, "symbol": "LLY"})
    assert not d["promoted"] and "SYMBOL_MISMATCH" in d["reasons"]
    d = _eval([_tr(PRE, []), _tr(REOPEN, ["5"])], datetime(2020, 3, 9, 13, 45, tzinfo=UTC),
              summary=_summary(0, complete=False))
    assert not d["promoted"] and "TRADE_EVIDENCE_INCOMPLETE" in d["reasons"]


# ================================================================== D3: regular-session-only rule validation
def _session_of() -> Any:
    return USEquityCalendarAdapter(calendar_id="XNAS").classify_session


def _pre_t_window() -> Dict[str, Any]:
    """BKNG interval on 2024-06-12 09:35 ET (4 bars) with a pre-market context bar whose prints all carry T."""
    t0 = datetime(2024, 6, 12, 13, 35, tzinfo=UTC)
    itv = {"interval_id": "BKNG_X", "symbol": "BKNG", "timestamps_utc": [(t0 + BAR * k).isoformat() for k in range(4)]}
    trades = [_trade(t0 - BAR * 2 + timedelta(seconds=10), "3770.5", 100, ["@", "T"], 1),       # 09:25 pre-market
              _trade(t0 - BAR * 2 + timedelta(seconds=20), "3769.0", 100, ["@", "T"], 2),
              _trade(t0 - BAR + timedelta(seconds=10), "3770.5", 100, ["@"], 3),                 # 09:30 regular
              _trade(t0 - BAR + timedelta(seconds=20), "3769.0", 100, ["@"], 4),
              _trade(t0 + timedelta(seconds=40), "3770.1", 2, ["@", "I"], 5)]
    return {"itv": itv, "trades": trades, "t0": t0}


def _windows(itv: Dict[str, Any], trades: List[Dict[str, Any]], **plan: Any) -> List[Dict[str, Any]]:
    out = []
    for w in TE.plan_trade_windows(itv, 15, **plan):
        res = TE.fetch_window_pages(FakeClient(trades), symbol=itv["symbol"], start=w["start"], end=w["end"])
        out.append({**w, **res})
    return out


def test_premarket_T_context_is_excluded_and_regular_context_validates() -> None:
    f = _pre_t_window()
    hl = {"high": D("3770.5"), "low": D("3769.0")}
    ctx = {(f["t0"] - BAR * 2).isoformat(): hl, (f["t0"] - BAR).isoformat(): hl}
    legacy = TE.analyze_evidence(f["itv"], _windows(f["itv"], f["trades"]), ctx)
    assert legacy["rules_validation"]["status"] == "FAILED"                # T prints excluded -> 09:25 bar inconsistent
    a = TE.analyze_evidence(f["itv"], _windows(f["itv"], f["trades"]), ctx, session_of=_session_of())
    rv = a["rules_validation"]
    assert rv["status"] == "PASSED" and rv["context_session_policy"] == "REGULAR_ONLY"
    assert rv["excluded_context_bars"] == [{"bar_utc": (f["t0"] - BAR * 2).isoformat(), "session": "PRE_MARKET"}]
    assert [d["session"] for d in rv["details"]] == ["REGULAR"]


def test_only_extended_hours_context_is_not_validation() -> None:
    f = _pre_t_window()
    ctx = {(f["t0"] - BAR * 2).isoformat(): {"high": D("3770.5"), "low": D("3769.0")}}
    a = TE.analyze_evidence(f["itv"], _windows(f["itv"], f["trades"]), ctx, session_of=_session_of())
    assert a["rules_validation"]["status"] == "NO_REGULAR_CONTEXT"
    ev = {**a["interval_summary"], "per_bar": a["per_bar"]}
    rec_itv = {**f["itv"], "timestamps_utc": f["itv"]["timestamps_utc"]}
    assert _classify(ev, rec_itv, 0) == GR.GapClassification.UNRESOLVED   # odd lots only, rules not validated


def test_regular_only_analysis_is_deterministic() -> None:
    f = _pre_t_window()
    hl = {"high": D("3770.5"), "low": D("3769.0")}
    ctx = {(f["t0"] - BAR * 2).isoformat(): hl, (f["t0"] - BAR).isoformat(): hl}
    runs = [json.dumps(TE.analyze_evidence(f["itv"], _windows(f["itv"], f["trades"]), ctx, session_of=_session_of()),
                       sort_keys=True, default=str) for _ in range(2)]
    assert runs[0] == runs[1]


# ================================================================== D4: one full regular-session query
SESSION = (datetime(2024, 6, 12, 13, 30, tzinfo=UTC), datetime(2024, 6, 12, 20, 0, tzinfo=UTC))


def _long_itv(n: int = 20) -> Dict[str, Any]:
    t0 = datetime(2024, 6, 12, 13, 40, tzinfo=UTC)                         # 09:40 ET: 09:30/09:35 present context
    return {"interval_id": f"BKNG_LONG_{n}", "symbol": "BKNG", "trading_date": "2024-06-12", "bar_count": n,
            "timestamps_utc": [(t0 + BAR * k).isoformat() for k in range(n)]}


def _session_trades() -> List[Dict[str, Any]]:
    o = datetime(2024, 6, 12, 13, 30, tzinfo=UTC)
    out = [_trade(o, "3770.5", 100, ["@"], 1, frac=".000000000"),                        # exactly at the open: inside
           _trade(o + timedelta(seconds=30), "3769.0", 100, ["@"], 2),
           _trade(o + BAR + timedelta(seconds=10), "3770.5", 100, ["@"], 3),
           _trade(o + BAR + timedelta(seconds=20), "3769.0", 100, ["@"], 4),
           _trade(SESSION[1], "3999.0", 100, ["@"], 99, frac=".000000000")]              # exactly at the close: outside
    out += [_odd(o + BAR * k, 10 + k) for k in (2, 3, 5)]                                # odd lots in 3 missing bars
    return out


CTX_SESSION = {(SESSION[0] + BAR * k).isoformat(): {"high": D("3770.5"), "low": D("3769.0")} for k in (0, 1)}


def _collect_fs(tmp: Path, client: Any, itv: Dict[str, Any], ctx: Any = CTX_SESSION, max_pages: int = 50) -> Dict[str, Any]:
    return TE.collect_trade_evidence(client=client, interval=itv, out_dir=str(tmp), context_bars=ctx,
                                     full_window_max_bars=15, provider_host="https://data.alpaca.markets",
                                     max_pages=max_pages, session_bounds=SESSION, session_of=_session_of())


def test_full_session_window_plan_and_bounds() -> None:
    w = TE.plan_trade_windows(_long_itv(), 15, session_bounds=SESSION)
    assert [(x["kind"], x["start"], x["end"]) for x in w] == [("FULL_SESSION", SESSION[0], SESSION[1])]
    assert len(TE.plan_trade_windows(_long_itv(), 15)) == 3                  # without bounds: legacy slices
    with pytest.raises(ValueError):
        TE.plan_trade_windows(_long_itv(), 15, session_bounds=(SESSION[0], SESSION[0] + BAR * 10))


def test_full_session_classifies_every_bar_from_its_own_slice(tmp_path: Path) -> None:
    itv = _long_itv()
    ev = _collect_fs(tmp_path, FakeClient(_session_trades(), page_size=3), itv)
    assert ev["window_kinds"] == ["FULL_SESSION"] and ev["full_window_covered"]
    w = ev["windows"][0]
    assert w["pages_fetched"] == ev["requests_made"] > 1 and w["pagination_complete"]
    assert w["trades_outside_half_open_window"] == 1                          # the close-boundary trade
    assert ev["rules_validation"]["status"] == "PASSED"
    classes = [_classify(ev, itv, k).value for k in range(len(itv["timestamps_utc"]))]
    assert classes.count("VERIFIED_NO_TRADE") == 3 and classes.count("PROVIDER_DATA_GAP") == 17
    hist = ev["per_bar"][itv["timestamps_utc"][0]]["top_conditions"]
    assert hist == [{"conditions": "@,I", "count": 1}]


def test_full_session_interruption_resume_and_tamper(tmp_path: Path) -> None:
    itv = _long_itv()
    with pytest.raises(RuntimeError):
        _collect_fs(tmp_path, FakeClient(_session_trades(), fault="HTTP_ERROR"), itv)
    assert not list(tmp_path.glob("*.v2.*"))                                 # nothing archived after an interruption
    first = _collect_fs(tmp_path, FakeClient(_session_trades(), page_size=3), itv)
    again = _collect_fs(tmp_path, None, itv)                                  # offline resume
    assert again["reused"] and again["requests_made"] == 0 and again["per_bar"] == first["per_bar"]
    gz = tmp_path / f"{itv['interval_id']}.v2.json.gz"
    gz.write_bytes(gzip.compress(gzip.decompress(gz.read_bytes()) + b" ", mtime=0))
    with pytest.raises(RuntimeError, match="TAMPERED"):
        _collect_fs(tmp_path, None, itv)


def test_full_session_duplicates_conflicts_and_incomplete(tmp_path: Path) -> None:
    itv = _long_itv()
    dup = _collect_fs(tmp_path / "d", FakeClient(_session_trades(), page_size=3, dup_across_pages=True), itv)
    assert dup["windows"][0]["duplicate_trades_removed"] > 0 and dup["windows"][0]["usable"]
    con = _collect_fs(tmp_path / "c", FakeClient(_session_trades(), page_size=3, conflict_across_pages=True), itv)
    assert not con["windows"][0]["usable"]
    assert {_classify(con, itv, k).value for k in range(20)} == {"UNRESOLVED"}
    bad = _collect_fs(tmp_path / "m", FakeClient(_session_trades(), fault="MALFORMED"), itv)
    assert {_classify(bad, itv, k).value for k in range(20)} == {"UNRESOLVED"}
    cap = _collect_fs(tmp_path / "p", FakeClient(_session_trades(), page_size=2), itv, max_pages=2)
    assert cap["windows"][0]["error"] == "MAX_PAGES_2_REACHED"
    assert {_classify(cap, itv, k).value for k in range(20)} == {"UNRESOLVED"}


def test_full_session_without_regular_context(tmp_path: Path) -> None:
    itv = _long_itv()
    ev = _collect_fs(tmp_path, FakeClient(_session_trades()), itv, ctx={})
    assert ev["rules_validation"]["status"] == "NO_CONTEXT_BARS"
    classes = [_classify(ev, itv, k).value for k in range(20)]
    assert classes.count("UNRESOLVED") == 3 and classes.count("PROVIDER_DATA_GAP") == 17   # odd lots need validation


# ================================================================== D5: cohort-neutral reports
def _rows(sym_cls: Dict[str, Dict[str, int]], date: str = "2022-01-26") -> List[Dict[str, Any]]:
    out = []
    for sym, cc in sym_cls.items():
        for cls, n in cc.items():
            out += [{"symbol": sym, "classification": cls, "trading_date": date,
                     "timestamp_start_ny": f"{date}T10:{k:02d}"} for k in range(n)]
    return out


@pytest.mark.parametrize("cohort, rows", [
    (["AAPL", "UNH", "WMT"], _rows({"AAPL": {"VERIFIED_NO_TRADE": 3}, "UNH": {"PROVIDER_DATA_GAP": 2}, "WMT": {"UNRESOLVED": 1}})),
    (["BKNG", "MCD"], _rows({"BKNG": {"VERIFIED_NO_TRADE": 4}, "MCD": {"PROVIDER_DATA_GAP": 1}}, date="2023-01-24")),
])
def test_reports_are_cohort_neutral_complete_and_exact(cohort: List[str], rows: List[Dict[str, Any]]) -> None:
    md = REP.render_gap_recovery_markdown(title="Report", cohort_label="c", source_pilot_dir="src", rows=rows, interval_count=3)
    assert foreign_tickers(md, cohort) == []                                 # no other cohort's symbols
    for c in REP.CLASS_ORDER:                                                 # every class has a row, UNRESOLVED included
        assert f"| `{c}` |" in md
    table = [ln for ln in md.splitlines() if ln.startswith("| `")]
    assert sum(int(ln.split("|")[2]) for ln in table) == len(rows)
    assert f"**Class totals sum to:** `{len(rows)}`" in md
    assert "NOT zero raw prints" in md
    pol = json.dumps(REP.residual_policy(rows))
    assert foreign_tickers(pol, cohort) == [] and "2021-10-25" not in pol and "U..X" not in pol


# ================================================================== end to end: pilot -> B2 -> D4 -> B2.2 (offline)
@pytest.fixture()
def long_gap_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    from ml_data.pipeline import pilot_sip as PS
    from ml_data.us.client import AlpacaCredential, AlpacaDataClient

    monkeypatch.chdir(ROOT)
    d0, mid, end = (datetime(2026, 1, 5, 14, 30, tzinfo=UTC), datetime(2026, 1, 5, 17, 30, tzinfo=UTC),
                    datetime(2026, 1, 5, 21, 0, tzinfo=UTC))
    missing = {datetime(2026, 1, 5, 18, 0, tzinfo=UTC) + BAR * k for k in range(20)}     # one long interval (20 bars)
    calls = {"n": 0}

    def px(t: datetime) -> D:
        return D("150") + D(int(t.timestamp()) // 300 % 97) / D("10")

    def transport(m, url, h, params, to):
        calls["n"] += 1
        s = datetime.fromisoformat(str(params["start"]).replace("Z", "+00:00"))
        e = datetime.fromisoformat(str(params["end"]).replace("Z", "+00:00"))
        t = s.replace(second=0, microsecond=0)
        t -= timedelta(minutes=t.minute % 5)
        bars, trades, i = [], [], 0
        while t <= e:
            p = px(t)
            if t not in missing:
                if t >= s:
                    bars.append({"t": _z(t), "o": str(p), "h": str(p + D("0.5")), "l": str(p - D("0.5")),
                                 "c": str(p + D("0.1")), "v": 300, "n": 2, "vw": str(p)})
                trades += [_trade(t + timedelta(seconds=5), str(p + D("0.5")), 100, ["@"], i),
                           _trade(t + timedelta(seconds=9), str(p - D("0.5")), 200, ["@"], i + 1)]
            if t.minute % 10 == 0:
                trades.append(_trade(t + timedelta(seconds=20), str(p), 3, ["@", "I"], i + 2))   # odd lots, every other bar
            i += 3
            t += BAR
        trades = [x for x in trades if s <= datetime.fromisoformat(x["t"].replace(".000000123Z", "+00:00")) <= e]
        sym = str(params.get("symbols"))
        if url.endswith("/v2/stocks/trades"):
            return AlpacaHTTPResponse(200, {"trades": {sym: trades} if trades else {}, "next_page_token": None}, {"X-Request-ID": "t"})
        return AlpacaHTTPResponse(200, {"bars": {sym: bars}, "next_page_token": None, "feed": "sip"}, {"X-Request-ID": "b"})

    client = AlpacaDataClient(credential=AlpacaCredential("PKTEST1234", "secret", "test"), transport=transport)
    chunks = (("2026", d0, mid), ("2027", mid, end))
    monkeypatch.setattr(PS, "YEAR_CHUNKS", chunks)
    monkeypatch.setattr(GR, "YEAR_CHUNKS", chunks)
    monkeypatch.setattr(PS, "PILOT_START_UTC", d0)
    monkeypatch.setattr(PS, "PILOT_END_UTC", end)
    monkeypatch.setitem(PS.PILOT_COHORTS, "cohort1", PS.PilotCohort("cohort1", ("AAPL",), "u", "t", "p", "u2", "e"))
    monkeypatch.setattr(PS, "build_default_alpaca_client", lambda: client)
    monkeypatch.setattr(PS, "_load_dotenv", lambda *a, **k: {"found": False})
    src = tmp_path / "pilot_v2"
    PS.run_pilot(output_dir=str(src), cohort="cohort1", workers=1)
    ev = tmp_path / "gap_evidence"
    GR.run_recovery_and_audit(source_pilot_dir=str(src), output_dir=str(ev), client=client, symbols=("AAPL",))
    return {"src": src, "ev": ev, "client": client, "calls": calls, "tmp": tmp_path}


def test_end_to_end_full_session_then_offline_reclassification(long_gap_run: Dict[str, Any]) -> None:
    src, ev, tmp = long_gap_run["src"], long_gap_run["ev"], long_gap_run["tmp"]
    md = (ev / "reports" / "phase1_priority4_gap_recovery_report.md").read_text(encoding="utf-8")
    assert foreign_tickers(md, ["AAPL"]) == [] and "| `UNRESOLVED` |" in md     # D5 in the generator itself
    before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in ev.rglob("*") if p.is_file()}
    fs = tmp / "full_session"
    with pytest.raises(ValueError):
        FS.run_full_session_retrieval(evidence_dir=str(ev), source_pilot_dir=str(src), output_dir=str(ev / "x"),
                                      client=long_gap_run["client"])
    res = FS.run_full_session_retrieval(evidence_dir=str(ev), source_pilot_dir=str(src), output_dir=str(fs),
                                        client=long_gap_run["client"])
    assert res["intervals"] == 1 and res["bars"] == 20 and res["requests_made_this_run"] == 1
    assert res["counts"] == {"PROVIDER_DATA_GAP": 10, "VERIFIED_NO_TRADE": 10}           # bar by bar, not wholesale
    calls = long_gap_run["calls"]["n"]
    off = FS.run_full_session_retrieval(evidence_dir=str(ev), source_pilot_dir=str(src), output_dir=str(fs), offline=True)
    assert off["requests_made_this_run"] == 0 and off["counts"] == res["counts"] and long_gap_run["calls"]["n"] == calls

    out1, out2 = tmp / "b22_a", tmp / "b22_b"
    target = json.loads((ev / "reports" / "gap_classification_detailed.json").read_text(encoding="utf-8"))["records"][0]
    corr = ({**R.APPROVED_CORRECTIONS[0], "symbol": "AAPL", "timestamp_start_utc": target["timestamp_start_utc"]},)
    with R.no_network() as attempts:
        r1 = R.reclassify(evidence_dir=str(ev), source_pilot_dir=str(src), output_dir=str(out1),
                          full_session_dir=str(fs), corrections_spec=corr)
        R.reclassify(evidence_dir=str(ev), source_pilot_dir=str(src), output_dir=str(out2),
                     full_session_dir=str(fs), corrections_spec=corr)
    assert attempts["connect_attempts"] == 0
    s = r1["summary"]
    assert s["full_session_intervals_used"] == 1
    assert s["evidence_basis"] == {"PROVIDER_DATA_GAP|FULL_SESSION": 10, "VERIFIED_NO_TRADE|FULL_SESSION": 9,
                                   "UNRESOLVED|FULL_SESSION": 1}            # one bar corrected by the D2 spec
    assert not any(k.endswith("INTERVAL_LEVEL_ONLY") for k in s["evidence_basis"])
    c = json.loads((out1 / "corrections.b2_2.json").read_text(encoding="utf-8"))["corrections"][0]
    assert c["new_classification"] == "UNRESOLVED" and c["previous_classification_original_artifact"]
    assert c["source_artifact_sha256"] == hashlib.sha256((ev / "reports/gap_classification_detailed.json").read_bytes()).hexdigest()
    for name in ("gap_classification_detailed.b2_2.json", "gap_classification_summary.b2_2.json",
                 "reclassification_diff.b2_2.json", "phase1_priority4_gap_recovery_report.b2_2.md"):
        assert (out1 / name).read_bytes() == (out2 / name).read_bytes()               # deterministic
    assert {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in ev.rglob("*") if p.is_file()} == before
    with pytest.raises(FileExistsError):                                              # never into a used directory
        R.reclassify(evidence_dir=str(ev), source_pilot_dir=str(src), output_dir=str(out1), corrections_spec=corr)
    with pytest.raises(ValueError):
        R.check_output_dir(tmp / "pilot_sip_new" / "x")


def test_no_network_guard_blocks_sockets() -> None:
    import socket

    with R.no_network() as attempts:
        with pytest.raises(RuntimeError):
            socket.create_connection(("127.0.0.1", 9))
    assert attempts["connect_attempts"] == 1

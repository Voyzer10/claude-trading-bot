"""Stage B / D1: full-window SIP trade evidence. Local fixtures only (fake HTTP transport); no network."""
from __future__ import annotations

import gzip
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest

from ml_data.calendars.us_equity import USEquityCalendarAdapter
from ml_data.pipeline import gap_recovery as GR
from ml_data.pipeline import trade_evidence as TE
from ml_data.us.client import AlpacaHTTPResponse
from ml_data.us.config import NY_TZ

UTC = timezone.utc
ROOT = Path(__file__).resolve().parents[3]
BAR = timedelta(minutes=5)


def _z(t: datetime, frac: str = "") -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S") + frac + "Z"


def _interval(sym: str, t0: datetime, n: int) -> Dict[str, Any]:
    ts = [(t0 + BAR * k).isoformat() for k in range(n)]
    return {"interval_id": f"{sym}_{t0:%Y%m%d%H%M}_{n}", "symbol": sym, "trading_date": t0.astimezone(NY_TZ).date().isoformat(),
            "bar_count": n, "timestamps_utc": ts}


def _trade(t: datetime, p: str, s: int, conds: Sequence[str], i: int, x: str = "V", frac: str = ".000000123") -> Dict[str, Any]:
    return {"t": _z(t, frac), "p": float(p), "s": s, "c": list(conds), "i": i, "x": x, "z": "C"}


class FakeClient:
    """Serves /v2/stocks/trades from a fixed trade list, ``page_size`` per page; optional faults."""
    data_base_url = "https://data.alpaca.markets"

    def __init__(self, trades: List[Dict[str, Any]], *, page_size: int = 1000, fault: Optional[str] = None,
                 dup_across_pages: bool = False, conflict_across_pages: bool = False) -> None:
        self.trades, self.page_size, self.fault = trades, page_size, fault
        self.dup, self.conflict = dup_across_pages, conflict_across_pages
        self.calls: List[Dict[str, Any]] = []

    def request(self, target: str, path: str, *, params: Dict[str, Any]) -> AlpacaHTTPResponse:
        assert target == "data" and path == "/v2/stocks/trades"
        self.calls.append(dict(params))
        if self.fault == "HTTP_ERROR":
            raise RuntimeError("Alpaca HTTP 403 forbidden: subscription does not permit SIP")
        s = TE.parse_trade_ts_ns(params["start"])
        e = TE.parse_trade_ts_ns(params["end"])
        # like Alpaca: `end` inclusive -> the boundary trade is returned too (the client must filter half-open)
        rows = [t for t in self.trades if s <= TE.parse_trade_ts_ns(t["t"]) <= e]
        k = int(params.get("page_token") or 0)
        page = rows[k:k + self.page_size]
        if k > 0 and self.dup and rows:
            page = [rows[k - 1]] + page                               # last trade of the previous page repeated
        if k > 0 and self.conflict and rows:
            page = [{**rows[k - 1], "p": rows[k - 1]["p"] + 1.0}] + page
        nxt = str(k + self.page_size) if k + self.page_size < len(rows) else None
        if self.fault == "REPEAT_TOKEN" and k > 0:
            nxt = str(k)
        if self.fault == "MALFORMED":
            return AlpacaHTTPResponse(200, {"message": "unexpected"}, {"X-Request-ID": "r"})
        sym = params["symbols"]
        return AlpacaHTTPResponse(200, {"trades": ({sym: page} if page else {}), "next_page_token": nxt, "symbol": sym},
                                  {"X-Request-ID": f"r{k}"})


T0 = datetime(2024, 6, 12, 16, 35, tzinfo=UTC)        # BKNG, 12:35 ET; 4 missing bars 16:35..16:50Z
CTX = {(T0 + BAR * k).isoformat(): {"high": D("3770.50"), "low": D("3769.00")} for k in (-2, -1, 4, 5)}


def _ctx_trades() -> List[Dict[str, Any]]:
    """Present context bars: eligible round lots at exactly the bar high and low, plus odd lots."""
    out, i = [], 1
    for k in (-2, -1, 4, 5):
        b = T0 + BAR * k
        out += [_trade(b + timedelta(seconds=10), "3770.50", 100, ["@"], i), _trade(b + timedelta(seconds=20), "3769.00", 200, ["@"], i + 1),
                _trade(b + timedelta(seconds=30), "3771.90", 3, ["@", "I"], i + 2)]
        i += 3
    return out


def _odd(b: datetime, i: int, sec: int = 40) -> Dict[str, Any]:
    return _trade(b + timedelta(seconds=sec), "3770.10", 2, ["@", "I"], i)


def _collect(tmp: Path, client: Any, itv: Dict[str, Any], *, max_bars: int = 15, ctx=CTX, max_pages: int = 200):
    return TE.collect_trade_evidence(client=client, interval=itv, out_dir=str(tmp), context_bars=ctx,
                                     full_window_max_bars=max_bars, provider_host="https://data.alpaca.markets",
                                     max_pages=max_pages)


def _rec(itv: Dict[str, Any], k: int) -> GR.MissingCandleRecord:
    u = datetime.fromisoformat(itv["timestamps_utc"][k])
    ny = u.astimezone(NY_TZ)
    return GR.MissingCandleRecord(
        instrument_id="US:NASDAQ:EQUITY:BKNG#0", symbol=itv["symbol"], exchange="XNAS", year=u.year,
        timestamp_start_utc=u.isoformat(), timestamp_end_utc=(u + BAR).isoformat(), timestamp_start_ny=ny.isoformat(),
        timestamp_end_ny=(ny + BAR).isoformat(), trading_date=ny.date().isoformat(), trading_session="REGULAR",
        calendar_version="x", source_dataset_id="d", source_manifest_id="d/v1", source_manifest_sha256="s",
        raw_meta_path="m", raw_meta_sha256="h")


def _classify(ev: Dict[str, Any], itv: Dict[str, Any], k: int) -> GR.GapClassification:
    rec = _rec(itv, k)
    return GR.classify_missing_timestamp(
        rec, recovered_bars_by_ts={}, conflict_timestamps=set(), validated_recovered_ts=set(), invalid_recovered_ts=set(),
        trade_summary=TE.trade_summary_for_bar(ev, rec.timestamp_start_utc), calendar=USEquityCalendarAdapter(calendar_id="XNAS"))[0]


# ------------------------------------------------------------------ window construction & sampling

def test_full_window_range_construction() -> None:
    itv = _interval("BKNG", T0, 5)
    (w,) = TE.plan_trade_windows(itv, 15)
    assert w["kind"] == "FULL_WINDOW" and w["start"] == T0 - 2 * BAR and w["end"] == T0 + 5 * BAR + 2 * BAR
    assert w["covers"] == itv["timestamps_utc"]
    slices = TE.plan_trade_windows(itv, 3)                       # legacy: first / middle / last 5-minute slices
    assert [s["start"] for s in slices] == [T0, T0 + 2 * BAR, T0 + 4 * BAR] and all(s["end"] - s["start"] == BAR for s in slices)
    with pytest.raises(ValueError, match="not a contiguous"):
        TE.plan_trade_windows({**itv, "timestamps_utc": [T0.isoformat(), (T0 + 2 * BAR).isoformat()]}, 15)


def test_trades_outside_the_three_sampled_slices_are_seen(tmp_path: Path) -> None:
    """Bar 1 holds an eligible round lot; the legacy slices (bars 0, 2, 4) never look at it."""
    itv = _interval("BKNG", T0, 5)
    hl = {"high": D("3770.50"), "low": D("3769.00")}
    ctx = {(T0 + BAR * k).isoformat(): hl for k in (-2, -1, 5, 6)}       # present bars around the 5-bar gap
    trades = []
    for n, k in enumerate((-2, -1, 5, 6)):
        b = T0 + BAR * k
        trades += [_trade(b + timedelta(seconds=10), "3770.50", 100, ["@"], 900 + 2 * n),
                   _trade(b + timedelta(seconds=20), "3769.00", 100, ["@"], 901 + 2 * n)]
    trades += [_odd(T0 + BAR * k, 100 + k) for k in range(5)] + [_trade(T0 + BAR + timedelta(seconds=50), "3770.20", 100, ["@"], 200)]
    legacy = _collect(tmp_path / "legacy", FakeClient(trades), itv, max_bars=3, ctx=ctx)
    v2 = _collect(tmp_path / "v2", FakeClient(trades), itv, max_bars=15, ctx=ctx)
    # legacy: bar 1 has no own window and inherits the slice summary (all odd lots) -> wrongly NO_TRADE-eligible
    assert TE.trade_summary_for_bar(legacy, itv["timestamps_utc"][1])["covered_by_own_window"] is False
    # v2: bar 1 is classified from its own trades -> an eligible trade without a bar is UNRESOLVED
    s1 = TE.trade_summary_for_bar(v2, itv["timestamps_utc"][1])
    assert s1["covered_by_own_window"] is True and s1["ohlc_eligible_count"] == 1
    assert _classify(v2, itv, 1) == GR.GapClassification.UNRESOLVED
    assert _classify(v2, itv, 0) == GR.GapClassification.VERIFIED_NO_TRADE
    assert v2["missing_bar_trade_conditions"]["eligible"] == 1 and v2["missing_bar_trade_conditions"]["odd_lot_I"] == 5


def test_half_open_boundaries_and_nanosecond_timestamps(tmp_path: Path) -> None:
    itv = _interval("BKNG", T0, 1)
    w_end = T0 + BAR + 2 * BAR
    trades = _ctx_trades() + [
        _trade(T0, "3770.10", 2, ["@", "I"], 500, frac=""),                       # exactly the bar start: in
        _trade(T0 + BAR, "3770.10", 2, ["@", "I"], 501, frac=""),                 # exactly the bar end: next bar
        _trade(T0 + BAR - timedelta(seconds=1), "3770.10", 2, ["@", "I"], 502, frac=".999999999"),   # last ns: in
        _trade(w_end, "3770.50", 100, ["@"], 503, frac=""),                       # exactly the window end: out
    ]
    ev = _collect(tmp_path, FakeClient(trades), itv)
    assert ev["per_bar"][itv["timestamps_utc"][0]]["total_trades"] == 2          # 500 and 502 only
    assert ev["windows"][0]["trades_outside_half_open_window"] == 1               # 503 (returned: `end` inclusive)
    assert TE.parse_trade_ts_ns("2024-06-12T16:39:59.999999999Z") - TE.parse_trade_ts_ns("2024-06-12T16:40:00Z") == -1
    assert TE.parse_trade_ts_ns("2024-06-12T12:40:00-04:00") == TE.parse_trade_ts_ns("2024-06-12T16:40:00Z")
    with pytest.raises(ValueError):
        TE.parse_trade_ts_ns("2024-06-12T16:40:00")                               # no timezone: refused


# ------------------------------------------------------------------ pagination

def test_multi_page_responses_are_followed_and_recorded(tmp_path: Path) -> None:
    itv = _interval("BKNG", T0, 4)
    trades = _ctx_trades() + [_odd(T0 + BAR * k, 300 + k) for k in range(4)]
    cl = FakeClient(trades, page_size=3)
    ev = _collect(tmp_path, cl, itv)
    n_pages = -(-len(trades) // 3)
    assert ev["requests_made"] == len(cl.calls) == n_pages and ev["windows"][0]["pages_fetched"] == n_pages
    assert len(ev["windows"][0]["page_sha256s"]) == n_pages and ev["all_windows_complete"]
    assert [c.get("page_token") for c in cl.calls] == [None] + [str(3 * k) for k in range(1, n_pages)]
    assert ev["windows"][0]["trades_in_window"] == len(trades)
    assert all(_classify(ev, itv, k) == GR.GapClassification.VERIFIED_NO_TRADE for k in range(4))


@pytest.mark.parametrize("fault,err", [("REPEAT_TOKEN", "REPEATED_PAGE_TOKEN"), ("MALFORMED", "MALFORMED_TRADES_BODY")])
def test_incomplete_pagination_is_never_evidence(tmp_path: Path, fault: str, err: str) -> None:
    itv = _interval("BKNG", T0, 2)
    ev = _collect(tmp_path, FakeClient(_ctx_trades() + [_odd(T0, 1)], page_size=2, fault=fault), itv)
    assert ev["windows"][0]["error"] == err and ev["all_windows_complete"] is False
    assert all(_classify(ev, itv, k) == GR.GapClassification.UNRESOLVED for k in range(2))


def test_max_pages_cap_leaves_evidence_incomplete(tmp_path: Path) -> None:
    itv = _interval("BKNG", T0, 1)
    ev = _collect(tmp_path, FakeClient(_ctx_trades() + [_odd(T0, 1)], page_size=1), itv, max_pages=3)
    assert ev["windows"][0]["error"] == "MAX_PAGES_3_REACHED" and ev["requests_made"] == 3
    assert _classify(ev, itv, 0) == GR.GapClassification.UNRESOLVED


def test_http_errors_propagate_and_nothing_is_archived(tmp_path: Path) -> None:
    itv = _interval("BKNG", T0, 1)
    with pytest.raises(RuntimeError, match="403"):
        _collect(tmp_path, FakeClient([], fault="HTTP_ERROR"), itv)
    assert not list(tmp_path.glob("*.v2.meta.json"))


def test_empty_but_complete_response_is_zero_trades_not_no_trade(tmp_path: Path) -> None:
    itv = _interval("BKNG", T0, 1)
    ev = _collect(tmp_path, FakeClient([]), itv)
    s = TE.trade_summary_for_bar(ev, itv["timestamps_utc"][0])
    assert ev["all_windows_complete"] and s["total_trades"] == 0 and ev["rules_validation"]["status"] == "FAILED"
    # zero trades everywhere: existing semantics -> PROVIDER_DATA_GAP, never VERIFIED_NO_TRADE
    assert _classify(ev, itv, 0) == GR.GapClassification.PROVIDER_DATA_GAP


# ------------------------------------------------------------------ duplicates / conflicts

def test_duplicate_trades_across_pages_count_once(tmp_path: Path) -> None:
    itv = _interval("BKNG", T0, 2)
    trades = _ctx_trades() + [_odd(T0, 1), _odd(T0 + BAR, 2)]
    ev = _collect(tmp_path, FakeClient(trades, page_size=4, dup_across_pages=True), itv)
    in_window = [t for t in trades if TE.parse_trade_ts_ns(_z(T0 - 2 * BAR)) <= TE.parse_trade_ts_ns(t["t"]) < TE.parse_trade_ts_ns(_z(T0 + 4 * BAR))]
    assert ev["windows"][0]["duplicate_trades_removed"] >= 1 and ev["windows"][0]["trades_in_window"] == len(in_window) == 8
    assert ev["per_bar"][itv["timestamps_utc"][0]]["total_trades"] == 1
    assert _classify(ev, itv, 0) == GR.GapClassification.VERIFIED_NO_TRADE


def test_conflicting_trades_across_pages_make_the_window_unusable(tmp_path: Path) -> None:
    itv = _interval("BKNG", T0, 2)
    ev = _collect(tmp_path, FakeClient(_ctx_trades() + [_odd(T0, 1), _odd(T0 + BAR, 2)], page_size=4,
                                       conflict_across_pages=True), itv)
    assert ev["windows"][0]["conflicting_trade_keys"] >= 1 and ev["windows"][0]["usable"] is False
    assert all(_classify(ev, itv, k) == GR.GapClassification.UNRESOLVED for k in range(2))


# ------------------------------------------------------------------ condition codes vs bar construction

def test_eligibility_rules_must_reproduce_the_providers_present_bars(tmp_path: Path) -> None:
    itv = _interval("BKNG", T0, 1)
    trades = _ctx_trades() + [_odd(T0, 1)]
    ok = _collect(tmp_path / "ok", FakeClient(trades), itv)
    assert ok["rules_validation"]["status"] == "PASSED" and ok["rules_validation"]["context_bars_checked"] == 2
    assert _classify(ok, itv, 0) == GR.GapClassification.VERIFIED_NO_TRADE
    # provider bar high does not match the eligible trades' max: the rules do not explain the provider's bars
    bad_ctx = {k: ({"high": D("3775.00"), "low": v["low"]} if k == (T0 - BAR).isoformat() else v) for k, v in CTX.items()}
    bad = _collect(tmp_path / "bad", FakeClient(trades), itv, ctx=bad_ctx)
    assert bad["rules_validation"]["status"] == "FAILED"
    assert _classify(bad, itv, 0) == GR.GapClassification.UNRESOLVED
    # no present context bar inside the window: cannot validate -> no NO_TRADE
    none = _collect(tmp_path / "none", FakeClient(trades), itv, ctx={})
    assert none["rules_validation"]["status"] == "NO_CONTEXT_BARS"
    assert _classify(none, itv, 0) == GR.GapClassification.UNRESOLVED
    # an odd-lot-free but condition-excluded print (e.g. 'W' average price) is ineligible, '@' alone is eligible
    assert TE._eligible({"c": ["@", "W"]}) is False and TE._eligible({"c": ["@"]}) is True and TE._eligible({"c": []}) is True


# ------------------------------------------------------------------ resume / stale / tamper / determinism

def test_resume_reuses_only_verified_archives(tmp_path: Path) -> None:
    itv = _interval("BKNG", T0, 3)
    trades = _ctx_trades() + [_odd(T0 + BAR * k, 10 + k) for k in range(3)]
    first = _collect(tmp_path, FakeClient(trades, page_size=4), itv)
    again = _collect(tmp_path, None, itv)                               # no client: must come from the archive
    assert again["reused"] is True and again["requests_made"] == 0
    assert again["per_bar"] == first["per_bar"] and again["rules_validation"] == first["rules_validation"]
    # interrupted run: archive written, meta (written last) missing -> fetched again
    meta = next(tmp_path.glob("*.v2.meta.json"))
    meta.unlink()
    with pytest.raises(RuntimeError, match="NO_ARCHIVE"):
        _collect(tmp_path, None, itv)
    redo = _collect(tmp_path, FakeClient(trades, page_size=4), itv)
    assert redo["reused"] is False and redo["per_bar"] == first["per_bar"]


@pytest.mark.parametrize("tamper,reason", [
    ("gz", "TAMPERED_GZ_SHA256"), ("page", "TAMPERED_GZ_SHA256"), ("policy", "STALE_QUERY_FINGERPRINT"),
    ("interval", "STALE_INTERVAL_FINGERPRINT"), ("version", "STALE_EVIDENCE_VERSION"),
])
def test_stale_or_tampered_evidence_is_rejected(tmp_path: Path, tamper: str, reason: str) -> None:
    itv = _interval("BKNG", T0, 2)
    trades = _ctx_trades() + [_odd(T0, 1), _odd(T0 + BAR, 2)]
    _collect(tmp_path, FakeClient(trades), itv)
    gz = next(tmp_path.glob("*.v2.json.gz"))
    meta = next(tmp_path.glob("*.v2.meta.json"))
    m = json.loads(meta.read_text(encoding="utf-8"))
    use_itv, max_bars = itv, 15
    if tamper == "gz":
        gz.write_bytes(gz.read_bytes()[:-3] + b"xyz")
    elif tamper == "page":
        p = json.loads(gzip.decompress(gz.read_bytes()))
        p["windows"][0]["pages"][0]["body"]["trades"]["BKNG"][0]["p"] = 1.0
        gz.write_bytes(gzip.compress(json.dumps(p).encode()))
    elif tamper == "policy":
        max_bars = 1                                                   # 2-bar interval now planned as slices
    elif tamper == "interval":
        m["interval_fingerprint"] = "0" * 64                           # meta no longer describes this interval
        meta.write_text(json.dumps(m), encoding="utf-8")
    elif tamper == "version":
        m["evidence_version"] = "trade-evidence-v1"
        meta.write_text(json.dumps(m), encoding="utf-8")
    with pytest.raises(RuntimeError, match=reason):
        _collect(tmp_path, None, use_itv, max_bars=max_bars)
    redo = _collect(tmp_path, FakeClient(trades), use_itv, max_bars=max_bars)
    assert redo["reused"] is False and redo["rejected_previous_evidence"] == reason


def test_page_body_tamper_with_consistent_gz_hash_is_caught(tmp_path: Path) -> None:
    """Even a rewritten archive whose gzip / payload hashes were recomputed fails on the per-page body hash."""
    import hashlib

    itv = _interval("BKNG", T0, 1)
    _collect(tmp_path, FakeClient(_ctx_trades() + [_odd(T0, 1)]), itv)
    gz, meta = next(tmp_path.glob("*.v2.json.gz")), next(tmp_path.glob("*.v2.meta.json"))
    p = json.loads(gzip.decompress(gz.read_bytes()))
    p["windows"][0]["pages"][0]["body"]["trades"]["BKNG"][0]["s"] = 999
    raw = json.dumps(p, sort_keys=True, separators=(",", ":")).encode()
    new_gz = gzip.compress(raw, mtime=0)
    gz.write_bytes(new_gz)
    m = json.loads(meta.read_text(encoding="utf-8"))
    m["raw_gz_sha256"], m["raw_payload_sha256"] = hashlib.sha256(new_gz).hexdigest(), hashlib.sha256(raw).hexdigest()
    meta.write_text(json.dumps(m), encoding="utf-8")
    with pytest.raises(RuntimeError, match="TAMPERED_PAGE_SHA256"):
        _collect(tmp_path, None, itv)


def test_output_is_deterministic(tmp_path: Path) -> None:
    itv = _interval("BKNG", T0, 4)
    trades = _ctx_trades() + [_odd(T0 + BAR * k, 300 + k) for k in range(4)]
    a = _collect(tmp_path / "a", FakeClient(list(reversed(trades)), page_size=5), itv)
    b = _collect(tmp_path / "b", FakeClient(trades, page_size=2), itv)
    for k in ("per_bar", "rules_validation", "missing_bar_trade_conditions", "query_fingerprint"):
        assert a[k] == b[k], k


# ------------------------------------------------------------------ cohort 1 unchanged

def test_cohort1_classifications_unchanged_from_archived_evidence() -> None:
    G = ROOT / "pilot_sip_gap_recovery_v1"
    if not (G / "reports" / "gap_classification_detailed.json").is_file():
        pytest.skip("cohort 1 gap-recovery evidence not present")
    inv = json.loads((G / "inventory" / "missing_candle_inventory.json").read_text(encoding="utf-8"))
    recs = [GR.MissingCandleRecord(**r) for r in inv["records"]]
    itv_of = {(i["symbol"], t): i["interval_id"] for i in GR.build_contiguous_intervals(recs) for t in i["timestamps_utc"]}
    stored = {(r["symbol"], r["timestamp_start_utc"]): r["classification"]
              for r in json.loads((G / "reports" / "gap_classification_detailed.json").read_text(encoding="utf-8"))["records"]}
    cals = {x: USEquityCalendarAdapter(calendar_id=x) for x in ("XNAS", "XNYS")}
    diffs = 0
    for r in recs:
        ts = json.loads((G / "trade_evidence" / f"{itv_of[(r.symbol, r.timestamp_start_utc)]}.meta.json").read_text(encoding="utf-8"))
        cls, _ = GR.classify_missing_timestamp(r, recovered_bars_by_ts={}, conflict_timestamps=set(), validated_recovered_ts=set(),
                                               invalid_recovered_ts=set(), trade_summary=ts, calendar=cals[r.exchange])
        diffs += stored[(r.symbol, datetime.fromisoformat(r.timestamp_start_utc).astimezone(UTC).isoformat())] != cls.value
    assert len(recs) == len(stored) == 1759 and diffs == 0


# ------------------------------------------------------------------ end to end: pilot -> gap recovery (v2)

def test_end_to_end_gap_recovery_with_v2_trade_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ml_data.pipeline import pilot_sip as PS
    from ml_data.us.client import AlpacaCredential, AlpacaDataClient

    monkeypatch.chdir(ROOT)
    d0, mid, end = (datetime(2026, 1, 5, 14, 30, tzinfo=UTC), datetime(2026, 1, 5, 17, 30, tzinfo=UTC),
                    datetime(2026, 1, 5, 21, 0, tzinfo=UTC))
    missing = {datetime(2026, 1, 5, 15, 0, tzinfo=UTC), datetime(2026, 1, 5, 15, 5, tzinfo=UTC), datetime(2026, 1, 5, 18, 0, tzinfo=UTC)}

    def px(t: datetime) -> D:
        return D("150") + D(int(t.timestamp()) // 300 % 97) / D("10")

    def transport(m, url, h, params, to):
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
            trades.append(_trade(t + timedelta(seconds=20), str(p), 3, ["@", "I"], i + 2))    # odd lot every bar
            i += 3
            t += BAR
        trades = [x for x in trades if s <= datetime.fromisoformat(x["t"].replace(".000000123Z", "+00:00")) <= e]
        sym = str(params.get("symbols"))
        if url.endswith("/v2/stocks/trades"):
            return AlpacaHTTPResponse(200, {"trades": {sym: trades} if trades else {}, "next_page_token": None}, {"X-Request-ID": "t"})
        return AlpacaHTTPResponse(200, {"bars": {sym: bars}, "next_page_token": None, "feed": "sip"}, {"X-Request-ID": "b"})

    client = AlpacaDataClient(credential=AlpacaCredential("PKTEST1234", "secret", "test"), transport=transport)
    chunks = (("2026", d0, mid), ("2027", mid, end))                 # gap recovery requires numeric chunk labels
    monkeypatch.setattr(PS, "YEAR_CHUNKS", chunks)
    monkeypatch.setattr(GR, "YEAR_CHUNKS", chunks)
    monkeypatch.setattr(PS, "PILOT_START_UTC", d0)
    monkeypatch.setattr(PS, "PILOT_END_UTC", end)
    monkeypatch.setitem(PS.PILOT_COHORTS, "cohort1", PS.PilotCohort("cohort1", ("AAPL",), "u", "t", "p", "u2", "e"))
    monkeypatch.setattr(PS, "build_default_alpaca_client", lambda: client)
    monkeypatch.setattr(PS, "_load_dotenv", lambda *a, **k: {"found": False})
    src = tmp_path / "pilot_v2"
    PS.run_pilot(output_dir=str(src), cohort="cohort1", workers=1)

    lines: List[str] = []
    out = tmp_path / "gap_evidence"
    res = GR.run_recovery_and_audit(source_pilot_dir=str(src), output_dir=str(out), client=client, symbols=("AAPL",),
                                    log=lines.append)
    assert res["trade_evidence_policy"] == "v2-full-window<=15"             # non-cohort-1 source defaults to D1
    assert res["total_missing_bars"] == 3
    assert res["classification_counts"]["VERIFIED_NO_TRADE"] == 3, res
    assert res["trade_requests_made_this_run"] == 2                           # 2 intervals x 1 page
    assert len(lines) == 2 and "trade_requests_total=" in lines[0]
    res2 = GR.run_recovery_and_audit(source_pilot_dir=str(src), output_dir=str(out), client=client, symbols=("AAPL",),
                                     log=lines.append)
    assert res2["trade_requests_made_this_run"] == 0 and res2["classification_counts"] == res["classification_counts"]

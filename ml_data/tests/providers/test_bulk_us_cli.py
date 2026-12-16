"""Offline tests for ml_data.pipeline.bulk_us_cli (fake transport; no network, no secrets, no real archives)."""
from __future__ import annotations

import io
import json
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ml_data.pipeline import bulk_us_cli as B
from ml_data.providers.contracts import HoldoutAccessError
from ml_data.providers.rate_limit import LimitSource, RateLimitBudget
from ml_data.providers.request_budget import MAX_HTTP_REQUESTS
from ml_data.tests.providers.test_o2_storage_authorization import NOW as O2_NOW, write_o2_bundle
from ml_data.us import AlpacaCredential
from ml_data.us.client import AlpacaHTTPResponse

UTC = timezone.utc
PAPER = AlpacaCredential(key_id="PKTEST00000000000001", secret_key="secret_test_value_never_print",
                         source="test_fixture", is_paper=True)
LIVE = AlpacaCredential(key_id="AKTEST00000000000001", secret_key="secret_test_value_never_print",
                        source="test_fixture", is_paper=False)
OWNER_REF = "OWNER-AUTH-2026-12-11-TEST-BULK"


@pytest.fixture(autouse=True)
def _fast_budget(monkeypatch):
    monkeypatch.setattr(B, "alpaca_basic_budget", lambda *, account_scope="default": RateLimitBudget(
        scope=f"alpaca:{account_scope}", requests_per_window=200, window_s=60.0,
        limit_source=LimitSource.PUBLIC_DOCS, source_ref="test_docs", jitter_max_s=0.0))


def _bundle(tmp_path: Path, store: Path, *, intervals=("1d", "5m"), date_end="2025-12-31",
            adjustments=("raw", "all")) -> Path:
    return write_o2_bundle(tmp_path / "bundle", authorization_id=B.BULK_O2_AUTH_ID, feeds=["sip"],
                           intervals=list(intervals), adjustments=list(adjustments), date_start="2016-01-01",
                           date_end=date_end, storage_formats=["parquet", "json_raw_envelope"],
                           storage_roots=[str(store)])


ASSETS = {
    "active": [
        {"id": "a1", "symbol": "AAPL", "name": "Apple Inc. Common Stock", "exchange": "NASDAQ", "class": "us_equity", "tradable": True},
        {"id": "a2", "symbol": "IBM", "name": "IBM", "exchange": "NYSE", "class": "us_equity", "tradable": True},
        {"id": "a3", "symbol": "SPY", "name": "SPDR S&P 500 ETF Trust", "exchange": "ARCA", "class": "us_equity", "tradable": True},
        {"id": "a4", "symbol": "OTCX", "name": "Pink sheet", "exchange": "OTC", "class": "us_equity", "tradable": False},
    ],
    "inactive": [
        {"id": "i1", "symbol": "XYZQ", "name": "Gone Corp", "exchange": "NYSE", "class": "us_equity", "tradable": False},
        {"id": "i2", "symbol": "AAPL", "name": "Old reused ticker", "exchange": "NASDAQ", "class": "us_equity", "tradable": False},
        {"id": "i3", "symbol": "0029900E0", "name": "CVR line", "exchange": "NYSE", "class": "us_equity", "tradable": False},
        {"id": "i4", "symbol": "G2007L139", "name": "Rights", "exchange": "NASDAQ", "class": "us_equity", "tradable": False},
    ],
}


def _transport(calls: List[Dict[str, Any]], *, per_page: int = 700, empty: tuple = ("XYZQ",), bad_bar: bool = False,
               fail_status: int | None = None, never_ending: bool = False, reject: tuple = ()):
    def t(method, url, headers, params, timeout):
        p = dict(params or {})
        u = urllib.parse.urlsplit(url)
        calls.append({"path": u.path, "params": p})
        if u.path == "/v2/assets":
            return AlpacaHTTPResponse(200, ASSETS[p["status"]], {"X-RateLimit-Remaining": "190"})
        assert u.path == "/v2/stocks/bars"
        assert p["feed"] == "sip" and p["adjustment"] in ("raw", "all") and p["asof"]
        bad = [x for x in p["symbols"].split(",") if x in reject]
        if bad:
            return AlpacaHTTPResponse(400, {"message": f"invalid symbol: {bad[0]}"}, {"X-RateLimit-Remaining": "190"})
        if fail_status:
            return AlpacaHTTPResponse(fail_status, {"message": "nope"}, {"X-RateLimit-Remaining": "190"})
        s = datetime.fromisoformat(p["start"].replace("Z", "+00:00"))
        e = datetime.fromisoformat(p["end"].replace("Z", "+00:00"))
        assert e <= datetime(2026, 1, 1, tzinfo=UTC)
        step = timedelta(days=1) if p["timeframe"] == "1Day" else timedelta(minutes=5)
        rows = []
        for sym in p["symbols"].split(","):
            if sym in empty:
                continue
            ts = s + timedelta(days=4, hours=9, minutes=25) if step == timedelta(minutes=5) else s
            n = 0
            while ts < e and n < 40:
                if ts.weekday() < 5:
                    rows.append((sym, {"t": ts.strftime("%Y-%m-%dT%H:%M:%SZ"), "o": 10.0, "h": 11.0, "l": 9.5,
                                       "c": 10.5, "v": 100, "n": 5, "vw": 10.2}))
                    n += 1
                ts += step
        if bad_bar and rows:
            rows[0][1]["h"] = 1.0              # high < open: must be dropped and counted
        off = int(p.get("page_token") or 0)
        page = rows[off:off + per_page]
        body: Dict[str, Any] = {"bars": {}}
        for sym, b in page:
            body["bars"].setdefault(sym, []).append(b)
        nxt = off + per_page
        body["next_page_token"] = str(nxt) if (nxt < len(rows) or never_ending) else None
        if never_ending:
            body["next_page_token"] = f"{nxt}"
        return AlpacaHTTPResponse(200, body, {"X-RateLimit-Remaining": "190"})
    return t


def _run(argv, tmp_path, transport, cred=PAPER):
    st = {"now": 1.0}

    def clock():
        st["now"] += 0.01
        return st["now"]

    def sleeper(dt):
        st["now"] += max(0.0, float(dt))

    out, err = io.StringIO(), io.StringIO()
    code = B.main(argv, stdout=out, stderr=err, now_fn=lambda: O2_NOW, clock=clock,
                  wall_clock=lambda: 1.8e9 + st["now"], sleeper=sleeper, transport_override=transport,
                  credential_override=cred, gate_dir_override=tmp_path / "gate")
    return code, out.getvalue(), err.getvalue()


def _syms_file(tmp_path: Path, syms) -> Path:
    f = tmp_path / "syms.txt"
    f.write_text("\n".join(syms) + "\n# comment\n", encoding="utf-8")
    return f


# ---------------------------------------------------------------------------------------------------------- plan

def test_plan_daily_chunks_caps_and_holdout_clamp():
    syms = [f"S{chr(65 + i // 26)}{chr(65 + i % 26)}" for i in range(45)]
    plan = B.build_bulk_plan(syms, timeframe="1d", start=date(2016, 1, 1), end=date(2025, 12, 31), asof="2026-12-11")
    assert len(plan.chunks) == 3 and plan.batch_size == 20
    for c in plan.chunks:
        assert c.end_utc == datetime(2026, 1, 1, tzinfo=UTC)          # clamped to the sealed cutoff
        assert c.worst_case_requests <= MAX_HTTP_REQUESTS
        assert c.page_cap == -(-c.upper_bars // B.OBSERVED_MIN_BARS_PER_PAGE) + 1
    assert plan.chunks[0].upper_bars == 20 * 2514                       # NYSE sessions 2016..2025
    again = B.build_bulk_plan(list(reversed(syms)), timeframe="1d", start=date(2016, 1, 1), end=date(2025, 12, 31),
                              asof="2026-12-11")
    assert again.sha256 == plan.sha256                                   # deterministic
    other = B.build_bulk_plan(syms, timeframe="1d", start=date(2016, 1, 1), end=date(2025, 12, 31), asof="-")
    assert other.sha256 != plan.sha256


def test_plan_intraday_quarters_and_ledger_ceiling():
    plan = B.build_bulk_plan(["AAPL", "MSFT"], timeframe="5m", start=date(2016, 1, 1), end=date(2016, 12, 31), asof="-")
    assert len(plan.chunks) == 4 and {c.symbols for c in plan.chunks} == {("AAPL", "MSFT")}
    assert all(c.worst_case_requests <= MAX_HTTP_REQUESTS for c in plan.chunks)
    with pytest.raises(B.PlanError, match="smaller --batch-size"):
        B.build_bulk_plan([f"S{chr(65 + i)}" for i in range(20)], timeframe="5m", start=date(2016, 1, 1),
                          end=date(2016, 3, 31), asof="-", batch_size=20)


@pytest.mark.parametrize("start,end", [("2015-12-31", "2016-01-05"), ("2025-12-01", "2026-01-02")])
def test_plan_refuses_out_of_window_and_holdout(start, end):
    with pytest.raises(HoldoutAccessError):
        B.build_bulk_plan(["AAPL"], timeframe="1d", start=date.fromisoformat(start), end=date.fromisoformat(end), asof="-")


def test_plan_command_is_read_only(tmp_path):
    store = tmp_path / "store"
    code, out, err = _run(["plan", "--root", str(store), "--dataset", "daily",
                           "--symbols-file", str(_syms_file(tmp_path, ["AAPL", "IBM"])), "--asof", "2026-12-11"],
                          tmp_path, transport=None)
    assert code == 0, err
    assert "plan sha256" in out and not store.exists()


def test_destination_rules(tmp_path):
    for bad in (tmp_path / "data" / "x", tmp_path / "holdout_store", tmp_path / "store_2026"):
        code, _, err = _run(["status", "--root", str(bad)], tmp_path, transport=None)
        assert code == 2 and "ERROR" in err


# ------------------------------------------------------------------------------------------------------ governance

def test_execution_refused_without_approvals(tmp_path):
    store = tmp_path / "store"
    o2 = _bundle(tmp_path, store)
    sf = _syms_file(tmp_path, ["AAPL"])
    calls: List[Dict[str, Any]] = []
    base = ["daily", "--root", str(store), "--symbols-file", str(sf), "--asof", "2026-12-11",
            "--evidence-base-dir", str(tmp_path / "bundle"), "--o2-auth", str(o2)]
    code, _, err = _run(base + ["--owner-storage-ref", OWNER_REF, "--approve-plan", "0" * 64], tmp_path, _transport(calls))
    assert code == 3 and "--approve-plan" in err
    code, out, _ = _run(["plan", "--root", str(store), "--dataset", "daily", "--symbols-file", str(sf), "--asof", "2026-12-11"],
                        tmp_path, None)
    sha = out.split("plan sha256 : ")[1].split()[0]
    code, _, err = _run(base + ["--approve-plan", sha], tmp_path, _transport(calls))
    assert code == 3 and "owner storage ref" in err and "O-2" not in err
    code, _, err = _run(base + ["--approve-plan", sha, "--owner-storage-ref", OWNER_REF], tmp_path, _transport(calls), cred=LIVE)
    assert code == 3 and "paper-trading key" in err
    o2_5m = _bundle(tmp_path / "o", store, intervals=("5m",))
    code, _, err = _run(base[:-4] + ["--evidence-base-dir", str(tmp_path / "o" / "bundle"), "--o2-auth", str(o2_5m),
                                     "--approve-plan", sha, "--owner-storage-ref", OWNER_REF],
                        tmp_path, _transport(calls))
    assert code == 3 and "does not permit interval '1d'" in err
    code, _, err = _run(base + ["--approve-plan", sha, "--owner-storage-ref", OWNER_REF, "--root", str(tmp_path / "elsewhere")],
                        tmp_path, _transport(calls))
    assert code == 3 and "allowed_storage_roots" in err
    assert calls == [] and not store.exists()


# ------------------------------------------------------------------------------------------------------- execution

def _approved(tmp_path, store, cmd, sf, extra=()):
    o2 = _bundle(tmp_path, store)
    ds = "daily" if cmd == "daily" else "intraday"
    plan_args = ["--root", str(store), "--symbols-file", str(sf), "--asof", "2026-12-11", *extra]
    _, out, _ = _run(["plan", "--dataset", ds, *plan_args], tmp_path, None)
    sha = out.split("plan sha256 : ")[1].split()[0]
    return [cmd, *plan_args, "--o2-auth", str(o2), "--evidence-base-dir", str(tmp_path / "bundle"), "--owner-storage-ref", OWNER_REF, "--approve-plan", sha]


def test_daily_download_pagination_storage_resume_and_status(tmp_path):
    pq = pytest.importorskip("pyarrow.parquet")
    store = tmp_path / "store"
    sf = _syms_file(tmp_path, [f"S{chr(65 + i)}" for i in range(25)] + ["XYZQ"])
    argv = _approved(tmp_path, store, "daily", sf)
    calls: List[Dict[str, Any]] = []
    code, out, err = _run(argv, tmp_path, _transport(calls, per_page=300, bad_bar=True))
    assert code == 0, err + out
    bar_calls = [c for c in calls if c["path"] == "/v2/stocks/bars"]
    assert len(bar_calls) >= 4 and any("page_token" in c["params"] for c in bar_calls)
    manifests = sorted((store / "manifests" / "1d").glob("*.json"))
    assert len(manifests) == 2
    total = 0
    for mp in manifests:
        m = json.loads(mp.read_text())
        t = pq.read_table(store / m["files"]["parquet"]["path"])
        assert t.num_rows == m["rows"]
        total += m["rows"]
        assert str(t.schema.field("ts_utc").type) == "timestamp[us, tz=UTC]"
    st = json.loads(_run(["status", "--root", str(store), "--verify"], tmp_path, None)[1])["timeframes"]["1d"]
    assert st["complete"] == 2 and st["pending"] == 0 and st["hash_mismatch"] == 0 and st["rows"] == total
    assert st["invalid_dropped"] == 2 and st["symbols_planned_n"] == 26 and st["symbols_with_bars_n"] == 25
    ledgers = list((store / "_bulk_budget").glob("1d_*.json"))
    assert ledgers and all(json.loads(p.read_text())["consumed"] <= MAX_HTTP_REQUESTS for p in ledgers)
    assert sum(json.loads(p.read_text())["consumed"] for p in ledgers) == len(bar_calls)
    # resume: nothing re-fetched
    calls2: List[Dict[str, Any]] = []
    code, out, _ = _run(argv, tmp_path, _transport(calls2))
    assert code == 0 and calls2 == [] and "2 already complete" in out
    # a tampered file is detected and the chunk is fetched again
    m = json.loads(manifests[0].read_text())
    (store / m["files"]["parquet"]["path"]).write_bytes(b"x")
    calls3: List[Dict[str, Any]] = []
    code, _, _ = _run(argv, tmp_path, _transport(calls3, per_page=5000))
    assert code == 0 and len(calls3) == 1


def test_intraday_session_tags_and_max_chunks(tmp_path):
    pq = pytest.importorskip("pyarrow.parquet")
    store = tmp_path / "store"
    sf = _syms_file(tmp_path, ["AAPL", "MSFT"])
    argv = _approved(tmp_path, store, "intraday", sf, extra=["--start", "2016-01-01", "--end", "2016-06-30"])
    calls: List[Dict[str, Any]] = []
    code, out, err = _run(argv + ["--max-chunks", "1"], tmp_path, _transport(calls))
    assert code == 0 and "--max-chunks 1 reached" in out, err
    mp = next((store / "manifests" / "5m").glob("*.json"))
    m = json.loads(mp.read_text())
    sess = set(pq.read_table(store / m["files"]["parquet"]["path"]).column("session").to_pylist())
    assert sess == {"regular", "pre"}
    code, out, _ = _run(argv, tmp_path, _transport(calls))
    assert code == 0 and "1 already complete" in out


def test_page_cap_overrun_is_not_stored_and_errors_stop(tmp_path):
    store = tmp_path / "store"
    sf = _syms_file(tmp_path, ["AAPL"])
    argv = _approved(tmp_path, store, "daily", sf)
    code, out, _ = _run(argv, tmp_path, _transport([], never_ending=True))
    assert code == 0 and "INCOMPLETE" in out
    assert not (store / "manifests").exists() and list((store / "failures" / "1d").glob("*.json"))
    code, out, err = _run(argv, tmp_path, _transport([], fail_status=401))
    assert code == 4 and "AlpacaAuthError" in out
    st = json.loads(_run(["status", "--root", str(store)], tmp_path, None)[1])["timeframes"]["1d"]
    assert st["failed"] == 1 and st["complete"] == 0


def test_universe_snapshot(tmp_path):
    store = tmp_path / "store"
    o2 = _bundle(tmp_path, store)
    calls: List[Dict[str, Any]] = []
    code, out, err = _run(["universe", "--root", str(store), "--o2-auth", str(o2),
                           "--evidence-base-dir", str(tmp_path / "bundle"), "--owner-storage-ref", OWNER_REF],
                          tmp_path, _transport(calls))
    assert code == 0, err
    assert [c["params"]["status"] for c in calls] == ["active", "inactive"]
    csvs = list((store / "universe").glob("universe_*.csv"))
    assert len(csvs) == 1
    text = csvs[0].read_text()
    assert "SPY" not in text and "OTCX" not in text and "XYZQ" in text
    man = json.loads(csvs[0].with_name(csvs[0].name[:-4] + ".manifest.json").read_text())
    assert man["stats"]["rows"] == 4 and man["stats"]["inactive"] == 2 and man["stats"]["symbol_dups"] == 2
    syms, meta = B.read_universe_csv(csvs[0], exchanges=["NASDAQ", "NYSE"], only_status="active")
    assert syms == ("AAPL", "IBM") and meta["snapshot_date"] == man["snapshot_date"]


def test_rolling_budget_rolls_and_resumes(tmp_path):
    kw = dict(wall_clock=lambda: 1.8e9, lock_clock=lambda: 1.0, sleeper=lambda s: None)
    rb = B.RollingBudget(tmp_path / "led", "1d_abc", **kw)
    b1 = rb.ensure(100)
    for _ in range(60):
        b1.consume("t")
    b2 = rb.ensure(100)                       # 90 left < 100: a new hash-chained ledger
    assert b2 is not b1 and b2.path.name == "1d_abc_00002.json"
    b2.consume("t")
    assert rb.consumed_this_run() == 61
    rb2 = B.RollingBudget(tmp_path / "led", "1d_abc", **kw)
    assert rb2.consumed_before_this_run == 61 and rb2.consumed_this_run() == 0
    assert rb2.ensure(10).path.name == "1d_abc_00002.json"
    with pytest.raises(B.RequestBudgetError):
        rb2.ensure(MAX_HTTP_REQUESTS + 1)


def test_symbol_shapes():
    for ok in ("AAPL", "BRK.B", "ABR.PRA", "AAC.WS", "A"):
        assert B._normalize_symbol(ok) == ok
    for bad in ("0029900E0", "G2007L139", "B042019", "266990670", "GRX.PRACLX", "", "AAPL$"):
        assert B._normalize_symbol(bad) is None


def test_invalid_symbol_is_excluded_and_chunk_still_stored(tmp_path):
    pytest.importorskip("pyarrow")
    store = tmp_path / "store"
    sf = _syms_file(tmp_path, ["AAPL", "BADX", "IBM", "WORSE"])
    argv = _approved(tmp_path, store, "daily", sf)
    calls: List[Dict[str, Any]] = []
    code, out, err = _run(argv, tmp_path, _transport(calls, reject=("BADX", "WORSE")))
    assert code == 0, err + out
    assert "excluded invalid symbols ['BADX', 'WORSE']" in out and len(calls) == 3
    st = json.loads(_run(["status", "--root", str(store)], tmp_path, None)[1])["timeframes"]["1d"]
    assert st["complete"] == 1 and st["invalid_symbols_excluded"] == ["BADX", "WORSE"] and st["symbols_with_bars_n"] == 2


def test_adjusted_dataset_is_separate_and_needs_o2_scope(tmp_path):
    pq = pytest.importorskip("pyarrow.parquet")
    store = tmp_path / "store"
    sf = _syms_file(tmp_path, ["AAPL", "IBM"])
    raw_argv = _approved(tmp_path, store, "daily", sf)
    assert _run(raw_argv, tmp_path, _transport([]))[0] == 0
    adj_argv = _approved(tmp_path, store, "daily", sf, extra=["--adjustment", "all"])
    assert adj_argv[adj_argv.index("--approve-plan") + 1] != raw_argv[raw_argv.index("--approve-plan") + 1]
    calls: List[Dict[str, Any]] = []
    code, out, err = _run(adj_argv, tmp_path, _transport(calls))
    assert code == 0, err + out
    assert calls and all(c["params"]["adjustment"] == "all" for c in calls)
    assert len(list((store / "manifests" / "1d").glob("*.json"))) == 1
    adj_m = list((store / "adjusted_all" / "manifests" / "1d").glob("*.json"))
    assert len(adj_m) == 1 and json.loads(adj_m[0].read_text())["adjustment"] == "all"
    st = json.loads(_run(["status", "--root", str(store), "--verify"], tmp_path, None)[1])["timeframes"]
    assert st["1d"]["complete"] == 1 and st["1d@all"]["complete"] == 1 and st["1d@all"]["hash_mismatch"] == 0
    # an O-2 that only covers raw refuses the adjusted download
    o2_raw = _bundle(tmp_path / "r", store, adjustments=("raw",))
    i = adj_argv.index("--o2-auth")
    bad = adj_argv[:i] + ["--o2-auth", str(o2_raw), "--evidence-base-dir", str(tmp_path / "r" / "bundle")] + adj_argv[i + 4:]
    code, _, err = _run(bad, tmp_path, _transport([]))
    assert code == 3 and "does not permit adjustment 'all'" in err

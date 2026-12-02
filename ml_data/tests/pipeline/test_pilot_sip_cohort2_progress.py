"""Second 20-symbol SIP pilot cohort: selection, identity, output isolation and live terminal progress."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ml_data.calendars.us_equity import USEquityCalendarAdapter
from ml_data.pipeline import pilot_sip as PS
from ml_data.pipeline.ingestion import AlpacaHistoricalIngestor
from ml_data.universes.security_master import (
    InstrumentLifecycle,
    ListingPeriodRecord,
    PointInTimeSecurityMaster,
    SecurityMasterRecord,
    SecurityType,
    SymbolMappingRecord,
)
from ml_data.us.client import AlpacaCredential, AlpacaDataClient, AlpacaHTTPResponse

UTC = timezone.utc
ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def repo_cwd(monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(ROOT)   # the security master / candidate universe paths are repo-relative, as in the CLI
    return ROOT


# ------------------------------------------------------------------ the cohort

def test_cohort2_is_20_new_balanced_symbols_and_cohort1_is_unchanged() -> None:
    c1, c2 = PS.PILOT_COHORTS["cohort1"], PS.PILOT_COHORTS["cohort2"]
    assert c2.symbols == PS.PILOT_SYMBOLS_COHORT2 and len(set(c2.symbols)) == 20
    assert not set(c2.symbols) & set(PS.PILOT_SYMBOLS_20)
    # the first cohort keeps every label its datasets were written with
    assert c1.symbols == PS.PILOT_SYMBOLS_20 and c1.default_output_dir == PS.DEFAULT_PILOT_OUTPUT_DIR == "pilot_sip_desktop_v1"
    assert (c1.universe_version, c1.source_provenance, c1.universe_id, c1.execution_id) == (
        "2.0.0-pilot20", "pilot_20_from_93_seed_incomplete_historical", "us_pilot_20_common", "pilot_sip_20200101")
    # the second cohort has its own labels and its own directory
    assert c2.default_output_dir == "pilot_sip_cohort2_v1"
    assert len({c1.universe_version, c2.universe_version}) == 2 and len({c1.execution_id, c2.execution_id}) == 2
    assert len({c1.universe_id, c2.universe_id}) == 2 and len({c1.source_provenance, c2.source_provenance}) == 2


def test_cohort2_identity_and_mic_resolve_against_master_and_candidate_universe(repo_cwd) -> None:
    plan = PS.cohort_plan(PS.PILOT_COHORTS["cohort2"])
    assert [r["symbol"] for r in plan] == list(PS.PILOT_SYMBOLS_COHORT2)
    mics = {r["symbol"]: r["exchange_mic"] for r in plan}
    assert sorted(s for s, m in mics.items() if m == "XNAS") == sorted(PS.PILOT_SYMBOLS_COHORT2[:10])
    assert sorted(s for s, m in mics.items() if m == "XNYS") == sorted(PS.PILOT_SYMBOLS_COHORT2[10:])
    for r in plan:
        assert r["security_type"] == "COMMON_STOCK" and r["provider_symbol"] == r["symbol"]
        venue = "NASDAQ" if r["exchange_mic"] == "XNAS" else "NYSE"
        assert r["instrument_id"].startswith(f"US:{venue}:EQUITY:{r['symbol']}#")
    # the first cohort still resolves too
    assert len(PS.cohort_plan(PS.PILOT_COHORTS["cohort1"])) == 20


def test_cohort_plan_rejects_overlap_duplicates_and_unknown_symbols(repo_cwd) -> None:
    base = PS.PILOT_COHORTS["cohort2"]
    with pytest.raises(ValueError, match="repeats first-cohort symbols"):
        PS.cohort_plan(PS.PilotCohort("x", ("AAPL",) + base.symbols[1:], "d", "v", "p", "u", "e"))
    with pytest.raises(ValueError, match="Duplicate"):
        PS.cohort_plan(PS.PilotCohort("x", ("KO", "KO"), "d", "v", "p", "u", "e"))
    with pytest.raises(ValueError, match="not in the security master"):
        PS.cohort_plan(PS.PilotCohort("x", ("SPY",), "d", "v", "p", "u", "e"))   # ETF: candidate, no master record


def test_unknown_cohort_and_iex_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Unknown pilot cohort"):
        PS.run_pilot(output_dir=str(tmp_path / "o"), cohort="cohort9")
    with pytest.raises(ValueError, match="IEX fallback is forbidden"):
        PS.run_pilot(output_dir=str(tmp_path / "o"), feed="iex", cohort="cohort2")
    assert not (tmp_path / "o").exists()


# ------------------------------------------------------------------ output isolation

def test_fresh_dir_gets_a_cohort_marker_and_accepts_only_that_cohort(tmp_path: Path) -> None:
    root = str(tmp_path / "pilot_sip_cohort2_v1")
    c1, c2 = PS.PILOT_COHORTS["cohort1"], PS.PILOT_COHORTS["cohort2"]
    assert PS.check_output_isolation(root, c2) == "FRESH_START"
    marker = json.loads((Path(root) / PS.COHORT_MARKER).read_text(encoding="utf-8"))
    assert marker["cohort_id"] == "cohort2" and marker["symbols"] == list(c2.symbols) and marker["feed"] == "sip"
    assert PS.check_output_isolation(root, c2) == "FRESH_START"            # re-run before any data: still fresh
    (Path(root) / "checkpoints").mkdir()
    (Path(root) / "checkpoints" / "x.json").write_text("{}", encoding="utf-8")
    assert PS.check_output_isolation(root, c2) == "RESUME"
    with pytest.raises(RuntimeError, match="belongs to pilot cohort 'cohort2'"):
        PS.check_output_isolation(root, c1)


def test_existing_first_cohort_dataset_is_never_written_by_cohort2(tmp_path: Path) -> None:
    root = tmp_path / "pilot_sip_desktop_v1"
    (root / "canonical" / "manifests" / "pilot_aapl_2020_can_5m").mkdir(parents=True)
    (root / "canonical" / "manifests" / "pilot_aapl_2020_can_5m" / "v1.json").write_text("{}", encoding="utf-8")
    before = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
    with pytest.raises(RuntimeError, match="no cohort marker"):
        PS.check_output_isolation(str(root), PS.PILOT_COHORTS["cohort2"])
    assert PS.check_output_isolation(str(root), PS.PILOT_COHORTS["cohort1"]) == "RESUME"
    assert sorted(p.relative_to(root).as_posix() for p in root.rglob("*")) == before   # nothing added (no marker)


def test_run_pilot_refuses_cohort2_into_a_first_cohort_dir_before_any_network(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "old"
    (root / "raw" / "us_5m_sip").mkdir(parents=True)
    (root / "raw" / "us_5m_sip" / "page.json.gz").write_bytes(b"x")
    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(PS, "build_default_alpaca_client", lambda: pytest.fail("must refuse before any client"))
    monkeypatch.setattr(PS, "_load_dotenv", lambda *a, **k: pytest.fail("must refuse before reading credentials"))
    with pytest.raises(RuntimeError, match="refusing to write cohort 'cohort2'"):
        PS.run_pilot(output_dir=str(root), cohort="cohort2")


# ------------------------------------------------------------------ live progress lines

def test_progress_lines_report_symbol_chunk_pages_rows_retries_and_completion(capsys) -> None:
    client_retries = {"n": 0}
    p = PS._PilotProgress(total_chunks=140, total_symbols=20, chunks_per_symbol=7,
                          client_retries=lambda: client_retries["n"])
    ys, ye = datetime(2021, 1, 1, tzinfo=UTC), datetime(2022, 1, 1, tzinfo=UTC)
    p.on_chunk_start(symbol="KO", yr_label="2021", y_start=ys, y_end=ye, sym_chunk=2)
    p.on_page(symbol="KO", yr_label="2021", y_start=ys, y_end=ye, page=1, page_rows=10000, window_cum_rows=10000,
              sym_chunk=2, page_retries=1, next_page=True)
    client_retries["n"] = 2
    p.on_page(symbol="KO", yr_label="2021", y_start=ys, y_end=ye, page=2, page_rows=3500, window_cum_rows=13500,
              sym_chunk=2, page_retries=0, next_page=False)
    p.on_chunk_done(symbol="KO", yr_label="2021", y_start=ys, y_end=ye, pages=2, rows=13500, status="COMPLETE",
                    sym_chunk=2)
    p.on_error(symbol="KO", yr_label="2022", y_start=ys, y_end=ye, page=0, err="boom", count_chunk=True, sym_chunk=3)
    p.on_resumed(symbol="CAT", yr_label="2020", y_start=ys, y_end=ye, rows=700, sym_chunk=1)
    p.on_symbol_done(symbol="KO", exchange_mic="XNYS", ok=True, detail="5m=13500")
    p.on_symbol_done(symbol="CAT", exchange_mic="XNYS", ok=False, detail="5m=700")
    print(p.final_line("PARTIAL"))
    lines = capsys.readouterr().out.splitlines()
    start, page1, page2, done, err, resumed, sym_ok, sym_bad, fin = lines
    assert start.startswith("[pilot][START]") and "sym=KO year=2021(2021-01-01..2022-01-01) sym_chunk=2/7" in start
    assert "chunks=0/140" in start and "retries=0" in start
    assert page1.startswith("[pilot][PAGE]") and "page=1 page_rows=10000 chunk_cum=10000 total_cum=10000" in page1
    assert "sym_chunk=2/7 next_page=yes retries=1" in page1
    assert "page=2" in page2 and "next_page=no retries=3" in page2 and "total_cum=13500" in page2   # 1 page + 2 client
    assert done.startswith("[pilot][DONE]") and "pages=2 status=COMPLETE chunk_rows=13500" in done
    assert "chunks=1/140" in done and "sym_chunk=2/7" in done
    assert err.startswith("[pilot][ERROR]") and "chunks=2/140 errors=1 sym_chunk=3/7 retries=3 err=boom" in err
    assert resumed.startswith("[pilot][RESUMED]") and "rows=700" in resumed and "chunks=3/140" in resumed
    assert sym_ok.startswith("[PILOT][SYMBOL]") and "sym=KO (XNYS) 5m=13500 status=OK symbols_done=1/20" in sym_ok
    assert "status=FAILED symbols_done=2/20 symbols_ok=1" in sym_bad
    assert fin.startswith("[pilot][FINISHED]") and "status=PARTIAL symbols_ok=1/20 chunks=3/140" in fin
    assert "total_cum=14200 downloaded_this_run=13500 resumed=700 retries=3 errors=1" in fin


def test_progress_counter_never_breaks_on_a_bad_retry_source(capsys) -> None:
    p = PS._PilotProgress(total_chunks=7, total_symbols=1, chunks_per_symbol=7,
                          client_retries=lambda: (_ for _ in ()).throw(RuntimeError("x")))
    assert p.retries() == 0
    p.on_chunk_start(symbol="KO", yr_label="2020", y_start=datetime(2020, 1, 1, tzinfo=UTC),
                     y_end=datetime(2021, 1, 1, tzinfo=UTC), sym_chunk=1)
    assert "retries=0" in capsys.readouterr().out


# ------------------------------------------------------------------ retries and pagination reach the progress

def _client(transport, max_retries: int = 2) -> AlpacaDataClient:
    return AlpacaDataClient(
        credential=AlpacaCredential(key_id="PKTEST_SECRET_KEYID", secret_key="SUPER_SECRET_SHOULD_NEVER_LOG", source="test"),
        transport=transport, max_retries=max_retries, base_backoff_s=0.05, sleeper=lambda s: None)


def test_http_client_counts_its_retries() -> None:
    calls = {"n": 0}

    def transport(method, url, headers, params, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            return AlpacaHTTPResponse(429, {"message": "slow down"}, {})
        if calls["n"] == 2:
            raise ConnectionError("connection reset")
        return AlpacaHTTPResponse(200, {"bars": {}}, {})

    c = _client(transport)
    assert c.retry_count == 0
    c.request("data", "/v2/stocks/bars", params={"symbols": "KO"})
    assert c.retry_count == 2 and calls["n"] == 3


def _master_ko():
    iid = PointInTimeSecurityMaster.build_instrument_id(exchange_mic="XNYS", security_type=SecurityType.COMMON_STOCK,
                                                        primary_symbol="KO")
    start = datetime(2020, 1, 1, tzinfo=UTC)
    sec = SecurityMasterRecord(instrument_id=iid, issuer_id="I_KO", security_type=SecurityType.COMMON_STOCK,
                               exchange_mic="XNYS", currency="USD", primary_listing_id="XNYS:KO", current_ticker="KO",
                               historical_tickers=("KO",), listing_effective_utc=start, delisting_effective_utc=None,
                               lifecycle_state=InstrumentLifecycle.ACTIVE, corporate_action_refs=(),
                               source_provenance="test", source_verified=True)
    lp = ListingPeriodRecord(instrument_id=iid, issuer_id="I_KO", exchange_mic="XNYS",
                             security_type=SecurityType.COMMON_STOCK, primary_listing_id="XNYS:KO",
                             effective_start_utc=start, effective_end_utc=None, listing_status="LISTED",
                             source_provenance="test", source_verified=True)
    mp = SymbolMappingRecord(instrument_id=iid, ticker="KO", exchange_mic="XNYS", effective_start_utc=start,
                             effective_end_utc=None, mapping_reason="INITIAL_LISTING", source_provenance="test")
    return PointInTimeSecurityMaster(securities=(sec,), listing_history=(lp,), symbol_mappings=(mp,),
                                     universe_version="t", has_verified_historical_listings=True), sec


def test_page_events_carry_retries_and_next_page(tmp_path: Path) -> None:
    s0 = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)
    bar = lambda ts: {"t": ts.isoformat().replace("+00:00", "Z"), "o": 60.0, "h": 60.2, "l": 59.9, "c": 60.1,
                      "v": 100, "n": 5, "vw": 60.05, "feed": "sip", "S": "KO"}
    calls = {"n": 0}

    def transport(method, url, headers, params, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            return AlpacaHTTPResponse(503, {"message": "busy"}, {})        # client retry
        if params.get("page_token") is None:
            return AlpacaHTTPResponse(200, {"bars": {"KO": [bar(s0)]}, "next_page_token": "t2", "feed": "sip"}, {})
        return AlpacaHTTPResponse(200, {"bars": {"KO": [bar(s0 + timedelta(minutes=5))]}, "next_page_token": None,
                                        "feed": "sip"}, {})

    master, sec = _master_ko()
    client = _client(transport)
    events: List[Dict[str, Any]] = []
    ing = AlpacaHistoricalIngestor(client=client, requests_per_second=1000.0)
    ing.fetch_instrument_5m(sec, symbol_mappings=master.symbol_mappings, start_utc=s0, end_utc=s0 + timedelta(minutes=10),
                            calendar=USEquityCalendarAdapter(calendar_id="XNYS"), progress_callback=events.append)
    pages = [e for e in events if e["event"] == "page"]
    assert [(e["page"], e["next_page"], e["retries"]) for e in pages] == [(1, True, 0), (2, False, 0)]
    assert client.retry_count == 1   # the 503 was retried inside the HTTP client, and is counted there


# ------------------------------------------------------------------ CLI dry run (no network, nothing written)

def test_cli_dry_run_prints_the_plan_and_writes_nothing(repo_cwd, tmp_path: Path, capsys) -> None:
    out = tmp_path / "pilot_sip_cohort2_v1"
    assert PS.main(["--cohort", "cohort2", "--feed", "sip", "--output-dir", str(out), "--dry-run"]) == 0
    text = capsys.readouterr().out
    assert "cohort=cohort2 feed=sip symbols=20 years=7 chunks=140 range=2020-01-01..2026-11-27" in text
    assert "isolation=FRESH_START" in text
    for sym in PS.PILOT_SYMBOLS_COHORT2:
        assert f"[pilot][DRY-RUN]   {sym:<6} " in text
    assert not out.exists()


def test_cli_dry_run_refuses_a_first_cohort_dir(repo_cwd, tmp_path: Path, capsys) -> None:
    old = tmp_path / "pilot_sip_desktop_v1" / "checkpoints"
    old.mkdir(parents=True)
    (old / "c.json").write_text("{}", encoding="utf-8")
    assert PS.main(["--cohort", "cohort2", "--output-dir", str(old.parent), "--dry-run"]) == 1
    assert "isolation=REFUSED: dir holds first-cohort data" in capsys.readouterr().out
    assert sorted(os.listdir(old.parent)) == ["checkpoints"]

"""Stage B2.1: independent read-only audit. Local fixtures only (fake HTTP transport); no network."""
from __future__ import annotations

import gzip
import hashlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ml_data.pipeline import b2_1_audit as A
from ml_data.pipeline import gap_recovery as GR
from ml_data.us.client import AlpacaHTTPResponse

from .test_phase1_stage_b_d1_trade_evidence import ROOT, _trade, _z

UTC = timezone.utc
BAR = timedelta(minutes=5)


def _hashes(d: Path) -> Dict[str, str]:
    return {p.relative_to(d).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(d.rglob("*")) if p.is_file()}


@pytest.fixture()
def evidence_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A real gap-recovery output (pilot -> gap recovery, v2 trade evidence) built from a fake transport."""
    from ml_data.pipeline import pilot_sip as PS
    from ml_data.us.client import AlpacaCredential, AlpacaDataClient

    monkeypatch.chdir(ROOT)
    d0, mid, end = (datetime(2026, 1, 5, 14, 30, tzinfo=UTC), datetime(2026, 1, 5, 17, 30, tzinfo=UTC),
                    datetime(2026, 1, 5, 21, 0, tzinfo=UTC))
    missing = {datetime(2026, 1, 5, 15, 0, tzinfo=UTC), datetime(2026, 1, 5, 15, 5, tzinfo=UTC),
               datetime(2026, 1, 5, 18, 0, tzinfo=UTC)}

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
            trades.append(_trade(t + timedelta(seconds=20), str(p), 3, ["@", "I"], i + 2))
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
    out = tmp_path / "gap_evidence"
    GR.run_recovery_and_audit(source_pilot_dir=str(src), output_dir=str(out), client=client, symbols=("AAPL",))
    return out


def _facts(ev: Path, tmp: Path, **kw: Any) -> Dict[str, Any]:
    return A.build_facts(repo_root=tmp, ev_dir=ev, cohort_symbols=["AAPL"], halt_events=GR.DEFAULT_OFFICIAL_HALT_EVENTS,
                         cohort1_evidence_dir=None, pdf_text=kw.get("pdf_text"),
                         protected_baseline=kw.get("protected_baseline"), original_hashes=None)


def test_audit_recomputes_from_raw_pages_and_writes_new_files_only(evidence_dir: Path, tmp_path: Path) -> None:
    before = _hashes(evidence_dir)
    f = _facts(evidence_dir, tmp_path)
    cl = f["classification"]
    assert cl["summary_equals_detailed"] and cl["inventory_total"] == cl["detailed_total"] == 3
    nt = f["no_trade"]["per_symbol"]["AAPL"]
    assert nt == {**nt, "bars": 3, "raw_prints": 3, "cond_I": 3, "no_cond_I": 0, "eligible": 0}
    assert f["no_trade"]["bars_where_report_summary_disagrees_with_raw"] == 0
    ei = f["evidence_integrity"]["trade_evidence_v2"]
    assert ei["archives"] == ei["gz_sha256_ok"] == ei["payload_sha256_ok"] == 2 and ei["page_sha256_ok"] == ei["pages"] == 2
    assert f["requests"]["trade_pages"] == f["requests"]["trade_windows"] == 2
    assert f["requests"]["bars_pages"] == 2 and f["requests"]["control_pages"] == 1
    written = A.write_outputs(f, evidence_dir / "reports")
    assert set(written) == set(A.OUT_NAMES)
    after = _hashes(evidence_dir)
    assert {k: v for k, v in after.items() if k in before} == before            # no existing file touched
    assert set(after) - set(before) == {f"reports/{n}" for n in A.OUT_NAMES.values()}
    with pytest.raises(FileExistsError):                                        # never overwrite, not even its own output
        A.write_outputs(f, evidence_dir / "reports")


STALE_PRE_B2_2_LINE = ("| `VERIFIED_NO_TRADE` | 3 | 100.00% | XNAS single-bar gaps (GOOGL 2021-06-03, COST 2024-08-23): "
                       "0 OHLC-eligible round-lot trades |\n| `PROVIDER_DATA_GAP` | 0 | 0.00% | Tape A gaps "
                       "(2022-01-26 15:00-16:00 UNH/V/WMT/XOM) |\n")


def test_stale_narrative_is_flagged_and_the_versioned_report_is_cohort_neutral(evidence_dir: Path, tmp_path: Path) -> None:
    md_path = evidence_dir / "reports" / "phase1_priority4_gap_recovery_report.md"
    assert A.foreign_tickers(md_path.read_text(encoding="utf-8"), ["AAPL"]) == []   # B2.2 / D5 generator is clean
    md_path.write_text(md_path.read_text(encoding="utf-8") + STALE_PRE_B2_2_LINE, encoding="utf-8")  # pre-B2.2 text
    f = _facts(evidence_dir, tmp_path)
    md = md_path.read_text(encoding="utf-8")
    assert {"GOOGL", "COST", "UNH", "WMT", "XOM"} <= set(f["classification"]["md_foreign_symbols_named"])
    assert A.foreign_tickers(md, ["AAPL"])
    v2 = A.render_versioned_report(f)
    assert A.foreign_tickers(v2, ["AAPL"]) == []
    assert "does **not** mean zero raw prints" in v2
    audit = A.render_audit(f)
    assert "Phase 1 remains BLOCKED" in audit and "not individually trade-verified" in audit.split("## 4.")[1]


def test_tampered_archives_are_reported(evidence_dir: Path, tmp_path: Path) -> None:
    gz = sorted((evidence_dir / "trade_evidence").glob("*.v2.json.gz"))[0]
    raw = gzip.decompress(gz.read_bytes()).replace(b'"p":', b'"p": ', 1)
    gz.write_bytes(gzip.compress(raw, mtime=0))
    ei = A.verify_all_evidence(evidence_dir)["trade_evidence_v2"]
    assert ei["gz_sha256_ok"] == 1 and ei["payload_sha256_ok"] == 1


@pytest.mark.parametrize("bad", ["pilot_sip_cohort2_v1/reports/x.md", "data/pilot_sip_new/x.md"])
def test_outputs_inside_pilot_dirs_are_refused(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ValueError):
        A.refuse_output(tmp_path / bad)


def test_rules_failures_are_split_by_session() -> None:
    def d(t: str, ok: bool) -> Dict[str, Any]:
        return {"bar_utc": t, "consistent": ok, "eligible_trades": 0 if not ok else 3, "bar_high": "2", "bar_low": "1",
                "eligible_max": None if not ok else "2", "eligible_min": None if not ok else "1"}
    ivs = {"PRE": {"rules_validation": {"status": "FAILED", "consistent": 1, "details": [
               d("2020-03-09T13:25:00+00:00", False), d("2020-03-09T13:30:00+00:00", True)]}},
           "REG": {"rules_validation": {"status": "FAILED", "consistent": 0, "details": [d("2020-03-09T15:00:00+00:00", False)]}},
           "OK": {"rules_validation": {"status": "PASSED", "consistent": 1, "details": [d("2020-03-09T15:00:00+00:00", True)]}}}
    r = A.rules_failure_analysis(ivs)
    assert r["failed_intervals"] == 2 and r["failed_only_on_extended_hours_context"] == 1
    assert r["inconsistent_context_bars_by_session"] == {"PRE_MARKET": 1, "REGULAR": 1}
    assert r["regular_session_failure_reasons"] == {"NO_ELIGIBLE_TRADES": 1}


def test_long_interval_bars_without_own_evidence_are_counted_as_not_queried() -> None:
    ts = [(datetime(2022, 3, 8, 14, 35, tzinfo=UTC) + BAR * k).isoformat() for k in range(10)]
    itv = {"interval_id": "X", "symbol": "CAT", "trading_date": "2022-03-08", "bar_count": 10, "full_window_covered": False,
           "per_bar": {ts[0]: {}, ts[5]: {}, ts[9]: {}}, "rules_validation": {"status": "NO_CONTEXT_BARS"},
           "windows": [{"start_utc": ts[k], "trades_in_window": 0, "pages_fetched": 1, "pagination_complete": True} for k in (0, 5, 9)]}
    recs = [{"interval_id": "X", "timestamp_start_utc": t, "classification": "PROVIDER_DATA_GAP"} for t in ts]
    r = A.long_interval_reconciliation(recs, {"X": itv})
    assert r["totals"] == {"sampled|PROVIDER_DATA_GAP": 3, "not_queried|PROVIDER_DATA_GAP": 7}


def test_halt_candidate_needs_zero_prints_overlap_and_a_later_reopen() -> None:
    base = {"raw_prints_in_bar": 0, "event": {"bar_intersects_halt": True, "bar_in_reopening_window": False,
                                              "bar_before_symbol_reopen": True}}
    assert A._is_halt_candidate(base)
    assert not A._is_halt_candidate({**base, "raw_prints_in_bar": 1})
    assert not A._is_halt_candidate({**base, "event": {**base["event"], "bar_before_symbol_reopen": False}})
    assert not A._is_halt_candidate({"raw_prints_in_bar": 0, "event": None})


def test_pdf_quote_check_and_protected_hash_check(tmp_path: Path) -> None:
    txt = tmp_path / "mwcb.txt"
    txt.write_text("\n".join(A.MWCB_REPORT_QUOTES), encoding="utf-8")
    assert A.pdf_quote_check(txt)["status"] == "PASSED"
    txt.write_text("nothing relevant", encoding="utf-8")
    assert A.pdf_quote_check(txt)["status"] == "FAILED"
    assert A.pdf_quote_check(None)["status"] == "NOT_RUN"

    d = tmp_path / "pilot_sip_x"
    d.mkdir()
    (d / "a.bin").write_bytes(b"a")
    base = tmp_path / "base.sha256"
    base.write_text(f"{hashlib.sha256(b'a').hexdigest()} *pilot_sip_x/a.bin\n", encoding="utf-8")
    assert A.verify_protected_hashes(tmp_path, base)["status"] == "PASSED"
    (d / "a.bin").write_bytes(b"b")
    (d / "new.bin").write_bytes(b"n")
    r = A.verify_protected_hashes(tmp_path, base)
    assert (r["status"], r["changed"], r["added"]) == ("FAILED", 1, 1)

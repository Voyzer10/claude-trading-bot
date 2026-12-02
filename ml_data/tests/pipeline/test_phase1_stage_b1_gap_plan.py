"""Phase 1 Stage B1: evidence-free gaps stay UNRESOLVED; the offline plan matches candidates without classifying them;
cohort-2 evidence can never be written into cohort-1 or pilot directories. No network, no pilot data written."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict

import pytest

from ml_data.calendars.us_equity import USEquityCalendarAdapter
from ml_data.pipeline import gap_recovery as GR
from ml_data.pipeline.gap_evidence_plan import (
    CAT_C1_PROVIDER_GAP_WINDOW,
    CAT_ISOLATED,
    CAT_LONG,
    CAT_MWCB_ADJACENT,
    CAT_MWCB_WINDOW,
    CAT_OPENING_BAR,
    CAT_SHORT,
    CAT_SYMBOL_HALT_EVENT_DATE,
    build_plan,
    plan_record,
)
from ml_data.us.config import NY_TZ

UTC = timezone.utc


def _rec(sym: str, exch: str, ny: datetime) -> GR.MissingCandleRecord:
    u = ny.astimezone(UTC)
    return GR.MissingCandleRecord(
        instrument_id=f"US:X:EQUITY:{sym}#0", symbol=sym, exchange=exch, year=u.year,
        timestamp_start_utc=u.isoformat(), timestamp_end_utc=(u + timedelta(minutes=5)).isoformat(),
        timestamp_start_ny=ny.isoformat(), timestamp_end_ny=(ny + timedelta(minutes=5)).isoformat(),
        trading_date=ny.date().isoformat(), trading_session="REGULAR", calendar_version="x",
        source_dataset_id="d", source_manifest_id="d/v1", source_manifest_sha256="s", raw_meta_path="m", raw_meta_sha256="h")


def _ny(y, mo, d, hh, mm) -> datetime:
    return datetime(y, mo, d, hh, mm, tzinfo=NY_TZ)


def _cls(rec, ts: Dict[str, Any]):
    return GR.classify_missing_timestamp(rec, recovered_bars_by_ts={}, conflict_timestamps=set(), validated_recovered_ts=set(),
                                         invalid_recovered_ts=set(), trade_summary=ts,
                                         calendar=USEquityCalendarAdapter(calendar_id=rec.exchange))[0]


# ------------------------------------------------------------------ classifier: no evidence -> UNRESOLVED

def test_missing_or_incomplete_trade_evidence_is_never_a_classification() -> None:
    in_mwcb = _rec("CRM", "XNYS", _ny(2020, 3, 9, 9, 40))           # inside the 2020-03-09 MWCB registry window
    plain = _rec("BKNG", "XNAS", _ny(2024, 6, 12, 12, 35))
    for r in (in_mwcb, plain):
        assert _cls(r, {}) == GR.GapClassification.UNRESOLVED                    # no evidence at all
        assert _cls(r, {"total_trades": 0, "ohlc_eligible_count": 0, "probe_windows": []}) == GR.GapClassification.UNRESOLVED
        incomplete = {"total_trades": 0, "ohlc_eligible_count": 0,
                      "probe_windows": [{"trades_count": 0, "pagination_complete": False}]}
        assert _cls(r, incomplete) == GR.GapClassification.UNRESOLVED            # incomplete pagination
    # with complete evidence the existing semantics are unchanged
    ok_zero = {"total_trades": 0, "ohlc_eligible_count": 0, "probe_windows": [{"trades_count": 0, "pagination_complete": True}]}
    assert _cls(in_mwcb, ok_zero) == GR.GapClassification.VERIFIED_MARKET_WIDE_HALT
    assert _cls(plain, ok_zero) == GR.GapClassification.PROVIDER_DATA_GAP          # 0 trades is not "no trade"
    odd_lots = {**GR._analyze_sip_trades([{"c": ["@", "I"], "s": 3}, {"c": ["I"], "s": 10}]),
                "probe_windows": [{"trades_count": 2, "pagination_complete": True}]}
    assert _cls(plain, odd_lots) == GR.GapClassification.VERIFIED_NO_TRADE
    eligible = {**GR._analyze_sip_trades([{"c": ["@"], "s": 100}]), "probe_windows": [{"trades_count": 1, "pagination_complete": True}]}
    assert _cls(plain, eligible) == GR.GapClassification.UNRESOLVED                 # trades that should form a bar


# ------------------------------------------------------------------ plan categories (candidates, never classes)

def _itv(n: int) -> Dict[str, Any]:
    return {"interval_id": "I", "bar_count": n}


def test_plan_categories_on_the_audit_cases() -> None:
    no_c1: Dict[Any, Any] = {}
    p = plan_record(_rec("CRM", "XNYS", _ny(2020, 3, 9, 9, 40)), _itv(1), no_c1)
    assert p["pattern_category"] == CAT_MWCB_WINDOW and p["registry_event_match"] == "MWCB_2020_03_09_L1"
    assert p["classification"] == "UNRESOLVED" and p["trade_evidence_required"] is True
    # 09:45 is inside the reopening-auction extension for JPM / PG / XOM only, not for CRM
    assert plan_record(_rec("CRM", "XNYS", _ny(2020, 3, 9, 9, 45)), _itv(1), no_c1)["pattern_category"] == CAT_MWCB_ADJACENT
    assert plan_record(_rec("JPM", "XNYS", _ny(2020, 3, 9, 9, 45)), _itv(1), no_c1)["pattern_category"] == CAT_MWCB_WINDOW
    # the 2020-03-16 halt triggered 09:30:01 but the registry window starts 09:35
    assert plan_record(_rec("CAT", "XNYS", _ny(2020, 3, 16, 9, 30)), _itv(1), no_c1)["pattern_category"] == CAT_MWCB_ADJACENT
    # 2023-01-24: the registry event names WMT only
    mcd = plan_record(_rec("MCD", "XNYS", _ny(2023, 1, 24, 9, 35)), _itv(1), no_c1)
    assert mcd["pattern_category"] == CAT_SYMBOL_HALT_EVENT_DATE and mcd["registry_event_match"] is None
    assert plan_record(_rec("LLY", "XNYS", _ny(2023, 3, 15, 9, 30)), _itv(1), no_c1)["pattern_category"] == CAT_OPENING_BAR
    c1 = {("XNYS", "2022-03-08"): {"min_et": "09:30", "max_et": "15:55", "c1_symbols": ["BAC"],
                                   "evidence_report": "r", "evidence_report_sha256": "s"}}
    ko = plan_record(_rec("KO", "XNYS", _ny(2022, 3, 8, 11, 0)), _itv(78), c1)
    assert ko["pattern_category"] == CAT_C1_PROVIDER_GAP_WINDOW and ko["classification"] == "UNRESOLVED"
    assert ko["existing_evidence_refs"]["c1_provider_gap_reference"]["c1_symbols"] == ["BAC"]
    # same date on the other exchange: no C1 reference applies
    assert plan_record(_rec("BKNG", "XNAS", _ny(2022, 3, 8, 11, 0)), _itv(1), c1)["pattern_category"] == CAT_ISOLATED
    assert plan_record(_rec("BKNG", "XNAS", _ny(2024, 6, 12, 12, 35)), _itv(3), no_c1)["pattern_category"] == CAT_SHORT
    assert plan_record(_rec("BKNG", "XNAS", _ny(2024, 6, 12, 12, 35)), _itv(9), no_c1)["pattern_category"] == CAT_LONG


# ------------------------------------------------------------------ output isolation

def test_cohort2_evidence_never_lands_in_cohort1_or_pilot_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pilot_sip_cohort2_v1").mkdir()
    with pytest.raises(ValueError, match="first cohort's evidence"):
        GR.check_gap_recovery_output_dir("pilot_sip_cohort2_v1", GR.DEFAULT_OUTPUT_DIR)
    with pytest.raises(ValueError, match="inside the source pilot dataset"):
        GR.check_gap_recovery_output_dir("pilot_sip_cohort2_v1", "pilot_sip_cohort2_v1/gaps")
    GR.check_gap_recovery_output_dir(GR.DEFAULT_SOURCE_PILOT_DIR, GR.DEFAULT_OUTPUT_DIR)      # the original pairing
    GR.check_gap_recovery_output_dir("pilot_sip_cohort2_v1", "local_market_data/x")
    with pytest.raises(ValueError, match="pilot data is immutable"):
        build_plan(source_pilot_dir="pilot_sip_cohort2_v1", symbols=("KO",), output_dir="pilot_sip_cohort2_v1/plan")
    with pytest.raises(ValueError, match="pilot data is immutable"):
        build_plan(source_pilot_dir="pilot_sip_cohort2_v1", symbols=("KO",), output_dir="pilot_sip_gap_recovery_v1/x")


def test_cli_passes_the_cohort_symbols_and_never_defaults_to_cohort1(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from ml_data.pipeline.pilot_sip import PILOT_COHORTS

    seen: Dict[str, Any] = {}
    monkeypatch.setattr(GR, "run_recovery_and_audit", lambda **kw: seen.update(kw) or {"ok": True})
    monkeypatch.setattr(GR, "build_missing_candle_inventory", lambda **kw: seen.update(kw) or {"ok": True})
    out = str(tmp_path / "ev")
    assert GR.main(["--stage", "all", "--source-pilot-dir", "pilot_sip_cohort2_v1", "--output-dir", out, "--cohort", "cohort2"]) == 0
    assert seen["symbols"] == list(PILOT_COHORTS["cohort2"].symbols) and seen["log"] is not None
    seen.clear()
    assert GR.main(["--stage", "inventory", "--source-pilot-dir", "pilot_sip_cohort2_v1", "--output-dir", out, "--cohort", "cohort2"]) == 0
    assert list(seen["symbols"]) == list(PILOT_COHORTS["cohort2"].symbols)
    with pytest.raises(ValueError, match="first cohort's evidence"):
        GR.main(["--stage", "all", "--source-pilot-dir", "pilot_sip_cohort2_v1", "--cohort", "cohort2"])

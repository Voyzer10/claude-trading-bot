"""Ingestion-time DQ (section 7): verified-calendar grid, DST, early close, causes, severities, checksums."""
from datetime import datetime, timedelta, timezone

import pytest

from ml_data.ingestion.quality import (DEFAULT_THRESHOLDS, DQThresholds, GapCause, GapEvidence, assess_batch,
                                       verify_report_checksum)
from ml_data.tests.ingestion import _fx

UTC = timezone.utc


def _codes(rep):
    return {(i["code"], i["severity"]) for i in rep["issues"]}


def _full_day(sym, open_utc, n):
    return [_fx.bar(sym, t) for t in _fx.session_slots(open_utc, n)]


def test_dst_transition_grid_is_built_in_new_york_time():
    # Fri 2024-03-08 is EST (open 14:30Z); Mon 2024-03-11 is EDT (open 13:30Z)
    req = _fx.request(start=datetime(2024, 3, 8, tzinfo=UTC), end=datetime(2024, 3, 12, tzinfo=UTC))
    bars = _full_day("AAPL", datetime(2024, 3, 8, 14, 30, tzinfo=UTC), 78) + _full_day("AAPL", datetime(2024, 3, 11, 13, 30, tzinfo=UTC), 78)
    rep = assess_batch(_fx.result(req, {"AAPL": bars}), calendar_id="XNYS")
    assert rep["status"] == "PASS" and rep["metrics"]["expected_bars"] == 156 and rep["metrics"]["coverage_ratio"] == 1.0
    assert rep["metrics"]["missing_bars_by_cause"] == {}
    # the same Monday bars stamped with the winter offset are misaligned (an hour late) -> CRITICAL
    wrong = _full_day("AAPL", datetime(2024, 3, 11, 14, 30, tzinfo=UTC), 78)
    req2 = _fx.request(start=datetime(2024, 3, 11, tzinfo=UTC), end=datetime(2024, 3, 12, tzinfo=UTC))
    rep2 = assess_batch(_fx.result(req2, {"AAPL": wrong}), calendar_id="XNYS")
    assert rep2["status"] == "FAIL"


def test_holiday_and_early_close():
    # Thu 2024-11-28 Thanksgiving (closed); Fri 2024-11-29 early close 13:00 ET (= 18:00Z) -> 42 five-minute slots
    req = _fx.request(start=datetime(2024, 11, 28, tzinfo=UTC), end=datetime(2024, 11, 30, tzinfo=UTC))
    bars = _full_day("AAPL", datetime(2024, 11, 29, 14, 30, tzinfo=UTC), 42)
    late = [_fx.bar("AAPL", datetime(2024, 11, 29, 18, 30, tzinfo=UTC))]            # post-market after the early close
    rep = assess_batch(_fx.result(req, {"AAPL": bars + late}), calendar_id="XNYS")
    m = rep["metrics"]
    assert m["expected_bars"] == 42 and m["closed_days"] == ["2024-11-28"] and m["early_close_days"] == ["2024-11-29"]
    assert m["extended_session_bars"] == 1 and m["regular_session_bars"] == 42 and rep["status"] == "PASS"


def test_missing_cause_is_unknown_unless_authoritative_evidence():
    req = _fx.request(start=datetime(2024, 3, 8, tzinfo=UTC), end=datetime(2024, 3, 9, tzinfo=UTC))
    slots = _fx.session_slots(datetime(2024, 3, 8, 14, 30, tzinfo=UTC), 78)
    bars = [_fx.bar("AAPL", t) for t in slots if t not in slots[10:12]]
    ev = [GapEvidence("AAPL", slots[10], GapCause.HALT, "synthetic halt record", authoritative=True),
          GapEvidence("AAPL", slots[11], GapCause.NO_TRADE, "a guess", authoritative=False)]
    # default allow-list is empty: even "authoritative" evidence from an unlisted source explains nothing (R1-08)
    dflt = assess_batch(_fx.result(req, {"AAPL": bars}), calendar_id="XNYS", evidence=ev)
    assert dflt["symbols"]["AAPL"]["missing_by_cause"] == {"UNKNOWN": 2} and dflt["evidence_rejected"] == 2
    assert dflt["recheck_required"] is True and dflt["status"] == "PASS"
    rep = assess_batch(_fx.result(req, {"AAPL": bars}), calendar_id="XNYS", evidence=ev,
                       evidence_sources=("synthetic halt record",))
    assert rep["symbols"]["AAPL"]["missing_by_cause"] == {"HALT": 1, "UNKNOWN": 1} and rep["evidence_rejected"] == 1
    assert ("MISSING_UNKNOWN_CAUSE", "WARNING") in _codes(rep) and ("MISSING_HALT", "INFO") in _codes(rep)
    assert rep["status"] == "PASS" and rep["recheck_required"] is True
    assert rep["evidence_sources"] == ["synthetic halt record"] and dflt["evidence_sources"] == []
    full = assess_batch(_fx.result(req, {"AAPL": [_fx.bar("AAPL", t) for t in slots]}), calendar_id="XNYS")
    assert full["recheck_required"] is False
    with pytest.raises(ValueError):
        GapEvidence("AAPL", slots[0], GapCause.UNKNOWN, "x", authoritative=True)


def test_unknown_missing_above_threshold_fails_closed():
    req = _fx.request(start=datetime(2024, 3, 8, tzinfo=UTC), end=datetime(2024, 3, 9, tzinfo=UTC))
    slots = _fx.session_slots(datetime(2024, 3, 8, 14, 30, tzinfo=UTC), 78)
    rep = assess_batch(_fx.result(req, {"AAPL": [_fx.bar("AAPL", t) for t in slots[:70]]}), calendar_id="XNYS")
    assert rep["status"] == "FAIL" and ("MISSING_UNKNOWN_CAUSE", "ERROR") in _codes(rep)
    empty = assess_batch(_fx.result(req, {"AAPL": []}), calendar_id="XNYS")
    assert empty["status"] == "FAIL"


@pytest.mark.parametrize("mutate,code", [
    (lambda b: _fx.bar("AAPL", datetime(2024, 3, 8, 3, 0, tzinfo=UTC)), "OUTSIDE_ANY_SESSION"),
    (lambda b: _fx.bar("AAPL", datetime(2024, 3, 8, 14, 32, tzinfo=UTC), tf="5m"), "MISALIGNED_TIMESTAMP"),
    (lambda b: _fx.bar("AAPL", b.start_utc, c="100.7"), "CONFLICTING_DUPLICATE"),
    (lambda b: _fx.bar("AAPL", b.start_utc, feed="iex"), "FIELD_MISMATCH"),
])
def test_critical_record_problems_fail(mutate, code):
    req = _fx.request(start=datetime(2024, 3, 8, tzinfo=UTC), end=datetime(2024, 3, 9, tzinfo=UTC))
    bars = _full_day("AAPL", datetime(2024, 3, 8, 14, 30, tzinfo=UTC), 78)
    rep = assess_batch(_fx.result(req, {"AAPL": bars + [mutate(bars[5])]}), calendar_id="XNYS")
    assert rep["status"] == "FAIL" and (code, "CRITICAL") in _codes(rep)


def test_identical_duplicate_warns_and_zero_volume_is_counted():
    req = _fx.request(start=datetime(2024, 3, 8, tzinfo=UTC), end=datetime(2024, 3, 9, tzinfo=UTC))
    bars = _full_day("AAPL", datetime(2024, 3, 8, 14, 30, tzinfo=UTC), 78)
    bars[3] = _fx.bar("AAPL", bars[3].start_utc, o="100", h="100", l="100", c="100", v="0")
    rep = assess_batch(_fx.result(req, {"AAPL": bars + [bars[7]]}), calendar_id="XNYS")
    assert rep["status"] == "PASS" and ("IDENTICAL_DUPLICATE", "WARNING") in _codes(rep)
    assert rep["metrics"]["zero_volume_bars"] == 1


def test_unverified_calendar_unresolved_identity_unknown_grid_incomplete_pagination():
    req = _fx.request(start=datetime(2024, 3, 8, tzinfo=UTC), end=datetime(2024, 3, 9, tzinfo=UTC))
    assert ("CALENDAR_UNVERIFIED", "CRITICAL") in _codes(assess_batch(_fx.result(req, {}), calendar_id="XXXX"))
    assert ("IDENTITY_UNRESOLVED", "CRITICAL") in _codes(assess_batch(_fx.result(req, {}), calendar_id="XNYS",
                                                                      unresolved_symbols=["AAPL"]))
    req_h = _fx.request(start=datetime(2024, 3, 8, tzinfo=UTC), end=datetime(2024, 3, 9, tzinfo=UTC), timeframe="1h")
    rep_h = assess_batch(_fx.result(req_h, {}), calendar_id="XNYS")
    assert ("NO_VERIFIED_GRID", "ERROR") in _codes(rep_h) and rep_h["metrics"]["expected_bars"] is None
    assert ("PAGINATION_INCOMPLETE", "CRITICAL") in _codes(assess_batch(_fx.result(req, {}, complete=False), calendar_id="XNYS"))


def test_unverified_old_year_fails_closed():
    req = _fx.request(start=datetime(2004, 3, 8, tzinfo=UTC), end=datetime(2004, 3, 9, tzinfo=UTC))
    rep = assess_batch(_fx.result(req, {}), calendar_id="XNYS")
    assert rep["status"] == "FAIL" and ("CALENDAR_UNVERIFIED", "CRITICAL") in _codes(rep)


def test_report_checksum_is_deterministic_and_tamper_evident():
    req = _fx.request(start=datetime(2024, 3, 8, tzinfo=UTC), end=datetime(2024, 3, 9, tzinfo=UTC))
    res = _fx.result(req, {"AAPL": _full_day("AAPL", datetime(2024, 3, 8, 14, 30, tzinfo=UTC), 77)})
    a, b = assess_batch(res, calendar_id="XNYS"), assess_batch(res, calendar_id="XNYS")
    assert a == b and verify_report_checksum(a)
    a["metrics"]["received_bars"] += 1
    assert not verify_report_checksum(a)
    th = DQThresholds(unknown_missing_error_ratio=0.5)
    assert assess_batch(res, calendar_id="XNYS", thresholds=th)["report_sha256"] != b["report_sha256"]
    assert DEFAULT_THRESHOLDS.version == "dq-thresholds-1.0.0"


def test_dq_failure_commits_no_rows(tmp_path):
    from ml_data.ingestion.store import IngestionStore
    from ml_data.ingestion.writer import IngestionWriter

    store = IngestionStore(str(tmp_path))
    w = IngestionWriter(store, descriptor=_fx.permitted_descriptor(), run_id="dq", calendar_id="XNYS",
                        identities=_fx.identities())
    req = _fx.request(start=datetime(2024, 3, 8, tzinfo=UTC), end=datetime(2024, 3, 9, tzinfo=UTC))
    bad = _full_day("AAPL", datetime(2024, 3, 8, 14, 30, tzinfo=UTC), 60)
    ack = w.commit("chunk-dq", _fx.result(req, {"AAPL": bad}))
    assert ack.outcome == "REJECTED_DQ" and not ack.durable
    c = store.counts()
    assert c["bars"] == 0 and c["chunks"] == 0 and c["quality_reports"] == 1 and c["deliveries"] == 1 and c["raw_index"] == 1
    assert store.committed("chunk-dq") is None


def test_unverified_year_fails_closed_even_for_a_weekend_only_range():
    # Sunday only: the grid walks Sat 2004-03-06 and Sun 2004-03-07, no weekday. An unverified year must still fail.
    req = _fx.request(start=datetime(2004, 3, 7, tzinfo=UTC), end=datetime(2004, 3, 7, 23, tzinfo=UTC))
    rep = assess_batch(_fx.result(req, {}), calendar_id="XNYS")
    assert rep["status"] == "FAIL" and ("CALENDAR_UNVERIFIED", "CRITICAL") in _codes(rep)

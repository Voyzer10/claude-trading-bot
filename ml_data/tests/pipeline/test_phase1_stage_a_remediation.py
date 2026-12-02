"""Phase 1 remediation, Stage A: chunk-boundary duplicates, honest chunk-level verification, versioned session rules,
explicit storage accounting. Every test runs on synthetic data in tmp_path; no pilot dataset is read or written."""
from __future__ import annotations

import json
from dataclasses import replace as dc_replace
from datetime import datetime, time as dt_time, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

import pytest

from ml_data.calendars.us_equity import USEquityCalendarAdapter
from ml_data.pipeline import pilot_sip as PS
from ml_data.pipeline.corporate_actions import AdjustmentMode
from ml_data.pipeline.quality import (
    CURRENT_NORMALIZATION_SEMANTICS,
    NORMALIZATION_SEMANTICS_V1_LEGACY,
    NORMALIZATION_SEMANTICS_V2,
    measure_and_normalize_raw_bars,
)
from ml_data.pipeline.storage_layers import (
    ChunkBoundaryConflictError,
    RawProviderArchive,
    merge_chunk_candles,
    persist_three_layer_datasets,
    replay_dataset,
)
from ml_data.storage.parquet import read_candles_parquet
from ml_data.us.client import AlpacaCredential, AlpacaDataClient, AlpacaHTTPResponse
from ml_data.us.config import (
    CURRENT_SESSION_RULES_VERSION,
    NY_TZ,
    SESSION_RULES_V1_LEGACY,
    SESSION_RULES_V2,
    session_rules_fingerprint,
    session_rules_version,
    with_session_rules,
)

UTC = timezone.utc
ROOT = Path(__file__).resolve().parents[3]
CRM_IID = "US:NYSE:EQUITY:CRM#8ad56bc06325628c9ddcdfb337af7025"


def _z(ts: datetime) -> str:
    return ts.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _bars(start: datetime, end_inclusive: datetime, *, sym: str, base: str = "300") -> List[Dict[str, Any]]:
    """Synthetic 5m SIP bars from start to end INCLUSIVE (Alpaca's `end` is inclusive). Prices depend only on the
    timestamp, so the same bar returned in two chunks is byte-identical."""
    out: List[Dict[str, Any]] = []
    t = start
    while t <= end_inclusive:
        k = int(t.timestamp()) // 300 % 97
        px = D(base) + D(k) / D("10")
        out.append({"t": _z(t), "o": str(px), "h": str(px + D("0.5")), "l": str(px - D("0.5")),
                    "c": str(px + D("0.1")), "v": 100 + k, "n": 7, "vw": str(px), "S": sym})
        t += timedelta(minutes=5)
    return out


def _persist(tmp: Path, ds: str, raw: Sequence[Dict[str, Any]], start: datetime, end: datetime, *, sym: str = "CRM",
             iid: str = CRM_IID, exch: str = "XNYS", semantics: str = NORMALIZATION_SEMANTICS_V2):
    return persist_three_layer_datasets(
        raw_archive=RawProviderArchive(str(tmp / "raw")), canonical_root=str(tmp / "canonical"),
        research_root=str(tmp / "research"), instrument_id=iid, symbol=sym, exchange=exch,
        expected_historical_tickers=(sym,), raw_bars=raw, calendar=USEquityCalendarAdapter(calendar_id=exch),
        requested_start_utc=start, requested_end_utc=end, dataset_id=ds, dataset_version="v1",
        universe_version="test", feed="sip", adjustment_mode=AdjustmentMode.RAW, partial_policy="MARK",
        require_verified_calendar=True, partition_granularity="month", normalization_semantics=semantics,
    )


def _read(man) -> list:
    return [c for fp in man.file_paths for c in read_candles_parquet(fp)]


# CRM 2025-01-01 00:00 UTC (= 2024-12-31 19:00 ET, post-market): the bar the audit found in both the 2024 and 2025
# chunks. Two adjacent chunks with the real boundary; raw payloads include the inclusive end bar, as Alpaca returns.
A_START, BOUNDARY, B_END = datetime(2024, 12, 31, 14, 30, tzinfo=UTC), datetime(2025, 1, 1, tzinfo=UTC), datetime(2025, 1, 1, 1, 0, tzinfo=UTC)


def _crm_chunks(tmp: Path, semantics: str):
    raw_a = _bars(A_START, BOUNDARY, sym="CRM")        # ends with the 00:00Z boundary bar (inclusive end)
    raw_b = _bars(BOUNDARY, B_END, sym="CRM")          # starts with it; ends with 01:00Z = 20:00 ET (outside session)
    a = _persist(tmp, "crm_2024", raw_a, A_START, BOUNDARY, semantics=semantics)
    b = _persist(tmp, "crm_2025", raw_b, BOUNDARY, B_END, semantics=semantics)
    return raw_a, raw_b, a, b


# ================================================================== 1. chunk-boundary duplicates

def test_crm_2025_01_01_boundary_bar_is_duplicated_under_legacy_semantics(tmp_path: Path) -> None:
    """Reproduces the audit finding: legacy (v1) normalization stores the boundary bar in BOTH chunks."""
    _, _, (_, qa, ca, ra), (_, qb, cb, rb) = _crm_chunks(tmp_path, NORMALIZATION_SEMANTICS_V1_LEGACY)
    a_ts = {c.timestamp_start_utc for c in _read(ca)}
    b_ts = {c.timestamp_start_utc for c in _read(cb)}
    assert a_ts & b_ts == {BOUNDARY}
    merged, rep = merge_chunk_candles([("2024", _read(ca)), ("2025", _read(cb))])
    assert rep.identical_duplicates_removed == 1 and rep.conflicting_keys == 0
    assert rep.duplicate_keys[0]["timestamp_start_utc"] == BOUNDARY.isoformat()
    assert rep.duplicate_keys[0]["chunks"] == ["2024", "2025"] and rep.duplicate_keys[0]["kept_from"] == "2024"
    assert rep.output_rows == rep.input_rows - 1 == len({c.timestamp_start_utc for c in merged})


def test_crm_2025_01_01_boundary_bar_belongs_to_one_chunk_under_v2(tmp_path: Path) -> None:
    raw_a, raw_b, (rec_a, qa, ca, ra), (rec_b, qb, cb, rb) = _crm_chunks(tmp_path, NORMALIZATION_SEMANTICS_V2)
    a, b = _read(ca), _read(cb)
    assert BOUNDARY not in {c.timestamp_start_utc for c in a}
    assert BOUNDARY in {c.timestamp_start_utc for c in b}
    assert not {c.timestamp_start_utc for c in a} & {c.timestamp_start_utc for c in b}
    # nothing silently dropped: the rejected boundary bar is counted, by reason, in the report and the manifest
    assert qa.out_of_window_count == 1 and ca.quality_summary["rejected_by_reason"] == {"OUT_OF_REQUESTED_WINDOW": 1}
    # 01:00Z = 20:00 ET is BOTH out of chunk B's window and outside the session; the window check runs first
    assert qb.out_of_window_count == 1 and cb.quality_summary["rejected_by_reason"] == {"OUT_OF_REQUESTED_WINDOW": 1}
    assert qa.valid_unique_row_count + qa.out_of_window_count + qa.session_violation_count == len(raw_a)
    # the raw layer keeps the provider payload exactly as returned (boundary bar included) and its hash
    assert rec_a.row_count == len(raw_a) and rec_b.row_count == len(raw_b)
    assert len(RawProviderArchive(str(tmp_path / "raw")).read_raw_bars(rec_a.raw_gz_path, rec_a.raw_sha256)) == len(raw_a)
    merged, rep = merge_chunk_candles([("2024", a), ("2025", b)])
    assert rep.identical_duplicates_removed == 0 and rep.conflicting_keys == 0 and rep.output_rows == len(a) + len(b)


def test_downstream_15m_and_1h_must_be_derived_after_dedup(tmp_path: Path) -> None:
    """Under legacy semantics the earlier chunk derives a PARTIAL bucket from the lone boundary bar while the later
    chunk derives the FULL bucket: the duplicated derived keys disagree, so they cannot be de-duplicated, only
    re-derived. The merge refuses them loudly; deriving from the de-duplicated 5m series gives unique buckets that
    equal what v2 chunks derive on their own."""
    from ml_data.pipeline.storage_layers import aggregate_context_bars

    cal = USEquityCalendarAdapter(calendar_id="XNYS")
    _, _, (_, _, ca1, ra1), (_, _, cb1, rb1) = _crm_chunks(tmp_path / "v1", NORMALIZATION_SEMANTICS_V1_LEGACY)
    _, _, (_, _, ca2, ra2), (_, _, cb2, rb2) = _crm_chunks(tmp_path / "v2", NORMALIZATION_SEMANTICS_V2)
    merged_5m, rep5 = merge_chunk_candles([("2024", _read(ca1)), ("2025", _read(cb1))])
    assert rep5.identical_duplicates_removed == 1
    for tf in ("15m", "1h"):
        a1, b1 = _read(ra1[tf]), _read(rb1[tf])
        assert {c.timestamp_start_utc for c in a1} & {c.timestamp_start_utc for c in b1} == {BOUNDARY}, tf
        with pytest.raises(ChunkBoundaryConflictError) as ei:
            merge_chunk_candles([("2024", a1), ("2025", b1)])
        assert ei.value.conflicts[0]["timeframe"] == tf
        derived, _ = aggregate_context_bars(merged_5m, target_timeframe=tf, calendar=cal, partial_policy="MARK")
        assert len({c.timestamp_start_utc for c in derived}) == len(derived)
        a2, b2 = _read(ra2[tf]), _read(rb2[tf])
        assert not {c.timestamp_start_utc for c in a2} & {c.timestamp_start_utc for c in b2}
        v2_union, rep2 = merge_chunk_candles([("2024", a2), ("2025", b2)])
        assert rep2.identical_duplicates_removed == 0 and rep2.conflicting_keys == 0
        sig = lambda cs: sorted((c.timestamp_start_utc, c.open, c.high, c.low, c.close, c.volume) for c in cs)  # noqa: E731
        assert sig(derived) == sig(v2_union), tf


def test_conflicting_boundary_records_fail_or_are_quarantined_never_resolved(tmp_path: Path) -> None:
    _, _, (_, _, ca, _), (_, _, cb, _) = _crm_chunks(tmp_path, NORMALIZATION_SEMANTICS_V1_LEGACY)
    a, b = _read(ca), _read(cb)
    b_bad = [dc_replace(c, close=c.close + D("1.00"), high=c.high + D("1.00")) if c.timestamp_start_utc == BOUNDARY else c
             for c in b]
    with pytest.raises(ChunkBoundaryConflictError) as ei:
        merge_chunk_candles([("2024", a), ("2025", b_bad)])
    conf = ei.value.conflicts[0]
    assert conf["timestamp_start_utc"] == BOUNDARY.isoformat() and conf["chunks"] == ["2024", "2025"]
    assert {r["chunk"] for r in conf["records"]} == {"2024", "2025"} and len({r["close"] for r in conf["records"]}) == 2
    merged, rep = merge_chunk_candles([("2024", a), ("2025", b_bad)], conflict_policy="QUARANTINE")
    assert rep.conflicting_keys == 1 and rep.quarantined_records == 2
    assert BOUNDARY not in {c.timestamp_start_utc for c in merged}        # no winner picked
    assert rep.output_rows == rep.input_rows - 2


def test_merge_and_persist_are_deterministic(tmp_path: Path) -> None:
    _, _, (_, _, ca, ra), (_, _, cb, rb) = _crm_chunks(tmp_path / "run1", NORMALIZATION_SEMANTICS_V1_LEGACY)
    _, _, (_, _, ca2, ra2), (_, _, cb2, rb2) = _crm_chunks(tmp_path / "run2", NORMALIZATION_SEMANTICS_V1_LEGACY)
    for x, y in ((ca, ca2), (cb, cb2), (ra["1h"], ra2["1h"]), (rb["15m"], rb2["15m"])):
        assert x.quality_summary["content_digest"] == y.quality_summary["content_digest"]
    m1, r1 = merge_chunk_candles([("2024", _read(ca)), ("2025", _read(cb))])
    m2, r2 = merge_chunk_candles([("2025", list(reversed(_read(cb2)))), ("2024", _read(ca2))])
    assert r1.content_hash == r2.content_hash and r1.duplicate_keys == r2.duplicate_keys and m1 == m2


def test_replay_uses_the_semantics_the_dataset_recorded(tmp_path: Path) -> None:
    for sem in (NORMALIZATION_SEMANTICS_V1_LEGACY, NORMALIZATION_SEMANTICS_V2):
        d = tmp_path / sem
        _, _, (rec, q, can, res), _ = _crm_chunks(d, sem)
        assert can.quality_summary.get("normalization_semantics", NORMALIZATION_SEMANTICS_V1_LEGACY) == sem
        rep = replay_dataset(
            raw_archive=RawProviderArchive(str(d / "raw")), raw_record=rec, exchange="XNYS",
            expected_historical_tickers=("CRM",), calendar=USEquityCalendarAdapter(calendar_id="XNYS"),
            expected_manifest=can, expected_quality_report=q, research_manifests=res, partial_policy="MARK",
        )
        assert rep.reproducible, (sem, rep.details)
        assert f"SEMANTICS:{sem}" in rep.stage_checks


def test_year_chunks_are_contiguous_half_open_and_bucket_aligned() -> None:
    """Boundaries never split a 15m / 1h bucket, so per-chunk derivation equals derivation over the merged series."""
    chunks = PS.YEAR_CHUNKS
    for (_, _, e), (_, s, _) in zip(chunks, chunks[1:]):
        assert e == s
    cal = USEquityCalendarAdapter(calendar_id="XNYS").inner
    for _, s, _ in chunks[1:]:
        sess = cal.classify_session(s)
        if sess == "CLOSED":
            continue
        ny = s.astimezone(NY_TZ)
        bounds = cal.extended_hours_bounds(ny.date())
        assert bounds is not None
        pre, ro, rc, _post = bounds
        anchor = {"PRE_MARKET": pre, "REGULAR": ro, "POST_MARKET": rc}[sess]
        off = int((ny - anchor).total_seconds())
        assert off % 3600 == 0 and off % 900 == 0, s


# ================================================================== 2. session rules / calendar provenance

def _cls(cal, y, mo, d, hh, mm) -> str:
    return cal.classify_session(datetime(y, mo, d, hh, mm, tzinfo=NY_TZ))


def test_session_rules_v2_and_legacy_v1_on_the_audit_cases() -> None:
    v2 = USEquityCalendarAdapter(calendar_id="XNYS").inner
    v1 = with_session_rules(v2, SESSION_RULES_V1_LEGACY)
    assert session_rules_version(v2) == SESSION_RULES_V2 == CURRENT_SESSION_RULES_VERSION
    assert session_rules_version(v1) == SESSION_RULES_V1_LEGACY
    assert v2.postmarket_close_early == dt_time(17, 0)          # with_session_rules never mutates its input
    # HD 2020-12-24 17:00 ET (early close 13:00): POST_MARKET under legacy rules, CLOSED under v2
    assert _cls(v1, 2020, 12, 24, 17, 0) == "POST_MARKET" and _cls(v2, 2020, 12, 24, 17, 0) == "CLOSED"
    assert _cls(v2, 2020, 12, 24, 16, 55) == "POST_MARKET" and _cls(v2, 2020, 12, 24, 12, 55) == "REGULAR"
    assert _cls(v2, 2020, 12, 24, 13, 0) == "POST_MARKET"
    # CRM 2021-09-09 and KO 2021-01-06 20:00 ET: a bar STARTING at 20:00 is outside 04:00-20:00 under both rule sets
    for y, mo, d in ((2021, 9, 9), (2021, 1, 6)):
        for cal in (v1, v2):
            assert _cls(cal, y, mo, d, 20, 0) == "CLOSED" and _cls(cal, y, mo, d, 19, 55) == "POST_MARKET"
    # regular / pre / post boundaries on a normal day
    assert _cls(v2, 2021, 9, 9, 3, 55) == "CLOSED" and _cls(v2, 2021, 9, 9, 4, 0) == "PRE_MARKET"
    assert _cls(v2, 2021, 9, 9, 9, 25) == "PRE_MARKET" and _cls(v2, 2021, 9, 9, 9, 30) == "REGULAR"
    assert _cls(v2, 2021, 9, 9, 15, 55) == "REGULAR" and _cls(v2, 2021, 9, 9, 16, 0) == "POST_MARKET"
    # fingerprints differ whenever the rules differ, and are stable otherwise
    assert session_rules_fingerprint(v1) != session_rules_fingerprint(v2)
    assert session_rules_fingerprint(v2) == session_rules_fingerprint(USEquityCalendarAdapter(calendar_id="XNYS").inner)


def test_dst_transitions_move_utc_session_bounds() -> None:
    cal = USEquityCalendarAdapter(calendar_id="XNAS").inner
    # Fri 2021-03-12 (EST, UTC-5) and Mon 2021-03-15 (EDT, UTC-4): 09:30 ET open is 14:30Z then 13:30Z
    assert cal.classify_session(datetime(2021, 3, 12, 14, 30, tzinfo=UTC)) == "REGULAR"
    assert cal.classify_session(datetime(2021, 3, 12, 13, 30, tzinfo=UTC)) == "PRE_MARKET"
    assert cal.classify_session(datetime(2021, 3, 15, 13, 30, tzinfo=UTC)) == "REGULAR"
    assert cal.classify_session(datetime(2021, 3, 15, 13, 25, tzinfo=UTC)) == "PRE_MARKET"
    # Fri 2021-11-05 (EDT) and Mon 2021-11-08 (EST): 16:00 ET close is 20:00Z then 21:00Z
    assert cal.classify_session(datetime(2021, 11, 5, 19, 55, tzinfo=UTC)) == "REGULAR"
    assert cal.classify_session(datetime(2021, 11, 5, 20, 0, tzinfo=UTC)) == "POST_MARKET"
    assert cal.classify_session(datetime(2021, 11, 8, 20, 55, tzinfo=UTC)) == "REGULAR"
    assert cal.classify_session(datetime(2021, 11, 8, 21, 0, tzinfo=UTC)) == "POST_MARKET"


def test_early_close_days_end_regular_13_00_and_post_17_00() -> None:
    cal = USEquityCalendarAdapter(calendar_id="XNYS").inner
    assert _cls(cal, 2020, 11, 27, 12, 55) == "REGULAR" and _cls(cal, 2020, 11, 27, 13, 0) == "POST_MARKET"
    assert _cls(cal, 2020, 11, 27, 16, 55) == "POST_MARKET" and _cls(cal, 2020, 11, 27, 17, 0) == "CLOSED"
    assert _cls(cal, 2020, 11, 26, 12, 0) == "CLOSED"     # Thanksgiving


def test_v2_normalization_rejects_and_counts_session_violations_with_rules_provenance() -> None:
    hd_iid = "US:NYSE:EQUITY:HD#2a3d2204be68aefa9facfc8e140e74a1"
    s = datetime(2020, 12, 24, 21, 30, tzinfo=UTC)               # 16:30 ET .. 17:05 ET inclusive (early close day)
    raw = _bars(s, datetime(2020, 12, 24, 22, 5, tzinfo=UTC), sym="HD")
    cal2 = USEquityCalendarAdapter(calendar_id="XNYS")
    cal1 = USEquityCalendarAdapter(calendar=with_session_rules(cal2.inner, SESSION_RULES_V1_LEGACY), calendar_id="XNYS")
    end = datetime(2020, 12, 25, tzinfo=UTC)
    q2, n2, rej2 = measure_and_normalize_raw_bars(raw, instrument_id=hd_iid, symbol="HD", exchange="XNYS", calendar=cal2,
                                                  requested_start_utc=s, requested_end_utc=end,
                                                  normalization_semantics=NORMALIZATION_SEMANTICS_V2)
    q1, n1, _ = measure_and_normalize_raw_bars(raw, instrument_id=hd_iid, symbol="HD", exchange="XNYS", calendar=cal1,
                                               requested_start_utc=s, requested_end_utc=end,
                                               normalization_semantics=NORMALIZATION_SEMANTICS_V2)
    hd_1700 = datetime(2020, 12, 24, 22, 0, tzinfo=UTC)          # HD 2020-12-24 17:00 ET
    assert hd_1700 not in {c.timestamp_start_utc for c in n2} and hd_1700 in {c.timestamp_start_utc for c in n1}
    assert q2.session_violation_count == 2 and q1.session_violation_count == 0          # 17:00 and 17:05 ET
    assert [r["reason"] for r in rej2] == ["SESSION_VIOLATION_CLOSED"] * 2
    assert q2.session_rules_version == SESSION_RULES_V2 and q1.session_rules_version == SESSION_RULES_V1_LEGACY
    assert q2.session_rules_fingerprint != q1.session_rules_fingerprint
    assert q2.calendar_version == q1.calendar_version            # same calendar source version...
    assert q2.report_sha256 != q1.report_sha256                  # ...but the rules are part of the report identity


def test_v2_manifest_records_calendar_rules_and_semantics(tmp_path: Path) -> None:
    _, _, (_, q, can, res), _ = _crm_chunks(tmp_path, NORMALIZATION_SEMANTICS_V2)
    qs = can.quality_summary
    assert qs["normalization_semantics"] == CURRENT_NORMALIZATION_SEMANTICS == NORMALIZATION_SEMANTICS_V2
    assert qs["session_rules_version"] == SESSION_RULES_V2
    assert qs["session_rules_fingerprint"] == session_rules_fingerprint(USEquityCalendarAdapter(calendar_id="XNYS").inner)
    assert qs["calendar_version"] == q.calendar_version
    assert res["1h"].quality_summary["session_rules_version"] == SESSION_RULES_V2


def test_legacy_semantics_report_is_unchanged_by_v2_fields() -> None:
    """Legacy (v1) reports hash exactly the payload they always did, so legacy datasets still replay byte-identically."""
    s = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    raw = _bars(s, s + timedelta(minutes=55), sym="CRM")
    q, _, _ = measure_and_normalize_raw_bars(raw, instrument_id=CRM_IID, symbol="CRM", exchange="XNYS",
                                            calendar=USEquityCalendarAdapter(calendar_id="XNYS"),
                                            requested_start_utc=s, requested_end_utc=s + timedelta(hours=1))
    assert q.normalization_semantics == NORMALIZATION_SEMANTICS_V1_LEGACY
    assert (q.out_of_window_count, q.session_rules_version, q.session_rules_fingerprint) == (0, "", "")


# ================================================================== 3. chunk-level verification

YEARS = [y for y, _, _ in PS.YEAR_CHUNKS]


def _recs(symbols: Sequence[str], verified: Dict[Tuple[str, str], Tuple[str, str]]) -> List[Dict[str, Any]]:
    return [{"symbol": s, "chunk": y, "manifest": verified.get((s, y), ("VERIFIED", "NOT_VERIFIED"))[0],
             "replay": verified.get((s, y), ("VERIFIED", "NOT_VERIFIED"))[1]} for s in symbols for y in YEARS]


def test_one_verified_chunk_of_seven_is_not_a_replay_verified_symbol() -> None:
    recs = _recs(["XOM"], {("XOM", "2020"): ("VERIFIED", "VERIFIED")})
    out = PS.summarize_chunk_verification(recs, ["XOM"], YEARS)
    assert out["symbol_verification"]["XOM"]["replay_status"] == PS.SYMBOL_PARTIAL
    assert out["symbol_verification"]["XOM"]["manifest_status"] == PS.SYMBOL_COMPLETE
    assert (out["replay_verified_chunks"], out["replay_unverified_chunks"], out["expected_chunks"]) == (1, 6, 7)


def test_forty_of_140_replayed_chunks_is_reported_as_40_of_140() -> None:
    """The audited pilots: 20 symbols x 7 years, replay only for 2020 and 2026 -> 40/140, zero COMPLETE symbols."""
    syms = [f"S{i:02d}" for i in range(20)]
    ver = {(s, y): ("VERIFIED", "VERIFIED") for s in syms for y in ("2020", "2026")}
    out = PS.summarize_chunk_verification(_recs(syms, ver), syms, YEARS)
    assert out["expected_chunks"] == 140
    assert (out["replay_verified_chunks"], out["replay_failed_chunks"], out["replay_unverified_chunks"]) == (40, 0, 100)
    assert out["manifest_verified_chunks"] == 140
    statuses = {v["replay_status"] for v in out["symbol_verification"].values()}
    assert statuses == {PS.SYMBOL_PARTIAL}
    summary = {"pilot_symbols_count": 20, "succeeded_symbols": syms, "failed_symbols": [], "error_count": 0,
               "manifest_verified_symbols": 20, "chart_verified_symbols": 20,
               "replay_verified_symbols": sum(v["replay_status"] == PS.SYMBOL_COMPLETE for v in out["symbol_verification"].values()),
               **{k: out[k] for k in out if k.endswith("_chunks")}}
    assert summary["replay_verified_symbols"] == 0
    st, code, errs = PS.evaluate_pilot_cli_exit(summary)
    assert st != "COMPLETE" and code == 1
    assert any(e.startswith("REPLAY_CHUNKS_UNVERIFIED:40/140") for e in errs)


def test_missing_replay_evidence_is_never_success() -> None:
    out = PS.summarize_chunk_verification([], ["A", "B"], YEARS)          # no records at all
    assert out["replay_verified_chunks"] == out["manifest_verified_chunks"] == 0
    assert out["replay_unverified_chunks"] == out["manifest_unverified_chunks"] == 14
    assert {v["replay_status"] for v in out["symbol_verification"].values()} == {PS.SYMBOL_NOT_VERIFIED}
    assert all(g["replay_detail"] == "NO_RECORD" for g in out["chunks"])
    # unknown / garbage statuses are NOT_VERIFIED, not VERIFIED
    out2 = PS.summarize_chunk_verification([{"symbol": "A", "chunk": "2020", "manifest": "ok", "replay": True}], ["A"], YEARS)
    assert out2["replay_verified_chunks"] == 0 and out2["manifest_verified_chunks"] == 0
    # a legacy summary (no chunk counters) can never evaluate COMPLETE
    legacy = {"pilot_symbols_count": 1, "succeeded_symbols": ["A"], "failed_symbols": [], "manifest_verified_symbols": 1,
              "replay_verified_symbols": 1, "chart_verified_symbols": 1, "error_count": 0}
    st, code, errs = PS.evaluate_pilot_cli_exit(legacy)
    assert st != "COMPLETE" and code == 1 and "CHUNK_LEVEL_EVIDENCE_MISSING" in errs


def test_manifest_and_replay_verification_are_separate_and_failure_dominates() -> None:
    ver = {("A", "2020"): ("VERIFIED", "FAILED"), ("A", "2021"): ("FAILED", "NOT_VERIFIED")}
    recs = [r for r in _recs(["A"], ver)]
    for r in recs:
        if (r["symbol"], r["chunk"]) not in ver:
            r["manifest"], r["replay"] = "VERIFIED", "VERIFIED"
    out = PS.summarize_chunk_verification(recs, ["A"], YEARS)
    assert (out["manifest_verified_chunks"], out["manifest_failed_chunks"]) == (6, 1)
    assert (out["replay_verified_chunks"], out["replay_failed_chunks"], out["replay_unverified_chunks"]) == (5, 1, 1)
    sv = out["symbol_verification"]["A"]
    assert sv["manifest_status"] == sv["replay_status"] == PS.SYMBOL_FAILED
    with pytest.raises(ValueError, match="outside the expected grid"):
        PS.summarize_chunk_verification([{"symbol": "Z", "chunk": "2020"}], ["A"], YEARS)


# ================================================================== 4. storage accounting

def test_storage_accounting_components_are_subsets_never_double_counted(tmp_path: Path) -> None:
    root = tmp_path / "pilot"
    files = {"raw/us_5m_sip/a.json.gz": 100, "canonical/x/p.parquet": 200, "research/y/q.parquet": 300,
             "charts/AAPL/c.png": 40, "checkpoints/ck.json": 1000, "download_tracker/pages/p1.json.gz": 70,
             "reports/cov.json": 9, "pilot_cohort.json": 3}
    for rel, n in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * n)
    acc = PS.storage_accounting(str(root))
    assert acc["components"] == {"raw": 100, "canonical": 200, "research": 300, "charts": 40}
    assert acc["additional_artifacts"] == {"checkpoints": 1000, "download_tracker": 70, "pilot_cohort.json": 3, "reports": 9}
    assert acc["components_sum"] + acc["additional_sum"] == acc["total"] == sum(files.values()) == PS._dir_size_bytes(str(root))
    assert acc["file_count"] == len(files)
    # the summary JSON is written after the walk: disk then exceeds the reported total by exactly its size
    (root / "reports" / "summary.json").write_bytes(b"y" * 17)
    assert PS._dir_size_bytes(str(root)) - acc["total"] == 17
    assert PS.storage_accounting(str(tmp_path / "missing"))["total"] == 0


# ================================================================== 5. original datasets are never resumed into

def test_legacy_semantics_dataset_is_refused_v2_dataset_is_accepted(tmp_path: Path) -> None:
    legacy = tmp_path / "legacy"
    (legacy / "canonical" / "manifests" / "pilot_aapl_2020_can_5m").mkdir(parents=True)
    (legacy / "canonical" / "manifests" / "pilot_aapl_2020_can_5m" / "v1.json").write_text(
        json.dumps({"quality_summary": {"content_digest": "x"}}), encoding="utf-8")
    before = sorted(p.as_posix() for p in legacy.rglob("*"))
    with pytest.raises(RuntimeError, match="immutable"):
        PS.check_normalization_semantics(str(legacy))
    assert sorted(p.as_posix() for p in legacy.rglob("*")) == before
    PS.check_normalization_semantics(str(tmp_path / "fresh"))         # empty / missing dir: fine
    _crm_chunks(tmp_path / "v2", NORMALIZATION_SEMANTICS_V2)
    PS.check_normalization_semantics(str(tmp_path / "v2"))


# ================================================================== 6. end to end: run_pilot, then resume

def _fake_transport(m, u, h, params, to):
    p = params or {}
    sym = str(p.get("symbols") or "AAPL").split(",")[0]
    s = datetime.fromisoformat(str(p["start"]).replace("Z", "+00:00"))
    e = datetime.fromisoformat(str(p["end"]).replace("Z", "+00:00"))
    return AlpacaHTTPResponse(200, {"bars": {sym: _bars(s, e, sym=sym, base="150" if sym == "AAPL" else "250")},
                                    "next_page_token": None, "feed": "sip"}, {"X-Request-ID": "r"})


def test_run_pilot_end_to_end_chunk_evidence_then_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two symbols x two adjacent chunks (boundary 12:30 ET, a 15m/1h bucket edge): every chunk manifest-verified
    and replayed, the inclusive-end boundary bar stored once, and a resumed run replays from the raw archive."""
    monkeypatch.chdir(ROOT)
    d0 = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    mid, end = datetime(2026, 1, 5, 17, 30, tzinfo=UTC), datetime(2026, 1, 5, 21, 0, tzinfo=UTC)
    monkeypatch.setattr(PS, "YEAR_CHUNKS", (("c1", d0, mid), ("c2", mid, end)))
    monkeypatch.setattr(PS, "PILOT_START_UTC", d0)
    monkeypatch.setattr(PS, "PILOT_END_UTC", end)
    co = PS.PilotCohort("cohort1", ("AAPL", "JPM"), "unused", "t-v", "t-prov", "t-uni", "t-exec")
    monkeypatch.setitem(PS.PILOT_COHORTS, "cohort1", co)
    client = AlpacaDataClient(credential=AlpacaCredential("PKTEST1234", "secret", "test"), transport=_fake_transport)
    monkeypatch.setattr(PS, "build_default_alpaca_client", lambda: client)
    monkeypatch.setattr(PS, "_load_dotenv", lambda *a, **k: {"found": False})
    out = tmp_path / "pilot_v2"

    s1 = PS.run_pilot(output_dir=str(out), cohort="cohort1", workers=1)
    assert s1["expected_chunks"] == 4
    assert s1["manifest_verified_chunks"] == s1["replay_verified_chunks"] == 4, s1["chunk_verification"]
    assert s1["manifest_failed_chunks"] == s1["replay_failed_chunks"] == s1["replay_unverified_chunks"] == 0
    assert s1["replay_verified_symbols"] == s1["manifest_verified_symbols"] == 2
    assert {c["source"] for c in s1["chunk_verification"]} == {"DOWNLOADED"}
    assert s1["normalization_semantics"] == CURRENT_NORMALIZATION_SEMANTICS
    acc = s1["storage_accounting"]
    assert acc["components_sum"] + acc["additional_sum"] == acc["total"] == s1["storage_bytes"]["total"]
    assert "checkpoints" in acc["additional_artifacts"] and "download_tracker" in acc["additional_artifacts"]
    cov = json.loads((out / "reports" / "pilot_sip_2020_2026_coverage.json").read_text(encoding="utf-8"))
    for row in cov["instruments"]:
        # chunk c1's raw payload ended with the 12:30 ET bar (inclusive end): stored only in chunk c2, counted in c1
        assert row["rejected_bars_by_reason"]["OUT_OF_REQUESTED_WINDOW"] >= 1
        assert row["replay_verified_chunks"] == row["expected_chunks"] == 2 and row["replay_status"] == "COMPLETE"
    assert "Replay chunks" in (out / "reports" / "pilot_sip_2020_2026_coverage.md").read_text(encoding="utf-8")
    # canonical uniqueness across the two chunks, per symbol
    for sym in ("aapl", "jpm"):
        per = []
        for lbl in ("c1", "c2"):
            man = json.loads((out / "canonical" / "manifests" / f"pilot_{sym}_{lbl}_can_5m" / "v1.json").read_text(encoding="utf-8"))
            per.append((lbl, [c for fp in man["file_paths"] for c in read_candles_parquet(fp)]))
        _, rep = merge_chunk_candles(per)
        assert rep.identical_duplicates_removed == 0 and rep.conflicting_keys == 0

    s2 = PS.run_pilot(output_dir=str(out), cohort="cohort1", workers=1)     # resume: no chunk is fetched again
    assert {c["source"] for c in s2["chunk_verification"]} == {"RESUMED"}
    assert s2["manifest_verified_chunks"] == s2["replay_verified_chunks"] == 4, s2["chunk_verification"]
    assert s2["total_5m_bars"] == s1["total_5m_bars"]

    # ---- replay-all over the same dataset: every chunk, read-only, resumable evidence
    from ml_data.pipeline.replay_all import replay_all

    with pytest.raises(ValueError, match="outside --data-root"):
        replay_all(str(out), str(out / "evidence"), session_rules="current", log=lambda m: None)
    ev_dir = tmp_path / "evidence"
    before = {p.as_posix(): p.stat().st_mtime_ns for p in out.rglob("*") if p.is_file()}
    r1 = replay_all(str(out), str(ev_dir), session_rules="current", log=lambda m: None)
    assert r1["verdict"] == "ALL_CHUNKS_REPLAY_VERIFIED" and r1["scope_is_full_expected_grid"]
    assert (r1["replay_verified_chunks"], r1["expected_chunks"]) == (4, 4)
    assert {p.as_posix(): p.stat().st_mtime_ns for p in out.rglob("*") if p.is_file()} == before   # nothing written
    for sym in ("AAPL", "JPM"):
        cx = r1["cross_checks"][sym]
        assert cx["can_5m"]["identical_duplicates"] == cx["can_5m"]["conflicting_keys"] == 0
        assert cx["res_1h"]["conflicting_keys"] == 0
        assert cx["derived_1h_vs_dedup_5m"]["stored_records_differing_from_derivation"] == 0
    r_again = replay_all(str(out), str(ev_dir), session_rules="current", log=lambda m: None)
    assert r_again["replay_verified_chunks"] == 4        # unchanged inputs: evidence reused, same verdict
    # missing raw evidence -> NOT_VERIFIED (never a pass); a corrupted partition -> FAILED
    meta = next((out / "raw" / "us_5m_sip").glob("JPM_5m_sip_*.meta.json"))
    meta.rename(meta.with_suffix(".moved"))
    part = Path(json.loads((out / "research" / "manifests" / "pilot_aapl_c2_res_1h" / "v1.json").read_text(encoding="utf-8"))["file_paths"][0])
    part.write_bytes(part.read_bytes() + b"\0")
    r2 = replay_all(str(out), str(ev_dir), session_rules="current", log=lambda m: None)
    assert r2["verdict"] == "NOT_ALL_CHUNKS_VERIFIED"
    by = {(e["symbol"], e["chunk"]): e for e in r2["chunk_evidence"]}
    assert by[("AAPL", "c2")]["manifest"] == "FAILED"
    jpm_missing = [e for (s, _), e in by.items() if s == "JPM" and e["replay"] == "NOT_VERIFIED"]
    assert len(jpm_missing) == 1 and jpm_missing[0]["replay_detail"] == "RAW_RECORD_NOT_FOUND"
    assert r2["replay_verified_chunks"] == 2 and r2["replay_failed_chunks"] == 0 and r2["replay_unverified_chunks"] == 2

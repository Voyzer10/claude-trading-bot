"""Phase 1 Stage B2.2: approved offline remediation of the Cohort 2 gap classification (D1, D2, D3, D5; merges D4).

Reads a finished gap-recovery output (``--evidence-dir``) and the source pilot dataset (canonical context bars), and
writes a NEW versioned derived classification under ``--output-dir``. Nothing it reads is modified; no network is
used (sockets are blocked while it runs); the original classification artifacts stay the authority of record for the
run that produced them.

* D3: every archived trade window is re-verified (fingerprints + gz / payload / page hashes) and re-analysed with
  REGULAR-session context bars only; pre/post-market context is recorded as excluded, never as validation.
* D1: bars on MWCB dates that the registry window did not cover are evaluated by ``mwcb_reopening`` (exact event
  times, partial overlap with zero eligible prints, condition-5 symbol reopening extension); every decision is kept.
* D2: approved corrections (MCD 2023-01-24 09:35 ET -> UNRESOLVED) with previous / new class, reason, missing evidence
  and the source fingerprint.
* D4: if ``--full-session-dir`` holds verified FULL_SESSION evidence for a long interval, its bars are classified
  from it; otherwise they keep the three-slice result and are labelled ``INTERVAL_LEVEL_ONLY`` (not trade-verified).
* D5: reports are rendered from this cohort's rows only (``gap_reports``).
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import socket
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Generator, List, Mapping, Optional, Sequence, Tuple

from ..calendars.us_equity import USEquityCalendarAdapter
from . import trade_evidence as TE
from .gap_recovery import (
    DEFAULT_OFFICIAL_HALT_EVENTS,
    GapClassification,
    MissingCandleRecord,
    _load_existing_canonical_by_symbol,
    classify_missing_timestamp,
)
from .gap_reports import CLASS_ORDER, render_gap_recovery_markdown, residual_policy
from .mwcb_reopening import evaluate_edge_bar, mwcb_event_for_date

UTC = timezone.utc
B22_VERSION = "b2_2-derived-classification-v1"
BAR = timedelta(minutes=5)
SOURCE_ARTIFACTS = (
    "reports/gap_classification_detailed.json", "reports/gap_classification_summary.json",
    "reports/trade_evidence_report.json", "inventory/missing_intervals.json", "inventory/missing_candle_inventory.json",
)
APPROVED_CORRECTIONS: Tuple[Dict[str, Any], ...] = (
    {
        "symbol": "MCD",
        "timestamp_start_utc": "2023-01-24T14:35:00+00:00",
        "new_classification": "UNRESOLVED",
        "approval": "B2.1 recommendation D2, approved for Stage B2.2",
        "reason": "Zero SIP prints from 09:30:57 to 09:40:27 ET, then a condition-5 re-opening print: consistent with a "
                  "symbol trading pause, so 'no regulatory halt' (PROVIDER_DATA_GAP) is not supported; but no "
                  "authoritative symbol-specific halt record exists, so it cannot be a verified halt either.",
        "missing_authoritative_evidence": "A per-symbol halt / LULD pause record for MCD on 2023-01-24 (e.g. the "
                                          "listing exchange's or CTA's halt history). The archived SEC Release "
                                          "34-104934 reports 84 NYSE LULD pauses that day but names no security.",
        "forbidden_outcome": "VERIFIED_SYMBOL_SPECIFIC_HALT",
    },
)


# --------------------------------------------------------------------------------------------- guards & io
@contextlib.contextmanager
def no_network() -> Generator[Dict[str, int], None, None]:
    """Block outbound sockets for the duration (counts attempts; any attempt raises)."""
    attempts = {"connect_attempts": 0}
    orig_connect, orig_create = socket.socket.connect, socket.create_connection

    def _blocked(*_a: Any, **_k: Any) -> Any:
        attempts["connect_attempts"] += 1
        raise RuntimeError("network access is disabled during B2.2 offline reclassification")

    socket.socket.connect = _blocked                                  # type: ignore[method-assign]
    socket.create_connection = _blocked                               # type: ignore[assignment]
    try:
        yield attempts
    finally:
        socket.socket.connect = orig_connect                          # type: ignore[method-assign]
        socket.create_connection = orig_create                        # type: ignore[assignment]


def check_output_dir(output_dir: Path, *, forbidden_parents: Sequence[Path] = ()) -> None:
    out = output_dir.resolve()
    if any(part.lower().startswith("pilot_sip_") for part in out.parts):
        raise ValueError(f"refusing to write inside a pilot_sip_* directory: {out}")
    for p in forbidden_parents:
        rp = p.resolve()
        if out == rp or rp in out.parents:
            raise ValueError(f"refusing to write inside source directory {rp}")
    if out.exists() and any(out.iterdir()):
        raise FileExistsError(f"output directory already holds files (new versioned directory required): {out}")


def _sha_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _dump(obj: Any) -> bytes:
    return (json.dumps(obj, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")


# --------------------------------------------------------------------------------------------- evidence
def regular_session_bounds(cal: USEquityCalendarAdapter, itv: Mapping[str, Any]) -> Optional[Tuple[datetime, datetime]]:
    """Verified regular session ``[open, close)`` (UTC) of the interval's trading day, early closes included."""
    day = datetime.fromisoformat(str(itv["interval_start_ny"])).date()
    b = cal.inner.extended_hours_bounds(day, require_verified=True)
    return None if b is None else (b[1].astimezone(UTC), b[2].astimezone(UTC))


def _context_for(bars: Mapping[datetime, Any], start: datetime, end: datetime) -> Dict[str, Dict[str, Any]]:
    return {ts.isoformat(): {"high": c.high, "low": c.low} for ts, c in bars.items() if start <= ts < end}


def load_interval_evidence(*, itv: Mapping[str, Any], ev_dir: Path, plan_kwargs: Mapping[str, Any],
                           context_bars: Mapping[str, Mapping[str, Any]],
                           session_of: Callable[[datetime], str],
                           eligibility_semantics: str = TE.ELIGIBILITY_SEMANTICS_V1) -> Tuple[Optional[Dict[str, Any]], str]:
    """Verified archive re-analysed offline (D3), or (None, rejection reason)."""
    meta_p = ev_dir / f"{itv['interval_id']}.v2.meta.json"
    gz_p = ev_dir / f"{itv['interval_id']}.v2.json.gz"
    if not meta_p.is_file():
        return None, "NO_ARCHIVE"
    meta = json.loads(meta_p.read_text(encoding="utf-8"))
    windows = TE.plan_trade_windows(itv, int(plan_kwargs.get("full_window_max_bars", TE.D1_FULL_WINDOW_MAX_BARS)),
                                    session_bounds=plan_kwargs.get("session_bounds"))
    qfp = TE.query_fingerprint(symbol=itv["symbol"], windows=windows, provider_host=str(meta.get("provider_host", "")))
    payload, why = TE._verify_archive(meta_p, gz_p, qfp, TE.interval_fingerprint(itv))
    if payload is None:
        return None, why
    fetched = [{**w, "pages": pw["pages"], "pagination_complete": pw["pagination_complete"], "error": pw.get("error")}
               for w, pw in zip(windows, payload["windows"])]
    analysis = TE.analyze_evidence(itv, fetched, context_bars, session_of=session_of,
                                   eligibility_semantics=eligibility_semantics)
    return {"interval_id": itv["interval_id"], "symbol": itv["symbol"], "meta": meta,
            "meta_path": meta_p, "gz_path": gz_p, "window_kinds": sorted({w["kind"] for w in windows}),
            "full_window_covered": all(w["kind"] in ("FULL_WINDOW", "FULL_SESSION") for w in windows),
            **analysis["interval_summary"], "per_bar": analysis["per_bar"], "windows": analysis["windows"],
            "rules_validation": analysis["rules_validation"]}, "OK"


def evidence_basis(evidence: Optional[Mapping[str, Any]], ts_iso: str) -> str:
    if evidence is None:
        return "NO_USABLE_EVIDENCE"
    if ts_iso not in (evidence.get("per_bar") or {}):
        return "INTERVAL_LEVEL_ONLY"
    kinds = evidence.get("window_kinds") or []
    return "FULL_SESSION" if "FULL_SESSION" in kinds else ("FULL_WINDOW" if "FULL_WINDOW" in kinds else "OWN_SLICE")


def classify_interval_records(*, records: Sequence[MissingCandleRecord], evidence: Optional[Mapping[str, Any]],
                              evidence_problem: str, calendar: USEquityCalendarAdapter,
                              halt_events: Sequence[Any] = DEFAULT_OFFICIAL_HALT_EVENTS,
                              edge_log: Optional[List[Dict[str, Any]]] = None,
                              eligibility_semantics: str = TE.ELIGIBILITY_SEMANTICS_V1) -> List[Dict[str, Any]]:
    """Per-bar classification from v2 evidence (each bar from its own window), plus the D1 MWCB edge decision."""
    from dataclasses import asdict

    out: List[Dict[str, Any]] = []
    trades_cache: Optional[Tuple[Dict[str, Any], List[Dict[str, Any]]]] = None
    for rec in records:
        ts_iso = datetime.fromisoformat(rec.timestamp_start_utc).astimezone(UTC).isoformat()
        basis = evidence_basis(evidence, ts_iso)
        if evidence is None:
            cls, det = GapClassification.UNRESOLVED, {"reason": f"Trade evidence unusable: {evidence_problem}"}
        else:
            summary = TE.trade_summary_for_bar(evidence, ts_iso)
            cls, det = classify_missing_timestamp(rec, recovered_bars_by_ts={}, conflict_timestamps=set(),
                                                  validated_recovered_ts=set(), invalid_recovered_ts=set(),
                                                  trade_summary=summary, calendar=calendar, halt_events=halt_events)
            det = dict(det)
            if basis == "INTERVAL_LEVEL_ONLY":
                det["individually_trade_verified"] = False
                det["note"] = "classified from the interval's three-slice result; this bar was not queried itself"
            ev = mwcb_event_for_date(rec.trading_date, halt_events)
            if (ev is not None and cls != GapClassification.VERIFIED_MARKET_WIDE_HALT
                    and basis in ("FULL_WINDOW", "FULL_SESSION")):
                if trades_cache is None:
                    trades_cache = TE.load_archived_trades(evidence["meta_path"], evidence["gz_path"])
                meta, trades = trades_cache
                decision = evaluate_edge_bar(record={**asdict(rec), "interval_id": evidence["interval_id"]},
                                             bar_summary=summary, trades=trades, archive_meta=meta,
                                             evidence_symbol=str(evidence["symbol"]), ev=ev,
                                             is_eligible=TE.eligibility_predicate(eligibility_semantics))
                decision["classification_before_d1"] = cls.value
                if edge_log is not None:
                    edge_log.append(decision)
                if decision["promoted"]:
                    cls = GapClassification.VERIFIED_MARKET_WIDE_HALT
                    det = {"reason": "Documented market-wide halt: " + decision["window_type"],
                           "window_type": decision["window_type"], "event_id": ev.event_id,
                           "halt_trigger_et": ev.source_trigger_et, "halt_resume_et": ev.source_resume_et,
                           "authority": ev.authority, "document_ref": ev.document_ref,
                           "archived_evidence_file": ev.archived_evidence_file, "overlap": decision["overlap"],
                           "symbol_reopening": decision.get("symbol_reopening"), "evidence": decision["evidence"],
                           "raw_prints_in_bar": decision["raw_prints_in_bar"], "ohlc_eligible_prints_in_bar": 0}
        out.append({**asdict(rec), "interval_id": evidence["interval_id"] if evidence else None,
                    "timestamp_start_utc": ts_iso, "classification": cls.value, "evidence_basis": basis,
                    "evidence_details": det})
    return out


# --------------------------------------------------------------------------------------------- driver
def reclassify(*, evidence_dir: str, source_pilot_dir: str, output_dir: str, full_session_dir: Optional[str] = None,
               halt_events: Sequence[Any] = DEFAULT_OFFICIAL_HALT_EVENTS, cohort1_evidence_dir: Optional[str] = None,
               sec_order_text: Optional[str] = None, log: Optional[Callable[[str], None]] = None,
               corrections_spec: Sequence[Mapping[str, Any]] = APPROVED_CORRECTIONS,
               eligibility_semantics: str = TE.ELIGIBILITY_SEMANTICS_V1,
               report_title: str = "Phase 1 B2.2: Cohort 2 Missing-Candle Classification (derived, versioned)",
               ) -> Dict[str, Any]:
    ev_root, src_root, out = Path(evidence_dir), Path(source_pilot_dir), Path(output_dir)
    fs_root = Path(full_session_dir) if full_session_dir else None
    check_output_dir(out, forbidden_parents=[p for p in (ev_root, src_root, fs_root) if p is not None])
    fingerprints = {a: _sha_file(ev_root / a) for a in SOURCE_ARTIFACTS}
    original = json.loads((ev_root / "reports/gap_classification_detailed.json").read_text(encoding="utf-8"))["records"]
    orig_cls = {(r["symbol"], r["timestamp_start_utc"]): r["classification"] for r in original}
    orig_summary = json.loads((ev_root / "reports/gap_classification_summary.json").read_text(encoding="utf-8"))
    if orig_summary["counts"].get("RECOVERED_FROM_ALPACA") or orig_summary["counts"].get("CONFLICTING_SOURCE_DATA"):
        raise ValueError("source run recovered or conflicted bars; this offline reclassification assumes neither")
    inv = json.loads((ev_root / "inventory/missing_candle_inventory.json").read_text(encoding="utf-8"))
    records = [MissingCandleRecord(**r) for r in inv["records"]]
    intervals = json.loads((ev_root / "inventory/missing_intervals.json").read_text(encoding="utf-8"))["intervals"]
    by_itv: Dict[str, List[MissingCandleRecord]] = defaultdict(list)
    ts_to_itv = {(i["symbol"], t): i["interval_id"] for i in intervals for t in i["timestamps_utc"]}
    for r in records:
        by_itv[ts_to_itv[(r.symbol, r.timestamp_start_utc)]].append(r)
    cals = {x: USEquityCalendarAdapter(calendar_id=x) for x in ("XNAS", "XNYS")}
    canon, _m = _load_existing_canonical_by_symbol(src_root, sorted({i["symbol"] for i in intervals}))

    rows: List[Dict[str, Any]] = []
    edge_log: List[Dict[str, Any]] = []
    rules_rows: List[Dict[str, Any]] = []
    orig_ter = {i["interval_id"]: i for i in json.loads((ev_root / "reports/trade_evidence_report.json")
                                                         .read_text(encoding="utf-8"))["intervals"]}
    for n, itv in enumerate(intervals, 1):
        cal = cals[itv["exchange"]]
        t0 = datetime.fromisoformat(itv["interval_start_utc"]).astimezone(UTC)
        t1 = datetime.fromisoformat(itv["interval_end_utc"]).astimezone(UTC)
        evidence, why, source = None, "NO_ARCHIVE", "B2_ORIGINAL"
        if fs_root is not None and (fs_root / "trade_evidence" / f"{itv['interval_id']}.v2.meta.json").is_file():
            sb = regular_session_bounds(cal, itv)
            evidence, why = load_interval_evidence(
                itv=itv, ev_dir=fs_root / "trade_evidence",
                plan_kwargs={"full_window_max_bars": TE.D1_FULL_WINDOW_MAX_BARS, "session_bounds": sb},
                context_bars=_context_for(canon[itv["symbol"]], sb[0].astimezone(UTC), sb[1].astimezone(UTC)) if sb else {},
                session_of=cal.classify_session, eligibility_semantics=eligibility_semantics)
            source = "D4_FULL_SESSION" if evidence is not None else "D4_FULL_SESSION_REJECTED"
        if evidence is None:
            prior_problem = why if source != "B2_ORIGINAL" else None
            pad0, pad1 = t0 - BAR * TE.CONTEXT_BARS, t1 + BAR * TE.CONTEXT_BARS
            evidence, why = load_interval_evidence(
                itv=itv, ev_dir=ev_root / "trade_evidence",
                plan_kwargs={"full_window_max_bars": TE.D1_FULL_WINDOW_MAX_BARS},
                context_bars=_context_for(canon[itv["symbol"]], pad0 - BAR, pad1 + BAR), session_of=cal.classify_session,
                eligibility_semantics=eligibility_semantics)
            if prior_problem:
                why = f"{why} (full-session evidence rejected: {prior_problem})"
            source = "B2_ORIGINAL"
        rv = (evidence or {}).get("rules_validation") or {}
        rules_rows.append({"interval_id": itv["interval_id"], "evidence_source": source,
                           "status_before": (orig_ter.get(itv["interval_id"]) or {}).get("rules_validation", {}).get("status"),
                           "status_regular_only": rv.get("status", f"UNUSABLE:{why}"),
                           "context_session_policy": rv.get("context_session_policy"),
                           "validated_context_bars": rv.get("details", []),
                           "excluded_context_bars": rv.get("excluded_context_bars", [])})
        rows += classify_interval_records(records=by_itv[itv["interval_id"]], evidence=evidence, evidence_problem=why,
                                          calendar=cal, halt_events=halt_events, edge_log=edge_log,
                                          eligibility_semantics=eligibility_semantics)
        if log is not None and n % 500 == 0:
            log(f"[b2.2] {n}/{len(intervals)} intervals re-analysed")

    # D2: approved corrections, applied last and recorded with their provenance
    corrections = []
    for c in corrections_spec:
        hit = [r for r in rows if r["symbol"] == c["symbol"] and r["timestamp_start_utc"] == c["timestamp_start_utc"]]
        if len(hit) != 1:
            raise ValueError(f"approved correction target not found exactly once: {c['symbol']} {c['timestamp_start_utc']}")
        r = hit[0]
        if c["new_classification"] == c["forbidden_outcome"]:
            raise ValueError("a correction may not assign its forbidden outcome")
        corrections.append({**c, "previous_classification_original_artifact": orig_cls[(r["symbol"], r["timestamp_start_utc"])],
                            "previous_classification_after_d1_d3": r["classification"],
                            "previous_evidence_details": r["evidence_details"],
                            "source_artifact": "reports/gap_classification_detailed.json",
                            "source_artifact_sha256": fingerprints["reports/gap_classification_detailed.json"]})
        r["classification"] = c["new_classification"]
        r["evidence_details"] = {"reason": c["reason"], "correction": "B2.2/D2",
                                 "missing_authoritative_evidence": c["missing_authoritative_evidence"],
                                 "previous_evidence_details": corrections[-1]["previous_evidence_details"]}

    rows.sort(key=lambda r: (r["symbol"], r["timestamp_start_utc"]))
    counts = Counter(r["classification"] for r in rows)
    diff = [{"symbol": r["symbol"], "timestamp_start_utc": r["timestamp_start_utc"], "interval_id": r["interval_id"],
             "previous": orig_cls[(r["symbol"], r["timestamp_start_utc"])], "new": r["classification"],
             "evidence_basis": r["evidence_basis"], "reason": r["evidence_details"].get("reason")}
            for r in rows if orig_cls[(r["symbol"], r["timestamp_start_utc"])] != r["classification"]]
    transitions = Counter(f"{d['previous']} -> {d['new']}" for d in diff)
    summary = {"version": B22_VERSION, "total_missing_bars": len(rows),
               "counts": {c: counts.get(c, 0) for c in CLASS_ORDER},
               "counts_original": {c: orig_summary["counts"].get(c, 0) for c in CLASS_ORDER},
               "by_symbol": {s: dict(sorted(Counter(r["classification"] for r in rows if r["symbol"] == s).items()))
                             for s in sorted({r["symbol"] for r in rows})},
               "evidence_basis": dict(sorted(Counter(f"{r['classification']}|{r['evidence_basis']}" for r in rows).items())),
               "transitions": dict(sorted(transitions.items())),
               "rules_status_regular_only": dict(sorted(Counter(x["status_regular_only"] for x in rules_rows).items())),
               "rules_status_before": dict(sorted(Counter(str(x["status_before"]) for x in rules_rows).items())),
               "mwcb_edge_decisions": {"evaluated": len(edge_log), "promoted": sum(1 for d in edge_log if d["promoted"]),
                                       "by_window_type": dict(Counter(d["window_type"] for d in edge_log if d["promoted"]))},
               "full_session_intervals_used": sum(1 for x in rules_rows if x["evidence_source"] == "D4_FULL_SESSION")}
    wmt = wmt_provenance_note(halt_events, cohort1_evidence_dir, sec_order_text,
                              wmt_corrected=any(c["symbol"] == "WMT" for c in corrections))
    d2_note = "; ".join(f"{c['symbol']} {c['timestamp_start_utc']} -> {c['new_classification']}" for c in corrections) or "none"
    report = render_gap_recovery_markdown(
        title=report_title,
        cohort_label=src_root.name, source_pilot_dir=source_pilot_dir.replace("\\", "/"), rows=rows,
        interval_count=len(intervals),
        notes=[f"Derived artifact `{B22_VERSION}`; supersedes nothing on disk. Source: `{ev_root.as_posix()}` "
               f"(gap_classification_detailed.json sha256 {fingerprints['reports/gap_classification_detailed.json']}).",
               f"Changed vs the original artifact: {len(diff)} bars ("
               + "; ".join(f"{k}: {v}" for k, v in sorted(transitions.items())) + ").",
               "D3: eligibility rules validated on REGULAR-session context bars only.",
               "D1: MWCB edge bars promoted only with exact-time overlap or a condition-5 primary-exchange reopening "
               "print within the documented bound; every decision in `mwcb_edge_decisions.b2_2.json`.",
               f"D2 corrections (`corrections.b2_2.json`): {d2_note}."])
    outputs = {
        "gap_classification_detailed.b2_2.json": _dump({"version": B22_VERSION, "total": len(rows), "records": rows}),
        "gap_classification_summary.b2_2.json": _dump(summary),
        "reclassification_diff.b2_2.json": _dump({"version": B22_VERSION, "changed": len(diff), "records": diff}),
        "corrections.b2_2.json": _dump({"version": B22_VERSION, "corrections": corrections}),
        "mwcb_edge_decisions.b2_2.json": _dump({"version": B22_VERSION, "decisions": edge_log}),
        "rules_validation_regular_only.b2_2.json": _dump({"version": B22_VERSION, "intervals": rules_rows}),
        "residual_gap_policy.b2_2.json": _dump({"version": B22_VERSION, "downstream_handling_policy": residual_policy(rows)}),
        "cohort1_wmt_provenance_note.b2_2.json": _dump(wmt),
        "phase1_priority4_gap_recovery_report.b2_2.md": report.encode("utf-8"),
    }
    out.mkdir(parents=True, exist_ok=True)
    for name, data in outputs.items():
        (out / name).write_bytes(data)
    manifest = {"version": B22_VERSION, "generated_at_utc": datetime.now(UTC).isoformat(),
                "evidence_dir": ev_root.as_posix(), "source_pilot_dir": src_root.as_posix(),
                "full_session_dir": fs_root.as_posix() if fs_root else None, "source_artifact_sha256": fingerprints,
                "outputs_sha256": {n: hashlib.sha256(d).hexdigest() for n, d in sorted(outputs.items())},
                "trade_evidence_version": TE.TRADE_EVIDENCE_VERSION, "eligibility_semantics": eligibility_semantics,
                "network_requests": 0}
    (out / "B2_2_manifest.json").write_bytes(_dump(manifest))
    return {"summary": summary, "manifest": manifest, "changed": len(diff), "corrections": len(corrections)}


def wmt_provenance_note(halt_events: Sequence[Any], cohort1_evidence_dir: Optional[str],
                        sec_order_text: Optional[str], wmt_corrected: bool = False) -> Dict[str, Any]:
    """Cohort 1 WMT 2023-01-24 registry event: provenance concern recorded (``wmt_corrected``: this run's D2 corrections
    set the WMT bar to UNRESOLVED; otherwise its classification is not touched)."""
    ev = next((e for e in halt_events if e.event_id == "NYSE_2023_01_24_PILLAR_LULD_WMT"), None)
    note: Dict[str, Any] = {"event": None if ev is None else {"event_id": ev.event_id, "symbols": list(ev.symbols),
                                                               "document_ref": ev.document_ref,
                                                               "archived_evidence_file": ev.archived_evidence_file},
                            "cohort1_classification_changed": wmt_corrected}
    if sec_order_text and Path(sec_order_text).is_file():
        txt = Path(sec_order_text).read_text(encoding="utf-8", errors="replace")
        note["sec_order_text_sha256"] = _sha_file(Path(sec_order_text))
        note["sec_order_names_wmt"] = any(k in txt for k in ("Walmart", "WMT", "Wal-Mart"))
        note["sec_order_names_mcd"] = any(k in txt for k in ("McDonald", "MCD"))
    else:
        note["sec_order_names_wmt"] = "NOT_CHECKED_IN_THIS_RUN"
    if cohort1_evidence_dir:
        det = Path(cohort1_evidence_dir) / "reports" / "gap_classification_detailed.json"
        if det.is_file():
            recs = json.loads(det.read_text(encoding="utf-8"))["records"]
            note["cohort1_wmt_2023_01_24_records"] = [
                {"timestamp_start_utc": r["timestamp_start_utc"], "classification": r["classification"]}
                for r in recs if r["symbol"] == "WMT" and r["trading_date"] == "2023-01-24"]
            note["cohort1_artifact_sha256"] = _sha_file(det)
    note["concern"] = ("The registry cites SEC Release 34-104934 as authority for a WMT-specific pause, but the archived "
                       "order text does not name WMT (or any individual security). The Cohort 1 classification is left "
                       "unchanged by B2.2; a per-symbol halt record for WMT is needed to keep it verified.")
    return note


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Phase 1 B2.2 offline derived reclassification (no network)")
    ap.add_argument("--evidence-dir", required=True)
    ap.add_argument("--source-pilot-dir", required=True)
    ap.add_argument("--output-dir", required=True, help="new versioned directory (must not hold files)")
    ap.add_argument("--full-session-dir", default=None, help="D4 output dir, once the user has run the retrieval")
    ap.add_argument("--cohort1-evidence-dir", default="pilot_sip_gap_recovery_v1")
    ap.add_argument("--sec-order-text", default=None, help="text extracted from the archived SEC Release 34-104934")
    ap.add_argument("--eligibility-semantics", choices=TE.ELIGIBILITY_SEMANTICS, default=TE.ELIGIBILITY_SEMANTICS_V1)
    a = ap.parse_args(argv)
    with no_network() as attempts:
        res = reclassify(evidence_dir=a.evidence_dir, source_pilot_dir=a.source_pilot_dir, output_dir=a.output_dir,
                         full_session_dir=a.full_session_dir, cohort1_evidence_dir=a.cohort1_evidence_dir,
                         sec_order_text=a.sec_order_text, log=print, eligibility_semantics=a.eligibility_semantics)
    print(json.dumps({"counts": res["summary"]["counts"], "transitions": res["summary"]["transitions"],
                      "changed": res["changed"], "network_connect_attempts": attempts["connect_attempts"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

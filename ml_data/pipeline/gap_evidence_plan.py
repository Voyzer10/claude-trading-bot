"""Phase 1 Stage B1: offline missing-interval inventory + trade-evidence retrieval PLAN for a pilot cohort.

No network. Reuses gap_recovery.build_missing_candle_inventory (unchanged) to recompute every missing expected
REGULAR-session 5m bar from the cohort's verified manifests, then adds a pre-evidence plan per bar:

  * classification stays UNRESOLVED for every bar: no symbol-level evidence exists for this cohort yet;
  * the bar is matched against the official halt registry (gap_recovery.DEFAULT_OFFICIAL_HALT_EVENTS), against
    nearby registry events on the same date, and against the dates / windows that Cohort 1's evidenced run
    classified as PROVIDER_DATA_GAP on the same exchange. A match is a CANDIDATE that tells which evidence to collect,
    never a classification;
  * the contiguous interval it belongs to (gap_recovery.build_contiguous_intervals) and the requests the existing
    recovery run would make for it (1 padded /v2/stocks/bars query + 1 or 3 /v2/stocks/trades probe windows).

Writes only under --output-dir (refused inside any pilot dataset).

    python -m ml_data.pipeline.gap_evidence_plan --cohort cohort2
"""
from __future__ import annotations

import argparse
import csv
import json
import os
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..storage.manifests import compute_file_sha256
from ..us.config import NY_TZ
from .gap_recovery import (
    DEFAULT_CA_DIR,
    DEFAULT_CAL_PROV_DIR,
    DEFAULT_OFFICIAL_HALT_EVENTS,
    DEFAULT_REPAIRS_DIR,
    MissingCandleRecord,
    OfficialHaltEvent,
    _interval_probe_windows,
    build_contiguous_intervals,
    build_missing_candle_inventory,
    match_official_halt_event,
)

UTC = timezone.utc
PLAN_VERSION = "gap-evidence-plan-v1"
C1_GAP_RECOVERY_DIR = "pilot_sip_gap_recovery_v1"
PILOT_DIR_PREFIX = "pilot_sip_"
NEARBY_MINUTES = 30

# Category = which evidence pattern applies (not a classification).
CAT_MWCB_WINDOW = "MWCB_REGISTRY_WINDOW"
CAT_MWCB_ADJACENT = "MWCB_DATE_ADJACENT_WINDOW"
CAT_SYMBOL_HALT_WINDOW = "SYMBOL_HALT_REGISTRY_WINDOW"
CAT_SYMBOL_HALT_EVENT_DATE = "SYMBOL_HALT_EVENT_DATE_OTHER_SYMBOL"
CAT_C1_PROVIDER_GAP_WINDOW = "C1_PROVIDER_GAP_DATE_WINDOW"
CAT_OPENING_BAR = "OPENING_BAR_0930"
CAT_ISOLATED = "ISOLATED_SINGLE_BAR"
CAT_SHORT = "SHORT_RUN_2_TO_3_BARS"
CAT_LONG = "LONG_RUN_OVER_3_BARS"


def _c1_provider_gap_windows(c1_dir: str) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """(exchange, trading_date) -> ET window and evidence refs of Cohort 1 bars classified PROVIDER_DATA_GAP."""
    p = Path(c1_dir) / "reports" / "gap_classification_detailed.json"
    if not p.is_file():
        return {}
    out: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for r in json.loads(p.read_text(encoding="utf-8"))["records"]:
        if r["classification"] != "PROVIDER_DATA_GAP":
            continue
        k = (r["exchange"], r["trading_date"])
        hm = r["timestamp_start_ny"][11:16]
        d = out.setdefault(k, {"min_et": hm, "max_et": hm, "c1_symbols": set(), "c1_interval_ids": set()})
        d["min_et"], d["max_et"] = min(d["min_et"], hm), max(d["max_et"], hm)
        d["c1_symbols"].add(r["symbol"])
        d["c1_interval_ids"].add(str(r.get("interval_id") or ""))
    return {k: {**v, "c1_symbols": sorted(v["c1_symbols"]), "c1_interval_ids": sorted(x for x in v["c1_interval_ids"] if x),
                "evidence_report": str(p).replace("\\", "/"), "evidence_report_sha256": compute_file_sha256(str(p))}
            for k, v in out.items()}


def _nearby_events(ts_u: datetime, events: Sequence[OfficialHaltEvent]) -> List[Dict[str, Any]]:
    out = []
    day = ts_u.astimezone(NY_TZ).date().isoformat()
    for ev in events:
        if ev.trading_date != day:
            continue
        w0 = datetime.fromisoformat(ev.affected_window_start_utc).astimezone(UTC)
        w1 = datetime.fromisoformat(ev.extended_window_end_utc or ev.affected_window_end_utc).astimezone(UTC)
        dist = 0 if w0 <= ts_u < w1 else int(min(abs((ts_u - w0).total_seconds()), abs((ts_u - w1).total_seconds())) // 60)
        if dist <= NEARBY_MINUTES:
            out.append({"event_id": ev.event_id, "event_type": ev.event_type, "minutes_from_window": dist,
                        "event_symbols": list(ev.symbols) or "MARKET_WIDE", "document_ref": ev.document_ref,
                        "archived_evidence_file": ev.archived_evidence_file})
    return out


def plan_record(r: MissingCandleRecord, interval: Dict[str, Any], c1_gaps: Dict[Tuple[str, str], Dict[str, Any]],
                events: Sequence[OfficialHaltEvent] = DEFAULT_OFFICIAL_HALT_EVENTS) -> Dict[str, Any]:
    """Pre-evidence plan for one missing bar. Classification is always UNRESOLVED here."""
    ts_u = datetime.fromisoformat(r.timestamp_start_utc).astimezone(UTC)
    ny = ts_u.astimezone(NY_TZ)
    hm = ny.strftime("%H:%M")
    matched = match_official_halt_event(symbol=r.symbol, timestamp_start_utc=ts_u, halt_events=events)
    nearby = _nearby_events(ts_u, events)
    c1 = c1_gaps.get((r.exchange, r.trading_date))
    in_c1_window = bool(c1 and c1["min_et"] <= hm <= c1["max_et"])
    n = int(interval["bar_count"])
    if matched is not None:
        cat = CAT_MWCB_WINDOW if matched.event_type == "MWCB" else CAT_SYMBOL_HALT_WINDOW
    elif any(e["event_type"] == "MWCB" for e in nearby):
        cat = CAT_MWCB_ADJACENT
    elif in_c1_window:
        cat = CAT_C1_PROVIDER_GAP_WINDOW
    elif any(e["event_type"] != "MWCB" for e in nearby) and r.exchange == "XNYS":
        cat = CAT_SYMBOL_HALT_EVENT_DATE
    elif hm == "09:30":
        cat = CAT_OPENING_BAR
    else:
        cat = CAT_ISOLATED if n == 1 else (CAT_SHORT if n <= 3 else CAT_LONG)
    evidence_needed = {
        CAT_MWCB_WINDOW: "SIP trades for the full window (0 OHLC-eligible trades) -> VERIFIED_MARKET_WIDE_HALT; archived MWCB report already referenced",
        CAT_MWCB_ADJACENT: "SIP trades for the full window; the registry window does not cover this symbol/time, so a halt class additionally needs authoritative per-symbol reopening-auction evidence (not available locally)",
        CAT_SYMBOL_HALT_WINDOW: "SIP trades for the full window (0 OHLC-eligible) -> VERIFIED_SYMBOL_SPECIFIC_HALT",
        CAT_SYMBOL_HALT_EVENT_DATE: "SIP trades; registry event names another symbol only: a halt class needs an authoritative halt/LULD record for THIS symbol (not available locally)",
        CAT_C1_PROVIDER_GAP_WINDOW: "Padded bars re-query + SIP trade probes for this symbol (C1 evidence covers other symbols only)",
        CAT_OPENING_BAR: "SIP trades for the bar (opening-auction timing); halt class only with an authoritative symbol record",
        CAT_ISOLATED: "Padded bars re-query + SIP trades for the full 5m window",
        CAT_SHORT: "Padded bars re-query + SIP trades for the full window",
        CAT_LONG: "Padded bars re-query + 3 SIP trade probe slices (first/middle/last bar) as in the existing run",
    }[cat]
    return {
        "symbol": r.symbol, "instrument_id": r.instrument_id, "exchange_mic": r.exchange,
        "timestamp_start_utc": ts_u.isoformat(), "timestamp_start_local": ny.isoformat(),
        "trading_date": r.trading_date, "expected_session": r.trading_session, "calendar_version": r.calendar_version,
        "classification": "UNRESOLVED", "status": "UNRESOLVED_PENDING_SYMBOL_EVIDENCE", "pattern_category": cat,
        "interval_id": interval["interval_id"], "interval_bar_count": n,
        "existing_evidence_refs": {
            "source_manifest_id": r.source_manifest_id, "source_manifest_sha256": r.source_manifest_sha256,
            "raw_meta_path": r.raw_meta_path, "raw_meta_sha256": r.raw_meta_sha256,
            "c1_provider_gap_reference": ({k: c1[k] for k in ("min_et", "max_et", "c1_symbols", "evidence_report", "evidence_report_sha256")}
                                          if in_c1_window and c1 else None),
        },
        "registry_event_match": matched.event_id if matched else None,
        "nearby_halt_events": nearby,
        "trade_evidence_required": True,
        "bars_requery_required": True,
        "potentially_recoverable": "UNKNOWN_UNTIL_BARS_REQUERY",
        "evidence_needed": evidence_needed,
        "reason_unresolved": "No symbol-level SIP bar re-query or trade evidence exists for this cohort; "
                             + ("a registry/date match is a candidate only, not evidence for this symbol" if (matched or nearby or in_c1_window)
                                else "no known market event matches this bar"),
    }


def build_plan(*, source_pilot_dir: str, symbols: Sequence[str], output_dir: str, c1_gap_dir: str = C1_GAP_RECOVERY_DIR,
               audit_breakdown: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    out = Path(output_dir).resolve()
    # any path component named pilot_sip_* is a pilot dataset (existing or not): never written by the plan
    if any(part.startswith(PILOT_DIR_PREFIX) for part in out.parts):
        raise ValueError(f"--output-dir {out} is inside a pilot dataset: refusing (pilot data is immutable)")
    inv_summary = build_missing_candle_inventory(
        source_pilot_dir=source_pilot_dir, output_dir=str(out), symbols=symbols,
        # the exact list gap_recovery.run_recovery_and_audit re-snapshots afterwards (dict equality)
        baseline_dirs=[source_pilot_dir, DEFAULT_REPAIRS_DIR, DEFAULT_CA_DIR, DEFAULT_CAL_PROV_DIR],
    )
    inv = json.loads((out / "inventory" / "missing_candle_inventory.json").read_text(encoding="utf-8"))
    recs = [MissingCandleRecord(**r) for r in inv["records"]]
    intervals = build_contiguous_intervals(recs)
    itv_of = {(i["symbol"], t): i for i in intervals for t in i["timestamps_utc"]}
    c1_gaps = _c1_provider_gap_windows(c1_gap_dir)
    rows = [plan_record(r, itv_of[(r.symbol, r.timestamp_start_utc)], c1_gaps) for r in recs]
    rows.sort(key=lambda x: (x["symbol"], x["timestamp_start_utc"]))

    # ---- invariants (fail loudly, never silently)
    keys = [(x["symbol"], x["timestamp_start_utc"]) for x in rows]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate (symbol, timestamp) keys in inventory")
    bad_sess = [k for k, x in zip(keys, rows) if x["expected_session"] != "REGULAR"]
    if bad_sess:
        raise ValueError(f"non-REGULAR expected session in inventory: {bad_sess[:5]}")
    if inv_summary["reconciles_to_baseline"] is not True:
        raise ValueError(f"inventory {inv_summary['total_missing_bars']} != coverage report {inv_summary['baseline_coverage_total']}")

    by_sym_cat: Dict[str, Counter] = defaultdict(Counter)
    for x in rows:
        by_sym_cat[x["symbol"]][x["pattern_category"]] += 1
    cats = Counter(x["pattern_category"] for x in rows)
    event_candidates = {CAT_MWCB_WINDOW, CAT_SYMBOL_HALT_WINDOW, CAT_C1_PROVIDER_GAP_WINDOW}
    no_known_event = [x for x in rows if x["pattern_category"] not in event_candidates]

    # ---- request plan, exactly as gap_recovery.run_recovery_and_audit would issue them (minimum: 1 page each)
    probes = {i["interval_id"]: len(_interval_probe_windows(i)) for i in intervals}
    req_plan = {
        "intervals": len(intervals),
        "bars_requests_min": len(intervals),
        "trade_probe_windows": sum(probes.values()),
        "intervals_fully_covered_by_trade_probes": sum(1 for i in intervals if i["bar_count"] <= 3),
        "intervals_probed_with_3_slices_only": sum(1 for i in intervals if i["bar_count"] > 3),
        "bars_in_3_slice_intervals": sum(i["bar_count"] for i in intervals if i["bar_count"] > 3),
        "control_requests": 1,
    }
    req_plan["total_requests_min"] = req_plan["bars_requests_min"] + req_plan["trade_probe_windows"] + 1
    req_plan["minutes_at_200_rpm_min"] = round(req_plan["total_requests_min"] / 200.0, 1)

    plan_dir = out / "plan"
    plan_dir.mkdir(parents=True, exist_ok=True)
    flat_fields = ["symbol", "exchange_mic", "timestamp_start_utc", "timestamp_start_local", "trading_date",
                   "expected_session", "classification", "status", "pattern_category", "interval_id", "interval_bar_count",
                   "registry_event_match", "trade_evidence_required", "bars_requery_required", "potentially_recoverable",
                   "reason_unresolved"]
    with open(plan_dir / "gap_evidence_plan.csv", "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=flat_fields)
        w.writeheader()
        for x in rows:
            w.writerow({k: x[k] for k in flat_fields})
    doc = {"plan_version": PLAN_VERSION, "generated_at_utc": datetime.now(UTC).isoformat(),
           "source_pilot_dir": source_pilot_dir, "symbols": list(symbols), "total_missing_bars": len(rows),
           "records": rows}
    with open(plan_dir / "gap_evidence_plan.json", "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1, sort_keys=True)
    summary = {
        "plan_version": PLAN_VERSION,
        "source_pilot_dir": source_pilot_dir,
        "inventory": {k: inv_summary[k] for k in ("total_missing_bars", "baseline_coverage_total", "reconciles_to_baseline",
                                                  "interval_count", "by_year", "by_exchange", "inventory_json_sha256",
                                                  "inventory_csv_sha256")},
        "verified_classifications_for_cohort": 0,
        "unresolved_total": len(rows),
        "event_candidate_bars": len(rows) - len(no_known_event),
        "no_known_event_bars": len(no_known_event),
        "by_category": dict(sorted(cats.items())),
        "by_symbol": {s: {"total": sum(c.values()), **dict(sorted(c.items()))} for s, c in sorted(by_sym_cat.items())},
        "no_known_event_by_symbol": dict(sorted(Counter(x["symbol"] for x in no_known_event).items())),
        "intervals_by_length": dict(sorted(Counter(i["bar_count"] for i in intervals).items())),
        "request_plan": req_plan,
        "plan_csv_sha256": compute_file_sha256(str(plan_dir / "gap_evidence_plan.csv")),
        "plan_json_sha256": compute_file_sha256(str(plan_dir / "gap_evidence_plan.json")),
    }
    if audit_breakdown is not None:
        summary["reconciliation_vs_previous_audit"] = {
            s: {"audit": audit_breakdown.get(s), "recomputed_no_known_event": summary["no_known_event_by_symbol"].get(s, 0)}
            for s in sorted(set(audit_breakdown) | set(summary["no_known_event_by_symbol"]))}
    with open(plan_dir / "gap_evidence_plan_summary.json", "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2, sort_keys=True)
    return summary


def main(argv: Optional[Sequence[str]] = None) -> int:
    from .pilot_sip import PILOT_COHORTS

    ap = argparse.ArgumentParser(description="Offline missing-interval inventory + trade-evidence plan (no network)")
    ap.add_argument("--cohort", choices=sorted(PILOT_COHORTS), required=True)
    ap.add_argument("--source-pilot-dir", default=None)
    ap.add_argument("--output-dir", default=None)
    a = ap.parse_args(argv)
    co = PILOT_COHORTS[a.cohort]
    src = a.source_pilot_dir or co.default_output_dir
    out = a.output_dir or os.path.join("local_market_data", "phase1_stageB_v1", f"{a.cohort}_gap_evidence_plan_v1")
    s = build_plan(source_pilot_dir=src, symbols=co.symbols, output_dir=out)
    print(json.dumps({k: s[k] for k in ("unresolved_total", "event_candidate_bars", "no_known_event_bars", "by_category",
                                        "request_plan")}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Phase 1 B2.6: offline regression of eligibility semantics v1 (conditions) vs v2 (conditions + cancel-aware).

For every interval of an approved derived classification, the archived trade windows are re-verified once and
analysed under both semantics with the same regular-session context; rules status, per-bar eligible counts and the
per-bar candidate class (classifier without D1/D2 overlays) are compared. Also inventories the provider's trade update
status values. Read-only; writes NEW files only; no network.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from . import trade_evidence as TE

UTC = timezone.utc
BAR = timedelta(minutes=5)
VERSION = "b2_6-cancel-aware-regression-v1"
KNOWN_UPDATE_STATUSES = frozenset({"canceled", "corrected", "incorrect"})


def _classes(records: Sequence[Any], analysis: Mapping[str, Any], cal: Any) -> Dict[str, str]:
    from .gap_recovery import classify_missing_timestamp

    ev = {**analysis["interval_summary"], "per_bar": analysis["per_bar"]}
    out = {}
    for rec in records:
        iso = datetime.fromisoformat(rec.timestamp_start_utc).astimezone(UTC).isoformat()
        cls, _d = classify_missing_timestamp(rec, recovered_bars_by_ts={}, conflict_timestamps=set(), validated_recovered_ts=set(),
                                             invalid_recovered_ts=set(), trade_summary=TE.trade_summary_for_bar(ev, iso),
                                             calendar=cal)
        out[iso] = cls.value
    return out


def run_regression(*, derived_dir: Path, evidence_dir: Path, full_session_dir: Path, source_pilot_dir: Path,
                   log: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    from ..calendars.us_equity import USEquityCalendarAdapter
    from .b2_2_reclassify import _context_for, regular_session_bounds
    from .gap_recovery import MissingCandleRecord, _load_existing_canonical_by_symbol

    rules = {x["interval_id"]: x for x in json.loads((derived_dir / "rules_validation_regular_only.b2_2.json")
                                                     .read_text(encoding="utf-8"))["intervals"]}
    itvs = {i["interval_id"]: i for i in json.loads((evidence_dir / "inventory/missing_intervals.json")
                                                    .read_text(encoding="utf-8"))["intervals"]}
    recs: Dict[str, List[MissingCandleRecord]] = defaultdict(list)
    t2i = {(i["symbol"], t): k for k, i in itvs.items() for t in i["timestamps_utc"]}
    for r in json.loads((evidence_dir / "inventory/missing_candle_inventory.json").read_text(encoding="utf-8"))["records"]:
        recs[t2i[(r["symbol"], r["timestamp_start_utc"])]].append(MissingCandleRecord(**r))
    cals = {x: USEquityCalendarAdapter(calendar_id=x) for x in ("XNAS", "XNYS")}
    canon, _m = _load_existing_canonical_by_symbol(source_pilot_dir, sorted({i["symbol"] for i in itvs.values()}))
    status_pairs: Counter = Counter()
    by_source: Counter = Counter()
    upd_all: Counter = Counter()
    upd_missing: Counter = Counter()
    status_changes, bar_changes, eligible_changes, unusable = [], [], [], []
    v1_matches_artifact = 0
    for n, (iid, itv) in enumerate(sorted(itvs.items()), 1):
        cal = cals[itv["exchange"]]
        src = rules[iid]["evidence_source"]
        by_source[src] += 1
        t0 = datetime.fromisoformat(itv["interval_start_utc"]).astimezone(UTC)
        t1 = datetime.fromisoformat(itv["interval_end_utc"]).astimezone(UTC)
        if src == "D4_FULL_SESSION":
            sb = regular_session_bounds(cal, itv)
            d, plan, ctx = full_session_dir / "trade_evidence", {"session_bounds": sb}, _context_for(canon[itv["symbol"]], sb[0], sb[1])
        else:
            pad0, pad1 = t0 - BAR * TE.CONTEXT_BARS, t1 + BAR * TE.CONTEXT_BARS
            d, plan, ctx = evidence_dir / "trade_evidence", {}, _context_for(canon[itv["symbol"]], pad0 - BAR, pad1 + BAR)
        meta_p, gz_p = d / f"{iid}.v2.meta.json", d / f"{iid}.v2.json.gz"
        meta = json.loads(meta_p.read_text(encoding="utf-8"))
        windows = TE.plan_trade_windows(itv, TE.D1_FULL_WINDOW_MAX_BARS, **plan)
        qfp = TE.query_fingerprint(symbol=itv["symbol"], windows=windows, provider_host=str(meta.get("provider_host", "")))
        payload, why = TE._verify_archive(meta_p, gz_p, qfp, TE.interval_fingerprint(itv))
        if payload is None:
            unusable.append({"interval_id": iid, "reason": why})
            continue
        fetched = [{**w, "pages": pw["pages"], "pagination_complete": pw["pagination_complete"], "error": pw.get("error")}
                   for w, pw in zip(windows, payload["windows"])]
        a1 = TE.analyze_evidence(itv, fetched, ctx, session_of=cal.classify_session,
                                 eligibility_semantics=TE.ELIGIBILITY_SEMANTICS_V1)
        a2 = TE.analyze_evidence(itv, fetched, ctx, session_of=cal.classify_session,
                                 eligibility_semantics=TE.ELIGIBILITY_SEMANTICS_V2)
        s1, s2 = a1["rules_validation"]["status"], a2["rules_validation"]["status"]
        v1_matches_artifact += s1 == rules[iid]["status_regular_only"]
        status_pairs[(s1, s2)] += 1
        for w in payload["windows"]:
            for pg in w["pages"]:
                for tr in ((pg.get("body") or {}).get("trades") or {}).get(itv["symbol"]) or []:
                    if tr.get("u"):
                        upd_all[str(tr["u"])] += 1
        for h, k in (a2["missing_bar_trade_conditions"]["update_status_histogram"] or {}).items():
            if h != "<NONE>":
                upd_missing[h] += k
        if s1 != s2:
            status_changes.append({"interval_id": iid, "v1": s1, "v2": s2, "evidence_source": src})
        for iso in a1["per_bar"]:
            e1, e2 = a1["per_bar"][iso]["ohlc_eligible_count"], a2["per_bar"][iso]["ohlc_eligible_count"]
            if e1 != e2:
                eligible_changes.append({"interval_id": iid, "bar_utc": iso, "v1": e1, "v2": e2})
        c1, c2 = _classes(recs[iid], a1, cal), _classes(recs[iid], a2, cal)
        for iso in c1:
            if c1[iso] != c2[iso]:
                bar_changes.append({"interval_id": iid, "symbol": itv["symbol"], "bar_utc": iso, "v1_candidate": c1[iso],
                                    "v2_candidate": c2[iso], "raw_prints": a2["per_bar"].get(iso, {}).get("total_trades"),
                                    "update_status_counts": a2["per_bar"].get(iso, {}).get("update_status_counts")})
        if log is not None and n % 1000 == 0:
            log(f"[b2.6] {n}/{len(itvs)} intervals")
    expected = {"BKNG_2023-04-14_1505_1510", "BKNG_2023-08-16_1450_1505"}
    got = {c["interval_id"] for c in status_changes if (c["v1"], c["v2"]) == ("FAILED", "PASSED")}
    return {"version": VERSION, "generated_at_utc": datetime.now(UTC).isoformat(),
            "intervals": len(itvs), "intervals_by_evidence_source": dict(by_source), "unusable": unusable,
            "v1_reproduces_artifact_rules_status": v1_matches_artifact,
            "status_pairs": {f"{a}->{b}": n for (a, b), n in sorted(status_pairs.items())},
            "status_changes": status_changes,
            "expected_transitions_reproduced": got == expected and len(status_changes) == len(expected),
            "unrelated_regressions": [c for c in status_changes if c["interval_id"] not in expected],
            "per_bar_eligible_count_changes": eligible_changes,
            "per_bar_candidate_class_changes": bar_changes,
            "provider_update_status_values": dict(upd_all),
            "update_status_values_unknown": sorted(set(upd_all) - KNOWN_UPDATE_STATUSES),
            "update_statuses_inside_missing_bars": dict(upd_missing)}


def render(r: Mapping[str, Any]) -> str:
    L = ["# B2.6: Cancel-aware eligibility semantics, offline regression", "",
         f"`{VERSION}` generated {r['generated_at_utc']}. Semantics v1 `{TE.ELIGIBILITY_SEMANTICS_V1}` vs v2 "
         f"`{TE.ELIGIBILITY_SEMANTICS_V2}` (canceled / incorrect prints not OHLC-eligible; raw prints kept and counted). "
         "No classification is derived here. **Phase 1 remains BLOCKED.**", "",
         f"- Intervals: {r['intervals']} ({r['intervals_by_evidence_source']}); unusable archives: {len(r['unusable'])}.",
         f"- v1 reproduces the approved artifact's rules status: {r['v1_reproduces_artifact_rules_status']}/{r['intervals']}.",
         f"- Rules status v1 -> v2: {r['status_pairs']}.",
         f"- Expected FAILED->PASSED transitions reproduced (and no others): {r['expected_transitions_reproduced']}; "
         f"unrelated regressions: {len(r['unrelated_regressions'])}.",
         f"- Per-bar eligible-count changes in missing bars: {len(r['per_bar_eligible_count_changes'])}.",
         f"- Provider update-status values seen: {r['provider_update_status_values']}; unknown values: "
         f"{r['update_status_values_unknown'] or 'none'}; inside missing bars: {r['update_statuses_inside_missing_bars']}.",
         "", "## Status changes", ""]
    L += [f"- `{c['interval_id']}`: {c['v1']} -> {c['v2']} ({c['evidence_source']})" for c in r["status_changes"]] or ["- none"]
    L += ["", "## Per-bar candidate class changes (classifier only; not a final classification)", ""]
    L += [f"- {c['symbol']} {c['bar_utc']}: {c['v1_candidate']} -> {c['v2_candidate']} (raw prints {c['raw_prints']}, "
          f"update statuses {c['update_status_counts']})" for c in r["per_bar_candidate_class_changes"]] or ["- none"]
    L += ["", "Final classification of these bars is deferred until security identity is verified (approved decision 2).", ""]
    return "\n".join(L)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="B2.6 offline regression of eligibility semantics")
    ap.add_argument("--derived-dir", required=True)
    ap.add_argument("--evidence-dir", required=True)
    ap.add_argument("--full-session-dir", required=True)
    ap.add_argument("--source-pilot-dir", required=True)
    ap.add_argument("--output-dir", required=True)
    a = ap.parse_args(argv)
    from .b2_2_reclassify import check_output_dir, no_network

    out = Path(a.output_dir)
    check_output_dir(out)
    with no_network():
        r = run_regression(derived_dir=Path(a.derived_dir), evidence_dir=Path(a.evidence_dir),
                           full_session_dir=Path(a.full_session_dir), source_pilot_dir=Path(a.source_pilot_dir), log=print)
    out.mkdir(parents=True, exist_ok=True)
    for name, data in (("B2_6_cancel_aware_regression.json", json.dumps(r, indent=2, sort_keys=True) + "\n"),
                       ("B2_6_CANCEL_AWARE_REGRESSION.md", render(r))):
        (out / name).write_text(data, encoding="utf-8")
        print(name, hashlib.sha256(data.encode("utf-8")).hexdigest())
    print(json.dumps({k: r[k] for k in ("status_pairs", "expected_transitions_reproduced", "unrelated_regressions")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Phase 1 Workstream C: corporate actions for an explicit cohort from a verified raw archive (no network).

Reuses the validated Cohort 1 engine (``normalize_alpaca_corporate_actions``, ``build_adjusted_pilot_datasets``,
``apply_corporate_actions``) with:
* a raw bundle rebuilt from the hash-verified pages of ``corporate_actions_raw`` (refused on any mismatch);
* the adjudicated (versioned) security master: every cohort security must be source-verified;
* a PIT no-leakage audit generated from the cohort's own events (each split / spin-off / reverse split, and the
  largest cash dividend), instead of the Cohort-1-specific COST / NVDA cases.
Outputs go to a new directory. The Alpaca adjusted-bar benchmark needs the network and is not run here.

Canonical-v2 cohorts (``--canonical-root``, repeatable): the raw 5m source is the set of lifecycle segment manifests of
each symbol (``regeneration_summary.json`` of a cohort_v2 root, or the latest ``download_status`` of a final55 root:
canonical segments only); adjusted datasets are named ``v2_<sym>_<mode>_res_<tf>``. The Cohort 1 raw archive written
by the original pilot collector (``raw/corporate_actions_raw_meta.json`` + bundle) is accepted after its bundle hash
is verified.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

UTC = timezone.utc
VERSION = "cohort-corporate-actions-v1"


def _canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def load_raw_bundle(raw_dir: Path) -> Dict[str, Any]:
    """Raw bundle (normalize_alpaca_corporate_actions input) from verified raw pages; raises on any mismatch."""
    meta = json.loads((raw_dir / "fetch_meta.json").read_text(encoding="utf-8"))
    if meta.get("status") != "COMPLETE":
        raise ValueError(f"raw corporate-action fetch is {meta.get('status')}, not COMPLETE")
    merged: Dict[str, List[Dict[str, Any]]] = {}
    for p in meta["pages"]:
        gz = (raw_dir / "pages" / p["file"]).read_bytes()
        if hashlib.sha256(gz).hexdigest() != p["gz_sha256"]:
            raise ValueError(f"{p['file']}: gz hash mismatch")
        page = json.loads(gzip.decompress(gz))
        if hashlib.sha256(_canon(page["body"])).hexdigest() != p["body_sha256"]:
            raise ValueError(f"{p['file']}: body hash mismatch")
        for g, recs in (page["body"].get("corporate_actions") or {}).items():
            merged.setdefault(g, []).extend(recs or [])
    payload_sha = hashlib.sha256(_canon({"corporate_actions": merged})).hexdigest()
    return {"bundle": {"corporate_actions": merged, "endpoint": meta["endpoint"], "query_params": meta["request_params"],
                       "pages_fetched": len(meta["pages"]), "pagination_complete": True,
                       "retrieved_at_utc": meta["completed_at_utc"]},
            "payload_sha256": payload_sha, "execution_id": f"ca_raw_{meta['request_fingerprint'][:16]}", "meta": meta}


def load_raw_bundle_v1(raw_dir: Path) -> Dict[str, Any]:
    """Cohort 1 raw archive of the original pilot collector (bundle + meta); raises on a bundle hash mismatch."""
    meta = json.loads((raw_dir / "corporate_actions_raw_meta.json").read_text(encoding="utf-8"))
    gz = (raw_dir / "corporate_actions_raw_bundle.json.gz").read_bytes()
    if hashlib.sha256(gz).hexdigest() != meta["raw_bundle_sha256"]:      # the collector hashed the .gz file itself
        raise ValueError("cohort 1 raw corporate-action bundle hash mismatch")
    bundle = json.loads(gzip.decompress(gz))
    if not bundle.get("pagination_complete"):
        raise ValueError("cohort 1 raw corporate-action bundle is not pagination-complete")
    return {"bundle": bundle, "payload_sha256": meta["raw_bundle_sha256"], "execution_id": meta["execution_id"], "meta": meta}


def load_any_raw(raw_dir: Path) -> Dict[str, Any]:
    if (raw_dir / "fetch_meta.json").is_file():
        return load_raw_bundle(raw_dir)
    if (raw_dir / "raw" / "corporate_actions_raw_meta.json").is_file():
        return load_raw_bundle_v1(raw_dir / "raw")
    if (raw_dir / "corporate_actions_raw_meta.json").is_file():
        return load_raw_bundle_v1(raw_dir)
    raise FileNotFoundError(f"no recognised raw corporate-action archive under {raw_dir}")


def v2_manifests_by_symbol(roots: Sequence[Path]) -> Dict[str, List[str]]:
    """Canonical 5m segment manifests per symbol from canonical-v2 roots (cohort_v2 or final55 layouts)."""
    out: Dict[str, List[str]] = {}
    for root in roots:
        summ = root / "reports" / "regeneration_summary.json"
        if summ.is_file():
            for ch in json.loads(summ.read_text(encoding="utf-8"))["chunk_records"]:
                for sg in ch["segments"]:
                    out.setdefault(ch["symbol"].upper(), []).append(
                        str(root / "canonical" / "manifests" / f"{sg['dataset_base']}_can_5m" / "v2.json"))
            continue
        sts = sorted((root / "reports").glob("download_status.*.json"))
        if not sts:
            raise FileNotFoundError(f"{root}: neither regeneration_summary.json nor download_status")
        for r in json.loads(sts[-1].read_text(encoding="utf-8"))["results"]:
            if r.get("canonical"):
                out.setdefault(r["symbol"].upper(), []).append(
                    str(root / "canonical" / "manifests" / f"{r['segment']}_can_5m" / "v2.json"))
    for sym, ms in out.items():
        missing = [m for m in ms if not Path(m).is_file()]
        if missing:
            raise FileNotFoundError(f"{sym}: canonical manifests missing: {missing[:3]}")
    return out


def cohort_manifests(manifests: Mapping[str, Sequence[str]], symbols: Sequence[str]) -> Dict[str, List[str]]:
    """The cohort's own segment manifests. A canonical root can hold more instruments than the cohort (final55 holds
    META and QQQ, which are not in its CA config); the build and the summary must list only the cohort's sources."""
    absent = [s for s in symbols if s not in manifests]
    if absent:
        raise ValueError(f"no canonical-v2 segments for {absent}")
    return {s: list(manifests[s]) for s in symbols}


def _candles(source_pilot_dir: Path, sym: str, d0: date, d1: date,
             manifests: Optional[Mapping[str, Sequence[str]]] = None) -> List[Any]:
    from ..storage.parquet import read_candles_parquet
    from ..storage.manifests import verify_manifest

    out = []
    if manifests is not None:
        for mp in manifests.get(sym.upper(), []):
            man = verify_manifest(str(mp))
            if not (datetime.fromisoformat(str(man.requested_start_utc)).date() <= d1
                    and datetime.fromisoformat(str(man.requested_end_utc)).date() >= d0):
                continue
            for fp in man.file_paths:
                out += [c for c in read_candles_parquet(fp) if d0 <= c.trading_date <= d1]
        return sorted(out, key=lambda c: c.timestamp_start_utc)
    for y in sorted({d0.year, d1.year}):
        mp = source_pilot_dir / "canonical" / "manifests" / f"pilot_{sym.lower()}_{y}_can_5m" / "v1.json"
        if not mp.is_file():
            continue
        man = verify_manifest(str(mp))
        for fp in man.file_paths:
            out += [c for c in read_candles_parquet(fp) if d0 <= c.trading_date <= d1]
    return sorted(out, key=lambda c: c.timestamp_start_utc)


def generic_pit_audit(*, source_pilot_dir: Path, events: Sequence[Any], security_master: Any,
                      manifests: Optional[Mapping[str, Sequence[str]]] = None) -> Dict[str, Any]:
    from .corporate_actions import AdjustmentMode, CorporateActionCoverageEvidence, apply_corporate_actions

    by_iid = {s.instrument_id: s for s in security_master.securities.values()}
    cases = [e for e in events if "SPLIT" in str(e.action_type).upper() or "SPIN" in str(e.action_type).upper()]
    divs = [e for e in events if "DIVIDEND" in str(e.action_type).upper() and getattr(e, "cash_amount", None) is not None]
    if divs:
        cases.append(max(divs, key=lambda e: float(e.cash_amount)))
    results = []
    for e in cases:
        sym = by_iid[e.instrument_id].current_ticker
        ex = e.effective_ts_utc
        cs = _candles(source_pilot_dir, sym, (ex - timedelta(days=6)).date(), (ex + timedelta(days=3)).date(), manifests)
        if not cs:
            results.append({"event_id": e.action_id, "symbol": sym, "verdict": "NOT_TESTABLE", "detail": "no canonical candles"})
            continue
        mode = AdjustmentMode.DIVIDEND_ADJUSTED if "DIVIDEND" in str(e.action_type).upper() else AdjustmentMode.SPLIT_ADJUSTED
        ev = [x for x in events if x.instrument_id == e.instrument_id and x.effective_ts_utc > cs[0].timestamp_start_utc]
        before = [c for c in cs if c.timestamp_end_utc <= ex]
        t_before = before[-1].timestamp_end_utc if before else ex - timedelta(days=1)
        t_after = cs[-1].timestamp_end_utc
        cov = lambda t, n: CorporateActionCoverageEvidence(evidence_id=f"pit_{e.action_id}_{n}", source_id="alpaca", as_of_utc=t,
                                                           instrument_ids=(e.instrument_id,), event_count=len(ev), verified_complete=True)
        pit_before = apply_corporate_actions(before, ev, adjustment_mode=mode, as_of_utc=t_before,
                                             coverage_evidence=cov(t_before, "b"), pit_availability_mode="POINT_IN_TIME")
        res_after = apply_corporate_actions(cs, ev, adjustment_mode=mode, as_of_utc=t_after,
                                            coverage_evidence=cov(t_after, "a"), pit_availability_mode="RESEARCH")
        leak = e.action_id in pit_before.applied_action_ids
        applied_after = e.action_id in res_after.applied_action_ids
        results.append({"event_id": e.action_id, "symbol": sym, "type": str(e.action_type), "effective_utc": ex.isoformat(),
                        "pre_event_pit_applied": list(pit_before.applied_action_ids),
                        "post_event_research_applied": list(res_after.applied_action_ids),
                        "verdict": "PASS" if (not leak and applied_after) else
                                   ("FAIL_LEAK" if leak else "NOT_APPLIED_AFTER_EVENT")})
    return {"cases": results, "verdict": "PASS" if results and all(r["verdict"] == "PASS" for r in results) else "REVIEW"}


def run(*, raw_dir: Path, source_pilot_dir: Path, security_master_dir: Path, cohort_manifest: Path, output_dir: Path,
        canonical_roots: Optional[Sequence[Path]] = None, workers: int = 6) -> Dict[str, Any]:
    from ..calendars.us_equity import USEquityCalendarAdapter
    from ..universes.security_master import load_security_master_artifacts
    from .corporate_actions_ingestion import _persist_normalized_artifacts, build_adjusted_pilot_datasets, normalize_alpaca_corporate_actions
    from .corporate_actions_raw import load_cohort_manifest

    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError(f"{output_dir} already holds files")
    man = load_cohort_manifest(cohort_manifest)
    master = load_security_master_artifacts(str(security_master_dir), verify_hashes=True)
    by_t = {s.current_ticker.upper(): s for s in master.securities.values()}
    unverified = [s for s in man["symbols"] if s not in by_t or not by_t[s].source_verified]
    if unverified:
        raise PermissionError(f"identity not verified for {unverified}")
    raw = load_any_raw(raw_dir)
    manifests = cohort_manifests(v2_manifests_by_symbol(canonical_roots), man["symbols"]) if canonical_roots else None
    norm = normalize_alpaca_corporate_actions(raw_bundle=raw["bundle"], raw_payload_sha256=raw["payload_sha256"],
                                              execution_id=raw["execution_id"], security_master=master, pilot_symbols=man["symbols"])
    output_dir.mkdir(parents=True)
    paths = _persist_normalized_artifacts(norm, output_dir)
    cal = USEquityCalendarAdapter(calendar_id="XNYS")
    build = build_adjusted_pilot_datasets(source_pilot_dir=source_pilot_dir, output_dir=output_dir, events=norm["events"],
                                          security_master=master, calendar=cal, symbols=man["symbols"], verbose=False,
                                          source_manifests_by_symbol=manifests,
                                          dataset_prefix="v2" if manifests is not None else "pilot", max_workers=workers)
    pit = generic_pit_audit(source_pilot_dir=source_pilot_dir, events=norm["events"], security_master=master,
                            manifests=manifests)
    summary = {"version": VERSION, "generated_at_utc": datetime.now(UTC).isoformat(), "cohort": man["cohort_id"],
               "raw_payload_sha256": raw["payload_sha256"], "raw_records": sum(len(v) for v in raw["bundle"]["corporate_actions"].values()),
               "normalized_events_in_window": len(norm["events"]), "normalized_type_counts": norm["normalized_type_counts"],
               "duplicates_removed": len(norm["duplicate_records"]), "revisions_detected": len(norm["revision_records"]),
               "out_of_window": len(norm["out_of_window_events"]), "external_or_unresolved": len(norm["external_or_unresolved"]),
               "external_or_unresolved_events": norm["external_or_unresolved"], "artifacts": paths,
               "adjusted_build": {k: build.get(k) for k in ("ledger_rows_count", "dataset_manifests_count", "blocked_fully_adjusted")},
               "pit_audit": pit, "benchmark_vs_alpaca_adjusted": "NOT_RUN_REQUIRES_NETWORK_BATCH",
               "source_layout": "canonical-v2" if manifests is not None else "pilot-v1",
               "canonical_roots": [r.as_posix() for r in canonical_roots] if canonical_roots else None,
               "source_manifests": manifests}
    (output_dir / "reports").mkdir(exist_ok=True)
    (output_dir / "reports" / "cohort_corporate_actions_summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    (output_dir / "reports" / "adjustment_build_report.json").write_text(json.dumps(build, indent=2, sort_keys=True, default=str) + "\n",
                                                                       encoding="utf-8")
    return summary


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Cohort corporate actions from a verified raw archive (offline)")
    ap.add_argument("--raw-dir", required=True)
    ap.add_argument("--source-pilot-dir", required=True)
    ap.add_argument("--security-master-dir", required=True)
    ap.add_argument("--cohort-manifest", required=True)
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--canonical-root", action="append", default=None,
                    help="canonical-v2 root (repeatable); default: the v1 pilot layout under --source-pilot-dir")
    ap.add_argument("--workers", type=int, default=6, help="symbol worker processes (memory: ~1-2 GB each)")
    a = ap.parse_args(argv)
    from .b2_2_reclassify import no_network

    with no_network():
        s = run(raw_dir=Path(a.raw_dir), source_pilot_dir=Path(a.source_pilot_dir), security_master_dir=Path(a.security_master_dir),
                cohort_manifest=Path(a.cohort_manifest), output_dir=Path(a.output_dir),
                canonical_roots=[Path(r) for r in a.canonical_root] if a.canonical_root else None, workers=a.workers)
    print(json.dumps({k: v for k, v in s.items() if k not in ("artifacts", "external_or_unresolved_events")}, indent=2, default=str)[:5000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

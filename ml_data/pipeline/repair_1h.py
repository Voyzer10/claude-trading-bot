"""Phase 1 Priority 1 Repair: Rebuild session-isolated 1h research dataset from immutable canonical 5m source."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..calendars.us_equity import USEquityCalendarAdapter
from ..storage.candle_store import CanonicalCandleStore, _partition_content_hash
from ..storage.manifests import DatasetManifest, verify_manifest
from ..storage.parquet import read_candles_parquet
from .corporate_actions import AdjustmentMode, apply_corporate_actions
from .pilot_sip import PILOT_SYMBOLS_20, YEAR_CHUNKS
from .quality import verify_calendar_coverage
from .storage_layers import aggregate_context_bars

REPAIR_PIPELINE_VERSION = "1h-session-isolation-v1.0.0"
AGGREGATION_POLICY_ID = "session_isolated_anchor_1h_v1"


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _repair_one_chunk(args: Tuple[str, str, str, str]) -> Dict[str, Any]:
    source_root_s, output_root_s, sym, yr_label = args
    source_root = Path(source_root_s)
    output_root = Path(output_root_s)
    ds_base = f"pilot_{sym.lower()}_{yr_label}"

    can_man_path = source_root / "canonical" / "manifests" / f"{ds_base}_can_5m" / "v1.json"
    can_man = verify_manifest(str(can_man_path))
    can_man_sha = _file_sha256(str(can_man_path))
    exch = str((can_man.quality_summary or {}).get("exchange_membership") or "")
    if exch not in ("XNAS", "XNYS"):
        raise ValueError(f"Unexpected exchange {exch!r} in {can_man_path}")

    cal = USEquityCalendarAdapter(calendar_id=exch)
    req_start = datetime.fromisoformat(can_man.requested_start_utc)
    req_end = datetime.fromisoformat(can_man.requested_end_utc)
    verify_calendar_coverage(cal, exchange=exch, start_utc=req_start, end_utc=req_end)

    candles_5m = sorted(
        (c for fp in can_man.file_paths for c in read_candles_parquet(fp)),
        key=lambda c: c.timestamp_start_utc,
    )
    if len(candles_5m) != can_man.row_count:
        raise ValueError(f"Canonical row count mismatch for {ds_base}: {len(candles_5m)} != {can_man.row_count}")

    ca_res = apply_corporate_actions(
        candles_5m,
        (),
        adjustment_mode=AdjustmentMode.RAW,
        as_of_utc=req_end,
        dataset_version=can_man.dataset_version,
        has_complete_event_coverage=False,
    )
    res_1h, agg_1h = aggregate_context_bars(
        ca_res.candles,
        target_timeframe="1h",
        calendar=cal,
        partial_policy="MARK",
    )

    research_root = output_root / "research"
    research_store = CanonicalCandleStore(
        canonical_root=str(research_root / "feed=sip" / f"adj={AdjustmentMode.RAW.value}" / f"exchange={exch}"),
        manifest_root=str(research_root / "manifests"),
    )
    partial_actual = sum(1 for c in res_1h if "partial_bucket" in c.quality_flags)

    # Old 1h manifest for read-only reconciliation only
    old_1h_path = source_root / "research" / "manifests" / f"{ds_base}_res_1h" / "v1.json"
    old_1h_rows = 0
    old_1h_sha = None
    if old_1h_path.is_file():
        old_man = verify_manifest(str(old_1h_path))
        old_1h_rows = old_man.row_count
        old_1h_sha = _file_sha256(str(old_1h_path))

    q_summary = dict(can_man.quality_summary or {})
    q_summary.update(
        {
            "adjustment_mode": AdjustmentMode.RAW.value,
            "mapping_version": ca_res.mapping_version,
            "corporate_actions_sha256": ca_res.result_sha256,
            "applied_action_ids": list(ca_res.applied_action_ids),
            "partial_policy": "MARK",
            "parent_dataset_version": can_man.dataset_version,
            "aggregation": asdict(agg_1h),
            "partial_bucket_count_actual": partial_actual,
            "content_digest": agg_1h.aggregation_sha256,
            "repair_pipeline_version": REPAIR_PIPELINE_VERSION,
            "aggregation_policy": AGGREGATION_POLICY_ID,
            "source_5m_dataset_id": can_man.dataset_id,
            "source_5m_dataset_version": can_man.dataset_version,
            "source_5m_manifest_sha256": can_man_sha,
            "source_5m_content_digest": (can_man.quality_summary or {}).get("content_digest"),
            "source_5m_row_count": can_man.row_count,
            "superseded_1h_manifest_sha256": old_1h_sha,
            "superseded_1h_row_count": old_1h_rows,
        }
    )

    out_man = research_store.write_partitioned(
        res_1h,
        dataset_id=f"{ds_base}_res_1h",
        dataset_version="v1",
        requested_start_utc=req_start,
        requested_end_utc=req_end,
        duplicate_count=can_man.duplicate_count,
        invalid_count=can_man.invalid_count,
        missing_timestamps_count=can_man.missing_timestamps_count,
        pagination_complete=can_man.pagination_complete,
        quality_summary=q_summary,
        partition_granularity="month",
    )
    out_man_path = research_root / "manifests" / f"{ds_base}_res_1h" / "v1.json"
    verified_out = verify_manifest(str(out_man_path))
    if verified_out.row_count != len(res_1h):
        raise ValueError(f"Output manifest count mismatch for {ds_base}: {verified_out.row_count} != {len(res_1h)}")

    sess_counts: Dict[str, int] = defaultdict(int)
    for c in res_1h:
        sess_counts[c.trading_session] += 1

    return {
        "symbol": sym,
        "year": yr_label,
        "exchange": exch,
        "source_5m_rows": can_man.row_count,
        "source_5m_manifest_sha256": can_man_sha,
        "source_5m_content_digest": (can_man.quality_summary or {}).get("content_digest"),
        "old_1h_rows": old_1h_rows,
        "new_1h_rows": verified_out.row_count,
        "delta_1h_rows": verified_out.row_count - old_1h_rows,
        "partial_buckets": partial_actual,
        "session_counts": dict(sorted(sess_counts.items())),
        "partition_count": len(verified_out.file_paths),
        "manifest_path": str(out_man_path),
        "manifest_sha256": _file_sha256(str(out_man_path)),
        "content_digest": agg_1h.aggregation_sha256,
        "earliest_ts_utc": verified_out.actual_start_utc,
        "latest_ts_utc": verified_out.actual_end_utc,
    }


def rebuild_repaired_1h_dataset(
    *,
    source_dir: str = "pilot_sip_desktop_v1",
    output_dir: str = "pilot_sip_repairs_v1",
    workers: int = 4,
) -> Dict[str, Any]:
    t0 = time.monotonic()
    src_root = os.path.abspath(source_dir)
    out_root = os.path.abspath(output_dir)
    if src_root == out_root:
        raise ValueError("output_dir must be distinct from immutable source_dir")

    jobs = [(src_root, out_root, sym, yr_label) for sym in PILOT_SYMBOLS_20 for yr_label, _, _ in YEAR_CHUNKS]
    chunk_results: List[Dict[str, Any]] = []
    if workers > 1:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_repair_one_chunk, j) for j in jobs]
            for fut in as_completed(futs):
                chunk_results.append(fut.result())
    else:
        for j in jobs:
            chunk_results.append(_repair_one_chunk(j))

    chunk_results.sort(key=lambda r: (r["symbol"], r["year"]))

    by_sym: Dict[str, Dict[str, Any]] = {}
    for sym in PILOT_SYMBOLS_20:
        sym_chunks = [c for c in chunk_results if c["symbol"] == sym]
        by_sym[sym] = {
            "symbol": sym,
            "exchange": sym_chunks[0]["exchange"],
            "source_5m_rows": sum(c["source_5m_rows"] for c in sym_chunks),
            "old_1h_rows": sum(c["old_1h_rows"] for c in sym_chunks),
            "new_1h_rows": sum(c["new_1h_rows"] for c in sym_chunks),
            "delta_1h_rows": sum(c["delta_1h_rows"] for c in sym_chunks),
            "partial_buckets": sum(c["partial_buckets"] for c in sym_chunks),
            "partitions": sum(c["partition_count"] for c in sym_chunks),
            "earliest_ts_utc": min(c["earliest_ts_utc"] for c in sym_chunks if c["earliest_ts_utc"]),
            "latest_ts_utc": max(c["latest_ts_utc"] for c in sym_chunks if c["latest_ts_utc"]),
            "years": {c["year"]: c for c in sym_chunks},
        }

    total_5m = sum(c["source_5m_rows"] for c in chunk_results)
    total_old_1h = sum(c["old_1h_rows"] for c in chunk_results)
    total_new_1h = sum(c["new_1h_rows"] for c in chunk_results)
    total_partial = sum(c["partial_buckets"] for c in chunk_results)
    total_parts = sum(c["partition_count"] for c in chunk_results)

    reports_dir = Path(out_root) / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    cov_json_path = reports_dir / "pilot_1h_repair_coverage.json"
    cov_md_path = reports_dir / "pilot_1h_repair_coverage.md"
    sum_json_path = reports_dir / "pilot_1h_repair_summary.json"

    cov_doc = {
        "repair_pipeline_version": REPAIR_PIPELINE_VERSION,
        "aggregation_policy": AGGREGATION_POLICY_ID,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "source_dir": src_root,
        "output_dir": out_root,
        "symbol_count": len(PILOT_SYMBOLS_20),
        "chunk_count": len(chunk_results),
        "total_source_5m_rows": total_5m,
        "total_old_1h_rows": total_old_1h,
        "total_new_1h_rows": total_new_1h,
        "net_1h_row_delta": total_new_1h - total_old_1h,
        "total_partial_buckets": total_partial,
        "total_partitions": total_parts,
        "symbols": by_sym,
        "chunks": chunk_results,
    }
    cov_json_path.write_text(json.dumps(cov_doc, indent=2, sort_keys=True), encoding="utf-8")

    md_lines = [
        "# Phase 1 Priority 1: Corrected 1-Hour Session-Isolated Research Dataset",
        "",
        f"- **Repair Pipeline Version**: `{REPAIR_PIPELINE_VERSION}`",
        f"- **Aggregation Policy**: `{AGGREGATION_POLICY_ID}`",
        f"- **Immutable Source**: `{src_root}`",
        f"- **Repaired Output**: `{out_root}`",
        f"- **Chunks Verified**: `{len(chunk_results)}/140`",
        f"- **Total Source 5m Rows**: `{total_5m:,d}`",
        f"- **Old 1h Rows**: `{total_old_1h:,d}`",
        f"- **Corrected 1h Rows**: `{total_new_1h:,d}` (`{total_new_1h - total_old_1h:+,d}`)",
        "",
        "| Symbol | Exch | 5m Rows | Old 1h | New 1h | Delta | Partial Buckets | Partitions |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for sym in sorted(by_sym):
        r = by_sym[sym]
        md_lines.append(
            f"| {sym} | {r['exchange']} | {r['source_5m_rows']} | {r['old_1h_rows']} | {r['new_1h_rows']} | {r['delta_1h_rows']:+d} | {r['partial_buckets']} | {r['partitions']} |"
        )
    cov_md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    summary = {
        "repair_pipeline_version": REPAIR_PIPELINE_VERSION,
        "aggregation_policy": AGGREGATION_POLICY_ID,
        "source_dir": src_root,
        "output_dir": out_root,
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "symbols_repaired": len(by_sym),
        "chunks_repaired": len(chunk_results),
        "total_source_5m_rows": total_5m,
        "total_old_1h_rows": total_old_1h,
        "total_new_1h_rows": total_new_1h,
        "net_1h_row_delta": total_new_1h - total_old_1h,
        "total_partial_buckets": total_partial,
        "total_partitions": total_parts,
        "coverage_json": str(cov_json_path),
        "coverage_md": str(cov_md_path),
    }
    sum_json_path.write_text(json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")
    return summary


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Rebuild session-isolated 1h research candles from canonical 5m data.")
    p.add_argument("--source-dir", default="pilot_sip_desktop_v1")
    p.add_argument("--output-dir", default="pilot_sip_repairs_v1")
    p.add_argument("--workers", type=int, default=4)
    args = p.parse_args(argv)
    summary = rebuild_repaired_1h_dataset(source_dir=args.source_dir, output_dir=args.output_dir, workers=args.workers)
    print(json.dumps(summary, indent=2, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

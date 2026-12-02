"""Phase 1 Task 4: canonical v2 rebuild of the pilot cohorts from their hash-verified raw archives (no network).

* Raw input: each chunk's archived provider payload in the ORIGINAL pilot directory, read through
  ``RawProviderArchive`` (SHA-256 verified on read). The original directories are only read.
* Output: a NEW versioned root (``--output-root``), never inside an original pilot directory.
* Semantics: normalization v2 (half-open requested windows, so a chunk-boundary bar belongs to exactly one chunk),
  current session rules, verified calendars.
* Lifecycle-aware segments from security_master_v4: a chunk (symbol, year) is split where the instrument's listing
  period changes exchange (e.g. WMT XNYS -> XNAS on 2025-12-09 NY midnight), so every bar carries the MIC in effect.
* Every source raw row gets a disposition: accepted in exactly one segment, or rejected with a reason
  (``row_dispositions`` in each chunk record).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

UTC = timezone.utc
COHORT_V2_VERSION = "cohort-canonical-v2"
DATASET_VERSION = "v2"


@dataclass(frozen=True)
class Segment:
    chunk_id: str
    year: str
    index: int
    exchange_mic: str
    start_utc: datetime
    end_utc: datetime

    @property
    def dataset_base(self) -> str:
        sym, yr = self.chunk_id.rsplit("_", 1)
        return f"v2_{sym.lower()}_{yr}" + (f"_s{self.index}" if self.index else "")


def listing_periods(master: Any, instrument_id: str) -> List[Tuple[str, datetime, Optional[datetime]]]:
    """[(mic, start, end)] for one instrument, from its verified listing history (half-open, contiguous)."""
    lps = sorted((lp for lp in master.listing_history if lp.instrument_id == instrument_id and lp.source_verified),
                 key=lambda lp: lp.effective_start_utc)
    if not lps:
        raise ValueError(f"{instrument_id}: no verified listing history")
    for a, b in zip(lps, lps[1:]):
        if a.effective_end_utc != b.effective_start_utc:
            raise ValueError(f"{instrument_id}: listing history has a gap or overlap at {a.effective_end_utc}")
    return [(lp.exchange_mic, lp.effective_start_utc, lp.effective_end_utc) for lp in lps]


def plan_segments(symbol: str, periods: Sequence[Tuple[str, datetime, Optional[datetime]]],
                  year_chunks: Sequence[Tuple[str, datetime, datetime]]) -> List[Segment]:
    out: List[Segment] = []
    for yr, ys, ye in year_chunks:
        k = 0
        for mic, ls, le in periods:
            s, e = max(ys, ls), min(ye, le) if le is not None else ye
            if s < e:
                out.append(Segment(f"{symbol}_{yr}", yr, k, mic, s, e))
                k += 1
    # only chunks with several segments carry a suffix; a single segment keeps index 0
    by = Counter(s.chunk_id for s in out)
    return [s if by[s.chunk_id] > 1 else Segment(s.chunk_id, s.year, 0, s.exchange_mic, s.start_utc, s.end_utc) for s in out]


def _rel(p: str) -> str:
    """Repo-relative posix path when possible (outputs may live on another drive)."""
    try:
        return os.path.relpath(p).replace("\\", "/")
    except ValueError:
        return os.path.abspath(p).replace("\\", "/")


def _sha_file(p: str) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def regenerate_symbol(*, source_root: Path, output_root: Path, symbol: str, master: Any,
                      universe_version: str) -> List[Dict[str, Any]]:
    from ..calendars.us_equity import USEquityCalendarAdapter
    from .pilot_sip import YEAR_CHUNKS
    from .quality import NORMALIZATION_SEMANTICS_V2
    from .storage_layers import RawProviderArchive, persist_three_layer_datasets

    sec = next(s for s in master.securities.values() if s.current_ticker == symbol)
    if not sec.source_verified:
        raise PermissionError(f"{symbol}: identity not verified in security_master_v4")
    periods = listing_periods(master, sec.instrument_id)
    segs = plan_segments(symbol, periods, YEAR_CHUNKS)
    src_raw = RawProviderArchive(str(source_root / "raw" / "us_5m_sip"))
    out_raw = RawProviderArchive(str(output_root / "raw" / "us_5m_sip"))
    cals = {m: USEquityCalendarAdapter(calendar_id=m) for m in ("XNAS", "XNYS")}
    records: List[Dict[str, Any]] = []
    for yr, ys, ye in YEAR_CHUNKS:
        chunk_segs = [s for s in segs if s.year == yr]
        rec = src_raw.load_record(symbol=symbol, instrument_id=sec.instrument_id, requested_start_utc=ys, requested_end_utc=ye)
        crec: Dict[str, Any] = {"chunk_id": f"{symbol}_{yr}", "symbol": symbol, "year": yr, "segments": []}
        if rec is None:
            crec["status"] = "SOURCE_RAW_MISSING"
            records.append(crec)
            continue
        bars = src_raw.read_raw_bars(rec.raw_gz_path, rec.raw_sha256)
        pages = (src_raw.read_raw_pages(rec.raw_pages_gz_path, rec.raw_pages_sha256)
                 if rec.raw_pages_gz_path and rec.raw_pages_sha256 else None)
        crec.update(source_raw_sha256=rec.raw_sha256, source_raw_rows=len(bars), source_window=[ys.isoformat(), ye.isoformat()])
        accepted_ts: Counter = Counter()
        for sg in chunk_segs:
            meta = {"endpoint": "/v2/stocks/bars", "provider": "alpaca", "regenerated_from_raw_sha256": rec.raw_sha256,
                    "regenerated_from_raw_path": _rel(rec.raw_gz_path),
                    "source_request_window": [ys.isoformat(), ye.isoformat()], "pagination_complete": rec.pagination_complete,
                    "pages_fetched": rec.pages_fetched, "request_ids": list(rec.request_ids), "page_tokens": list(rec.page_tokens),
                    "response_status": 200}
            done = _verified_existing(output_root, sg.dataset_base)
            if done is not None:                       # resume: a fully written, hash-verified segment is reused
                can_man, res_mans = done
            else:
                raw_rec, q, can_man, res_mans = persist_three_layer_datasets(
                raw_archive=out_raw, canonical_root=str(output_root / "canonical"), research_root=str(output_root / "research"),
                instrument_id=sec.instrument_id, symbol=symbol, exchange=sg.exchange_mic, raw_bars=bars,
                calendar=cals[sg.exchange_mic], requested_start_utc=sg.start_utc, requested_end_utc=sg.end_utc,
                dataset_id=sg.dataset_base, dataset_version=DATASET_VERSION, universe_version=universe_version,
                partial_policy="MARK", request_metadata=meta, raw_pages=pages, require_verified_calendar=True,
                normalization_semantics=NORMALIZATION_SEMANTICS_V2)
            qs = can_man.quality_summary or {}
            man_path = os.path.join(str(output_root / "canonical"), "manifests", can_man.dataset_id, f"{DATASET_VERSION}.json")
            crec["segments"].append({"dataset_base": sg.dataset_base, "index": sg.index, "exchange_mic": sg.exchange_mic,
                                     "window": [sg.start_utc.isoformat(), sg.end_utc.isoformat()],
                                     "rows": can_man.row_count, "rejected_by_reason": qs.get("rejected_by_reason"),
                                     "canonical_manifest": _rel(man_path),
                                     "canonical_manifest_sha256": _sha_file(man_path),
                                     "research_rows": {tf: m.row_count for tf, m in res_mans.items()},
                                     "content_digest": qs.get("content_digest")})
            accepted_ts[sg.index] = can_man.row_count
        # disposition of every source row: accepted in one segment, or rejected (reasons from the segment whose
        # window contains the row; rows outside every segment window are OUT_OF_CHUNK_WINDOW)
        crec["row_dispositions"] = _dispositions(bars, chunk_segs, crec["segments"])
        crec["status"] = "REGENERATED" if crec["row_dispositions"]["reconciled"] else "DISPOSITION_MISMATCH"
        records.append(crec)
    return records


def _verified_existing(output_root: Path, base: str) -> Optional[Tuple[Any, Dict[str, Any]]]:
    from ..storage.manifests import verify_manifest

    can_p = output_root / "canonical" / "manifests" / f"{base}_can_5m" / f"{DATASET_VERSION}.json"
    res_p = {tf: output_root / "research" / "manifests" / f"{base}_res_{tf}" / f"{DATASET_VERSION}.json" for tf in ("5m", "15m", "1h")}
    if not (can_p.is_file() and all(x.is_file() for x in res_p.values())):
        return None
    return verify_manifest(str(can_p)), {tf: verify_manifest(str(x)) for tf, x in res_p.items()}


def _symbol_worker(args: Tuple[str, str, str, str, str]) -> List[Dict[str, Any]]:
    from ..universes.security_master import load_security_master_artifacts

    source_root, output_root, sym, master_dir, uv = args
    master = load_security_master_artifacts(master_dir, verify_hashes=True)
    return regenerate_symbol(source_root=Path(source_root), output_root=Path(output_root), symbol=sym, master=master,
                             universe_version=uv)


def _dispositions(bars: Sequence[Mapping[str, Any]], segs: Sequence[Segment], seg_recs: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Independent count of where each source row must go, reconciled against the persisted segments."""
    inside = Counter()
    outside = 0
    for b in bars:
        t = datetime.fromisoformat(str(b["t"]).replace("Z", "+00:00"))
        hit = [s.index for s in segs if s.start_utc <= t < s.end_utc]
        if hit:
            inside[hit[0]] += 1
        else:
            outside += 1
    seg_detail: List[Dict[str, Any]] = []
    ok = True
    for s, r in zip(segs, seg_recs):
        rej = dict(r.get("rejected_by_reason") or {})
        in_window_rejected = sum(v for k, v in rej.items() if k != "OUT_OF_REQUESTED_WINDOW")
        exp_accept = inside[s.index] - in_window_rejected
        seg_detail.append({"index": s.index, "rows_in_window": inside[s.index], "accepted": r["rows"],
                           "rejected_in_window": {k: v for k, v in rej.items() if k != "OUT_OF_REQUESTED_WINDOW"}})
        ok &= exp_accept == r["rows"]
    accepted = sum(r["rows"] for r in seg_recs)
    rejected = sum(int(d["rows_in_window"]) - int(d["accepted"]) for d in seg_detail)
    return {"source_rows": len(bars), "accepted": accepted, "rejected_in_window": rejected,
            "out_of_chunk_window": outside, "segments": seg_detail,
            "reconciled": ok and accepted + rejected + outside == len(bars)}


def run(*, cohort_id: str, source_root: Path, output_root: Path, master_dir: Path, symbols: Sequence[str],
        resume: bool = False, workers: int = 1) -> Dict[str, Any]:
    from concurrent.futures import ProcessPoolExecutor

    from ..universes.security_master import load_security_master_artifacts

    marker = output_root / ".cohort_v2_in_progress.json"
    if output_root.exists() and any(output_root.iterdir()):
        if not resume:
            raise FileExistsError(f"{output_root} already holds files (never overwritten; pass resume to continue a run)")
        if (output_root / "cohort_v2.json").is_file():
            raise FileExistsError(f"{output_root} is a completed cohort-v2 root")
    output_root.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"cohort_id": cohort_id, "started_utc": datetime.now(UTC).isoformat()}), encoding="utf-8")
    src = source_root.resolve()
    out = output_root.resolve()
    if out == src or src in out.parents:
        raise ValueError("output root must not be inside the original pilot directory")
    master = load_security_master_artifacts(str(master_dir), verify_hashes=True)
    uv = f"phase1-{cohort_id}-v2"
    del master
    records: List[Dict[str, Any]] = []
    jobs = [(str(source_root), str(output_root), sym, str(master_dir), uv) for sym in symbols]
    if workers <= 1:
        for j in jobs:
            records += _symbol_worker(j)
    else:
        with ProcessPoolExecutor(max_workers=workers) as ex:
            for r in ex.map(_symbol_worker, jobs):
                records += r
    summary = {"version": COHORT_V2_VERSION, "cohort": cohort_id, "generated_at_utc": datetime.now(UTC).isoformat(),
               "source_root": str(source_root).replace("\\", "/"), "security_master": str(master_dir).replace("\\", "/"),
               "chunks": len(records), "segments": sum(len(r["segments"]) for r in records),
               "status_counts": dict(Counter(r["status"] for r in records)),
               "source_raw_rows": sum(r.get("source_raw_rows", 0) for r in records),
               "canonical_rows": sum(s["rows"] for r in records for s in r["segments"]),
               "research_rows": {tf: sum(s["research_rows"][tf] for r in records for s in r["segments"]) for tf in ("5m", "15m", "1h")},
               "rejected_in_window": sum(r["row_dispositions"]["rejected_in_window"] for r in records if "row_dispositions" in r),
               "rejected_by_reason": dict(sum((Counter({k: v for k, v in (s["rejected_by_reason"] or {}).items() if k != "OUT_OF_REQUESTED_WINDOW"})
                                               for r in records for s in r["segments"]), Counter())),
               "out_of_chunk_window": sum(r["row_dispositions"]["out_of_chunk_window"] for r in records if "row_dispositions" in r),
               "chunk_records": records}
    (output_root / "reports").mkdir(parents=True, exist_ok=True)
    (output_root / "reports" / "regeneration_summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True, default=str) + "\n",
                                                                     encoding="utf-8")
    (output_root / "cohort_v2.json").write_text(json.dumps({"cohort_id": cohort_id, "symbols": list(symbols),
                                                          "version": COHORT_V2_VERSION}, indent=2) + "\n", encoding="utf-8")
    return summary


def main(argv: Optional[Sequence[str]] = None) -> int:
    from .pilot_sip import PILOT_COHORTS

    ap = argparse.ArgumentParser(description="Canonical v2 rebuild of a pilot cohort from its archived raw data (offline)")
    ap.add_argument("--cohort", required=True, choices=sorted(PILOT_COHORTS))
    ap.add_argument("--source-root", required=True)
    ap.add_argument("--output-root", required=True)
    ap.add_argument("--security-master-dir", required=True)
    ap.add_argument("--resume", action="store_true", help="continue an interrupted run (verified segments are reused)")
    ap.add_argument("--workers", type=int, default=1)
    a = ap.parse_args(argv)
    from .b2_2_reclassify import no_network

    with no_network():
        s = run(cohort_id=a.cohort, source_root=Path(a.source_root), output_root=Path(a.output_root),
                master_dir=Path(a.security_master_dir), symbols=PILOT_COHORTS[a.cohort].symbols,
                resume=a.resume, workers=a.workers)
    print(json.dumps({k: v for k, v in s.items() if k != "chunk_records"}, indent=2, default=str))
    return 0 if s["status_counts"].get("REGENERATED") == s["chunks"] else 2


if __name__ == "__main__":
    raise SystemExit(main())

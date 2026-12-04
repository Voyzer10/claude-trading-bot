"""Phase 1: replay EVERY expected chunk of a pilot dataset and write chunk-level evidence (read-only on the dataset).

For each expected (symbol, chunk) it records, independently:
  * manifest verification: canonical 5m + research 5m/15m/1h manifests exist and every file hash matches;
  * replay: the archived RAW payload is re-run RAW -> quality -> canonical 5m -> 15m/1h under the normalization
    semantics the chunk's manifest recorded and the session rules chosen with --session-rules, and must reproduce
    the recorded quality-report hash and content digests.
Per symbol it also checks cross-chunk uniqueness (5m / 15m / 1h, identical duplicates vs conflicts), that the
stored 15m/1h equal what the de-duplicated 5m series derives, and chart provenance (PNG hash, semantic dataset-
manifest identity, source partitions).

Nothing under --data-root is written. Evidence goes to --output-dir (default under local_market_data/, gitignored),
one JSON per chunk; a re-run reuses evidence whose input fingerprint is unchanged, so an interrupted run resumes.
A chunk without evidence is NOT_VERIFIED, never a pass.

    python -m ml_data.pipeline.replay_all --data-root pilot_sip_desktop_v1 --session-rules legacy-v1
    python -m ml_data.pipeline.replay_all --data-root pilot_sip_cohort2_v1 --session-rules current
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

# v1.1: each dataset is replayed with the asset class it was written with (v1 always used EQUITY, so every ETF chunk
# failed with CANONICAL_HASH_MISMATCH although its data was intact); failed evidence is never reused
REPLAY_TOOL_VERSION = "phase1-replay-all-v1.1"
SESSION_RULE_CHOICES = {"current": "us-equity-sessions-v2-early-close-post17",
                        "legacy-v1": "us-equity-sessions-v1-post20-always"}


def _sha_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for ch in iter(lambda: fh.read(1 << 20), b""):
            h.update(ch)
    return h.hexdigest()


def _expected_grid(data_root: str) -> Tuple[List[str], List[Tuple[str, datetime, datetime]]]:
    """Expected symbols (cohort marker, else coverage report) x the pilot's chunk windows."""
    from .pilot_sip import YEAR_CHUNKS

    marker = os.path.join(data_root, "pilot_cohort.json")
    if os.path.isfile(marker):
        with open(marker, encoding="utf-8") as fh:
            syms = list(json.load(fh)["symbols"])
    else:
        cov = os.path.join(data_root, "reports", "pilot_sip_2020_2026_coverage.json")
        if not os.path.isfile(cov):
            raise FileNotFoundError(f"{data_root}: neither a cohort marker nor a coverage report names the symbols")
        with open(cov, encoding="utf-8") as fh:
            syms = [r["symbol"] for r in json.load(fh)["instruments"]]
    return sorted(syms), list(YEAR_CHUNKS)


def manifest_asset_class(instrument_ids: Sequence[str], file_paths: Sequence[str]) -> str:
    """Asset class a canonical dataset was written with. Two independent records must agree: the instrument id prefix
    (``{market}:{exchange}:{asset_class}:{symbol}#...``) and the ``asset_class=`` segment of every partition path.
    Raises on a malformed id, an unknown value, a missing partition segment or any disagreement (never a default)."""
    from ..instruments.enums import AssetClass

    if len(instrument_ids) != 1:
        raise ValueError(f"expected exactly one instrument id, got {list(instrument_ids)!r}")
    parts = str(instrument_ids[0]).split("#")[0].split(":")
    if len(parts) != 4:
        raise ValueError(f"instrument id prefix is not market:exchange:asset_class:symbol: {instrument_ids[0]!r}")
    ac = AssetClass(parts[2]).value
    for fp in file_paths:
        segs = [s.split("=", 1)[1] for s in str(fp).replace("\\", "/").split("/") if s.startswith("asset_class=")]
        if segs != [ac]:
            raise ValueError(f"partition {fp!r}: asset_class {segs} disagrees with instrument id asset class {ac}")
    return ac


def _calendar(exchange: str, rules_version: str) -> Any:
    from ..calendars.us_equity import USEquityCalendarAdapter
    from ..us.config import with_session_rules

    base = USEquityCalendarAdapter(calendar_id=exchange)
    return USEquityCalendarAdapter(calendar=with_session_rules(base.inner, rules_version), calendar_id=exchange)


def _manifest_paths(data_root: str, sym: str, label: str, base: Optional[str] = None, version: str = "v1") -> Dict[str, str]:
    b = base or f"pilot_{sym.lower()}_{label}"
    out = {"can_5m": os.path.join(data_root, "canonical", "manifests", f"{b}_can_5m", f"{version}.json")}
    for tf in ("5m", "15m", "1h"):
        out[f"res_{tf}"] = os.path.join(data_root, "research", "manifests", f"{b}_res_{tf}", f"{version}.json")
    return out


def _v2_layout(data_root: str) -> Optional[Dict[str, List[Tuple[str, List[Tuple[str, str, str]]]]]]:
    """Canonical-v2 cohorts (``cohort_v2``): symbol -> [(chunk label, [(dataset base, start, end) per segment])].

    A ``final55_download`` root (no ``cohort_v2.json``; latest ``reports/download_status.*.json``) gives the same layout
    from its canonical segments; raw-only segments (no verified calendar) have no canonical output and are skipped."""
    marker = os.path.join(data_root, "cohort_v2.json")
    if not os.path.isfile(marker):
        import glob

        sts = sorted(glob.glob(os.path.join(data_root, "reports", "download_status.*.json")))
        if not sts:
            return None
        with open(sts[-1], encoding="utf-8") as fh:
            st = json.load(fh)
        grouped: Dict[str, Dict[str, List[Tuple[str, str, str]]]] = {}
        for r in st["results"]:
            if not r.get("canonical"):
                continue
            year = r["segment"].split("_")[2]
            grouped.setdefault(r["symbol"], {}).setdefault(year, []).append((r["segment"], r["window"][0], r["window"][1]))
        return {sym: [(y, sorted(v, key=lambda x: x[1])) for y, v in sorted(ys.items())] for sym, ys in grouped.items()}
    with open(os.path.join(data_root, "reports", "regeneration_summary.json"), encoding="utf-8") as fh:
        summ = json.load(fh)
    out: Dict[str, List[Tuple[str, List[Tuple[str, str, str]]]]] = {}
    for r in summ["chunk_records"]:
        out.setdefault(r["symbol"], []).append(
            (r["year"], [(sg["dataset_base"], sg["window"][0], sg["window"][1]) for sg in r["segments"]]))
    return out


def replay_one_chunk(data_root: str, sym: str, label: str, start: datetime, end: datetime, rules_version: str,
                     evidence_path: str, force: bool, base: Optional[str] = None, version: str = "v1") -> Dict[str, Any]:
    """Evidence for one chunk (or one exchange segment of a v2 chunk); reused when its input fingerprint is unchanged."""
    from ..storage.manifests import verify_manifest
    from .corporate_actions import AdjustmentMode
    from .storage_layers import RawProviderArchive, replay_dataset

    paths = _manifest_paths(data_root, sym, label, base, version)
    ev: Dict[str, Any] = {"symbol": sym, "chunk": label, "requested_start_utc": start.isoformat(),
                          "requested_end_utc": end.isoformat(), "session_rules_version": rules_version,
                          "tool_version": REPLAY_TOOL_VERSION, "manifest": "NOT_VERIFIED", "replay": "NOT_VERIFIED",
                          "manifest_detail": "", "replay_detail": ""}
    missing = [k for k, p in paths.items() if not os.path.isfile(p)]
    if missing:
        ev["manifest_detail"] = ev["replay_detail"] = f"MANIFEST_MISSING:{','.join(missing)}"
        return ev
    with open(paths["can_5m"], encoding="utf-8") as fh:
        can_doc = json.load(fh)
    iid = (can_doc.get("instrument_ids") or [""])[0]
    archive = RawProviderArchive(os.path.join(data_root, "raw", "us_5m_sip"))
    raw_rec = archive.load_record(symbol=sym, instrument_id=iid, requested_start_utc=start, requested_end_utc=end)
    # the fingerprint covers every byte the evidence depends on (manifests, every partition they list, raw payload
    # and pages), so evidence is reused only when nothing it was computed from has changed
    fp_parts = [REPLAY_TOOL_VERSION, rules_version] + [_sha_file(paths[k]) for k in sorted(paths)]
    for k in sorted(paths):
        with open(paths[k], encoding="utf-8") as fh:
            for fp in sorted(json.load(fh).get("file_paths") or ()):
                fp_parts.append(_sha_file(fp) if os.path.isfile(fp) else f"MISSING:{fp}")
    if raw_rec is not None:
        fp_parts.append(_sha_file(raw_rec.meta_path))
        for rp in (raw_rec.raw_gz_path, raw_rec.raw_pages_gz_path):
            if rp:
                fp_parts.append(_sha_file(rp) if os.path.isfile(rp) else f"MISSING:{rp}")
    else:
        fp_parts.append("NO_RAW")
    ev["input_fingerprint"] = hashlib.sha256("|".join(fp_parts).encode("utf-8")).hexdigest()
    if not force and os.path.isfile(evidence_path):
        with open(evidence_path, encoding="utf-8") as fh:
            old = json.load(fh)
        if old.get("input_fingerprint") == ev["input_fingerprint"] and old.get("replay") == "VERIFIED":
            old["reused"] = True
            return old

    t0 = time.monotonic()
    try:
        can_man = verify_manifest(paths["can_5m"])
        res = {tf: verify_manifest(paths[f"res_{tf}"]) for tf in ("5m", "15m", "1h")}
        ev["manifest"] = "VERIFIED"
    except Exception as exc:  # noqa: BLE001
        ev["manifest"], ev["manifest_detail"] = "FAILED", str(exc)[:400]
        ev["replay_detail"] = "MANIFEST_FAILED"
        return ev
    qs = can_man.quality_summary or {}
    ev.update({"row_count": can_man.row_count, "exchange": qs.get("exchange_membership"),
               "normalization_semantics_recorded": qs.get("normalization_semantics") or "norm-v1-inclusive-window (legacy, unrecorded)",
               "session_rules_recorded": qs.get("session_rules_version") or "unrecorded (legacy)",
               "calendar_versions": list(can_man.calendar_versions)})
    if raw_rec is None:
        ev["replay_detail"] = "RAW_RECORD_NOT_FOUND"
        return ev
    try:
        asset_class = manifest_asset_class(can_man.instrument_ids, can_man.file_paths)
        rep = replay_dataset(
            raw_archive=archive, raw_record=raw_rec, exchange=str(qs.get("exchange_membership")),
            asset_class=asset_class, expected_historical_tickers=(sym,),
            calendar=_calendar(str(qs.get("exchange_membership")), rules_version),
            expected_manifest=can_man, feed="sip", adjustment_mode=AdjustmentMode.RAW, research_manifests=res,
            partial_policy="MARK", manifest_path=paths["can_5m"], require_verified_calendar=True,
        )
        ev["replay"] = "VERIFIED" if rep.reproducible else "FAILED"
        ev["replay_detail"] = "MATCH" if rep.reproducible else str(rep.details)[:600]
        ev["stage_checks"] = list(rep.stage_checks)
        ev["raw_sha256"] = raw_rec.raw_sha256
    except Exception as exc:  # noqa: BLE001
        ev["replay"], ev["replay_detail"] = "FAILED", f"REPLAY_ERROR: {str(exc)[:500]}"
    ev["seconds"] = round(time.monotonic() - t0, 2)
    return ev


def symbol_cross_checks(data_root: str, sym: str, labels: Sequence[str],
                        segments: Optional[Sequence[Tuple[str, Optional[str], str]]] = None) -> Dict[str, Any]:
    """Cross-chunk uniqueness, derived-vs-5m consistency, chart provenance for one symbol."""
    from ..charts.snapshot import dataset_manifest_identity
    from ..storage.manifests import verify_manifest
    from ..storage.parquet import read_candles_parquet
    from .storage_layers import aggregate_context_bars, merge_chunk_candles

    out: Dict[str, Any] = {"symbol": sym}
    series: Dict[str, List[Tuple[str, list]]] = {"can_5m": [], "res_15m": [], "res_1h": []}
    unreadable: List[str] = []
    exch = None
    units = list(segments) if segments is not None else [(lbl, None, "v1") for lbl in labels]
    for lbl, base, version in units:
        paths = _manifest_paths(data_root, sym, lbl, base, version)
        for k in series:
            if not os.path.isfile(paths[k]):
                continue
            try:
                # only hash-verified files are read: a corrupted partition is evidence, not a crash
                man = verify_manifest(paths[k])
                exch = exch or (man.quality_summary or {}).get("exchange_membership")
                series[k].append((lbl, [c for fp in man.file_paths for c in read_candles_parquet(fp)]))
            except Exception as exc:  # noqa: BLE001
                unreadable.append(f"{k}:{lbl}:{str(exc)[:160]}")
    out["unverifiable_inputs"] = unreadable
    merged: Dict[str, Any] = {}
    for k, per in series.items():
        m, rep = merge_chunk_candles(per, conflict_policy="QUARANTINE")
        merged[k] = m
        out[k] = {"input_rows": rep.input_rows, "unique_rows": rep.output_rows,
                  "identical_duplicates": rep.identical_duplicates_removed, "conflicting_keys": rep.conflicting_keys,
                  "duplicate_keys": [d["timestamp_start_utc"] for d in rep.duplicate_keys][:50],
                  "conflicts": [c["timestamp_start_utc"] for c in rep.conflicts][:50]}
    # stored derived bars vs bars derived from the de-duplicated 5m series
    if exch and merged.get("can_5m"):
        cal = _calendar(exch, SESSION_RULE_CHOICES["current"])
        for tf in ("15m", "1h"):
            derived, _ = aggregate_context_bars(merged["can_5m"], target_timeframe=tf, calendar=cal, partial_policy="MARK")
            sig = lambda c: (c.open, c.high, c.low, c.close, c.volume, c.trading_session)  # noqa: E731
            d_map = {c.timestamp_start_utc: sig(c) for c in derived}
            # stored keys incl. quarantined conflicts: every stored record compared
            s_recs = [c for _, cs in series[f"res_{tf}"] for c in cs]
            s_keys = {c.timestamp_start_utc for c in s_recs}
            mism = sum(1 for c in s_recs if d_map.get(c.timestamp_start_utc) != sig(c))
            out[f"derived_{tf}_vs_dedup_5m"] = {"derived_unique": len(d_map), "stored_records": len(s_recs),
                                                "stored_unique_keys": len(s_keys),
                                                "only_derived": len(set(d_map) - s_keys), "only_stored": len(s_keys - set(d_map)),
                                                "stored_records_differing_from_derivation": mism}
    # chart provenance
    charts = sorted(glob.glob(os.path.join(data_root, "charts", sym, "*.manifest.json")))
    ch: Dict[str, Any] = {"charts": len(charts), "ok": 0, "issues": []}
    for mp in charts:
        with open(mp, encoding="utf-8") as fh:
            cm = json.load(fh)
        png = os.path.join(os.path.dirname(mp), cm["image_path"])
        dm_path = os.path.join(data_root, "canonical", "manifests", cm["dataset_id"], f"{cm.get('dataset_version', 'v1')}.json")
        issues = []
        if not os.path.isfile(png) or _sha_file(png) != cm.get("image_sha256"):
            issues.append("PNG_SHA_MISMATCH")
        try:
            man_sha, parts = dataset_manifest_identity(verify_manifest(dm_path))
            if man_sha != cm.get("dataset_manifest_sha256"):
                issues.append("DATASET_MANIFEST_IDENTITY_MISMATCH")
            if not set(cm.get("source_file_sha256s") or ()) <= set(parts):
                issues.append("SOURCE_PARTITIONS_NOT_IN_MANIFEST")
            if not cm.get("source_file_sha256s"):
                issues.append("NO_SOURCE_PARTITIONS")
        except Exception as exc:  # noqa: BLE001
            issues.append(f"DATASET_MANIFEST_UNVERIFIABLE:{str(exc)[:200]}")
        if issues:
            ch["issues"].append({"chart": os.path.basename(mp), "issues": issues})
        else:
            ch["ok"] += 1
    ch["status"] = "VERIFIED" if charts and ch["ok"] == len(charts) else ("FAILED" if ch["issues"] else "NOT_VERIFIED")
    out["chart"] = ch
    return out


def _v2_symbol_job(data_root: str, sym: str, chunks: Sequence[Tuple[str, Sequence[Tuple[str, str, str]]]], rules_version: str,
                   out_dir: str, force: bool, cross: bool) -> Dict[str, Any]:
    """A v2 chunk is VERIFIED only when every exchange segment's manifest and replay are."""
    evs = []
    seg_units: List[Tuple[str, Optional[str], str]] = []
    for label, segs in chunks:
        seg_evs = []
        for base, s_iso, e_iso in segs:
            ev_path = os.path.join(out_dir, "chunks", f"{base}.json")
            ev = replay_one_chunk(data_root, sym, label, datetime.fromisoformat(s_iso), datetime.fromisoformat(e_iso),
                                  rules_version, ev_path, force, base=base, version="v2")
            if not ev.get("reused"):
                tmp = ev_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(ev, fh, indent=2, sort_keys=True, default=str)
                os.replace(tmp, ev_path)
            seg_evs.append({**ev, "dataset_base": base})
            seg_units.append((label, base, "v2"))

        def agg(k: str) -> str:
            if seg_evs and all(e[k] == "VERIFIED" for e in seg_evs):
                return "VERIFIED"
            return "FAILED" if any(e[k] == "FAILED" for e in seg_evs) else "NOT_VERIFIED"

        evs.append({"symbol": sym, "chunk": label, "manifest": agg("manifest"), "replay": agg("replay"),
                    "segments": len(seg_evs), "row_count": sum(int(e.get("row_count") or 0) for e in seg_evs),
                    "manifest_detail": "; ".join(e["manifest_detail"] for e in seg_evs if e.get("manifest_detail")),
                    "replay_detail": "; ".join(f"{e['dataset_base']}:{e['replay_detail']}" for e in seg_evs),
                    "normalization_semantics_recorded": sorted({str(e.get("normalization_semantics_recorded")) for e in seg_evs}),
                    "session_rules_recorded": sorted({str(e.get("session_rules_recorded")) for e in seg_evs}),
                    "exchanges": [e.get("exchange") for e in seg_evs], "segment_evidence": seg_evs})
    return {"symbol": sym, "chunks": evs,
            "cross": symbol_cross_checks(data_root, sym, [], segments=seg_units) if cross else None}


def _symbol_job(data_root: str, sym: str, chunks: Sequence[Tuple[str, str, str]], rules_version: str,
                out_dir: str, force: bool, cross: bool) -> Dict[str, Any]:
    evs = []
    for label, s_iso, e_iso in chunks:
        ev_path = os.path.join(out_dir, "chunks", f"{sym}_{label}.json")
        ev = replay_one_chunk(data_root, sym, label, datetime.fromisoformat(s_iso), datetime.fromisoformat(e_iso),
                              rules_version, ev_path, force)
        if not ev.get("reused"):
            tmp = ev_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(ev, fh, indent=2, sort_keys=True, default=str)
            os.replace(tmp, ev_path)
        evs.append(ev)
    return {"symbol": sym, "chunks": evs,
            "cross": symbol_cross_checks(data_root, sym, [c[0] for c in chunks]) if cross else None}


def replay_all(data_root: str, output_dir: str, *, session_rules: str, symbols: Optional[Sequence[str]] = None,
               chunk_labels: Optional[Sequence[str]] = None, force: bool = False, workers: int = 1,
               cross_checks: bool = True, log=print) -> Dict[str, Any]:
    from .pilot_sip import summarize_chunk_verification

    data_root = os.path.abspath(data_root)
    output_dir = os.path.abspath(output_dir)
    if os.path.commonpath([data_root, output_dir]) == data_root:
        raise ValueError("--output-dir must be outside --data-root: the dataset being verified is never written")
    if session_rules not in SESSION_RULE_CHOICES:
        raise ValueError(f"--session-rules must be one of {sorted(SESSION_RULE_CHOICES)}")
    rules_version = SESSION_RULE_CHOICES[session_rules]
    v2 = _v2_layout(data_root)
    if v2 is not None:
        all_syms = sorted(v2)
        labels = sorted({lbl for chs in v2.values() for lbl, _ in chs})
        chunks = [(lbl, "", "") for lbl in labels if not chunk_labels or lbl in chunk_labels]
        grid = [(lbl, None, None) for lbl in labels]
    else:
        all_syms, grid = _expected_grid(data_root)
        chunks = [(lbl, s.isoformat(), e.isoformat()) for lbl, s, e in grid if not chunk_labels or lbl in chunk_labels]
    syms = [s for s in all_syms if not symbols or s in symbols]

    def job_args(s: str) -> Any:
        if v2 is None:
            return _symbol_job, chunks
        return _v2_symbol_job, [(lbl, segs) for lbl, segs in v2[s] if not chunk_labels or lbl in chunk_labels]
    os.makedirs(os.path.join(output_dir, "chunks"), exist_ok=True)
    t0 = time.monotonic()
    log(f"[replay-all] data_root={data_root} rules={rules_version} symbols={len(syms)} chunks/symbol={len(chunks)} "
        f"expected={len(syms) * len(chunks)} workers={workers} out={output_dir}")
    results: List[Dict[str, Any]] = []

    def _done(r: Dict[str, Any]) -> None:
        results.append(r)
        ok = sum(1 for e in r["chunks"] if e["replay"] == "VERIFIED")
        log(f"[replay-all] {r['symbol']}: replay {ok}/{len(r['chunks'])} "
            f"{[e['chunk'] + ':' + e['replay'] for e in r['chunks'] if e['replay'] != 'VERIFIED']} "
            f"elapsed={time.monotonic() - t0:.0f}s")

    if int(workers) <= 1:
        for s in syms:
            fn, ch = job_args(s)
            _done(fn(data_root, s, ch, rules_version, output_dir, force, cross_checks))
    else:
        with ProcessPoolExecutor(max_workers=int(workers)) as pool:
            futs = [pool.submit(job_args(s)[0], data_root, s, job_args(s)[1], rules_version, output_dir, force, cross_checks)
                    for s in syms]
            for f in as_completed(futs):
                _done(f.result())
    results.sort(key=lambda r: r["symbol"])
    recs = [e for r in results for e in r["chunks"]]
    exp_by = ({s: [lbl for lbl, _ in v2[s] if not chunk_labels or lbl in chunk_labels] for s in syms}
              if v2 is not None else None)
    ver = summarize_chunk_verification(recs, syms, [c[0] for c in chunks], expected_by_symbol=exp_by)
    complete_grid = len(syms) == len(all_syms) and len(chunks) == len(grid)
    cross: Dict[str, Any] = {r["symbol"]: r["cross"] for r in results if r["cross"] is not None}
    summary: Dict[str, Any] = {
        "tool_version": REPLAY_TOOL_VERSION, "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "data_root": data_root, "session_rules": rules_version, "scope_is_full_expected_grid": complete_grid,
        "symbols": syms, "chunk_labels": [c[0] for c in chunks], "elapsed_seconds": round(time.monotonic() - t0, 1),
        **{k: v for k, v in ver.items() if k != "chunks"},
        "chunk_evidence": [{k: e.get(k) for k in ("symbol", "chunk", "manifest", "replay", "manifest_detail",
                                                    "replay_detail", "normalization_semantics_recorded",
                                                    "session_rules_recorded", "row_count")} for e in recs],
        "cross_checks": cross,
    }
    all_pass = (complete_grid and ver["replay_verified_chunks"] == ver["expected_chunks"] ==
                ver["manifest_verified_chunks"])
    summary["verdict"] = "ALL_CHUNKS_REPLAY_VERIFIED" if all_pass else "NOT_ALL_CHUNKS_VERIFIED"
    with open(os.path.join(output_dir, "replay_summary.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2, sort_keys=True, default=str)
    md = [f"# Replay-all: `{data_root}`", "",
          f"- Session rules: `{rules_version}` | tool `{REPLAY_TOOL_VERSION}` | full expected grid: `{complete_grid}`",
          f"- Manifest chunks: {ver['manifest_verified_chunks']}/{ver['expected_chunks']} verified, "
          f"{ver['manifest_failed_chunks']} failed, {ver['manifest_unverified_chunks']} not verified",
          f"- Replay chunks: {ver['replay_verified_chunks']}/{ver['expected_chunks']} verified, "
          f"{ver['replay_failed_chunks']} failed, {ver['replay_unverified_chunks']} not verified",
          f"- Verdict: **{summary['verdict']}**", "",
          "| Symbol | Manifest | Replay | 5m dup / conflict | 15m dup / conflict | 1h dup / conflict | Chart |",
          "|---|---|---|---|---|---|---|"]
    for s in syms:
        sv = ver["symbol_verification"][s]
        cx = cross.get(s) or {}
        f = lambda k: f"{cx[k]['identical_duplicates']} / {cx[k]['conflicting_keys']}" if k in cx else "n/a"  # noqa: E731
        md.append(f"| {s} | {sv['manifest_status']} ({sv['manifest_verified_chunks']}/{sv['expected_chunks']}) | "
                  f"{sv['replay_status']} ({sv['replay_verified_chunks']}/{sv['expected_chunks']}) | {f('can_5m')} | "
                  f"{f('res_15m')} | {f('res_1h')} | {(cx.get('chart') or {}).get('status', 'n/a')} |")
    failed = [e for e in recs if e["replay"] != "VERIFIED" or e["manifest"] != "VERIFIED"]
    if failed:
        md += ["", "## Chunks not verified", "", "| Symbol | Chunk | Manifest | Replay | Detail |", "|---|---|---|---|---|"]
        md += [f"| {e['symbol']} | {e['chunk']} | {e['manifest']} | {e['replay']} | "
               f"{(e.get('replay_detail') or e.get('manifest_detail') or '')[:160]} |" for e in failed]
    with open(os.path.join(output_dir, "replay_summary.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(md) + "\n")
    log(f"[replay-all][DONE] verdict={summary['verdict']} replay={ver['replay_verified_chunks']}/{ver['expected_chunks']} "
        f"manifest={ver['manifest_verified_chunks']}/{ver['expected_chunks']} elapsed={summary['elapsed_seconds']}s")
    return summary


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Replay every expected chunk of a pilot dataset (read-only)")
    ap.add_argument("--data-root", required=True)
    ap.add_argument("--session-rules", required=True, choices=sorted(SESSION_RULE_CHOICES),
                    help="current = v2 (post-market ends 17:00 ET on early-close days); legacy-v1 = the rules before "
                         "commit 1b6ba89 (20:00 ET always). Choose explicitly: the result depends on it.")
    ap.add_argument("--output-dir", default=None)
    ap.add_argument("--symbols", nargs="*", default=None)
    ap.add_argument("--chunks", nargs="*", default=None, help="chunk labels, e.g. 2020 2026")
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--force", action="store_true", help="ignore reusable evidence")
    ap.add_argument("--no-cross-checks", action="store_true")
    a = ap.parse_args(argv)
    out = a.output_dir or os.path.join("local_market_data", "phase1_replay_v1",
                                       f"{os.path.basename(os.path.abspath(a.data_root))}__{a.session_rules}")
    s = replay_all(a.data_root, out, session_rules=a.session_rules, symbols=a.symbols, chunk_labels=a.chunks,
                   force=a.force, workers=a.workers, cross_checks=not a.no_cross_checks,
                   log=lambda m: print(m, flush=True))
    return 0 if s["verdict"] == "ALL_CHUNKS_REPLAY_VERIFIED" else 1


if __name__ == "__main__":
    sys.exit(main())

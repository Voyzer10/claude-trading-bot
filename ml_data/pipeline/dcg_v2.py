"""Phase 1 Task 6: dataset completeness + sample accounting for the canonical v2 cohorts (offline).

* Gap classifications: Cohort 2 = ``cohort2_classification_final_v1`` (B2.2-B2.5 rules). Cohort 1 = its archived
  classification with the approved B2.2/D2 correction applied: WMT 2023-01-24 09:35 ET is UNRESOLVED, because the cited
  SEC Release 34-104934 names no security (same rule as MCD in Cohort 2). The correction is written to a new file;
  the original is untouched.
* Samples: every REGULAR 5m bar of the v2 dataset, evaluated by ``training_gate.validate_training_readiness`` (1h
  lookback, 15m label horizon, verified calendars, verified identities from security_master_v4), per instrument and
  exchange period with context continuous across year chunks (the legacy per-chunk evaluation excluded the first 11
  bars of every year for lack of context that exists in the previous chunk).
* Coverage: expected regular bars (verified calendar, from the listing start) = present + classified missing.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

UTC = timezone.utc
DCG_V2_VERSION = "dcg-v2-continuous-context"
WMT_CORRECTION = {"symbol": "WMT", "timestamp_start_utc": "2023-01-24T14:35:00+00:00", "from": "VERIFIED_SYMBOL_SPECIFIC_HALT",
                  "to": "UNRESOLVED", "correction": "B2.2/D2",
                  "reason": "The cited SEC Release 34-104934 (NYSE opening-auction failure, 2,800+ securities) names no "
                            "security; no per-symbol halt record for WMT is archived. Zero SIP prints in the window "
                            "do not establish a symbol halt (same rule as MCD 2023-01-24 in Cohort 2)."}
HALT_CLASSES = ("VERIFIED_MARKET_WIDE_HALT", "VERIFIED_SYMBOL_SPECIFIC_HALT")


def _sha_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def cohort1_classification_v2(src_detailed: Path, out_dir: Path) -> Dict[str, Any]:
    if out_dir.exists() and any(out_dir.iterdir()):
        raise FileExistsError(f"{out_dir} already holds files")
    raw = src_detailed.read_bytes()
    recs = json.loads(raw)["records"]
    hit = [r for r in recs if r["symbol"] == WMT_CORRECTION["symbol"] and r["timestamp_start_utc"] == WMT_CORRECTION["timestamp_start_utc"]]
    if len(hit) != 1 or hit[0]["classification"] != WMT_CORRECTION["from"]:
        raise ValueError("WMT 2023-01-24 record not found in its expected original state")
    out = []
    for r in recs:
        if r is hit[0]:
            r = {**r, "classification": "UNRESOLVED", "correction": WMT_CORRECTION,
                 "previous_evidence_details": r.get("evidence_details"), "evidence_details": {"reason": WMT_CORRECTION["reason"]}}
        out.append({**r, "rule_basis": r.get("rule_basis") or "COHORT1_ARCHIVED_CLASSIFICATION"})
    doc = {"version": "cohort1-classification-v2", "source": str(src_detailed).replace("\\", "/"), "source_sha256": _sha_bytes(raw),
           "corrections": [WMT_CORRECTION], "total": len(out), "counts": dict(Counter(r["classification"] for r in out)),
           "records": out}
    out_dir.mkdir(parents=True)
    data = (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
    (out_dir / "gap_classification_detailed.v2.json").write_bytes(data)
    return {"path": str(out_dir / "gap_classification_detailed.v2.json"), "sha256": _sha_bytes(data), "counts": doc["counts"]}


def _load_manifested(manifest_path: Path) -> Tuple[Any, List[Any]]:
    from ..storage.manifests import verify_manifest
    from ..storage.parquet import read_candles_parquet

    man = verify_manifest(str(manifest_path))
    candles = [c for fp in man.file_paths for c in read_candles_parquet(fp)]
    if len(candles) != man.row_count:
        raise ValueError(f"{manifest_path}: {len(candles)} rows != manifest {man.row_count}")
    return man, candles


def cohort_segments(root: Path) -> Dict[str, List[Dict[str, Any]]]:
    """symbol -> canonical segments ({dataset_base, exchange_mic}) of a cohort_v2 root or a final55_download root."""
    summ = root / "reports" / "regeneration_summary.json"
    out: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    if summ.is_file():
        for r in json.loads(summ.read_text(encoding="utf-8"))["chunk_records"]:
            out[r["symbol"]] += [{"dataset_base": s["dataset_base"], "exchange_mic": s["exchange_mic"]} for s in r["segments"]]
        return dict(out)
    sts = sorted((root / "reports").glob("download_status.*.json"))
    if not sts:
        raise FileNotFoundError(f"{root}: no regeneration_summary.json or download_status")
    for r in json.loads(sts[-1].read_text(encoding="utf-8"))["results"]:
        if r.get("canonical"):
            out[r["symbol"]].append({"dataset_base": r["segment"], "exchange_mic": r["exchange_mic"]})
    return dict(out)


def etf_security(master_dir: Path, sym: str, instrument_id: str) -> Any:
    """Proxy security for a VERIFIED ETF of the separate ETF registry (never part of the common-stock master)."""
    from types import SimpleNamespace

    reg = json.loads((master_dir.parent / "etf_benchmark_registry.json").read_text(encoding="utf-8"))["records"]
    r = next((x for x in reg if x["symbol"] == sym), None)
    if r is None or r["adjudication_status"] != "VERIFIED":
        raise PermissionError(f"{sym}: ETF identity not verified")
    return SimpleNamespace(instrument_id=instrument_id, current_ticker=sym, exchange_mic=r["listing_mic"],
                           listing_effective_utc=datetime(2019, 12, 31, tzinfo=UTC), delisting_effective_utc=None,
                           source_verified=True)


def run(*, cohort_root: Path, classification: Path, master_dir: Path, symbols: Sequence[str], output_dir: Path) -> Dict[str, Any]:
    from ..calendars.us_equity import USEquityCalendarAdapter
    from ..universes.security_master import load_security_master_artifacts
    from .training_gate import validate_training_readiness

    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError(f"{output_dir} already holds files")
    master = load_security_master_artifacts(str(master_dir), verify_hashes=True)
    by_t = {s.current_ticker: s for s in master.securities.values()}
    cls_raw = classification.read_bytes()
    recs = json.loads(cls_raw)["records"]
    win: Dict[str, Dict[str, List[Tuple[datetime, datetime]]]] = defaultdict(lambda: {"pg": [], "vh": [], "ug": []})
    missing_by: Dict[str, Counter] = defaultdict(Counter)
    for r in recs:
        w = (datetime.fromisoformat(r["timestamp_start_utc"]), datetime.fromisoformat(r["timestamp_end_utc"]))
        k = {"PROVIDER_DATA_GAP": "pg", "UNRESOLVED": "ug", "CONFLICTING_SOURCE_DATA": "ug"}.get(r["classification"],
                                                                                              "vh" if r["classification"] in HALT_CLASSES else None)
        if k:
            win[r["symbol"]][k].append(w)
        missing_by[r["symbol"]][r["classification"]] += 1
    seg_map = cohort_segments(cohort_root)
    cals = {m: USEquityCalendarAdapter(calendar_id=m) for m in ("XNAS", "XNYS")}
    per_symbol: Dict[str, Any] = {}
    tot = Counter()
    reasons = Counter()
    seen_samples = set()
    dup_samples = 0
    for sym in symbols:
        segs = seg_map[sym]
        if sym in by_t:
            sec = by_t[sym]
        else:
            iid = json.loads((cohort_root / "canonical" / "manifests" / f"{segs[0]['dataset_base']}_can_5m" / "v2.json")
                             .read_text(encoding="utf-8"))["instrument_ids"][0]
            sec = etf_security(master_dir, sym, iid)
        if not sec.source_verified:
            raise PermissionError(f"{sym}: identity not verified")
        by_mic: Dict[str, Dict[str, List[Any]]] = defaultdict(lambda: {"5m": [], "15m": [], "1h": [], "manifests": []})
        for s in segs:
            base = s["dataset_base"]
            can_p = cohort_root / "canonical" / "manifests" / f"{base}_can_5m" / "v2.json"
            _, c5 = _load_manifested(can_p)
            _, c15 = _load_manifested(cohort_root / "research" / "manifests" / f"{base}_res_15m" / "v2.json")
            _, c1h = _load_manifested(cohort_root / "research" / "manifests" / f"{base}_res_1h" / "v2.json")
            g = by_mic[s["exchange_mic"]]
            g["5m"] += c5
            g["15m"] += c15
            g["1h"] += c1h
            g["manifests"].append(str(can_p))
        sym_c = Counter()
        sym_r = Counter()
        for mic, g in sorted(by_mic.items()):
            sec_m = replace(sec, exchange_mic=mic) if hasattr(sec, "__dataclass_fields__") else type(sec)(**{**vars(sec), "exchange_mic": mic})
            rep = validate_training_readiness(
                [c for c in g["5m"] if c.trading_session == "REGULAR"], security=sec_m, calendar=cals[mic],
                candles_15m=[c for c in g["15m"] if c.trading_session == "REGULAR"],
                candles_1h=[c for c in g["1h"] if c.trading_session == "REGULAR"],
                provider_gap_windows=win[sym]["pg"], verified_halt_windows=win[sym]["vh"], unresolved_gap_windows=win[sym]["ug"],
                canonical_manifest_paths=g["manifests"], allow_declared_scope_lifecycle=False, require_context_timeframes=True)
            for rr in rep.records:
                key = (rr.instrument_id, rr.candle_start_utc)
                if key in seen_samples:
                    dup_samples += 1
                seen_samples.add(key)
            sym_c.update({"candidates": rep.candidate_samples, "eligible": rep.eligible_samples,
                          "excluded": rep.excluded_samples, "blocked": rep.blocked_samples})
            sym_r.update(rep.exclusion_reason_counts)
        per_symbol[sym] = {"samples": dict(sym_c), "reasons": dict(sym_r), "exchange_periods": sorted(by_mic),
                           "missing_regular_bars_by_class": dict(missing_by[sym])}
        tot.update(sym_c)
        reasons.update(sym_r)
    res = {"version": DCG_V2_VERSION, "generated_at_utc": datetime.now(UTC).isoformat(),
           "cohort_root": str(cohort_root).replace("\\", "/"),
           "classification": {"path": str(classification).replace("\\", "/"), "sha256": _sha_bytes(cls_raw),
                              "counts": dict(Counter(r["classification"] for r in recs))},
           "security_master": str(master_dir).replace("\\", "/"),
           "rules": {"lookback": "1h", "label_horizon": "15m", "overlap": "half-open", "context": "continuous per instrument "
                     "and exchange period", "halt_and_provider_gap_windows": "EXCLUDED", "unresolved_windows": "BLOCKED"},
           "totals": dict(tot), "reason_counts": dict(reasons), "duplicate_samples": dup_samples,
           "bridge_ok": tot["candidates"] == tot["eligible"] + tot["excluded"] + tot["blocked"],
           "per_symbol": per_symbol}
    output_dir.mkdir(parents=True)
    data = json.dumps(res, indent=2, sort_keys=True, default=str) + "\n"
    (output_dir / "dcg_v2_summary.json").write_text(data, encoding="utf-8")
    return res


def main(argv: Optional[Sequence[str]] = None) -> int:
    from .pilot_sip import PILOT_COHORTS

    ap = argparse.ArgumentParser(description="DCG v2 on a canonical v2 cohort (offline)")
    ap.add_argument("--cohort", default=None, choices=sorted(PILOT_COHORTS))
    ap.add_argument("--symbols", nargs="*", default=None, help="explicit symbols (e.g. the final55 eligible set)")
    ap.add_argument("--cohort-root", required=True)
    ap.add_argument("--classification", required=True)
    ap.add_argument("--security-master-dir", required=True)
    ap.add_argument("--output-dir", required=True)
    a = ap.parse_args(argv)
    from .b2_2_reclassify import no_network

    with no_network():
        r = run(cohort_root=Path(a.cohort_root), classification=Path(a.classification), master_dir=Path(a.security_master_dir),
                symbols=a.symbols if a.symbols else PILOT_COHORTS[a.cohort].symbols, output_dir=Path(a.output_dir))
    print(json.dumps({k: r[k] for k in ("totals", "reason_counts", "duplicate_samples", "bridge_ok")}, indent=2))
    return 0 if r["bridge_ok"] and not r["duplicate_samples"] else 2


if __name__ == "__main__":
    raise SystemExit(main())

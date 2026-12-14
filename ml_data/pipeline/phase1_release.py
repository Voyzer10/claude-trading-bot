"""Phase 1 Task 10: final release manifest (offline).

The release PINS the verified datasets instead of copying them: every canonical 5m, research 15m / 1h and adjusted
dataset manifest of every released instrument is listed with its SHA-256 (each manifest in turn pins its parquet files
by SHA-256), together with the identity, eligibility, calendar, gap-classification, corporate-action, DCG, replay and
benchmark artifacts it was built from. Nothing is written outside ``--output-dir`` and no input is modified.

Inputs come from one JSON config (``--config``):
{"release_id", "master_dir", "eligibility", "calendar_provenance_dir", "benchmark", "tests",
 "groups": [{"name", "root", "classification", "ca_dir", "dcg", "replay"}...]}
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

UTC = timezone.utc
VERSION = "phase1-release-builder-v1"
ADJ_MODES = ("SPLIT_ADJUSTED", "DIVIDEND_ADJUSTED", "SPLIT_AND_DIVIDEND_ADJUSTED", "FULLY_ADJUSTED")


def _sha_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _dump(o: Any) -> bytes:
    return (json.dumps(o, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")


def _segments(root: Path) -> Dict[str, List[Dict[str, Any]]]:
    from .dcg_v2 import cohort_segments

    return cohort_segments(root)


def _manifest_info(p: Path) -> Dict[str, Any]:
    m = json.loads(p.read_text(encoding="utf-8"))
    return {"manifest_path": p.as_posix(), "manifest_sha256": _sha_file(p), "row_count": int(m["row_count"]),
            "actual_start_utc": m.get("actual_start_utc"), "actual_end_utc": m.get("actual_end_utc"),
            "files": len(m["file_paths"])}


def build(cfg: Mapping[str, Any], output_dir: Path) -> Dict[str, Any]:
    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError(f"{output_dir} already holds files")
    elig = json.loads(Path(cfg["eligibility"]).read_text(encoding="utf-8"))
    states = {x["symbol"]: x for x in elig["instruments"]}
    inputs: Dict[str, str] = {}

    def pin(p: Any) -> Path:
        q = Path(p)
        inputs[q.as_posix()] = _sha_file(q)
        return q

    pin(cfg["eligibility"])
    for f in ("security_master_v4_manifest.json", "identity_adjudication_v4.json", "etf_benchmark_registry.json"):
        pin(Path(cfg["master_dir"]) / f)
    for f in sorted(Path(cfg["calendar_provenance_dir"]).rglob("*")):
        if f.is_file():
            pin(f)
    for k in ("benchmark", "tests"):
        if cfg.get(k):
            pin(cfg[k])
    for ep in cfg.get("extra_pins") or []:
        pin(ep)
    datasets: List[Dict[str, Any]] = []
    per: Dict[str, Dict[str, Any]] = {}
    for g in cfg["groups"]:
        root = Path(g["root"])
        cls = json.loads(pin(g["classification"]).read_text(encoding="utf-8"))["records"] if g.get("classification") else []
        by_cls: Dict[str, Counter] = defaultdict(Counter)
        for r in cls:
            by_cls[r["symbol"]][r["classification"]] += 1
        dcg = json.loads(pin(g["dcg"]).read_text(encoding="utf-8")) if g.get("dcg") else {"per_symbol": {}}
        rep_paths = list(g.get("replays") or ([g["replay"]] if g.get("replay") else []))
        rep_sym: Dict[str, Any] = {}
        for rp in rep_paths:
            rep = json.loads(pin(rp).read_text(encoding="utf-8"))
            rep_sym.update(rep.get("symbol_verification") or {})
        ca_paths = [Path(p) for p in (g.get("ca_dirs") or ([g["ca_dir"]] if g.get("ca_dir") else []))]
        ca_sym: Dict[str, Dict[str, Any]] = {}
        ca_of_sym: Dict[str, Path] = {}
        for ca in ca_paths:
            ca_build = json.loads(pin(ca / "reports" / "adjustment_build_report.json").read_text(encoding="utf-8"))
            pin(ca / "reports" / "cohort_corporate_actions_summary.json")
            pin(ca / "adjustments" / "adjustment_factor_ledger.json")
            pin(ca / "normalized" / "corporate_actions_normalized.json")
            for c_sym, c_info in (ca_build.get("per_symbol") or {}).items():
                ca_sym[c_sym] = c_info
                ca_of_sym[c_sym] = ca
        for sym, segs in sorted(_segments(root).items()):
            if sym not in states:
                continue
            st = states[sym]
            rows = Counter()
            first, last = None, None
            for s in segs:
                b = s["dataset_base"]
                for kind, rel in (("canonical_5m", f"canonical/manifests/{b}_can_5m/v2.json"),
                                  ("research_15m", f"research/manifests/{b}_res_15m/v2.json"),
                                  ("research_1h", f"research/manifests/{b}_res_1h/v2.json")):
                    info = _manifest_info(root / rel)
                    datasets.append({"symbol": sym, "group": g["name"], "kind": kind, "segment": b,
                                     "exchange_mic": s["exchange_mic"], **info})
                    rows[kind] += info["row_count"]
                    if kind == "canonical_5m":
                        first = min(filter(None, [first, info["actual_start_utc"]]), default=None)
                        last = max(filter(None, [last, info["actual_end_utc"]]), default=None)
            adj_modes = {}
            if sym in ca_sym:
                sym_ca = ca_of_sym[sym]
                for mode in ADJ_MODES:
                    mi = (ca_sym[sym].get("modes") or {}).get(mode) or {}
                    if mi.get("status") == "BUILT_AND_VERIFIED":
                        for tf in ("5m", "15m", "1h"):
                            mp = sym_ca / "research" / "manifests" / f"v2_{sym.lower()}_{mode.lower()}_res_{tf}" / "v1.json"
                            info = _manifest_info(mp)
                            datasets.append({"symbol": sym, "group": g["name"], "kind": f"adjusted_{mode}_{tf}", **info})
                    adj_modes[mode] = mi.get("status", "NOT_BUILT")
            per[sym] = {**{k: st[k] for k in ("symbol", "instrument_id", "asset_type", "identity_state", "data_state",
                                              "adjustment_state", "training_state", "raw_series_training_eligible",
                                              "adjusted_series_training_eligible", "listing", "reasons_not_eligible")},
                        "adjustment_detail": st.get("adjustment_detail"), "group": g["name"],
                        "exchange_periods": sorted({s["exchange_mic"] for s in segs}), "segments": len(segs),
                        "first_bar_utc": first, "last_bar_end_utc": last, "rows": dict(rows),
                        "missing_regular_bars_by_class": dict(by_cls.get(sym, {})),
                        "adjusted_modes": adj_modes,
                        "dcg": (dcg.get("per_symbol") or {}).get(sym, {}).get("samples"),
                        "replay": {k: (rep_sym.get(sym) or {}).get(k) for k in ("manifest_status", "replay_status",
                                                                              "replay_verified_chunks", "expected_chunks")}}
    not_released = sorted(set(states) - set(per))
    for sym in not_released:
        st = states[sym]
        per[sym] = {"symbol": sym, "instrument_id": st["instrument_id"], "asset_type": st["asset_type"],
                    "identity_state": st["identity_state"], "data_state": st["data_state"],
                    "adjustment_state": st["adjustment_state"], "training_state": st["training_state"],
                    "reasons_not_eligible": st["reasons_not_eligible"], "released_datasets": "NONE (raw archive only)"}
    eligible = sorted(s for s, v in per.items() if v["training_state"] == "TRAINING_ELIGIBLE")
    tot = Counter()
    for d in datasets:
        tot[d["kind"].split("_")[0] + ("_" + d["kind"].split("_")[-1])] += d["row_count"]
    counts = {"instruments_intended": len(states), "instruments_with_released_datasets": len(per) - len(not_released),
              "training_eligible": len(eligible), "not_training_eligible": sorted(set(per) - set(eligible)),
              "datasets": len(datasets), "dataset_rows": dict(tot),
              "rows_eligible": {k: sum(per[s]["rows"].get(k, 0) for s in eligible)
                                for k in ("canonical_5m", "research_15m", "research_1h")},
              "identity": dict(Counter(v["identity_state"] for v in per.values())),
              "adjustment": dict(Counter(v["adjustment_state"] for v in per.values())),
              "missing_regular_bars_by_class": dict(sum((Counter(v.get("missing_regular_bars_by_class") or {}) for v in per.values()), Counter())),
              "dcg_eligible_samples_training_universe": sum((per[s].get("dcg") or {}).get("eligible", 0) for s in eligible)}
    output_dir.mkdir(parents=True)
    files = {"instruments.json": _dump({"release_id": cfg["release_id"], "instruments": [per[s] for s in sorted(per)]}),
             "datasets.json": _dump({"release_id": cfg["release_id"], "datasets": datasets}),
             "counts.json": _dump({"release_id": cfg["release_id"], **counts}),
             "generation_config.json": _dump(cfg)}
    for n, b in files.items():
        (output_dir / n).write_bytes(b)
    manifest = {"release_id": cfg["release_id"], "builder_version": VERSION, "generated_at_utc": datetime.now(UTC).isoformat(),
                "pinning": "datasets are pinned by manifest SHA-256 (each manifest pins its parquet files); no bytes are copied",
                "training_universe": eligible, "inputs_sha256": inputs,
                "files_sha256": {n: hashlib.sha256(b).hexdigest() for n, b in files.items()}}
    (output_dir / "release_manifest.json").write_bytes(_dump(manifest))
    return {"counts": counts, "manifest": {k: v for k, v in manifest.items() if k != "inputs_sha256"}}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Phase 1 final release manifest (offline)")
    ap.add_argument("--config", required=True)
    ap.add_argument("--output-dir", required=True)
    a = ap.parse_args(argv)
    from .b2_2_reclassify import no_network

    with no_network():
        r = build(json.loads(Path(a.config).read_text(encoding="utf-8")), Path(a.output_dir))
    print(json.dumps(r["counts"], indent=2, default=str)[:4000])
    return 0


if __name__ == "__main__":
    sys.exit(main())

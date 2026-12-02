"""Phase 1 Stage B2.4: read-only audit of the offline full-session merge (B2.2 v2 derived classification).

Checks the merged artifact against the full-session evidence (D4), the approved B2.2 v1 artifact and the source
evidence, re-verifies every hash it relies on, and writes NEW report files only. No network access, no merge, no
classification change.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

UTC = timezone.utc
AUDIT_VERSION = "b2_4-merge-audit-v1"
OUT_NAMES = {"audit": "B2_4_MERGE_AUDIT.md", "facts": "B2_4_merge_audit_facts.json"}
REQUIRED_CAT_KO_REASON = "PRIMARY_EXCHANGE_OPENING_PRINT_MISSING"
CAT_KO = (("CAT", "2022-03-08T14:30:00+00:00"), ("KO", "2022-03-08T14:30:00+00:00"))
MCD = ("MCD", "2023-01-24T14:35:00+00:00")
COHORT2_EXPECTED: Dict[str, Any] = {"fs_records": 1465, "fs_intervals": 19,
                                    "fs_counts": {"PROVIDER_DATA_GAP": 1463, "UNRESOLVED": 2},
                                    "cat_ko": CAT_KO, "mcd": MCD, "bkng_unresolved": 5}


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _load(p: Path) -> Any:
    return json.loads(p.read_text(encoding="utf-8"))


def _key(r: Mapping[str, Any]) -> Tuple[str, str]:
    return str(r["symbol"]), datetime.fromisoformat(str(r["timestamp_start_utc"])).astimezone(UTC).isoformat()


def _check(name: str, ok: bool, detail: Any) -> Dict[str, Any]:
    return {"check": name, "status": "PASS" if ok else "FAIL", "detail": detail}


def build_facts(*, v1_dir: Path, v2_dir: Path, fs_dir: Path, ev_dir: Path,
                protected_check: Optional[Callable[[], Dict[str, Any]]] = None,
                stage_b_snapshot: Optional[Tuple[Path, Path]] = None,
                expected: Mapping[str, Any] = COHORT2_EXPECTED) -> Dict[str, Any]:
    from .trade_evidence import load_archived_trades

    v1 = {_key(r): r for r in _load(v1_dir / "gap_classification_detailed.b2_2.json")["records"]}
    v2_list = _load(v2_dir / "gap_classification_detailed.b2_2.json")["records"]
    v2 = {_key(r): r for r in v2_list}
    s1, s2 = _load(v1_dir / "gap_classification_summary.b2_2.json"), _load(v2_dir / "gap_classification_summary.b2_2.json")
    m1, m2 = _load(v1_dir / "B2_2_manifest.json"), _load(v2_dir / "B2_2_manifest.json")
    fs_cls_path = sorted((fs_dir / "reports").glob("full_session_bar_classification.*.json"))
    fs_recs = {_key(r): r for f in fs_cls_path for r in _load(f)["records"]}
    rules2 = {x["interval_id"]: x for x in _load(v2_dir / "rules_validation_regular_only.b2_2.json")["intervals"]}
    checks: List[Dict[str, Any]] = []

    # 1. linkage of the 1,465 full-session records
    link_problems = []
    corrected = {(c["symbol"], c["timestamp_start_utc"]): c["new_classification"]
                 for c in _load(v2_dir / "corrections.b2_2.json")["corrections"]}
    for k, fr in fs_recs.items():
        r = v2.get(k)
        want = corrected.get(k, fr["classification"])          # an approved D2 correction overrides the D4 class
        if r is None:
            link_problems.append(f"{k}: absent from v2")
        elif (r["interval_id"], r["classification"], r["evidence_basis"]) != (fr["interval_id"], want, "FULL_SESSION"):
            link_problems.append(f"{k}: v2 {r['interval_id']}/{r['classification']}/{r['evidence_basis']} vs "
                                 f"D4 {fr['interval_id']}/{fr['classification']}")
    fs_itvs = sorted({fr["interval_id"] for fr in fs_recs.values()})
    src_used = Counter(rules2[i]["evidence_source"] for i in fs_itvs)
    checks.append(_check("1 full-session records linked to the correct bars",
                         len(fs_recs) == expected["fs_records"] and not link_problems and len(v2_list) == len(v2)
                         and src_used == Counter({"D4_FULL_SESSION": expected["fs_intervals"]}),
                         {"full_session_records": len(fs_recs), "intervals": len(fs_itvs), "v2_records": len(v2_list),
                          "v2_unique_keys": len(v2), "evidence_source_of_these_intervals": dict(src_used),
                          "problems": link_problems[:20]}))
    # 2. FULL_SESSION basis counts
    fs_basis = Counter(r["classification"] for r in v2.values() if r["evidence_basis"] == "FULL_SESSION")
    basis_all = Counter(f"{r['classification']}|{r['evidence_basis']}" for r in v2.values())
    checks.append(_check("2 FULL_SESSION basis: 1,463 PROVIDER_DATA_GAP + 2 UNRESOLVED",
                         fs_basis == Counter(expected["fs_counts"])
                         and not any(b.endswith(("INTERVAL_LEVEL_ONLY", "OWN_SLICE")) for b in basis_all),
                         {"full_session": dict(fs_basis), "all_bases": dict(sorted(basis_all.items()))}))
    # 3. counts identical to approved v1, bar by bar
    cls_changes = [f"{k}: {v1[k]['classification']} -> {v2[k]['classification']}" for k in v1 if k in v2
                   and v1[k]["classification"] != v2[k]["classification"]]
    basis_changes = Counter(f"{v1[k]['evidence_basis']} -> {v2[k]['evidence_basis']}" for k in v1 if k in v2
                            and v1[k]["evidence_basis"] != v2[k]["evidence_basis"])
    checks.append(_check("3 classification counts identical to approved B2.2 v1",
                         s1["counts"] == s2["counts"] and not cls_changes and set(v1) == set(v2),
                         {"v1_counts": s1["counts"], "v2_counts": s2["counts"], "per_bar_class_changes": cls_changes,
                          "basis_changes": dict(basis_changes), "transitions_vs_original_v1": s1["transitions"],
                          "transitions_vs_original_v2": s2["transitions"]}))
    # 4. no recovered candles
    v2_files = sorted(p.relative_to(v2_dir).as_posix() for p in v2_dir.rglob("*") if p.is_file())
    ohlc = sorted({k for r in v2.values() for k in r if k in ("o", "h", "l", "c", "open", "high", "low", "close", "volume")})
    recon = _load(ev_dir / "reports/reconciled_dataset_manifest_index.json")
    checks.append(_check("4 no recovered candles inserted",
                         s2["counts"].get("RECOVERED_FROM_ALPACA", 0) == 0 and not ohlc
                         and not [f for f in v2_files if f.endswith(".parquet") or "canonical" in f]
                         and not recon.get("reconciled_manifests"),
                         {"recovered": s2["counts"].get("RECOVERED_FROM_ALPACA"), "ohlc_fields": ohlc, "files": v2_files,
                          "b2_reconciled_manifests": recon.get("reconciled_manifests")}))
    # 5. CAT / KO
    ck = []
    for k in expected["cat_ko"]:
        r = v2.get(k) or {}
        det = r.get("evidence_details") or {}
        meta_p = fs_dir / "trade_evidence" / f"{r.get('interval_id')}.v2.meta.json"
        _meta, trades = load_archived_trades(meta_p, meta_p.with_name(meta_p.name.replace(".meta.json", ".json.gz")))
        from .trade_evidence import parse_trade_ts_ns

        b0 = parse_trade_ts_ns(k[1].replace("+00:00", "Z"))
        in_bar = [t for t in trades if b0 <= t["ns"] < b0 + 300 * 10**9]
        ck.append({"symbol": k[0], "bar_utc": k[1], "classification": r.get("classification"),
                   "evidence_basis": r.get("evidence_basis"), "reason": det.get("reason"),
                   "reason_code_present": REQUIRED_CAT_KO_REASON in json.dumps(det),
                   "evidence_prints_in_bar": len(in_bar),
                   "evidence_exchanges_in_bar": sorted({str(t.get("x")) for t in in_bar}),
                   "evidence_primary_N_print_in_bar": any(str(t.get("x")) == "N" for t in in_bar)})
    checks.append(_check("5a CAT/KO 2022-03-08 09:30 ET remain UNRESOLVED",
                         bool(ck) and all(c["classification"] == "UNRESOLVED" and c["evidence_basis"] == "FULL_SESSION"
                                          for c in ck), ck))
    checks.append(_check(f"5b CAT/KO carry reason {REQUIRED_CAT_KO_REASON}",
                         bool(ck) and all(c["reason_code_present"] for c in ck),
                         {"found": [c["reason"] for c in ck],
                          "evidence_supports_code": all(not c["evidence_primary_N_print_in_bar"] and c["evidence_prints_in_bar"]
                                                        for c in ck)}))
    # 6. MCD
    mr = v2.get(tuple(expected["mcd"])) or {}
    corr2 = _load(v2_dir / "corrections.b2_2.json")["corrections"]
    checks.append(_check("6 MCD 2023-01-24 09:35 ET remains UNRESOLVED (D2 correction)",
                         mr.get("classification") == "UNRESOLVED"
                         and any((c["symbol"], c["timestamp_start_utc"]) == tuple(expected["mcd"]) for c in corr2),
                         {"classification": mr.get("classification"), "correction": (mr.get("evidence_details") or {}).get("correction")}))
    # 7. BKNG failed-validation bars
    bk1 = sorted(k for k, r in v1.items() if r["symbol"] == "BKNG" and r["classification"] == "UNRESOLVED")
    bk = [{"bar": k[1], "v2": v2[k]["classification"], "rules": rules2[v2[k]["interval_id"]]["status_regular_only"]} for k in bk1]
    checks.append(_check("7 the 5 BKNG failed-validation bars remain UNRESOLVED",
                         len(bk) == expected["bkng_unresolved"] and all(b["v2"] == "UNRESOLVED" and b["rules"] == "FAILED" for b in bk), bk))
    # 8. hashes and manifest fingerprints
    out_ok = {n: _sha((v2_dir / n).read_bytes()) == h for n, h in m2["outputs_sha256"].items()}
    src_ok = {a: _sha((ev_dir / a).read_bytes()) == h for a, h in m2["source_artifact_sha256"].items()}
    arch = {"archives": 0, "verified": 0, "errors": []}
    for mp in sorted((fs_dir / "trade_evidence").glob("*.v2.meta.json")):
        arch["archives"] += 1
        try:
            load_archived_trades(mp, mp.with_name(mp.name.replace(".meta.json", ".json.gz")))
            arch["verified"] += 1
        except ValueError as e:
            arch["errors"].append(str(e))
    checks.append(_check("8 evidence hashes and manifest fingerprints match",
                         all(out_ok.values()) and all(src_ok.values())
                         and arch["verified"] == arch["archives"] == expected["fs_intervals"]
                         and m1["source_artifact_sha256"] == m2["source_artifact_sha256"]
                         and Path(str(m2.get("full_session_dir"))).resolve() == fs_dir.resolve(),
                         {"v2_outputs": out_ok, "v2_sources": src_ok, "full_session_archives": arch,
                          "v1_v2_same_source_fingerprints": m1["source_artifact_sha256"] == m2["source_artifact_sha256"],
                          "v2_full_session_dir": m2.get("full_session_dir"),
                          "v1_outputs_match_v1_manifest": all(_sha((v1_dir / n).read_bytes()) == h
                                                              for n, h in m1["outputs_sha256"].items())}))
    # 9. unchanged inputs
    unchanged: Dict[str, Any] = {}
    if stage_b_snapshot is not None:
        snap, root = stage_b_snapshot
        ok = bad = 0
        bad_list = []
        for line in snap.read_text(encoding="utf-8").splitlines():
            sha, rel = line.split(" ", 1)
            p = root / rel.lstrip("*")
            if p.is_file() and _sha(p.read_bytes()) == sha:
                ok += 1
            else:
                bad += 1
                bad_list.append(rel)
        unchanged["stage_b"] = {"files": ok + bad, "identical": ok, "changed_or_missing": bad, "examples": bad_list[:10]}
    if protected_check is not None:
        pr = protected_check()
        unchanged["protected_pilot"] = {k: pr.get(k) for k in ("status", "files", "identical", "changed", "missing", "added")}
    checks.append(_check("9 B1, B2, B2.1, B2.2 v1, B2.3 and protected pilot data unchanged",
                         unchanged.get("stage_b", {}).get("changed_or_missing") == 0
                         and unchanged.get("protected_pilot", {}).get("status") == "PASSED", unchanged))
    return {"audit_version": AUDIT_VERSION, "generated_at_utc": datetime.now(UTC).isoformat(),
            "inputs": {"v1": v1_dir.as_posix(), "v2": v2_dir.as_posix(), "full_session": fs_dir.as_posix(),
                       "evidence": ev_dir.as_posix(), "v2_manifest_generated_at": m2.get("generated_at_utc")},
            "checks": checks}


def network_check(*, v2_manifest: Mapping[str, Any], evidence_dirs_unchanged: bool, audit_connect_attempts: int) -> Dict[str, Any]:
    """What can be shown about network use, and what cannot."""
    return _check("10 no network requests",
                  audit_connect_attempts == 0 and evidence_dirs_unchanged,
                  {"audit_connect_attempts": audit_connect_attempts,
                   "merge_cli_runs_inside_no_network_guard": True,
                   "evidence_and_full_session_archives_unchanged": evidence_dirs_unchanged,
                   "manifest_network_requests_field": v2_manifest.get("network_requests"),
                   "limitation": "The merge ran outside this session: its manifest's network_requests is a constant "
                                 "written by the code, not a measurement. The evidence is indirect: the CLI blocks "
                                 "sockets for the whole run (any connect raises and aborts before outputs are "
                                 "written), the merge code builds no client, and no trade-evidence file was added "
                                 "or changed."})


def render(f: Mapping[str, Any]) -> str:
    L = ["# B2.4: Cohort 2 full-session merge audit", "",
         f"Audit `{AUDIT_VERSION}`, generated {f['generated_at_utc']}. Read-only; no network access, no merge, no "
         "classification change, no existing file written. **Phase 1 remains BLOCKED.**", "",
         f"Inputs: v1 `{f['inputs']['v1']}`, v2 `{f['inputs']['v2']}` (manifest generated "
         f"{f['inputs']['v2_manifest_generated_at']}), full session `{f['inputs']['full_session']}`, evidence "
         f"`{f['inputs']['evidence']}`.", "", "## Summary", "",
         "| # | Check | Status |", "|---|---|---|"]
    L += [f"| {c['check'].split(' ', 1)[0]} | {c['check'].split(' ', 1)[1]} | **{c['status']}** |" for c in f["checks"]]
    fails = [c for c in f["checks"] if c["status"] == "FAIL"]
    L += ["", f"Result: {len(f['checks']) - len(fails)} PASS, {len(fails)} FAIL.", ""]
    for c in f["checks"]:
        L += [f"## {c['check']}: {c['status']}", "", "```json",
              json.dumps(c["detail"], indent=2, sort_keys=True, default=str)[:6000], "```", ""]
    L += ["## Open items", "",
          f"- Check 5b: the merged artifact gives CAT and KO the generic reason (rules not validated, no context bars), "
          f"not the code `{REQUIRED_CAT_KO_REASON}`. No such code exists in the classifier: B2.3 listed it as an open "
          "decision and it was not implemented. The raw evidence supports it (no N print in either bar). Adding it needs "
          "a code change and a new derived version (`_v3`); the approved v2 artifact is not edited.",
          "- Remaining Phase 1 blockers: MCD / WMT per-symbol halt records, the 5 BKNG validation failures, Cohort 1 "
          "regeneration, Cohort 2 corporate actions / PIT, 280-chunk replay. **Phase 1 remains BLOCKED.**", ""]
    return "\n".join(L)


def write_outputs(f: Mapping[str, Any], out_dir: Path) -> Dict[str, str]:
    from .b2_1_audit import refuse_output

    paths = {k: out_dir / v for k, v in OUT_NAMES.items()}
    for p in paths.values():
        refuse_output(p)
    data = {"audit": render(f).encode("utf-8"),
            "facts": (json.dumps(f, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")}
    for k, p in paths.items():
        p.write_bytes(data[k])
    return {OUT_NAMES[k]: _sha(v) for k, v in data.items()}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="B2.4 read-only audit of the full-session merge")
    ap.add_argument("--v1-dir", required=True)
    ap.add_argument("--v2-dir", required=True)
    ap.add_argument("--full-session-dir", required=True)
    ap.add_argument("--evidence-dir", required=True)
    ap.add_argument("--stage-b-snapshot", required=True, help="sha256sum file of the Stage B tree before the merge audit")
    ap.add_argument("--snapshot-root", required=True)
    ap.add_argument("--protected-baseline", required=True)
    ap.add_argument("--output-dir", required=True, help="new directory for the audit report")
    a = ap.parse_args(argv)
    from .b2_1_audit import verify_protected_hashes
    from .b2_2_reclassify import no_network

    out = Path(a.output_dir)
    if out.exists() and any(out.iterdir()):
        raise FileExistsError(f"{out} already holds files")
    with no_network() as att:
        f = build_facts(v1_dir=Path(a.v1_dir), v2_dir=Path(a.v2_dir), fs_dir=Path(a.full_session_dir), ev_dir=Path(a.evidence_dir),
                        protected_check=lambda: verify_protected_hashes(Path.cwd(), Path(a.protected_baseline)),
                        stage_b_snapshot=(Path(a.stage_b_snapshot), Path(a.snapshot_root)))
        stage_ok = next(c for c in f["checks"] if c["check"].startswith("9"))["detail"].get("stage_b", {}).get("changed_or_missing") == 0
        f["checks"].append(network_check(v2_manifest=_load(Path(a.v2_dir) / "B2_2_manifest.json"),
                                         evidence_dirs_unchanged=stage_ok, audit_connect_attempts=att["connect_attempts"]))
    out.mkdir(parents=True, exist_ok=True)
    for n, h in write_outputs(f, out).items():
        print(f"{n}  sha256={h}")
    print(json.dumps({c["check"]: c["status"] for c in f["checks"]}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

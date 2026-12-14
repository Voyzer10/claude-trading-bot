"""Phase 3.1 finalisation: test evidence, human report, artifact hash inventory (written last).

Reads only the outputs written by the earlier stages (never the label outcomes directly) and the junit/evidence files
passed on the command line. No model is trained, no MLflow run is created.
"""
from __future__ import annotations

import json
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Mapping

from . import spec as S

OUT = S.REPO / S.OUT_DIR
KNOWN_FAILURE = "ml_data.tests.india.test_archive::test_option_archive_policy_dry_run_dedup_and_expired_retention"   # pre-existing India archive date-bomb; separate approved maintenance task


def _j(rel: str) -> Dict[str, Any]:
    return json.loads((OUT / rel).read_text("utf-8"))


def _junit(path: Path) -> Dict[str, Any]:
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    tot = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    failed: List[str] = []
    for s in suites:
        for k in tot:
            tot[k] += int(s.get(k, 0))
        for tc in s.iter("testcase"):
            if tc.find("failure") is not None or tc.find("error") is not None:
                failed.append(f"{tc.get('classname')}::{tc.get('name')}")
    tot["passed"] = tot["tests"] - tot["failures"] - tot["errors"] - tot["skipped"]
    return {**tot, "failed": failed}


def _fmt(v: Any, nd: int = 3) -> str:
    if v is None:
        return "n/a"
    if isinstance(v, float):
        return "nan" if v != v else f"{v:.{nd}f}"
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_fmt(x, nd) for x in v) + "]"
    return str(v)


def render(assoc: Mapping[str, Any], cls: Mapping[str, Any], mt: Mapping[str, Any], inter: Mapping[str, Any],
           red: Mapping[str, Any], contract: Mapping[str, Any], efa: Mapping[str, Any], aud: Mapping[str, Any],
           tests: Mapping[str, Any], frozen_sha: str, prereg_sha: str) -> str:
    feats = assoc["features"]
    L: List[str] = [
        "# PHASE 3.1 — DECISION-TIME FEATURE RESEARCH & PREDICTIVE SIGNAL DISCOVERY V1", "",
        f"**Status:** {cls['status']}", "",
        "Statistics only. No predictive model was trained, no LightGBM, no online learning, no registration, no "
        "deployment. 2026 holdout: " + S.HOLDOUT_LABEL + ". Logistic Regression V1 artifacts unchanged.", "",
        f"All fold/year results below are **{S.EXPLORATORY_LABEL}** (these OOS folds were already observed in "
        "Phase 2/3).", "",
        "## 1. Scanner visibility contract", "",
        f"Verdict: **{contract['verdict']}**", "",
        f"- Scanner decisions: {contract['governing_contract_for_scanner_decisions']['rule']} "
        f"(max {contract['governing_contract_for_scanner_decisions']['max_bars']} bars).",
        f"- `intraday_v1_200bar`: {contract['intraday_v1_200bar']['what']} — "
        f"{contract['intraday_v1_200bar']['stage']}.",
        f"- Window evidence: `{json.dumps(contract.get('evidence', {}))[:400]}`", "",
        "## 2. Pre-registration and freeze", "",
        f"- Pre-registration `{S.PREREG_VERSION}` sha256 `{prereg_sha}` (written before any outcome association).",
        f"- Frozen `feature_snapshot_v2.parquet` sha256 `{frozen_sha}`; labels joined only after the freeze "
        "(hash re-verified at load).", "",
        "## 3. Existing 17-feature audit", "",
        "```json", json.dumps({k: v for k, v in efa.items() if k != "provenance"}, indent=1, default=str)[:3500],
        "```", "",
        "## 4. Univariate association (day-cluster bootstrap CI, cluster permutation p, BH q)", "",
        f"Population: {assoc['population']}", "",
        "| feature | origin | avail | AUC | AUC CI95 | perm p | BH q | Spearman(net R) | MI (null) | class |",
        "|---|---|---|---|---|---|---|---|---|---|"]
    origin = {r["feature"]: r["origin"] for r in mt["rows"]}
    order = sorted(feats, key=lambda n: (feats[n].get("perm_p_day_cluster") is None,
                                         feats[n].get("perm_p_day_cluster") or 1.0))
    for n in order:
        f = feats[n]
        L.append(f"| `{n}` | {origin.get(n, 'new' if n in S.NEW_FEATURE_NAMES else 'v1')} | "
                 f"{_fmt(f.get('availability'), 2)} | {_fmt(f.get('auc'))} | {_fmt(f.get('auc_ci95_day_cluster'))} | "
                 f"{_fmt(f.get('perm_p_day_cluster'), 4)} | {_fmt(f.get('bh_q'), 3)} | {_fmt(f.get('spearman_net_r'))} | "
                 f"{_fmt(f.get('mi_binned_nats'), 4)} ({_fmt(f.get('mi_perm_null_mean'), 4)}) | "
                 f"{cls['classes'].get(n, {}).get('class', '-')} |")
    L += ["", f"Significant at BH q < {S.BH_Q}: {mt['significant_at_q'] or 'none'}", "",
          "## 5. Redundancy (|Spearman| >= 0.70)", ""]
    for p in red["high_pairs"]:
        L.append(f"- `{p['a']}` ~ `{p['b']}`: rho {_fmt(p['spearman'])}{' **(>=0.90)**' if p['flag_0_90'] else ''}"
                 f"{' affine' if p['affine_equivalent'] else ''}")
    L += ["", "## 6. Pre-registered interactions (max 5)", "",
          "| id | a × b | n | contrast take-rate | CI95 | rank-product AUC | p | q | supported |", "|---|---|---|---|---|---|---|---|---|"]
    for k, it in inter["interactions"].items():
        L.append(f"| {k} | `{it['a']}` × `{it['b']}` | {it['n']} | {_fmt(it['contrast_take_rate'])} | "
                 f"{_fmt(it['contrast_ci95_day_cluster'])} | {_fmt(it['rank_product_auc'])} | "
                 f"{_fmt(it['rank_product_perm_p'], 4)} | {_fmt(it['bh_q'])} | {it['supported']} |")
    L += ["", "## 7. Classification", "", f"Counts: {cls['counts']}", ""]
    for k, v in cls["v2_gate"].items():
        L.append(f"- **{k}**: {v or 'none'}")
    L += ["", "## 8. Independent verification", "",
          f"Verdict **{aud['verdict']}** — {aud['checks_passed']}/{aud['checks_total']} checks; problems: "
          f"{aud['problems'] or 'none'}", "", "## 9. Tests", ""]
    for k, t in tests["suites"].items():
        L.append(f"- {k}: {t['passed']} passed / {t['failures'] + t['errors']} failed / {t['skipped']} skipped"
                 f"{' (failed: ' + ', '.join(t['failed']) + ')' if t['failed'] else ''}")
    L += ["", "## 10. Governance", "", "- No model trained; no LightGBM/CatBoost/NN; no online learning; nothing "
          "registered, promoted or deployed.", "- 2026 sealed holdout outcomes not read.",
          "- Phase 1/2/3 artifacts verified unchanged by hash; V6 scanner and cost profile untouched.",
          "- No Git commit/push/stash/reset.", "", "## 11. Next step", "",
          "Stop for owner review. Model V2 is NOT authorised by this report.", ""]
    return "\n".join(L)


def finalize(junits: Mapping[str, str], evidence: Mapping[str, str]) -> Dict[str, Any]:
    from .run import code_fingerprint, pretty, prov, sha256_file, write_once

    inv_p = OUT / "artifact_hash_inventory.json"
    if inv_p.exists():
        raise SystemExit(f"{inv_p} already exists (write-once)")
    ev_dir = OUT / "reports_v1/evidence"
    ev_dir.mkdir(parents=True, exist_ok=True)
    suites: Dict[str, Any] = {}
    for label, p in junits.items():
        dst = ev_dir / f"junit_{label}.xml"
        if not dst.exists():
            shutil.copyfile(p, dst)
        suites[label] = _junit(dst)
    for name, p in evidence.items():
        dst = ev_dir / name
        if not dst.exists():
            shutil.copyfile(p, dst)
    problems: List[str] = []
    for label, t in suites.items():
        bad = [f for f in t["failed"] if not (label == "full" and KNOWN_FAILURE in f)]
        if bad:
            problems.append(f"{label}: unexpected failures {bad}")
        if t["tests"] == 0:
            problems.append(f"{label}: no tests")
    if "new" not in suites:
        problems.append("junit for the new Phase 3.1 suite missing")
    tests = {"suites": suites, "allowed_known_failure": f"{KNOWN_FAILURE} (full suite only; pre-existing, separate "
             "approved maintenance task; test and archive logic not modified here)", "problems": problems}
    write_once(OUT / "reports_v1/test_verification_report.json",
               pretty({"provenance": prov("tests"), **tests, "ok": not problems}))
    aud = _j("independent_audit_v1/independent_feature_audit.json")
    if aud["verdict"] != "PASS":
        problems.append("independent audit not PASS")
    frozen = _j("features_v1/feature_hash_inventory.json")
    pre = _j("preregistration/preregistration_manifest.v1.json")
    md = render(_j("signal_research_v1/feature_signal_association.json"),
                _j("signal_research_v1/feature_classification.json"),
                _j("signal_research_v1/multiple_testing_report.json"),
                _j("signal_research_v1/feature_interaction_report.json"),
                _j("signal_research_v1/feature_redundancy_report.json"),
                _j("quality_audit_v1/scanner_visibility_contract_audit.json"),
                _j("quality_audit_v1/existing_feature_audit.json"), aud, tests,
                frozen["feature_snapshot_sha256"], pre["content_sha256"])
    write_once(OUT / "reports_v1/PHASE3_1_FEATURE_RESEARCH_REPORT.md", md.encode("utf-8"))
    files = {p.relative_to(OUT).as_posix(): sha256_file(p) for p in sorted(OUT.rglob("*"))
             if p.is_file() and p != inv_p}
    cls = _j("signal_research_v1/feature_classification.json")
    write_once(inv_p, pretty({"provenance": prov("inventory"), "research_id": S.RESEARCH_ID,
                              "status": cls["status"], "code_fingerprint": code_fingerprint(),
                              "model_trained": False, "files": files, "problems": problems}))
    return {"ok": not problems, "status": cls["status"], "problems": problems, "files": len(files),
            "inventory_sha256": sha256_file(inv_p)}

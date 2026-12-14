"""Phase 3.2 finalisation: test evidence, human report, artifact hash inventory (written last)."""
from __future__ import annotations

import json
import shutil
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping

from . import spec as S
from .collect import pretty, sha256_file, write_once

OUT = S.REPO / S.OUT_DIR
KNOWN_FAILURE = ("ml_data.tests.india.test_archive::"
                 "test_option_archive_policy_dry_run_dedup_and_expired_retention")
PENDING = ["feature_snapshots_v1/prospective_feature_snapshots.parquet",
           "quality_audit_v1/prospective_candidate_accounting.json", "quality_audit_v1/feature_quality_report.json",
           "outcomes_v1/prospective_outcome_ledger.parquet", "outcomes_v1/prospective_label_summary.json",
           "analysis_v1/feature_association_results.json", "analysis_v1/multiple_testing_report.json",
           "analysis_v1/cluster_bootstrap_report.json", "analysis_v1/temporal_stability_report.json",
           "analysis_v1/feature_redundancy_report.json"]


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


def render(pre: Mapping[str, Any], sha: str, aud: Mapping[str, Any], st: Mapping[str, Any],
           tests: Mapping[str, Any], gate: Mapping[str, Any]) -> str:
    pa = pre["power_analysis"]
    L = ["# PHASE 3.2 — PROSPECTIVE FEATURE CONFIRMATION V1", "",
         "**Status: COLLECTION READY — PROSPECTIVE EVIDENCE PENDING**", "",
         "No genuine prospective observation has been collected yet: data retrieval is an owner-run foreground "
         "batch (network), and the first eligible session is after the freeze. No association statistic exists. "
         "No model trained; no online learning; no registration, order or deployment. 2026 holdout: "
         + S.HOLDOUT_LABEL + ".", "",
         "## 1. Pre-registration", "",
         f"- ID `{S.PREREG_ID}`; content SHA-256 `{sha}`",
         f"- prospective_freeze_timestamp_utc `{pre['prospective_freeze_timestamp_utc']}`",
         f"- Collection start `{pre['collection_start']['trading_date']}` (first complete regular session after the "
         f"freeze); maximum horizon through `{pre['collection_end_limit_date']}`",
         f"- Phase 1 data end (holdout end) `{pre['boundaries']['phase1_data_end_utc']}`", "",
         "## 2. Hypotheses (one BH family, q = %.2f, one-sided)" % S.FDR_Q, ""]
    for f in pre["primary_features"]:
        L.append(f"- `{f['name']}` ({f['phase31_id']}): higher -> TAKE; formula: {f['formula']}")
    L += [f"- Comparator `{S.COMPARATOR['name']}` (lower -> TAKE) reported separately; not in the family.", "",
          "## 3. Sample size and power (design evidence: Phase 3.1, " + S.EXPLORATORY_LABEL + ")", "",
          f"- Frozen target: **{pa['frozen_target_n']}** resolved primary trades ({pa['target_rule']})",
          f"- Historical accrual: {pa['accrual']['expected_per_year']:.0f} resolved trades / year; "
          f"years to target: {pa['accrual']['years_to_reach_target']:.1f}; expected at the horizon: "
          f"{pa['accrual']['expected_at_max_horizon']}",
          "- Power at the horizon if the historical effects were true: " + ", ".join(
              f"`{k}` {v:.2f}" for k, v in pa["power_at_max_horizon_if_historical_effect_true"].items()), "",
          "| feature | hist AUC | design effect | N (80 %, observed) | N (80 %, 75 % effect) | N (80 %, 50 % effect) |",
          "|---|---|---|---|---|---|"]
    for k, v in pa["per_feature"].items():
        sens = {(x["effect_shrinkage"], x["power"]): x["required_n"] for x in v["sensitivity"]}
        L.append(f"| `{k}` | {v['historical_auc']:.3f} | {v['design_effect']:.2f} | "
                 f"{v['required_n_at_observed_effect']} | {sens[(0.75, 0.8)]} | {sens[(0.5, 0.8)]} |")
    L += ["", "**Feasibility:** " + pa["feasibility"]["statement"], "",
          "## 4. Collection readiness", "",
          f"- Collected partitions: {st['partitions']}; candidates: {st['candidates']}; primary eligible: "
          f"{st['primary_eligible']} of {st['frozen_target_n']}",
          f"- Analysis gate: {gate['mode']} — {gate['reason']}",
          "- Runbook: see `collection_v1/prospective_collection_manifest.json`", "",
          "## 5. Independent audit (readiness)", "",
          f"Verdict **{aud['verdict']}** — {aud['checks_passed']}/{aud['checks_total']} applicable checks; "
          f"not applicable (no data yet): {aud['not_applicable']}", "", "## 6. Tests", ""]
    for k, t in tests["suites"].items():
        L.append(f"- {k}: {t['passed']} passed / {t['failures'] + t['errors']} failed / {t['skipped']} skipped"
                 + (f" (failed: {', '.join(t['failed'])})" if t["failed"] else ""))
    L += ["", "## 7. Pending deliverables (created only when the pre-registered gate opens)", ""]
    L += [f"- `{p}`" for p in PENDING]
    L += ["", "## 8. Next approval", "",
          "Owner decision required before the first `collect` run: proceed with the frozen protocol (expected "
          "result INCOMPLETE at the horizon), amend it as a new numbered pre-registration before any prospective "
          "association statistic, or stop this line of research. Model V2 remains NOT AUTHORIZED.", ""]
    return "\n".join(L)


def finalize(junits: Mapping[str, str], evidence: Mapping[str, str]) -> Dict[str, Any]:
    from . import collect as C
    from .run import load_prereg, stage_analyze

    inv_p = OUT / "artifact_hash_inventory.json"
    if inv_p.exists():
        raise SystemExit(f"{inv_p} already exists (write-once)")
    pre = load_prereg()
    ev = OUT / "reports_v1/evidence"
    ev.mkdir(parents=True, exist_ok=True)
    suites = {}
    for label, p in junits.items():
        dst = ev / f"junit_{label}.xml"
        if not dst.exists():
            shutil.copyfile(p, dst)
        suites[label] = _junit(dst)
    for name, p in evidence.items():
        dst = ev / name
        if not dst.exists():
            shutil.copyfile(p, dst)
    problems = []
    for label, t in suites.items():
        bad = [f for f in t["failed"] if not (label == "full" and f == KNOWN_FAILURE)]
        if bad:
            problems.append(f"{label}: unexpected failures {bad}")
    if "new" not in suites:
        problems.append("junit for the new suite missing")
    tests = {"suites": suites, "allowed_known_failure": KNOWN_FAILURE + " (full suite only; pre-existing; separate "
             "approved maintenance task; not modified here)", "problems": problems}
    write_once(OUT / "reports_v1/test_verification_report.json", pretty({**tests, "ok": not problems}))
    aud = json.loads((OUT / "independent_audit_v1/independent_confirmation_audit.json").read_text("utf-8"))
    if aud["verdict"] != "PASS":
        problems.append("independent audit not PASS")
    st = C.status(OUT / "collection_v1", pre)
    gate = stage_analyze()["gate"]
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    write_once(OUT / f"collection_v1/status_snapshots/status_{ts}.json", pretty({**st, "gate": gate}))
    md = render(pre, pre["_sha256"], aud, st, tests, gate)
    write_once(OUT / "reports_v1/PHASE3_2_PROSPECTIVE_FEATURE_CONFIRMATION_REPORT.md", md.encode("utf-8"))
    files = {p.relative_to(OUT).as_posix(): sha256_file(p) for p in sorted(OUT.rglob("*"))
             if p.is_file() and p != inv_p}
    write_once(inv_p, pretty({"study_id": S.STUDY_ID, "prereg_sha256": pre["_sha256"],
                              "status": "COLLECTION READY — PROSPECTIVE EVIDENCE PENDING", "model_trained": False,
                              "files": files, "pending_deliverables": PENDING, "problems": problems}))
    return {"ok": not problems, "problems": problems, "files": len(files), "inventory_sha256": sha256_file(inv_p)}

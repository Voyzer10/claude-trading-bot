"""Phase 3 finalisation: test verification report, markdown report, artifact hash inventory (written last)."""
from __future__ import annotations

import json
import shutil
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping

from . import spec as S
from .run import phase3_code_fingerprint, pretty, provenance, write_once

REQUIRED_TEST_RUNS = ("phase3-new", "related", "full-suite")
KNOWN_OUT_OF_SCOPE_FAILURES = {
    "ml_data.tests.india.test_archive::test_option_archive_policy_dry_run_dedup_and_expired_retention":
        "pre-existing wall-clock dependency (fixture option expiry 2026-12-03 compared with datetime.now()); "
        "disclosed and unwaived since the Phase 2 Cohort 1 final audit; outside Phase 3 scope",
}
MODEL_STATUS_BLOCKED_SAMPLE = "BLOCKED — INSUFFICIENT RESOLVED TRAINING DATA"
MODEL_STATUS_BLOCKED_INTEGRITY = "BLOCKED — DATA OR FEATURE INTEGRITY FAILURE"
PROCESS_COMPLETE = "COMPLETE — OFFLINE MODEL TRAINED AND INDEPENDENTLY VERIFIED"


def parse_junit(path: Path) -> Dict[str, Any]:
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
    tot["failed_tests"] = failed
    return tot


def junit_verdicts(junits: Mapping[str, str]) -> Dict[str, Any]:
    runs, problems = {}, []
    for label in REQUIRED_TEST_RUNS:
        if label not in junits:
            problems.append(f"missing junit for {label}")
            continue
        r = parse_junit(Path(junits[label]))
        unexplained = [t for t in r["failed_tests"] if t not in KNOWN_OUT_OF_SCOPE_FAILURES]
        if label != "full-suite" and r["failed_tests"]:
            unexplained = r["failed_tests"]
        r["unexplained_failures"] = unexplained
        r["known_out_of_scope_failures"] = [t for t in r["failed_tests"] if t not in unexplained]
        runs[label] = r
        problems += [f"{label}: {t}" for t in unexplained]
    return {"runs": runs, "problems": problems, "ok": not problems,
            "known_out_of_scope": KNOWN_OUT_OF_SCOPE_FAILURES}


def _j(p: Path) -> Any:
    return json.loads(p.read_text(encoding="utf-8"))


def _f(x: Any, nd: int = 4) -> str:
    try:
        return f"{float(x):.{nd}f}"
    except (TypeError, ValueError):
        return str(x)


def finalize(rdir: Path, junits: Mapping[str, str], evidence: Mapping[str, str]) -> Dict[str, Any]:
    out = S.REPO / S.OUT_DIR
    ev_dir = rdir / "evidence"
    for label, p in list(junits.items()) + list(evidence.items()):
        write_once(ev_dir / Path(p).name, Path(p).read_bytes())
    tv = junit_verdicts({k: str(ev_dir / Path(v).name) for k, v in junits.items()})
    write_once(rdir / "test_verification_report.json", pretty({
        "provenance": provenance(stage="M_tests", code_fingerprint=phase3_code_fingerprint()), **tv,
        "commands": {"phase3-new": "pytest -p no:cacheprovider ml_data/tests/phase3",
                     "related": "pytest -p no:cacheprovider ml_data/tests/phase2 ml_data/tests/experiments",
                     "full-suite": "pytest -p no:cacheprovider ml_data/tests"},
        "evidence_files": sorted(Path(p).name for p in evidence.values())}))
    res = _j(rdir / "walk_forward_model_results.json")
    ia = _j(rdir / "independent_model_audit.json")
    lin = _j(rdir / "mlflow_run_lineage.json")
    gate = _j(out / "sample_gate_v1/sample_sufficiency_report.json")
    leak = _j(out / "features_v1/feature_leakage_audit.json")
    integrity_ok = ia["verdict"] == "PASS" and leak["verdict"] == "PASS" and lin["complete"]
    if gate["verdict"] != "PASS":
        model_status, process = MODEL_STATUS_BLOCKED_SAMPLE, MODEL_STATUS_BLOCKED_SAMPLE
    elif not integrity_ok:
        model_status, process = MODEL_STATUS_BLOCKED_INTEGRITY, "INCOMPLETE — VERIFICATION FAILED"
    else:
        model_status = res["aggregate"]["acceptance"]["status"]
        process = PROCESS_COMPLETE if tv["ok"] else "INCOMPLETE — TEST VERIFICATION FAILED"
    md = render(res, ia, lin, gate, leak, tv, out, rdir, model_status, process)
    write_once(rdir / "PHASE3_OFFLINE_METALABEL_MODEL_V1_REPORT.md", md.encode("utf-8"))
    files = {}
    for base in (out / "source_audit_v1", out / "dataset_v1", out / "features_v1", out / "sample_gate_v1", rdir):
        for p in sorted(base.rglob("*")):
            if p.is_file() and p.name != "artifact_hash_inventory.json":
                from .data import sha256_file
                files[p.relative_to(S.REPO).as_posix()] = {"sha256": sha256_file(p), "bytes": p.stat().st_size}
    write_once(rdir / "artifact_hash_inventory.json", pretty({
        "provenance": provenance(stage="final_inventory", generated_utc=datetime.now(timezone.utc).isoformat()),
        "process_status": process, "model_status": model_status, "files": files, "file_count": len(files)}))
    return {"status_ok": process == PROCESS_COMPLETE, "process_status": process, "model_status": model_status,
            "tests": {k: {x: v[x] for x in ("passed", "failures", "errors", "skipped")} for k, v in tv["runs"].items()},
            "files": len(files)}


def render(res, ia, lin, gate, leak, tv, out, rdir, model_status, process) -> str:  # noqa: ANN001
    agg = res["aggregate"]
    L: List[str] = []
    a = L.append
    a("# Phase 3 — Offline Numerical Meta-Label Model V1 (Logistic Regression)\n")
    a(f"- **Process status:** `{process}`")
    a(f"- **Model status:** `{model_status}`")
    a(f"- **Attempt:** `{res['provenance']['attempt']}` · MLflow parent `{lin['parent_run_id']}` "
      f"(experiment `{S.EXPERIMENT}`)")
    a(f"- **Label contract:** `{S.LABEL_CONTRACT_VERSION}` · dataset `{S.DATASET_ID}` · features `{S.FEATURE_SCHEMA_VERSION}`")
    a(f"- **Pre-registration SHA-256:** `{res['provenance']['preregistration_sha256']}`")
    a("- **Scope:** offline research only. No deployment, no online learning, no model registry, no live orders. "
      "The 2026 holdout stayed sealed (count only; no labels, predictions or outcomes).\n")
    a("## 1. Label dataset\n")
    rec = _j(out / "dataset_v1/label_reconciliation_report.json")
    a(f"- Primary development trades: {rec['primary_development_trades']} → labelled {rec['labelled_rows']} "
      f"(TAKE {rec['take']} / SKIP {rec['skip']}) + unlabeled/excluded {rec['unlabeled_excluded']}; "
      f"identity holds: {rec['identity_holds']}")
    a(f"- Exclusions by reason: `{json.dumps(rec['excluded_by_primary_reason'])}`\n")
    a("## 2. Sample-sufficiency gate\n")
    a(f"- Verdict: **{gate['verdict']}** · folds passing {gate['folds_passing']}/6\n")
    a("| Fold | Train rows (TAKE) | Val rows (TAKE) | Test rows (TAKE) | Gate |")
    a("|---:|---:|---:|---:|---|")
    for f in gate["folds"]:
        c = f["counts"]
        a(f"| {f['fold_index']} | {c['train']['rows']} ({c['train']['take']}) | {c['val']['rows']} ({c['val']['take']}) | "
          f"{c['test']['rows']} ({c['test']['take']}) | {f['status']} |")
    a("\n## 3. Feature schema and leakage audit\n")
    a(f"- {len(S.FEATURE_NAMES)} decision-time features: `{', '.join(S.FEATURE_NAMES)}`")
    a(f"- Leakage audit: **{leak['verdict']}** ({leak['checks']['rows_checked']} rows; problems {len(leak['problems'])})\n")
    a("## 4. Walk-forward results (test windows, frozen validation choices)\n")
    a("| Fold | Test window | C / weight | Thr (basis) | Selected / rows | Model net R | Model PF | TAKE-ALL net R | ROC-AUC |")
    a("|---:|---|---|---|---:|---:|---:|---:|---:|")
    for f in res["folds"]:
        w = f["window"]
        if f["status"] == "TRAINED":
            m = f["test_model_selected"]
            a(f"| {f['fold_index']} | {w['test_start'][:10]}..{w['test_end'][:10]} | {f['chosen']['C']} / "
              f"{f['chosen']['class_weight']} | {f['threshold']} ({f['threshold_basis']}) | {f['test_selected']} / "
              f"{f['counts']['test']['rows']} | {_f(m['net_r'])} | {_f(m['profit_factor'])} | "
              f"{_f(f['test_take_all_matched']['net_r'])} | {_f(f['test_classification']['roc_auc'])} |")
        else:
            a(f"| {f['fold_index']} | {w['test_start'][:10]}..{w['test_end'][:10]} | — | — | — | {f['status']} | — | "
              f"{_f(f['test_take_all_matched']['net_r'])} | — |")
    a("\n## 5. Combined OOS comparison\n")
    a("| Baseline | Trades | Gross R | Cost R | Net R | Expectancy | PF | Max DD R |")
    a("|---|---:|---:|---:|---:|---:|---:|---:|")
    a("| No-trade | 0 | 0 | 0 | 0 | — | — | 0 |")
    for name, k in (("TAKE-ALL original Phase 2 (all OOS trades)", "oos_take_all_original_phase2"),
                    ("TAKE-ALL matched (labelled rows, trained folds)", "oos_take_all_matched_trained_folds"),
                    ("ML-filtered V6", "oos_model_selected")):
        m = agg[k]
        a(f"| {name} | {m['executed_trades']} | {_f(m['gross_r'])} | {_f(m['total_cost_r'])} | {_f(m['net_r'])} | "
          f"{_f(m['net_expectancy_r'])} | {_f(m['profit_factor'])} | {_f(m['max_drawdown_r'])} |")
    oc = agg.get("oos_classification_pooled", {})
    a(f"\n- Pooled OOS classification: ROC-AUC {_f(oc.get('roc_auc'))}, PR-AUC {_f(oc.get('pr_auc'))} "
      f"(base rate {_f(oc.get('base_rate'))}), Brier {_f(oc.get('brier'))}, ECE {_f(oc.get('ece_10_bins'))}; "
      f"confusion at fold thresholds `{json.dumps(oc.get('confusion_at_fold_thresholds'))}`")
    a(f"- Coverage: {agg['oos_selected']} of {agg['oos_rows_scored']} scored OOS rows selected.\n")
    a("## 6. Acceptance (pre-registered proposal, owner review)\n")
    for k, v in agg["acceptance"]["criteria"].items():
        a(f"- {'PASS' if v else 'FAIL'} — {k}")
    a(f"\n**{model_status}**. A trained model is not a profitable model.\n")
    a("## 7. Verification\n")
    a(f"- Independent audit: **{ia['verdict']}** ({ia['checks_passed']}/{ia['checks_total']} checks)")
    a(f"- MLflow lineage complete: {lin['complete']} (children {len(lin['child_run_ids'])})")
    for k, r in tv["runs"].items():
        a(f"- Tests `{k}`: {r['passed']} passed, {r['failures'] + r['errors']} failed, {r['skipped']} skipped"
          + (f" (known out-of-scope: {r['known_out_of_scope_failures']})" if r["known_out_of_scope_failures"] else ""))
    a("\n## 8. Boundaries\n")
    a("- LightGBM: NOT RUN (Stage J conditions not met / separate decision).")
    a("- No scanner, execution or cost change; the filter only selects among already-simulated primary trades.")
    a("- 2026 holdout sealed; online learning and deployment NOT started; no model registered or promoted.")
    return "\n".join(L) + "\n"

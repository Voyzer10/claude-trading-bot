"""Publish the top-level Phase 2 Cohort 1 report and manifest from one verified attempt (write-once).

    python -m ml_data.phase2.publish --report-dir <attempt dir> --tests-json <pytest summary json>

Refuses unless: the attempt's MLflow verification is complete, its independent verification verdict is PASS, every
output and report file still matches its recorded SHA-256, the reconciliations hold, and the recorded test runs have
no failures. Only then is the status ``PHASE 2 COHORT 1 SIMULATION: COMPLETE — VERIFIED`` written.
"""
from __future__ import annotations

import argparse
import gzip
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import run as R
from .bars import sha256_file
from .metrics import exact_sum
from .report import render_report

FINAL = "PHASE 2 COHORT 1 SIMULATION: COMPLETE — VERIFIED"
SUPERSEDED_REASONS = {
    "20261203T150627Z": "identical candidates, outcomes and ledger (same output hashes), but its R aggregates were summed "
                        "in a 28-digit Decimal context, so take-all gross R differed from the ledger-file sum by 1E-26 "
                        "(summation-order rounding). Publication refused; aggregates made exact and order-independent "
                        "(exact_sum), checkpoints reused, re-finalized as the next attempt.",
}


def publish(rdir: Path, tests: Dict[str, Any], independent_name: str = "independent_verification.json") -> Dict[str, Any]:
    res = json.loads((rdir / "run_result.json").read_text(encoding="utf-8"))
    man = json.loads((rdir / "phase2_cohort1_simulation_manifest.attempt.json").read_text(encoding="utf-8"))
    iv_file = rdir / independent_name
    iv = json.loads(iv_file.read_text(encoding="utf-8"))
    superseded = sorted(p.name for p in rdir.glob("independent_verification*.json") if p.name != independent_name)
    probs: List[str] = []
    if not res["mlflow_verification"]["complete"]:
        probs.append("MLflow verification incomplete")
    if iv["verdict"] != "PASS" or iv["attempt"] != man["attempt"]:
        probs.append(f"independent verification {iv['verdict']} for attempt {iv['attempt']}")
    for relp, meta in man["outputs"].items():
        if sha256_file(R.OUT / relp) != meta["sha256"]:
            probs.append(f"output {relp} changed")
    for name, meta in man["reports"].items():
        if sha256_file(Path(meta["path"])) != meta["sha256"]:
            probs.append(f"report {name} changed")
    if sha256_file(R.INPUT_MANIFEST) != man["input_manifest"]["sha256"]:
        probs.append("input manifest changed")
    if res["reconciliation"]["problems"]:
        probs.append("reconciliation problems recorded")
    failed = {k: v for k, v in tests.items() if v.get("failed", 1) != 0 or v.get("errors", 1) != 0}
    if failed:
        probs.append(f"test runs with failures: {sorted(failed)}")
    ledger = [json.loads(x) for x in gzip.decompress((R.OUT / "execution_ledger" / "trade_ledger.jsonl.gz").read_bytes())
              .decode("utf-8").splitlines() if x]
    led_net = exact_sum(o["net_r"] for o in ledger)
    led_gross = exact_sum(o["gross_r"] for o in ledger)
    dev = res["dev_metrics"]
    extra = {
        "trade ledger net R (summed from the ledger file)": {"left": str(led_net), "right_name": "take-all net R",
                                                             "right": dev["net_r"], "ok": led_net == Decimal(dev["net_r"])},
        "trade ledger gross R (summed from the ledger file)": {"left": str(led_gross), "right_name": "take-all gross R",
                                                               "right": dev["gross_r"],
                                                               "ok": led_gross == Decimal(dev["gross_r"])},
    }
    probs += [k for k, v in extra.items() if not v["ok"]]
    status = FINAL if not probs else "NOT COMPLETE: " + "; ".join(probs)
    report_files = {**{n: m["sha256"] for n, m in man["reports"].items()},
                    independent_name: sha256_file(iv_file),
                    **{n: sha256_file(rdir / n) + " (earlier independent run, kept as evidence)" for n in superseded}}
    tests_lines = {k: f"{v['passed']} passed, {v.get('skipped', 0)} skipped, {v['failed']} failed, {v.get('errors', 0)} errors"
                   f" ({v.get('duration_s', '?')} s){' — ' + v['note'] if v.get('note') else ''}" for k, v in tests.items()}
    superseded_attempts = []
    for other in sorted((R.OUT / "reports").iterdir()):
        om = other / "phase2_cohort1_simulation_manifest.attempt.json"
        if other == rdir or not om.exists():
            continue
        o = json.loads(om.read_text(encoding="utf-8"))
        superseded_attempts.append({"attempt": o["attempt"], "parent_run_id": o["parent_run_id"],
                                    "child_run_ids": o["child_run_ids"], "reason": SUPERSEDED_REASONS.get(o["attempt"],
                                    "earlier attempt; superseded by the published attempt")})
    md = render_report(res, res["mlflow_verification"],
                       extras={"final_status": status, "independent": iv, "tests": tests_lines,
                               "report_files": report_files, "reconciliation_extra": extra,
                               "superseded_attempts": superseded_attempts})
    if probs:
        print(md[:3000])
        raise SystemExit(f"refusing to publish: {probs}")
    top_md = R.OUT / "PHASE2_COHORT1_SIMULATION_REPORT.md"
    R.write_once(top_md, md.encode("utf-8"))
    top = {
        "manifest": "phase2-cohort1-simulation-manifest-v1", "status": status, "attempt": man["attempt"],
        "phase1_status": "NOT COMPLETE (tracked separately; this simulation does not close Phase 1)",
        "experiment": man["experiment"], "experiment_id": man["experiment_id"],
        "mlflow_navigation": "V6_Phase2_Cohort1_ExecutionSimulation → Parent Run → Fold Child Runs",
        "parent_run_id": man["parent_run_id"], "child_run_ids": man["child_run_ids"],
        "superseded_attempts": superseded_attempts,
        "mlflow_artifacts_sha256": man["mlflow_artifacts_sha256"],
        "input_manifest": man["input_manifest"], "outputs": man["outputs"],
        "attempt_reports": {**man["reports"], independent_name: {"path": iv_file.as_posix(), "sha256": sha256_file(iv_file)},
                            **{n: {"path": (rdir / n).as_posix(), "sha256": sha256_file(rdir / n),
                                   "note": "earlier independent verification run, superseded, kept as evidence"}
                               for n in superseded},
                            "run_result.json": {"path": (rdir / "run_result.json").as_posix(),
                                                "sha256": sha256_file(rdir / "run_result.json")}},
        "report": {"path": top_md.as_posix(), "sha256": sha256_file(top_md)},
        "independent_verification": {"file": independent_name, "verdict": iv["verdict"], "summary": iv["summary"],
                                     "superseded_runs": superseded},
        "tests": tests, "reconciliation": res["reconciliation"],
        "owner_decision_required_before_phase3": "binary meta-label (TAKE/SKIP) definition; none approved, none built",
        "lineage": man["lineage"],
    }
    data = (json.dumps(top, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")
    R.write_once(R.OUT / "phase2_cohort1_simulation_manifest.json", data)
    return {"status": status, "report": top_md.as_posix(), "report_sha256": sha256_file(top_md),
            "manifest_sha256": sha256_file(R.OUT / "phase2_cohort1_simulation_manifest.json")}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_data.phase2.publish")
    ap.add_argument("--report-dir", required=True)
    ap.add_argument("--tests-json", required=True)
    ap.add_argument("--independent", default="independent_verification.json")
    a = ap.parse_args(argv)
    tests = json.loads(Path(a.tests_json).read_text(encoding="utf-8"))
    print(json.dumps(publish(Path(a.report_dir), tests, a.independent), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())

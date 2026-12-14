"""Phase 3.3 pipeline (diagnostic only; no model, no scanner change).

    python -m ml_data.phase3_diagnostics.run register   # pre-flight, Phase 3.2 owner-closure addendum, FREEZE prereg
    python -m ml_data.phase3_diagnostics.run analyze    # taxonomy, funnel, trade / counterfactual / symbol-year-fold
                                                        # diagnostics and the pre-registered statistics
    python -m ml_data.phase3_diagnostics.run audit      # independent verification (separate calculation path)
    python -m ml_data.phase3_diagnostics.run finalize --junit LABEL=path ... [--evidence-file NAME=path]

Every output is write-once.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

import numpy as np

from . import spec as S

OUT = S.REPO / S.OUT_DIR
PRE = OUT / "preregistration"
PREREG_JSON = PRE / "preregistration_body.v1.json"
PREREG_MD = PRE / "SCANNER_DIAGNOSTICS_PREREGISTRATION.v1.md"
CODE_FILES = ("ml_data/phase3_diagnostics/__init__.py", "ml_data/phase3_diagnostics/spec.py",
              "ml_data/phase3_diagnostics/taxonomy.py", "ml_data/phase3_diagnostics/diagnostics.py",
              "ml_data/phase3_diagnostics/stats.py", "ml_data/phase3_diagnostics/run.py",
              "ml_data/phase3_diagnostics/independent_check.py", "ml_data/phase3_diagnostics/report.py")


# ============================================================================================== io
def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _clean(o: Any) -> Any:
    if isinstance(o, float):
        return None if (math.isnan(o) or math.isinf(o)) else round(o, 10)
    if isinstance(o, np.floating):
        return _clean(float(o))
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, np.bool_):
        return bool(o)
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    return o


def pretty(obj: Any) -> bytes:
    return (json.dumps(_clean(obj), indent=2, sort_keys=True, ensure_ascii=False, default=str) + "\n").encode("utf-8")


def write_once(path: Path, data: bytes) -> str:
    if path.exists():
        raise FileExistsError(f"{path} exists (write-once)")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return hashlib.sha256(data).hexdigest()


def gz_rows(p: Path) -> List[Dict[str, Any]]:
    with gzip.open(p, "rt", encoding="utf-8") as fh:
        return [json.loads(x) for x in fh if x.strip()]


def code_fingerprint() -> str:
    h = hashlib.sha256()
    for rel in CODE_FILES:
        p = S.REPO / rel
        h.update(f"#{rel}\n".encode())
        h.update(p.read_bytes().replace(b"\r\n", b"\n") if p.is_file() else b"<absent>")
    return h.hexdigest()


def git_state() -> Dict[str, Any]:
    def g(*a: str) -> str:
        return subprocess.run(["git", *a], cwd=S.REPO, capture_output=True, text=True, check=False).stdout
    return {"branch": g("rev-parse", "--abbrev-ref", "HEAD").strip(), "head": g("rev-parse", "HEAD").strip(),
            "status_porcelain": g("status", "--porcelain").splitlines(),
            "diffstat": g("diff", "--stat").splitlines()}


def mlflow_parent() -> Dict[str, Any]:
    """Read-only REST GET of the accepted Phase 2 parent run (local server, no network beyond 127.0.0.1)."""
    url = f"{S.MLFLOW_URI}/api/2.0/mlflow/runs/get?run_id={S.MLFLOW_PARENT}"
    with urllib.request.urlopen(url, timeout=10) as r:
        run = json.loads(r.read().decode())["run"]
    exp_url = f"{S.MLFLOW_URI}/api/2.0/mlflow/experiments/get?experiment_id={run['info']['experiment_id']}"
    with urllib.request.urlopen(exp_url, timeout=10) as r:
        exp = json.loads(r.read().decode())["experiment"]
    return {"run_id": run["info"]["run_id"], "status": run["info"]["status"], "experiment": exp["name"],
            "experiment_id": exp["experiment_id"], "ok": run["info"]["status"] == "FINISHED" and
            exp["name"] == S.MLFLOW_EXPERIMENT}


# ============================================================================================== pre-flight
def phase32_verification() -> Dict[str, Any]:
    from ..phase3_prospective import run as R32

    inv_p = S.REPO / S.P32_DIR / "artifact_hash_inventory.json"
    if sha256_file(inv_p) != S.P32_INVENTORY_SHA256:
        raise RuntimeError("Phase 3.2 artifact inventory changed")
    inv = json.loads(inv_p.read_text("utf-8"))
    bad = [k for k, v in inv["files"].items() if sha256_file(S.REPO / S.P32_DIR / k) != v]
    if bad:
        raise RuntimeError(f"Phase 3.2 artifacts changed: {bad}")
    pre = R32.load_prereg()
    if pre["_sha256"] != S.P32_PREREG_CONTENT_SHA256:
        raise RuntimeError("Phase 3.2 pre-registration content changed")
    R32.verify_frozen(pre)
    coll = S.REPO / S.P32_DIR / "collection_v1"
    partitions = sorted(p.relative_to(coll).as_posix() for p in coll.rglob("*.parquet")) if coll.exists() else []
    return {"inventory_sha256": S.P32_INVENTORY_SHA256, "files_verified": len(inv["files"]),
            "prereg_content_sha256": pre["_sha256"], "freeze_utc": pre["prospective_freeze_timestamp_utc"],
            "frozen_code_files_verified": len(pre["frozen_code_sha256"]), "frozen_code_unchanged": True,
            "collected_partitions": partitions, "status_at_closure": inv["status"]}


def preflight() -> Dict[str, Any]:
    from ..phase3_prospective import run as R32

    base = R32.stage_a_sources()          # Phase 1 release, Phase 2 outputs + manifest, Cohort 1, Phase 3 V1, 3.1
    if base["scanner_code_fingerprint"] != S.SCANNER_FINGERPRINT:
        raise RuntimeError("scanner fingerprint changed")
    if base["cost_profile_sha256"] != S.COST_SHA256 or base["execution_spec_sha256"] != S.EXEC_SPEC_SHA256:
        raise RuntimeError("cost profile / execution spec changed")
    p32 = phase32_verification()
    if p32["collected_partitions"]:
        raise RuntimeError("Phase 3.2 collection has partitions: closure precondition violated")
    ml = mlflow_parent()
    if not ml["ok"]:
        raise RuntimeError(f"MLflow parent run check failed: {ml}")
    man = json.loads((S.REPO / S.P2_DIR / "manifests_v1/full_universe_simulation_manifest.json").read_text("utf-8"))
    return {"sources": base, "phase3_2": p32, "mlflow_parent": ml, "git": git_state(),
            "phase2_manifest": {"executed_trades": man["executed_trades"], "candidates_total": man["candidates_total"],
                                "outputs_verified": base["phase1_2_3"]["phase1_phase2_cohort1"].get(
                                    "simulation_outputs_verified")},
            "checked_utc": datetime.now(timezone.utc).isoformat(timespec="seconds")}


# ============================================================================================== stage register
def closure_records(p32: Mapping[str, Any], now: str) -> Dict[str, Any]:
    return {
        "document": "PHASE3_2_OWNER_CLOSURE_DECISION", "revision": "r1", "recorded_utc": now,
        "phase": "Phase 3.2 Prospective Feature Confirmation V1",
        "status": S.P32_CLOSURE_STATUS,
        "decision": "OWNER DECISION TO CLOSE WITHOUT STARTING COLLECTION (stated in the Phase 3.3 master task)",
        "reason_recorded": "frozen target 2196 resolved trades needs ~13.1 years at ~168 trades / year; ~336 expected "
                           "by the 2028-12-03 horizon (power 0.17-0.24): the pre-registered confirmation was "
                           "infeasible within the horizon",
        "original_preregistration": {"content_sha256": p32["prereg_content_sha256"], "freeze_utc": p32["freeze_utc"],
                                     "modified": False},
        "frozen_code": {"files_verified": p32["frozen_code_files_verified"], "unchanged": True},
        "artifacts": {"inventory_sha256": p32["inventory_sha256"], "files_verified": p32["files_verified"],
                      "modified": False},
        "collection": {"started": False, "partitions": p32["collected_partitions"], "collector_run": False},
        "evidence_status": "NO PROSPECTIVE EVIDENCE EXISTS; no association statistic was ever computed",
        "consequences": ["the Phase 3.1 B-class features stay UNCONFIRMED (exploratory only)",
                         "Model V2 remains NOT AUTHORIZED", "the 2026 holdout stays sealed",
                         "reopening requires a new numbered pre-registration approved by the owner"],
        "addendum_note": "This is an addendum. The original Phase 3.2 pre-registration, frozen code and artifacts are "
                         "unchanged and remain the record of what was planned.",
    }


def closure_md(c: Mapping[str, Any]) -> str:
    L = ["# PHASE 3.2 — OWNER CLOSURE DECISION (r1, addendum)", "", f"**Status: {c['status']}**", "",
         f"- Recorded: `{c['recorded_utc']}`", f"- Decision: {c['decision']}", f"- Reason: {c['reason_recorded']}",
         f"- Original pre-registration `{c['original_preregistration']['content_sha256']}` (frozen "
         f"{c['original_preregistration']['freeze_utc']}): **unchanged**",
         f"- Frozen code: {c['frozen_code']['files_verified']} files verified unchanged",
         f"- Phase 3.2 artifacts: inventory `{c['artifacts']['inventory_sha256']}`, "
         f"{c['artifacts']['files_verified']} files verified unchanged",
         f"- Collection started: **{c['collection']['started']}**; partitions: {len(c['collection']['partitions'])}",
         f"- Evidence: {c['evidence_status']}", "", "## Consequences", ""]
    L += [f"- {x}" for x in c["consequences"]]
    L += ["", c["addendum_note"], ""]
    return "\n".join(L)


def stage_register() -> Dict[str, Any]:
    if PREREG_JSON.exists():
        raise SystemExit("pre-registration already frozen (write-once)")
    pf = preflight()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    c = closure_records(pf["phase3_2"], now)
    out = {"closure_json": write_once(PRE / "PHASE3_2_OWNER_CLOSURE_DECISION.r1.json", pretty(c)),
           "closure_md": write_once(PRE / "PHASE3_2_OWNER_CLOSURE_DECISION.r1.md", closure_md(c).encode("utf-8")),
           "preflight": write_once(PRE / "preflight_verification.json", pretty(pf))}
    body = S.preregistration_body()
    sha = S.prereg_sha256(body)
    out["prereg_json"] = write_once(PREREG_JSON, pretty(body))
    md = S.render_prereg_md(body, sha, now)
    out["prereg_md"] = write_once(PREREG_MD, md.encode("utf-8"))
    out["prereg_sidecar"] = write_once(PRE / "preregistration_manifest.v1.json", pretty(
        {"study_id": S.STUDY_ID, "content_sha256": sha, "frozen_utc": now, "md_sha256": out["prereg_md"],
         "body_file_sha256": out["prereg_json"], "code_fingerprint_at_freeze": code_fingerprint(),
         "outcome_association_computed_before_freeze": False}))
    return {"prereg_content_sha256": sha, "frozen_utc": now, **out}


def load_prereg() -> Dict[str, Any]:
    body = json.loads(PREREG_JSON.read_text("utf-8"))
    man = json.loads((PRE / "preregistration_manifest.v1.json").read_text("utf-8"))
    sha = S.prereg_sha256(body)
    if sha != man["content_sha256"] or sha != S.prereg_sha256():
        raise RuntimeError("pre-registration body differs from the frozen record or from spec.py")
    if sha256_file(PREREG_MD) != man["md_sha256"]:
        raise RuntimeError("pre-registration markdown changed")
    return {**body, "_sha256": sha, "_frozen_utc": man["frozen_utc"]}


# ============================================================================================== stage analyze
def stage_analyze(log=print) -> Dict[str, Any]:
    from . import diagnostics as D
    from . import taxonomy as T

    pre = load_prereg()
    inputs = D.load_inputs()
    log(f"inputs: {len(inputs['cands'])} candidates, {len(inputs['ledger'])} trades, {len(inputs['cf'])} cf")
    results = D.run_all(inputs, pre)
    prov = {"study_id": S.STUDY_ID, "preregistration_sha256": pre["_sha256"], "code_fingerprint": code_fingerprint(),
            "classification": S.RETRO_LABEL, "holdout": S.HOLDOUT_LABEL, "generator": "ml_data.phase3_diagnostics.run"}
    tax = T.build()
    files = {"signal_taxonomy_v1/scanner_signal_taxonomy.json": pretty({**tax, "provenance": prov}),
             "signal_taxonomy_v1/scanner_signal_taxonomy.md": T.render_md(tax).encode("utf-8"),
             "signal_taxonomy_v1/scanner_logic_inventory.json": pretty({**T.logic_inventory(), "provenance": prov})}
    for rel, obj in results["json"].items():
        files[rel] = pretty({**obj, "provenance": prov})
    for rel, text in results["text"].items():
        files[rel] = text.encode("utf-8")
    shas = {rel: write_once(OUT / rel, data) for rel, data in sorted(files.items())}
    return {"written": shas, "summary": results["summary"]}


# ============================================================================================== cli
def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="ml_data.phase3_diagnostics.run")
    ap.add_argument("stage", choices=["register", "analyze", "audit", "finalize"])
    ap.add_argument("--junit", action="append", default=[])
    ap.add_argument("--evidence-file", action="append", default=[])
    a = ap.parse_args(argv)
    if a.stage == "register":
        res = stage_register()
    elif a.stage == "analyze":
        res = stage_analyze()
    elif a.stage == "audit":
        from . import independent_check as I
        res = I.run()
    else:
        from . import report as R
        res = R.finalize(dict(x.split("=", 1) for x in a.junit), dict(x.split("=", 1) for x in a.evidence_file))
    sys.stdout.write(json.dumps(_clean(res), indent=2, default=str)[:20000] + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

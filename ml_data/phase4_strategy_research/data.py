"""Read-only data access with explicit holdout gates, source verification and the frozen V6 baseline manifest."""
from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import subprocess
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Mapping

import numpy as np

from . import spec as S

P2 = S.REPO / S.P2_DIR


class HoldoutAccessError(RuntimeError):
    """Raised when a 2026 holdout outcome, window or trade would be read."""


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


def jload(p: Path) -> Any:
    return json.loads(Path(p).read_text("utf-8"))


# ============================================================================================== holdout-gated access
def is_holdout(c: Mapping[str, Any]) -> bool:
    return c["partition"] == "FINAL_HOLDOUT_SEALED" or c["decision_ts_utc"] >= S.HOLDOUT_START


def development_candidates() -> List[Dict[str, Any]]:
    """DEVELOPMENT candidates only; holdout records are dropped here, before anything else can touch them."""
    out = []
    for c in gz_rows(P2 / "candidate_inventory_v1/candidates.jsonl.gz"):
        if is_holdout(c):
            continue
        if c["partition"] != "DEVELOPMENT":
            raise HoldoutAccessError(f"unexpected partition {c['partition']}")
        out.append(c)
    return out


def holdout_count() -> Dict[str, Any]:
    n, syms = 0, set()
    for c in gz_rows(P2 / "candidate_inventory_v1/candidates.jsonl.gz"):
        if is_holdout(c):
            n += 1
            syms.add(c["symbol"])
    return {"candidates": n, "symbols": len(syms), "policy": S.HOLDOUT_LABEL}


def development_outcomes(dev_ids: set) -> Dict[str, Dict[str, Any]]:
    out = {}
    for o in gz_rows(P2 / "primary_simulation_v1/outcomes.jsonl.gz"):
        if o["candidate_id"] in dev_ids:
            out[o["candidate_id"]] = o
        elif o["outcome_state"] != "SEALED_HOLDOUT" or any(k in o for k in ("net_r", "gross_r", "exit_price")):
            raise HoldoutAccessError("non-development outcome row carries a result")
    return out


def development_ledger(dev_ids: set) -> List[Dict[str, Any]]:
    rows = gz_rows(P2 / "primary_simulation_v1/trade_ledger.jsonl.gz")
    bad = [r["candidate_id"] for r in rows if r["candidate_id"] not in dev_ids or r["decision_ts_utc"] >= S.HOLDOUT_START]
    if bad:
        raise HoldoutAccessError(f"trade ledger contains non-development rows: {bad[:3]}")
    return rows


def counterfactual_ids() -> set:
    """Ids only: counterfactual records are never read as trades in Phase 4."""
    return {r["candidate_id"] for r in gz_rows(P2 / "counterfactual_v1/counterfactual_outcomes.jsonl.gz")}


def quarantine() -> Dict[str, Any]:
    q = jload(P2 / "primary_simulation_v1/candidate_quality_restrictions.json")
    recs = {r["candidate_id"]: r for r in q["records"]}
    return {"ids": set(q["quarantined_candidate_ids"]), "records": recs, "policy": q["policy"]}


# ============================================================================================== fingerprints / verification
def simulator_fingerprint() -> Dict[str, Any]:
    files = {rel: hashlib.sha256((S.REPO / rel).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
             for rel in S.SIMULATOR_FILES}
    return {"version": S.SIMULATOR_VERSION, "files": files,
            "fingerprint": hashlib.sha256(S.canonical(files)).hexdigest()}


def git_state() -> Dict[str, Any]:
    def g(*a: str) -> str:
        return subprocess.run(["git", *a], cwd=S.REPO, capture_output=True, text=True, check=False).stdout
    return {"branch": g("rev-parse", "--abbrev-ref", "HEAD").strip(), "head": g("rev-parse", "HEAD").strip(),
            "status_porcelain": g("status", "--porcelain").splitlines(), "diffstat": g("diff", "--stat").splitlines()}


def mlflow_get(path: str) -> Dict[str, Any]:
    with urllib.request.urlopen(f"{S.MLFLOW_URI}/api/2.0/mlflow/{path}", timeout=15) as r:  # noqa: S310 loopback
        return json.loads(r.read().decode())


def mlflow_post(ep: str, body: Mapping[str, Any]) -> Dict[str, Any]:
    req = urllib.request.Request(f"{S.MLFLOW_URI}/api/2.0/mlflow/{ep}", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 loopback
        return json.loads(r.read().decode())


def mlflow_runs() -> Dict[str, Any]:
    full = mlflow_get(f"runs/get?run_id={S.MLFLOW_PARENT_FULL}")["run"]
    c1 = mlflow_get(f"runs/get?run_id={S.MLFLOW_PARENT_COHORT1}")["run"]
    exp = mlflow_get(f"experiments/get?experiment_id={full['info']['experiment_id']}")["experiment"]
    man = jload(P2 / "manifests_v1/full_universe_simulation_manifest.json")
    kids = {}
    for rid in man["mlflow"]["child_run_ids"]:
        kids[rid] = mlflow_get(f"runs/get?run_id={rid}")["run"]["info"]["status"]
    return {"full_universe_parent": {"run_id": full["info"]["run_id"], "status": full["info"]["status"],
                                     "experiment": exp["name"]},
            "cohort1_parent": {"run_id": c1["info"]["run_id"], "status": c1["info"]["status"]},
            "full_universe_children": kids,
            "ok": full["info"]["status"] == "FINISHED" and exp["name"] == S.MLFLOW_EXPERIMENT_FULL and
            c1["info"]["status"] == "FINISHED" and all(v == "FINISHED" for v in kids.values())}


def verify_inventory(rel_dir: Path, sha: str) -> int:
    inv_p = S.REPO / rel_dir / "artifact_hash_inventory.json"
    if sha256_file(inv_p) != sha:
        raise RuntimeError(f"{rel_dir} inventory hash changed")
    inv = jload(inv_p)
    bad = []
    for k, v in inv["files"].items():
        want = v["sha256"] if isinstance(v, dict) else v
        if sha256_file(S.REPO / rel_dir / k) != want:
            bad.append(k)
    if bad:
        raise RuntimeError(f"{rel_dir}: changed artifacts {bad[:5]}")
    return len(inv["files"])


def preflight() -> Dict[str, Any]:
    from ..phase3_diagnostics import run as R33

    base = R33.preflight()           # Phase 1 release, Phase 2 outputs, Cohort 1, Phase 3 V1, 3.1, 3.2, MLflow parent
    p33 = verify_inventory(S.P33_DIR, S.P33_INVENTORY_SHA256)
    p33_inv = jload(S.REPO / S.P33_DIR / "artifact_hash_inventory.json")
    if not p33_inv["status"].startswith("COMPLETE — SCANNER DIAGNOSTICS VERIFIED"):
        raise RuntimeError("Phase 3.3 status unexpected")
    coll = S.REPO / S.P32_DIR / "collection_v1"
    p32_files = sorted(p.relative_to(S.REPO / S.P32_DIR).as_posix() for p in (S.REPO / S.P32_DIR).rglob("*")
                       if p.is_file())
    prospective_data = [f for f in p32_files if f.endswith(".parquet") or "partitions" in f or "outcomes_v1" in f or
                        "feature_snapshots_v1" in f]
    closure = jload(S.REPO / S.P33_DIR / "preregistration/PHASE3_2_OWNER_CLOSURE_DECISION.r1.json")
    if prospective_data or closure["collection"]["started"]:
        raise RuntimeError(f"Phase 3.2 prospective data exists: {prospective_data[:5]}")
    sim = simulator_fingerprint()
    ml = mlflow_runs()
    if not ml["ok"]:
        raise RuntimeError(f"MLflow runs not as accepted: {ml}")
    ind = jload(P2 / "independent_audit_v1/independent_verification_report.json")
    return {"phase1_to_3_2": base["sources"], "phase3_2": {**base["phase3_2"],
            "closure": {"status": closure["status"], "recorded_utc": closure["recorded_utc"]},
            "collection_dir_exists": coll.exists(), "prospective_data_files": prospective_data},
            "phase3_3": {"inventory_sha256": S.P33_INVENTORY_SHA256, "files_verified": p33,
                         "status": p33_inv["status"]},
            "phase2_independent_audit": {"verdict": ind["verdict"], "problems": len(ind["problems"])},
            "simulator": sim, "mlflow": ml, "git": git_state()}


def baseline_manifest(pf: Mapping[str, Any]) -> Dict[str, Any]:
    man_p = P2 / "manifests_v1/full_universe_simulation_manifest.json"
    man = jload(man_p)
    dev = development_candidates()
    dev_ids = {c["candidate_id"] for c in dev}
    led = development_ledger(dev_ids)
    q = quarantine()
    excl = []
    for t in led:
        if t["candidate_id"] in q["ids"]:
            r = q["records"].get(t["candidate_id"], {})
            excl.append({"candidate_id": t["candidate_id"], "symbol": t["symbol"], "trading_date": t["trading_date"],
                         "reason": r.get("reason", "listed in quarantined_candidate_ids"),
                         "missing_bars_by_class": r.get("missing_bars_by_class"),
                         "ml_training_eligible": r.get("ml_training_eligible"), "net_r": t["net_r"]})
    return {"baseline_id": S.BASELINE_ID, "status": "FROZEN BENCHMARK — UNCHANGED",
            "scanner_fingerprint": S.SCANNER_FINGERPRINT, "simulator": pf["simulator"],
            "cost_profile_sha256": S.COST_SHA256, "execution_spec_sha256": S.EXEC_SPEC_SHA256,
            "data_release_id": S.DATA_RELEASE_ID, "input_manifest_content_sha256": S.INPUT_CONTENT_SHA256,
            "simulation_manifest_sha256": sha256_file(man_p), "simulation_outputs": len(man["outputs"]),
            "mlflow": pf["mlflow"], "development_candidates": len(dev), "executed_trades": len(led),
            "holdout": holdout_count(),
            "clean_population": {"executed": len(led), "excluded": len(excl), "clean": len(led) - len(excl),
                                 "excluded_records": sorted(excl, key=lambda x: x["candidate_id"]),
                                 "jnj_excluded": any(x["candidate_id"] == S.JNJ_QUARANTINED_ID for x in excl),
                                 "note": "quality quarantine (unrecovered missing bars in the input window); no data "
                                         "defect beyond the documented restriction"}}

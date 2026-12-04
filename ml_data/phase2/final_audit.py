"""Phase 2 Cohort 1 final audit closure (read-only over the official evidence; writes only final_audit_v1/).

    python -m ml_data.phase2.final_audit --evidence-baseline <sha256sum file> --git-baseline <git status file>
        --junit LABEL=path.xml [--junit ...] [--dry-run]

Audits the official attempt (parent run ece8f37e30b34dbfb876c67b803044ff) from the retrieved MLflow artifacts, the
supplemental raw evidence and the original simulation outputs:
  A provenance (retrieval / supplement hashes, official output hashes, MLflow parent/child state over REST, lineage,
    dataset release, code fingerprints, cost configuration, fold parameters);
  B candidate accounting; C primary trades, label states, audit-only binary classification and costs;
  D counterfactual reconciliation; E the eight missing-input-window candidates (+ candidate quality restrictions);
  F walk-forward folds (development records only; the 2026 holdout stays sealed).
A separate pandas/Fraction path (``final_audit_crosscheck``) recomputes the aggregates independently.
Nothing here trains a model, builds a training dataset, reruns the simulation or edits any existing file.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import subprocess
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import quality_restrictions as QR

UTC = timezone.utc
AUDIT_VERSION = "phase2-cohort1-final-audit-v1"
REPO = Path(__file__).resolve().parents[2]
P2 = Path("local_market_data") / "phase2_simulation_v1"
COHORT = P2 / "cohort1"
RETRIEVAL = P2 / "audit_retrieval_20261204_110756"
SUPPLEMENT = P2 / "audit_supplement_20261204_113525"
OUT = COHORT / "final_audit_v1"
ATTEMPT = "20261203T153219Z"
ATTEMPT_DIR = COHORT / "reports" / ATTEMPT
PARENT_DIR = RETRIEVAL / "parent" / f"cohort1_v6_take_all_{ATTEMPT}_ece8f37e"
INPUT_MANIFEST = COHORT / "manifests" / "simulation_input_manifest.json"
OWNER_RECORD = COHORT / "manifests" / "PHASE2_OWNER_DECISIONS.v1.json"
CLASSIFICATION = Path("local_market_data") / "phase1_cohorts_v2" / "cohort1_classification_d1d4_v1" / \
    "gap_classification_detailed.b2_2.json"
EXPERIMENT = "V6_Phase2_Cohort1_ExecutionSimulation"
PARENT_RUN = "ece8f37e30b34dbfb876c67b803044ff"
CHILD_RUNS = ("a53c43e1f00541518f1757f060bf383c", "fbfad853e1714953a5d63e89dbbf8cf4", "2d7d96a663f943d886dadaaf0bc69bc0",
              "a39818a265bd4372a5d03d7fca7eeff1", "958daa17fe6a484183ae24f3e0ef02b2", "e9ed86dbe1084bdf989279bb2a8e33fb")
SUPPLEMENT_SHA256 = {"counterfactual/counterfactual_outcomes.jsonl.gz":
                     "97120e1e28c1e9f70f9a74feaacd63f1479eb5c6f2d21bca0e81fef759fdc3f6",
                     "candidate_inventory/candidates.jsonl.gz":
                     "68424950078da41270ca0b3731e54041848712e50eb94402812ab46c94cedf1e"}
FINAL_PASS = "COMPLETE — VERIFIED WITH DATA QUALITY RESTRICTIONS"
FINAL_OPEN = "AUDIT OPEN — VERIFICATION INCOMPLETE"
EXECUTED = ("POSITIVE", "NEGATIVE", "NEUTRAL", "TIMEOUT", "AMBIGUOUS")
RESOLVED_FOR_BINARY = ("POSITIVE", "NEGATIVE", "NEUTRAL", "TIMEOUT")
PRIMARY_EXCLUSION_REASONS = ("RR_BELOW_MIN_AT_ENTRY", "ENTRY_AT_OR_AFTER_FLAT_TIME", "NO_NEXT_BAR_IN_SESSION",
                             "LEVEL_REVALIDATION_FAILED", "ADVERSE_GAP_EXCEEDS_MAX")
COUNTERFACTUAL_REASONS = ("RR_BELOW_MIN_AT_ENTRY", "LEVEL_REVALIDATION_FAILED", "ADVERSE_GAP_EXCEEDS_MAX")
CF_SOURCE = "COUNTERFACTUAL_REJECTED_BY_EXECUTION_RULE"
HOLDOUT_START = datetime(2026, 1, 1, tzinfo=UTC)
SPREAD_BPS, SLIPPAGE_BPS, BPS = Decimal("1"), Decimal("1"), Decimal("10000")
R_TOL = Decimal("1e-24")
# Owner benchmark for this audit (task of 2026-12-04). Every value is recomputed from records, then compared.
EXPECTED: Dict[str, Any] = {
    "accounting": {"development": 832, "executed": 215, "excluded": 617, "holdout": 135, "total": 967},
    "exclusions": {"RR_BELOW_MIN_AT_ENTRY": 580, "ENTRY_AT_OR_AFTER_FLAT_TIME": 17, "NO_NEXT_BAR_IN_SESSION": 14,
                   "LEVEL_REVALIDATION_FAILED": 5, "ADVERSE_GAP_EXCEEDS_MAX": 1},
    "primary_states": {"POSITIVE": 62, "NEGATIVE": 121, "TIMEOUT": 32, "AMBIGUOUS": 0, "INVALID_DATA": 0,
                       "RIGHT_CENSORED": 0},
    "binary": {"TAKE": 84, "SKIP": 131}, "timeout_split": {"positive": 22, "negative": 10},
    "dev_metrics": {"gross_r": "6.3920303", "total_cost_r": "45.9388824", "net_r": "-39.5468521",
                    "net_expectancy_r": "-0.1839388", "profit_factor": "0.7432332", "max_drawdown_r": "50.2652743"},
    "dev_metrics_tol": "0.00000005",
    "counterfactual_reasons": {"RR_BELOW_MIN_AT_ENTRY": 580, "LEVEL_REVALIDATION_FAILED": 5, "ADVERSE_GAP_EXCEEDS_MAX": 1},
    "counterfactual_states": {"POSITIVE": 338, "NEGATIVE": 203, "TIMEOUT": 38, "AMBIGUOUS": 2, "NOT_SIMULATABLE": 5},
    "missing_input": [("HD", "2020-03-10", "VERIFIED_MARKET_WIDE_HALT", 2), ("UNH", "2020-03-16", "VERIFIED_MARKET_WIDE_HALT", 4),
                      ("AVGO", "2020-03-17", "VERIFIED_MARKET_WIDE_HALT", 4), ("WMT", "2020-03-18", "VERIFIED_MARKET_WIDE_HALT", 6),
                      ("V", "2020-03-19", "VERIFIED_MARKET_WIDE_HALT", 4), ("TSLA", "2020-03-23", "VERIFIED_MARKET_WIDE_HALT", 2),
                      ("UNH", "2020-03-24", "VERIFIED_MARKET_WIDE_HALT", 2), ("JNJ", "2021-10-27", "PROVIDER_DATA_GAP", 77)],
    "folds": [(0, 67, 14, "-4.8265", "0.555"), (1, 72, 19, "3.7897", "1.351"), (2, 79, 15, "-3.5540", "0.667"),
              (3, 66, 17, "-1.6532", "0.887"), (4, 59, 14, "0.6302", "1.079"), (5, 67, 25, "-8.3751", "0.571")],
    "oos": {"candidates": 410, "executed_trades": 104, "gross_r": "14.26825996", "total_cost_r": "28.25733561",
            "net_r": "-13.98907565", "net_expectancy_r": "-0.13451034", "profit_factor": "0.81211825",
            "max_drawdown_r": "18.22465941"},
    "oos_tol": "0.000000005",
}


# ================================================================================================ small helpers
def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def read_jsonl_gz(p: Path) -> List[Dict[str, Any]]:
    return [json.loads(x) for x in gzip.decompress(Path(p).read_bytes()).decode("utf-8").splitlines() if x]


def D(x: Any) -> Decimal:
    return x if isinstance(x, Decimal) else Decimal(str(x))


def xsum(xs: Iterable[Any]) -> Decimal:
    """Exact, order-independent sum."""
    with localcontext() as ctx:
        ctx.prec = 120
        t = Decimal(0)
        for x in xs:
            t += D(x)
        return t


def ts(s: str) -> datetime:
    return datetime.fromisoformat(s)


class Checks:
    """Named mandatory checks; a check fails with evidence, never silently."""

    def __init__(self) -> None:
        self.items: List[Dict[str, Any]] = []

    def add(self, name: str, ok: bool, detail: Any = None) -> bool:
        self.items.append({"check": name, "pass": bool(ok), "detail": detail})
        return bool(ok)

    @property
    def failed(self) -> List[Dict[str, Any]]:
        return [c for c in self.items if not c["pass"]]


# ================================================================================================ A. provenance
def verify_retrieval(ret_dir: Path, chk: Checks) -> Dict[str, Any]:
    man_p = ret_dir / "retrieval_manifest.json"
    man = json.loads(man_p.read_text(encoding="utf-8"))
    listed = {f["relative_path"].replace("\\", "/"): f for f in man["files"]}
    on_disk = {p.relative_to(ret_dir).as_posix() for p in ret_dir.rglob("*") if p.is_file()} - {"retrieval_manifest.json"}
    rows, bad = [], []
    for rel, f in sorted(listed.items()):
        p = ret_dir / rel
        got = sha256_file(p) if p.exists() else None
        ok = got == f["sha256"] and p.stat().st_size == f["size_bytes"]
        rows.append({"path": (ret_dir / rel).as_posix(), "sha256_manifest": f["sha256"], "sha256_actual": got,
                     "size_bytes": f["size_bytes"], "match": ok})
        if not ok:
            bad.append(rel)
    unexpected, missing = sorted(on_disk - set(listed)), sorted(set(listed) - on_disk)
    chk.add("A1 retrieval manifest: every listed file present with matching SHA-256 and size", not bad and not missing,
            {"files": len(listed), "mismatched": bad, "missing": missing})
    chk.add("A1 retrieval directory holds no unlisted file", not unexpected, {"unexpected": unexpected})
    chk.add("A1 retrieval manifest names the official parent and six FINISHED children",
            man["parent_run_id"] == PARENT_RUN and man["found_child_runs"] == 6 and
            sorted(c["run_id"] for c in man["child_runs"]) == sorted(CHILD_RUNS) and
            all(c["status"] == "FINISHED" for c in man["child_runs"]),
            {"parent": man["parent_run_id"], "children": [c["run_id"] for c in man["child_runs"]]})
    zip_p = ret_dir.with_suffix(".zip")
    zinfo = verify_zip(zip_p, ret_dir) if zip_p.exists() else {"present": False}
    if zip_p.exists():
        chk.add("A1 retrieval zip members equal the extracted files", zinfo["mismatches"] == [], zinfo)
    return {"manifest": {"path": man_p.as_posix(), "sha256": sha256_file(man_p)}, "files": rows,
            "unexpected": unexpected, "missing": missing, "zip": zinfo}


def verify_zip(zip_p: Path, extracted: Path) -> Dict[str, Any]:
    mism, n = [], 0
    with zipfile.ZipFile(zip_p) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            n += 1
            name = info.filename.replace("\\", "/")
            parts = name.split("/", 1)
            rel = parts[1] if parts[0] == extracted.name and len(parts) > 1 else name
            p = extracted / rel
            if not p.exists() or sha256_bytes(z.read(info)) != sha256_file(p):
                mism.append(name)
    return {"present": True, "path": zip_p.as_posix(), "sha256": sha256_file(zip_p), "members": n, "mismatches": mism}


def verify_supplement(sup_dir: Path, official_outputs: Mapping[str, Any], chk: Checks) -> Dict[str, Any]:
    man_p = sup_dir / "supplement_manifest.json"
    raw = man_p.read_bytes()
    man = json.loads(raw.decode("utf-8-sig"))
    by_name = {m["File"]: m for m in man}
    rows = []
    for rel, want in SUPPLEMENT_SHA256.items():
        p = sup_dir / rel
        got = sha256_file(p)
        name = Path(rel).name
        off_key = {"counterfactual_outcomes.jsonl.gz": "outcome_labels/counterfactual_outcomes.jsonl.gz",
                   "candidates.jsonl.gz": "candidate_inventory/candidates.jsonl.gz"}[name]
        off = official_outputs[off_key]
        ok = got == want == by_name[name]["ActualSHA256"] == off["sha256"]
        rows.append({"path": p.as_posix(), "sha256_expected": want, "sha256_actual": got,
                     "sha256_supplement_manifest": by_name[name]["ActualSHA256"],
                     "sha256_official_output": off["sha256"], "official_output_path": off["path"], "match": ok})
        chk.add(f"A3 supplement {name}: SHA-256 = expected = supplement manifest = official simulation output", ok, rows[-1])
    on_disk = {p.relative_to(sup_dir).as_posix() for p in sup_dir.rglob("*") if p.is_file()} - {"supplement_manifest.json"}
    chk.add("A3 supplement directory holds only the two declared files", on_disk == set(SUPPLEMENT_SHA256),
            {"files": sorted(on_disk)})
    zip_p = sup_dir.with_suffix(".zip")
    zinfo = verify_zip(zip_p, sup_dir) if zip_p.exists() else {"present": False}
    if zip_p.exists():
        chk.add("A3 supplement zip members equal the extracted files", zinfo["mismatches"] == [], zinfo)
    return {"manifest": {"path": man_p.as_posix(), "sha256": sha256_file(man_p)}, "files": rows, "zip": zinfo}


def verify_official_outputs(chk: Checks) -> Dict[str, Any]:
    """The published manifest's recorded hashes still hold for every official output and attempt report."""
    top_p = COHORT / "phase2_cohort1_simulation_manifest.json"
    top = json.loads(top_p.read_text(encoding="utf-8"))
    rows, bad = [], []
    for rel, meta in top["outputs"].items():
        got = sha256_file(Path(meta["path"]))
        rows.append({"path": meta["path"], "sha256_recorded": meta["sha256"], "sha256_actual": got, "rows": meta["rows"]})
        bad += [meta["path"]] if got != meta["sha256"] else []
    for name, meta in top["attempt_reports"].items():
        got = sha256_file(Path(meta["path"]))
        rows.append({"path": meta["path"], "sha256_recorded": meta["sha256"], "sha256_actual": got})
        bad += [meta["path"]] if got != meta["sha256"] else []
    rep = Path(top["report"]["path"])
    rows.append({"path": rep.as_posix(), "sha256_recorded": top["report"]["sha256"], "sha256_actual": sha256_file(rep)})
    bad += [rep.as_posix()] if sha256_file(rep) != top["report"]["sha256"] else []
    im = top["input_manifest"]
    rows.append({"path": im["path"], "sha256_recorded": im["sha256"], "sha256_actual": sha256_file(Path(im["path"]))})
    bad += [im["path"]] if sha256_file(Path(im["path"])) != im["sha256"] else []
    chk.add("A original simulation outputs, reports and input manifest match the published manifest hashes", not bad,
            {"checked": len(rows), "mismatched": bad})
    chk.add("A published manifest names the official attempt and parent run",
            top["attempt"] == ATTEMPT and top["parent_run_id"] == PARENT_RUN and
            sorted(top["child_run_ids"]) == sorted(CHILD_RUNS) and top["status"].startswith("PHASE 2 COHORT 1 SIMULATION"),
            {"attempt": top["attempt"], "parent": top["parent_run_id"], "status": top["status"]})
    return {"published_manifest": {"path": top_p.as_posix(), "sha256": sha256_file(top_p)}, "files": rows, "top": top}


class MlflowRest:
    """Read-only MLflow REST client (loopback only): GET run/experiment/artifacts, POST runs/search (a query)."""

    def __init__(self, uri: str) -> None:
        if urllib.parse.urlparse(uri).hostname not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("loopback tracking URI only")
        self.uri = uri.rstrip("/")

    def get(self, endpoint: str, **params: str) -> Any:
        with urllib.request.urlopen(f"{self.uri}{endpoint}?{urllib.parse.urlencode(params)}", timeout=30) as r:  # noqa: S310
            data = r.read()
        return data if endpoint == "/get-artifact" else json.loads(data)

    def search_children(self, exp_id: str, parent: str) -> List[Dict[str, Any]]:
        body = json.dumps({"experiment_ids": [exp_id], "filter": f"tags.mlflow.parentRunId = '{parent}'",
                           "max_results": 100}).encode()
        req = urllib.request.Request(f"{self.uri}/api/2.0/mlflow/runs/search", data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310
            return json.loads(r.read()).get("runs", [])

    def run(self, run_id: str) -> Dict[str, Any]:
        r = self.get("/api/2.0/mlflow/runs/get", run_id=run_id)["run"]
        return {"info": r["info"], "tags": {t["key"]: t["value"] for t in r["data"].get("tags", [])},
                "params": {p["key"]: p["value"] for p in r["data"].get("params", [])},
                "metrics": {m["key"]: m["value"] for m in r["data"].get("metrics", [])}}

    def artifact_sha(self, run_id: str, path: str) -> str:
        return sha256_bytes(self.get("/get-artifact", path=path, run_uuid=run_id))


def verify_mlflow(rest: MlflowRest, chk: Checks) -> Dict[str, Any]:
    p = rest.run(PARENT_RUN)
    exp = rest.get("/api/2.0/mlflow/experiments/get", experiment_id=p["info"]["experiment_id"])["experiment"]
    chk.add("A4 parent run FINISHED, tracking_status COMPLETE, in experiment V6_Phase2_Cohort1_ExecutionSimulation",
            p["info"]["status"] == "FINISHED" and p["tags"].get("tracking_status") == "COMPLETE" and exp["name"] == EXPERIMENT,
            {"status": p["info"]["status"], "tracking_status": p["tags"].get("tracking_status"),
             "experiment": exp["name"], "experiment_id": exp["experiment_id"]})
    want_tags = {"project": "V6", "phase": "Phase2_ExecutionSimulation", "experiment_type": "HistoricalScannerSimulation",
                 "model_training": "false", "run_purpose": "cohort1_execution_simulation",
                 "dataset_type": "historical_cohort1", "result_validity": "SIMULATION_RESULT_NOT_MODEL_RESULT"}
    chk.add("A4 parent tags declare a simulation (no model training)",
            all(p["tags"].get(k) == v for k, v in want_tags.items()), {k: p["tags"].get(k) for k in want_tags})
    kids = rest.search_children(p["info"]["experiment_id"], PARENT_RUN)
    kid_ids = sorted(k["info"]["run_id"] for k in kids)
    chk.add("A5 MLflow store: exactly the six expected children under the parent", kid_ids == sorted(CHILD_RUNS),
            {"found": kid_ids})
    children = []
    for i, rid in enumerate(CHILD_RUNS):
        c = rest.run(rid)
        ok = (c["info"]["status"] == "FINISHED" and c["tags"].get("tracking_status") == "COMPLETE"
              and c["tags"].get("mlflow.parentRunId") == PARENT_RUN and c["tags"].get("fold_id") == str(i)
              and c["params"].get("fold.id") == str(i) and c["info"]["experiment_id"] == p["info"]["experiment_id"]
              and c["tags"].get("model_training") == "false")
        chk.add(f"A5 child fold {i} ({rid}) FINISHED/COMPLETE, parent = official parent, fold index {i}", ok,
                {"status": c["info"]["status"], "parent": c["tags"].get("mlflow.parentRunId"),
                 "fold_id": c["tags"].get("fold_id"), "run_name": c["info"].get("run_name")})
        children.append({"fold": i, "run_id": rid, "run_name": c["info"].get("run_name"), "status": c["info"]["status"],
                         "params": c["params"], "metrics": c["metrics"], "tags": {k: v for k, v in c["tags"].items()
                                                                                  if not k.startswith("mlflow.log")}})
    # retrieved artifacts == bytes served by the MLflow store now
    arts = []
    for f in sorted(PARENT_DIR.rglob("*")):
        if f.is_file():
            rel = f.relative_to(PARENT_DIR).as_posix()
            arts.append({"run_id": PARENT_RUN, "artifact": rel, "sha256_local": sha256_file(f),
                         "sha256_store": rest.artifact_sha(PARENT_RUN, rel)})
    for i, rid in enumerate(CHILD_RUNS):
        for f in sorted((RETRIEVAL / "folds").glob(f"*__fold_{i}_{rid[:8]}/fold/*")):
            rel = f"fold/{f.name}"
            arts.append({"run_id": rid, "artifact": rel, "sha256_local": sha256_file(f),
                         "sha256_store": rest.artifact_sha(rid, rel)})
    bad = [a for a in arts if a["sha256_local"] != a["sha256_store"]]
    chk.add("A2 every retrieved artifact is byte-identical to the MLflow store", not bad and len(arts) >= 20,
            {"artifacts": len(arts), "mismatched": bad})
    return {"experiment": {"name": exp["name"], "experiment_id": exp["experiment_id"]},
            "parent": {"run_id": PARENT_RUN, "status": p["info"]["status"], "run_name": p["info"].get("run_name"),
                       "tags": {k: v for k, v in p["tags"].items() if not k.startswith("mlflow.log")},
                       "params": p["params"], "metrics": p["metrics"]},
            "children": children, "artifacts": arts}


def verify_lineage(ml: Mapping[str, Any], chk: Checks, now_fingerprints: Mapping[str, str]) -> Dict[str, Any]:
    lin = json.loads((PARENT_DIR / "lineage" / "run_lineage.json").read_text(encoding="utf-8"))
    cost = json.loads((PARENT_DIR / "config" / "cost_config.json").read_text(encoding="utf-8"))
    owner = json.loads(OWNER_RECORD.read_text(encoding="utf-8"))["decisions"]["D1_cost_profile"]["cost_profile"]
    im = json.loads(INPUT_MANIFEST.read_text(encoding="utf-8"))
    params, tags = ml["parent"]["params"], ml["parent"]["tags"]
    im_sha = sha256_file(INPUT_MANIFEST)
    ds = lin["dataset"]
    chk.add("A6 dataset manifest SHA-256: lineage = MLflow param = MLflow tag = file on disk",
            ds["dataset_manifest_sha256"] == params.get("input_manifest.file_sha256") ==
            tags.get("dataset_manifest_sha256") == im_sha,
            {"lineage": ds["dataset_manifest_sha256"], "param": params.get("input_manifest.file_sha256"), "file": im_sha})
    rel_id = f"phase2-sim-input-cohort1-v1:{im['content_sha256'][:16]}"
    chk.add("A6 dataset release id: lineage = MLflow dataset_id tag = derived from the frozen content hash",
            ds["dataset_release_id"] == tags.get("dataset_id") == rel_id and
            params.get("input_manifest.content_sha256") == im["content_sha256"],
            {"lineage": ds["dataset_release_id"], "tag": tags.get("dataset_id"), "derived": rel_id})
    chk.add("A6 scanner code fingerprint: MLflow param = lineage = current scanner_v6 code",
            params.get("scanner.code_fingerprint") == now_fingerprints["scanner"] and
            lin["execution"]["scanner_strategy_version"] == f"scanner_v6@{now_fingerprints['scanner'][:16]}",
            {"param": params.get("scanner.code_fingerprint"), "current": now_fingerprints["scanner"]})
    chk.add("A6 simulation code fingerprint: MLflow param = current simulation modules",
            params.get("phase2.code_fingerprint") == now_fingerprints["phase2"],
            {"param": params.get("phase2.code_fingerprint"), "current": now_fingerprints["phase2"]})
    prof = cost["cost_profile"]
    chk.add("A6 cost configuration: cost_config = owner record D1 = lineage/param hash = recomputed profile hash",
            all(str(prof.get(k)) == str(v) for k, v in owner.items()) and
            cost["cost_profile_sha256"] == lin["execution"]["execution_cost_config_sha256"] ==
            params.get("spec.cost_profile_sha256") == now_fingerprints["cost_profile"],
            {"profile": {k: prof.get(k) for k in ("spread_half_bps", "slippage_bps", "fee_bps", "tax_bps",
                                                  "fixed_fee_per_order", "per_contract_fee")},
             "sha256": cost["cost_profile_sha256"], "recomputed": now_fingerprints["cost_profile"]})
    return {"lineage": lin, "cost_config": cost, "owner_cost_profile": owner, "input_manifest_sha256": im_sha,
            "dataset_release_id": rel_id}


# ================================================================================================ B. accounting
def candidate_accounting(cands: Sequence[Mapping[str, Any]], outcomes: Sequence[Mapping[str, Any]],
                         ledger: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    probs: List[str] = []
    cid = [c["candidate_id"] for c in cands]
    oid = [o["candidate_id"] for o in outcomes]
    lid = [o["candidate_id"] for o in ledger]
    for name, ids in (("candidate", cid), ("outcome", oid), ("ledger", lid)):
        dup = [k for k, n in Counter(ids).items() if n > 1]
        if dup:
            probs.append(f"duplicate {name} ids: {dup[:5]}")
    if set(cid) != set(oid):
        probs.append("candidate ids != outcome ids")
    part = {c["candidate_id"]: c["partition"] for c in cands}
    by_o = {o["candidate_id"]: o for o in outcomes}
    dev = {i for i in cid if part[i] == "DEVELOPMENT"}
    hold = {i for i in cid if part[i] == "FINAL_HOLDOUT_SEALED"}
    other_part = set(cid) - dev - hold
    executed = {i for i in dev if by_o.get(i, {}).get("outcome_state") in EXECUTED}
    excluded = {i for i in dev if by_o.get(i, {}).get("outcome_state") == "EXCLUDED"}
    other_dev = dev - executed - excluded
    if other_part:
        probs.append(f"candidates with unknown partition: {sorted(other_part)[:5]}")
    if other_dev:
        probs.append(f"development candidates neither executed nor excluded: "
                     f"{Counter(by_o[i]['outcome_state'] for i in other_dev)}")
    if set(lid) != executed:
        probs.append(f"ledger ids != executed outcome ids (ledger-only {len(set(lid) - executed)}, "
                     f"outcome-only {len(executed - set(lid))})")
    bad_hold = [i for i in hold if by_o[i]["outcome_state"] != "SEALED_HOLDOUT"]
    if bad_hold:
        probs.append(f"holdout candidates not SEALED_HOLDOUT: {bad_hold[:5]}")
    sets = {"executed": executed, "excluded": excluded, "holdout": hold}
    for a in sets:
        for b in sets:
            if a < b and sets[a] & sets[b]:
                probs.append(f"{a} and {b} overlap")
    reasons = Counter(by_o[i]["outcome_reason"] for i in excluded)
    unknown = sorted(set(reasons) - set(PRIMARY_EXCLUSION_REASONS))
    if unknown:
        probs.append(f"unknown primary exclusion reasons: {unknown}")
    counts = {"development": len(dev), "executed": len(executed), "excluded": len(excluded), "holdout": len(hold),
              "total": len(cid)}
    if counts["executed"] + counts["excluded"] + counts["holdout"] != counts["total"]:
        probs.append("executed + excluded + holdout != total")
    return {"counts": counts, "unique": {"candidate_ids": len(set(cid)), "outcome_ids": len(set(oid)),
                                         "ledger_ids": len(set(lid))},
            "exclusion_reasons": {r: reasons.get(r, 0) for r in PRIMARY_EXCLUSION_REASONS},
            "unknown_exclusion_reasons": unknown, "problems": probs,
            "id_set_sha256": {k: hashlib.sha256(canonical(sorted(v))).hexdigest() for k, v in sets.items()}}


HOLDOUT_FORBIDDEN_FIELDS = ("net_r", "gross_r", "cost_r", "exit_price", "entry_price", "exit_reason",
                            "label_available_ts_utc", "gross_pnl_per_share", "net_pnl_per_share")


def holdout_violations(hold: Sequence[Mapping[str, Any]], ledger_ids: set, cf_ids: set) -> List[str]:
    """Sealing invariants for final-holdout outcome records: state SEALED_HOLDOUT, no outcome/PnL field, decision on or
    after the holdout start, never in the trade ledger or the counterfactual set."""
    bad = []
    for o in hold:
        cid = o["candidate_id"]
        if o.get("outcome_state") != "SEALED_HOLDOUT":
            bad.append(f"{cid}: state {o.get('outcome_state')}")
        leaked = sorted(k for k in HOLDOUT_FORBIDDEN_FIELDS if k in o)
        if leaked:
            bad.append(f"{cid}: outcome fields present {leaked}")
        if ts(o["decision_ts_utc"]) < HOLDOUT_START:
            bad.append(f"{cid}: decision before the holdout start")
        if cid in ledger_ids or cid in cf_ids:
            bad.append(f"{cid}: in the trade ledger or counterfactual set")
    return bad


# ================================================================================================ C. trades / costs / labels
def expected_trade_values(rec: Mapping[str, Any]) -> Dict[str, Decimal]:
    entry, exit_, stop = D(rec["entry_price"]), D(rec["exit_price"]), D(rec["stop_loss"])
    sign = 1 if rec["side"] == "long" else -1
    risk = abs(entry - stop)
    gross = (exit_ - entry) * sign
    spread = entry * SPREAD_BPS / BPS + exit_ * SPREAD_BPS / BPS
    slip = entry * SLIPPAGE_BPS / BPS + exit_ * SLIPPAGE_BPS / BPS
    total = (entry + exit_) * Decimal("0.0002")
    return {"risk_per_share": risk, "gross_pnl_per_share": gross, "spread_cost_per_share": spread,
            "slippage_cost_per_share": slip, "commission_per_share": Decimal(0), "other_fees_per_share": Decimal(0),
            "total_cost_per_share": total, "net_pnl_per_share": gross - total, "gross_r": gross / risk,
            "spread_cost_r": spread / risk, "slippage_cost_r": slip / risk, "cost_r": total / risk,
            "net_r": (gross - total) / risk}


def check_trade(rec: Mapping[str, Any], cost_model: Optional[Callable[[str, Decimal], Decimal]] = None) -> List[str]:
    """Per-trade arithmetic: per-share fields exact; R fields to 1e-24; spread and slippage are separate 1 bp/fill
    components (total = spread + slippage, never a doubled single component); state consistent with net R."""
    cid = rec["candidate_id"]
    e = expected_trade_values(rec)
    probs = []
    for k in ("risk_per_share", "gross_pnl_per_share", "spread_cost_per_share", "slippage_cost_per_share",
              "commission_per_share", "other_fees_per_share", "total_cost_per_share", "net_pnl_per_share"):
        if D(rec[k]) != e[k]:
            probs.append(f"{cid} {k} {rec[k]} != {e[k]}")
    for k in ("gross_r", "spread_cost_r", "slippage_cost_r", "cost_r", "net_r"):
        if abs(D(rec[k]) - e[k]) > R_TOL:
            probs.append(f"{cid} {k} {rec[k]} != {e[k]}")
    if D(rec["commission_r"]) != 0 or D(rec["other_fees_r"]) != 0:
        probs.append(f"{cid} non-zero commission/other fees")
    if D(rec["spread_cost_per_share"]) + D(rec["slippage_cost_per_share"]) != D(rec["total_cost_per_share"]):
        probs.append(f"{cid} total cost != spread + slippage")
    if abs((D(rec["gross_r"]) - D(rec["cost_r"])) - D(rec["net_r"])) > R_TOL:
        probs.append(f"{cid} net_r != gross_r - cost_r")
    if cost_model is not None:
        got = cost_model(rec["side"], D(rec["entry_price"])) + cost_model("exit_" + rec["side"], D(rec["exit_price"]))
        if got != D(rec["total_cost_per_share"]):
            probs.append(f"{cid} TransactionCostModel total {got} != recorded {rec['total_cost_per_share']}")
    st, reason, net = rec["outcome_state"], rec.get("exit_reason"), D(rec["net_r"])
    want = ("TIMEOUT" if reason == "TIMEOUT" else "AMBIGUOUS" if reason == "AMBIGUOUS_STOP_FIRST" else
            "POSITIVE" if net > 0 else "NEGATIVE" if net < 0 else "NEUTRAL")
    if st != want:
        probs.append(f"{cid} state {st} != {want} (exit {reason}, net {net})")
    return probs


def binary_target(rec: Mapping[str, Any]) -> Optional[int]:
    """AUDIT-ONLY classification: 1 (TAKE) iff resolved cost-adjusted net R > 0, 0 (SKIP) iff <= 0; None for
    ambiguous / invalid / right-censored / excluded / holdout / not-simulatable records. Never uses exit reason or
    gross R. Not an approved training label."""
    if rec.get("outcome_state") not in RESOLVED_FOR_BINARY or rec.get("net_r") is None:
        return None
    return 1 if D(rec["net_r"]) > 0 else 0


def actual_cost_model() -> Callable[[str, Decimal], Decimal]:
    from ..simulator.costs import TransactionCostModel
    from ..simulator.models import OrderSide
    from .spec import approved_cost_profile

    m = TransactionCostModel(approved_cost_profile())
    side_of = {"long": OrderSide.BUY, "short": OrderSide.SELL, "exit_long": OrderSide.SELL, "exit_short": OrderSide.BUY}
    return lambda which, px: m.compute(side=side_of[which], raw_price=px, quantity=Decimal(1),
                                       multiplier=Decimal(1)).total_cost


def trade_metrics(records: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    ex = sorted((r for r in records if r["outcome_state"] in EXECUTED),
                key=lambda r: (r["label_available_ts_utc"], r["decision_ts_utc"], r["candidate_id"]))
    net = [D(r["net_r"]) for r in ex]
    wins, losses = [x for x in net if x > 0], [x for x in net if x < 0]
    with localcontext() as ctx:
        ctx.prec = 120
        cum = peak = dd = Decimal(0)
        for x in net:
            cum += x
            peak = max(peak, cum)
            dd = max(dd, peak - cum)
    n = len(ex)
    sn, sw, sl = xsum(net), xsum(wins), xsum(losses)
    return {"candidates": len(records), "executed_trades": n, "gross_r": xsum(r["gross_r"] for r in ex),
            "spread_cost_r": xsum(r["spread_cost_r"] for r in ex), "slippage_cost_r": xsum(r["slippage_cost_r"] for r in ex),
            "commission_r": xsum(r["commission_r"] for r in ex), "other_fees_r": xsum(r["other_fees_r"] for r in ex),
            "total_cost_r": xsum(r["cost_r"] for r in ex), "net_r": sn,
            "net_expectancy_r": (sn / n) if n else None, "profit_factor": (sw / -sl) if sl < 0 else None,
            "max_drawdown_r": dd, "wins": len(wins), "losses": len(losses)}


def primary_reconciliation(ledger: Sequence[Mapping[str, Any]], outcomes: Sequence[Mapping[str, Any]],
                           dev_ids: set, cost_model: Optional[Callable[[str, Decimal], Decimal]]) -> Dict[str, Any]:
    by_o = {o["candidate_id"]: o for o in outcomes}
    probs: List[str] = []
    field_mismatch = []
    for r in ledger:
        o = by_o.get(r["candidate_id"])
        if o is None:
            probs.append(f"ledger record {r['candidate_id']} missing from outcomes")
            continue
        diff = sorted(k for k in set(r) & set(o) if r[k] != o[k])
        extra = sorted(set(r) ^ set(o))
        if diff or extra:
            field_mismatch.append({"candidate_id": r["candidate_id"], "different": diff, "not_shared": extra})
        if r["candidate_id"] not in dev_ids:
            probs.append(f"ledger record {r['candidate_id']} is not a development candidate")
        probs += check_trade(r, cost_model)
    if field_mismatch:
        probs.append(f"{len(field_mismatch)} ledger/outcome records differ")
    states = Counter(r["outcome_state"] for r in ledger)
    targets = Counter(binary_target(r) for r in ledger)
    to = [r for r in ledger if r["outcome_state"] == "TIMEOUT"]
    m = trade_metrics(ledger)
    return {"records": len(ledger), "states": {s: states.get(s, 0) for s in
                                               ("POSITIVE", "NEGATIVE", "NEUTRAL", "TIMEOUT", "AMBIGUOUS",
                                                "INVALID_DATA", "RIGHT_CENSORED")},
            "exit_reasons": dict(sorted(Counter(r["exit_reason"] for r in ledger).items())),
            "binary_audit_only": {"TAKE": targets.get(1, 0), "SKIP": targets.get(0, 0), "UNLABELLED": targets.get(None, 0),
                                  "rule": "TAKE=1 iff resolved net_r > 0; SKIP=0 iff resolved net_r <= 0; "
                                          "AMBIGUOUS/INVALID/RIGHT_CENSORED/unsupported: no label",
                                  "status": "AUDIT ONLY — not an approved training label; no training dataset created"},
            "timeout_split": {"positive": sum(1 for r in to if D(r["net_r"]) > 0),
                              "negative": sum(1 for r in to if D(r["net_r"]) < 0),
                              "zero": sum(1 for r in to if D(r["net_r"]) == 0)},
            "trades_with_exact_cost_and_r": len(ledger) - len({p.split()[0] for p in probs if " " in p}),
            "field_mismatches": field_mismatch, "metrics": m, "problems": probs}


# ================================================================================================ D. counterfactuals
def _grid(x: Decimal) -> Decimal:
    from decimal import ROUND_HALF_UP

    q = x / Decimal("0.01")
    return x if q == q.to_integral_value() else q.to_integral_value(rounding=ROUND_HALF_UP) * Decimal("0.01")


def not_simulatable_reason(cand: Mapping[str, Any], exec_px: Decimal) -> str:
    """Recompute from the candidate's own recorded levels/pools why no level set exists at the executable entry."""
    long_ = cand["side"] == "long"
    f = cand["feature_snapshot"]
    e = _grid(exec_px)
    sl = _grid(D(f["sweep_low"]) - Decimal("0.02")) if long_ else _grid(D(f["sweep_high"]) + Decimal("0.02"))
    if (long_ and e <= sl) or (not long_ and e >= sl):
        return "ENTRY_AT_OR_BEYOND_STRUCTURAL_STOP"
    pools = [p for p in cand["pools_snapshot_active"] if p["status"] == "ACTIVE" and
             ((p["side"] == "BSL" and D(p["price"]) > e) if long_ else (p["side"] == "SSL" and D(p["price"]) < e))]
    if not pools:
        return "NO_ACTIVE_OPPOSING_POOL_BEYOND_ENTRY"
    pools.sort(key=lambda p: ((D(p["price"]) if long_ else -D(p["price"])), int(p["formed_index"]), p["pool_id"]))
    tp = _grid(D(pools[0]["price"]) - Decimal("0.01")) if long_ else _grid(D(pools[0]["price"]) + Decimal("0.01"))
    if (long_ and tp <= e) or (not long_ and tp >= e):
        return "TARGET_AT_OR_BEHIND_EXECUTABLE_ENTRY"
    return "LEVELS_EXIST"


def counterfactual_reconciliation(cfs: Sequence[Mapping[str, Any]], cands: Sequence[Mapping[str, Any]],
                                  outcomes: Sequence[Mapping[str, Any]], ledger: Sequence[Mapping[str, Any]],
                                  cost_model: Optional[Callable[[str, Decimal], Decimal]]) -> Dict[str, Any]:
    probs: List[str] = []
    ids = [c["candidate_id"] for c in cfs]
    by_c = {c["candidate_id"]: c for c in cands}
    by_o = {o["candidate_id"]: o for o in outcomes}
    led = {r["candidate_id"] for r in ledger}
    dup = [k for k, n in Counter(ids).items() if n > 1]
    if dup:
        probs.append(f"duplicate counterfactual ids {dup[:5]}")
    missing = sorted(set(ids) - set(by_c))
    if missing:
        probs.append(f"counterfactual ids not in the candidate inventory: {missing[:5]}")
    overlap = sorted(set(ids) & led)
    if overlap:
        probs.append(f"counterfactual ids overlap executed trades: {overlap[:5]}")
    wrong_src = [c["candidate_id"] for c in cfs if c.get("source") != CF_SOURCE]
    if wrong_src:
        probs.append(f"{len(wrong_src)} counterfactual records without source {CF_SOURCE}")
    for c in cfs:
        o = by_o.get(c["candidate_id"], {})
        if o.get("outcome_state") != "EXCLUDED" or o.get("outcome_reason") != c.get("counterfactual_of"):
            probs.append(f"{c['candidate_id']}: counterfactual_of {c.get('counterfactual_of')} != primary "
                         f"{o.get('outcome_state')}:{o.get('outcome_reason')}")
        if by_c.get(c["candidate_id"], {}).get("partition") != "DEVELOPMENT":
            probs.append(f"{c['candidate_id']}: counterfactual for a non-development candidate")
    # every primary rejection by one of the three execution rules has exactly one counterfactual
    rejected = {o["candidate_id"] for o in outcomes if o["outcome_state"] == "EXCLUDED"
                and o["outcome_reason"] in COUNTERFACTUAL_REASONS}
    if rejected != set(ids):
        probs.append(f"rule-rejected primary ids != counterfactual ids ({len(rejected)} vs {len(set(ids))})")
    sim = [c for c in cfs if c["outcome_state"] in EXECUTED]
    ns = [c for c in cfs if c["outcome_state"] == "NOT_SIMULATABLE"]
    other = [c for c in cfs if c["outcome_state"] not in EXECUTED and c["outcome_state"] != "NOT_SIMULATABLE"]
    if other:
        probs.append(f"unexpected counterfactual states {Counter(c['outcome_state'] for c in other)}")
    for c in sim:
        probs += [f"cf {p}" for p in check_trade(c, cost_model)]
    ns_rows = []
    for c in ns:
        cand = by_c[c["candidate_id"]]
        recomputed = not_simulatable_reason(cand, D(c["executable_entry_price"]))
        prim = by_o[c["candidate_id"]]
        rec_msg = c.get("outcome_reason") or ""
        consistent = (recomputed == "TARGET_AT_OR_BEHIND_EXECUTABLE_ENTRY" and "wrong side" in rec_msg) or \
                     (recomputed == "NO_ACTIVE_OPPOSING_POOL_BEYOND_ENTRY" and "no active opposing" in rec_msg) or \
                     (recomputed == "ENTRY_AT_OR_BEYOND_STRUCTURAL_STOP" and "beyond structural SL" in rec_msg)
        ns_rows.append({"candidate_id": c["candidate_id"], "symbol": c["symbol"], "decision_ts_utc": c["decision_ts_utc"],
                        "side": c["side"], "counterfactual_of": c["counterfactual_of"],
                        "primary_detail": (prim.get("detail") or {}).get("message"), "recorded_reason": rec_msg,
                        "executable_entry_price": c["executable_entry_price"], "recomputed_reason": recomputed,
                        "consistent": consistent, "has_trade_fields": any(k in c for k in ("net_r", "exit_price"))})
        if not consistent or ns_rows[-1]["has_trade_fields"]:
            probs.append(f"NOT_SIMULATABLE {c['candidate_id']}: recorded '{rec_msg}' vs recomputed {recomputed}")
    return {"records": len(cfs), "unique_ids": len(set(ids)),
            "by_reason": {r: sum(1 for c in cfs if c.get("counterfactual_of") == r) for r in COUNTERFACTUAL_REASONS},
            "by_state": dict(sorted(Counter(c["outcome_state"] for c in cfs).items())),
            "simulated": len(sim), "not_simulatable": len(ns), "not_simulatable_records": ns_rows,
            "ns_by_reason": dict(Counter(c["counterfactual_of"] for c in ns)),
            "in_candidate_inventory": len(set(ids) & set(by_c)), "overlap_with_executed_trades": len(overlap),
            "metrics": trade_metrics(sim), "binary_audit_only": dict(Counter(
                {1: "TAKE", 0: "SKIP", None: "UNLABELLED"}[binary_target(c)] for c in cfs)),
            "policy": "research/counterfactual evidence only; never executed strategy trades; never mixed into a "
                      "primary label set", "problems": probs}


# ================================================================================================ E. missing input windows
def missing_input_audit(cands: Sequence[Mapping[str, Any]], outcomes: Sequence[Mapping[str, Any]],
                        ledger_ids: set, cf_ids: set, cls_records: Sequence[Mapping[str, Any]],
                        bars_present: Optional[Callable[[Mapping[str, Any], List[str]], List[str]]] = None) -> Dict[str, Any]:
    by_o = {o["candidate_id"]: o for o in outcomes}
    rows, probs = [], []
    idx: Dict[str, List[Mapping[str, Any]]] = {}
    for r in cls_records:
        idx.setdefault(r["symbol"], []).append(r)
    for c in sorted((c for c in cands if c.get("input_window_missing_bars")),
                    key=lambda c: (c["decision_ts_utc"], c["symbol"])):
        ws, d = c["source_5m"]["window_start_date"], c["trading_date"]
        ev = [r for r in idx.get(c["symbol"], []) if ws <= r["trading_date"] <= d
              and r["timestamp_start_utc"] < c["decision_bar_start_utc"] and r["trading_session"] == "REGULAR"]
        ev_counts = dict(Counter(r["classification"] for r in ev))
        state, reason = QR.classify_input_window(c["input_window_missing_bars"])
        present = bars_present(c, sorted(r["timestamp_start_utc"] for r in ev)) if bars_present else None
        o = by_o[c["candidate_id"]]
        row = {"candidate_id": c["candidate_id"], "symbol": c["symbol"], "trading_date": d, "scanner_window_start": ws,
               "recorded_missing_bars": c["input_window_missing_bars"],
               "missing_bars": sum(c["input_window_missing_bars"].values()),
               "gap_classification_evidence": ev_counts,
               "evidence_intervals": sorted({r["interval_id"].rsplit("_", 2)[0] + "_" + r["trading_date"] for r in ev}),
               "evidence_events": sorted({str((r.get("evidence_details") or {}).get("event_id"))
                                          for r in ev if (r.get("evidence_details") or {}).get("event_id")}),
               "evidence_basis": sorted({r.get("evidence_basis") for r in ev}),
               "canonical_bars_present_at_missing_timestamps": present,
               "primary_outcome": o["outcome_state"], "primary_reason": o.get("outcome_reason"),
               "primary_executed_trade": c["candidate_id"] in ledger_ids,
               "in_counterfactual_set": c["candidate_id"] in cf_ids,
               "restriction_state": state, "restriction_reason": reason}
        if ev_counts != {k: int(v) for k, v in c["input_window_missing_bars"].items()}:
            probs.append(f"{c['symbol']} {d}: recorded {c['input_window_missing_bars']} != classification evidence {ev_counts}")
        if present:
            probs.append(f"{c['symbol']} {d}: canonical bars exist at 'missing' timestamps {present[:3]}")
        rows.append(row)
    return {"records": rows, "count": len(rows),
            "halt_bars": sum(r["recorded_missing_bars"].get("VERIFIED_MARKET_WIDE_HALT", 0) for r in rows),
            "provider_gap_bars": sum(r["recorded_missing_bars"].get("PROVIDER_DATA_GAP", 0) for r in rows),
            "policy": "no artificial candles; verified market-wide halts keep provenance and follow the existing calendar/"
                      "eligibility rules; provider-gap windows are quarantined from ML training eligibility",
            "problems": probs}


def canonical_bars_present_fn(input_manifest: Mapping[str, Any]) -> Callable[[Mapping[str, Any], List[str]], List[str]]:
    """Returns a checker reading only the canonical Parquet files of the candidate's window dates (read-only)."""
    import pyarrow.parquet as pq

    def check(c: Mapping[str, Any], starts: List[str]) -> List[str]:
        want = set(starts)
        dates = {s[:10] for s in starts} | {c["trading_date"]}
        found: List[str] = []
        for seg in input_manifest["content"]["symbols"][c["symbol"]]["segments"]:
            man = json.loads(Path(seg["manifest"]).read_text(encoding="utf-8"))
            for fp in man["file_paths"]:
                fpn = fp.replace("\\", "/")
                if not any(f"trading_date={d}" in fpn for d in dates):
                    continue
                t = pq.read_table(fp, columns=["timestamp_start_utc", "trading_session", "provider_symbol"])
                for r in t.to_pylist():
                    if r["provider_symbol"] == c["symbol"] and r["trading_session"] == "REGULAR" and \
                            r["timestamp_start_utc"].isoformat() in want:
                        found.append(r["timestamp_start_utc"].isoformat())
        return sorted(found)

    return check


# ================================================================================================ F. folds
def fold_reconciliation(dev_outcomes: Sequence[Mapping[str, Any]], fold_summary: Mapping[str, Any],
                        child_folds: Mapping[int, Mapping[str, Any]],
                        mlflow_children: Optional[Sequence[Mapping[str, Any]]] = None) -> Dict[str, Any]:
    """Test membership = development records with decision in [test_start, test_end) and label available before the
    holdout start (the official purge rule). ``dev_outcomes`` must contain development records only."""
    probs: List[str] = []
    if any(o["outcome_state"] == "SEALED_HOLDOUT" for o in dev_outcomes):
        probs.append("holdout records passed to the fold reconciliation")
    holdout = ts(fold_summary["protocol"]["final_holdout_start_utc"])
    rows, seen = [], {}
    for f in fold_summary["folds"]:
        i = f["fold_index"]
        w = f["window"]
        t0, t1 = ts(w["test_start"]), ts(w["test_end"])
        mem = [o for o in dev_outcomes if t0 <= ts(o["decision_ts_utc"]) < t1 and
               ts(o.get("label_available_ts_utc") or o["decision_ts_utc"]) < holdout]
        ids = sorted(o["candidate_id"] for o in mem)
        for x in ids:
            if x in seen:
                probs.append(f"candidate {x} in test windows of folds {seen[x]} and {i}")
            seen[x] = i
        m = trade_metrics(mem)
        ids_sha = hashlib.sha256(canonical(ids)).hexdigest()
        cf = child_folds.get(i)
        cmp_child = {}
        if cf is None:
            probs.append(f"fold {i}: child artifact missing")
        else:
            tm = cf["test_metrics"]
            cmp_child = {"window_equal": cf["window"] == w, "ids_sha_equal": cf["test_candidate_ids_sha256"] == ids_sha,
                         "count_equal": cf["counts"]["test"] == len(ids) and tm["executed_trades"] == m["executed_trades"],
                         "net_equal": D(tm["net_r"]) == m["net_r"], "gross_equal": D(tm["gross_r"]) == m["gross_r"],
                         "cost_equal": D(tm["total_cost_r"]) == m["total_cost_r"],
                         "pf_equal": (tm["profit_factor"] is None and m["profit_factor"] is None) or
                                     (tm["profit_factor"] is not None and m["profit_factor"] is not None and
                                      abs(D(tm["profit_factor"]) - m["profit_factor"]) <= R_TOL),
                         "mdd_equal": D(tm["max_drawdown_r"]) == m["max_drawdown_r"], "status": cf["status"]}
            if not all(v for k, v in cmp_child.items() if k != "status") or cf["status"] != "COMPLETE":
                probs.append(f"fold {i}: recomputation differs from the child artifact {cmp_child}")
        cmp_ml = {}
        if mlflow_children is not None:
            ch = mlflow_children[i]
            mets, prm = ch["metrics"], ch["params"]
            cmp_ml = {"run_id": ch["run_id"],
                      "params_window_equal": all(prm.get(f"fold.{k}_utc") == w[k] for k in
                                                 ("train_start", "train_end", "val_start", "val_end", "test_start", "test_end")),
                      "params_ids_sha_equal": prm.get("fold.test_candidate_ids_sha256") == ids_sha,
                      "metric_candidates": mets.get("test.candidates") == len(ids),
                      "metric_trades": mets.get("test.executed_trades") == m["executed_trades"],
                      "metric_net_r": abs(mets.get("test.net_r", 1e9) - float(m["net_r"])) < 1e-9,
                      "metric_gross_r": abs(mets.get("test.gross_r", 1e9) - float(m["gross_r"])) < 1e-9}
            if not all(v for k, v in cmp_ml.items() if k != "run_id"):
                probs.append(f"fold {i}: MLflow child run differs {cmp_ml}")
        rows.append({"fold": i, "window": w, "test_candidates": len(ids), "test_candidate_ids_sha256": ids_sha,
                     "metrics": m, "child_artifact_match": cmp_child, "mlflow_child_match": cmp_ml})
    for a, b in zip(fold_summary["folds"], fold_summary["folds"][1:]):
        if a["window"]["test_end"] != b["window"]["test_start"]:
            probs.append(f"fold {a['fold_index']}/{b['fold_index']} test windows not contiguous")
    t0, t1 = ts(fold_summary["folds"][0]["window"]["test_start"]), ts(fold_summary["folds"][-1]["window"]["test_end"])
    union = [o for o in dev_outcomes if t0 <= ts(o["decision_ts_utc"]) < t1]
    um = trade_metrics(union)
    if um["candidates"] != sum(r["test_candidates"] for r in rows) or \
            um["executed_trades"] != sum(r["metrics"]["executed_trades"] for r in rows) or \
            um["net_r"] != xsum(r["metrics"]["net_r"] for r in rows) or \
            um["gross_r"] != xsum(r["metrics"]["gross_r"] for r in rows):
        probs.append("fold sums do not reconcile with the OOS union")
    return {"folds": rows, "oos_union": um, "test_window": [t0.isoformat(), t1.isoformat()], "problems": probs}


# ================================================================================================ report guard
FORBIDDEN_CLAIMS = (
    r"phase\s*3\s+(is\s+|has\s+been\s+)?(approved|authori[sz]ed|started|complete[d]?|begun)",
    r"\b(we|i)\s+trained\b", r"\btrained\s+(a|the|an)\s+(ml\s+|machine[- ]learning\s+)?model\b",
    r"\bprofitable\s+(ml\s+|machine[- ]learning\s+)?model\b", r"\bmodel\s+is\s+profitable\b",
    r"\bready\s+for\s+(live|deployment|production)\b", r"\bdeployed\b(?!\s+nothing)",
)
REQUIRED_STATEMENTS = ("does NOT authorise Phase 3", "not a model-performance claim", "Phase 1 is not complete",
                       "no model was trained")


def check_report_claims(md: str) -> List[str]:
    probs = [f"forbidden claim /{p}/" for p in FORBIDDEN_CLAIMS if re.search(p, md, flags=re.I)]
    probs += [f"missing statement '{s}'" for s in REQUIRED_STATEMENTS if s.lower() not in md.lower()]
    return probs


# ================================================================================================ tests evidence
def parse_junit(label: str, path: Path) -> Dict[str, Any]:
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root)
    tot = {k: sum(int(s.get(k, 0)) for s in suites) for k in ("tests", "failures", "errors", "skipped")}
    skips = Counter(sk.get("message") for s in suites for tc in s.iter("testcase") for sk in tc.findall("skipped"))
    failed = [f"{tc.get('classname')}::{tc.get('name')}" for s in suites for tc in s.iter("testcase")
              if tc.find("failure") is not None or tc.find("error") is not None]
    return {"label": label, "junit_path": path.as_posix(), "junit_sha256": sha256_file(path),
            "tests": tot["tests"], "passed": tot["tests"] - tot["failures"] - tot["errors"] - tot["skipped"],
            "failed": tot["failures"], "errors": tot["errors"], "skipped": tot["skipped"],
            "time_s": round(sum(float(s.get("time", 0)) for s in suites), 1),
            "skip_reasons": dict(skips), "failing_tests": failed,
            "timestamp": suites[0].get("timestamp") if suites else None}


REQUIRED_TEST_RUNS = ("new-final-audit", "related-phase2-labels-simulator-provenance")
# Failures outside this audit's scope, found while running the full suite. Listed openly, never silently skipped: the
# full-suite run keeps the failure, the report shows it, and the check demands an evidence run in which it passes.
KNOWN_OUT_OF_SCOPE_FAILURES = {
    "ml_data.tests.india.test_archive::test_option_archive_policy_dry_run_dedup_and_expired_retention": {
        "cause": "pre-existing wall-clock dependency: the fixture's NIFTY option expiry 2026-12-03 is compared with "
                 "datetime.now() in ml_data/india/archive.py; from 2026-12-04 the contract counts as expired and "
                 "selected_count is 0 instead of 2",
        "evidence_run": "evidence-frozen-clock-india-archive",
        "relation_to_audit": "none: India option archive; no file it imports or tests was changed by this audit",
        "action": "not fixed (outside the Phase 2 audit scope); fixing the test fixture needs owner approval"},
}


def _junit_passed_names(path: Path) -> set:
    root = ET.parse(path).getroot()
    return {f"{tc.get('classname')}::{tc.get('name')}" for tc in root.iter("testcase")
            if tc.find("failure") is None and tc.find("error") is None and tc.find("skipped") is None}


def junit_verdicts(tests: Sequence[Mapping[str, Any]], paths: Mapping[str, Path]) -> Dict[str, Any]:
    by = {t["label"]: t for t in tests}
    req = {lbl: ({k: by[lbl][k] for k in ("tests", "passed", "failed", "errors", "skipped")} if lbl in by else "MISSING")
           for lbl in REQUIRED_TEST_RUNS}
    required_ok = all(isinstance(v, dict) and v["failed"] == 0 and v["errors"] == 0 and v["tests"] > 0 for v in req.values())
    full, base = by.get("full-ml_data"), by.get("baseline-full-ml_data")
    detail: Dict[str, Any] = {"full": None, "baseline": None, "documented_failures": {}, "undocumented_failures": []}
    ok = full is not None and base is not None and full["errors"] == 0
    if full is not None and base is not None:
        detail["full"] = {k: full[k] for k in ("tests", "passed", "failed", "errors", "skipped")}
        detail["baseline"] = {k: base[k] for k in ("tests", "passed", "failed", "errors", "skipped")}
        ok = ok and full["passed"] >= base["passed"] and base["failed"] == 0
        for name in full["failing_tests"]:
            known = KNOWN_OUT_OF_SCOPE_FAILURES.get(name)
            ev = by.get(known["evidence_run"]) if known else None
            passes = bool(ev and ev["failed"] == 0 and ev["errors"] == 0 and
                          name in _junit_passed_names(paths[known["evidence_run"]]))
            if known and passes:
                detail["documented_failures"][name] = {**known, "passes_in_evidence_run": True}
            else:
                detail["undocumented_failures"].append(name)
                ok = False
    return {"required": req, "required_ok": required_ok, "full": detail, "full_ok": ok}


# ================================================================================================ runner
def _cmp(name: str, got: Any, want: Any, chk: Checks, tol: Optional[str] = None) -> bool:
    if tol is not None:
        ok = got is not None and abs(D(got) - D(want)) <= D(tol)
    else:
        ok = got == want
    return chk.add(name, ok, {"recomputed": str(got) if isinstance(got, Decimal) else got, "expected": want})


def _jsonable(o: Any) -> Any:
    if isinstance(o, Decimal):
        return str(o)
    if isinstance(o, dict):
        return {str(k): _jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_jsonable(v) for v in o]
    return o


def code_sha256() -> Dict[str, str]:
    base = REPO / "ml_data" / "phase2"
    return {n: sha256_file(base / n) for n in ("final_audit.py", "final_audit_crosscheck.py", "final_audit_report.py",
                                                "quality_restrictions.py")}


def snapshot_evidence(exclude: Path) -> Dict[str, str]:
    ex = exclude.as_posix()
    return {p.as_posix(): sha256_file(p) for p in sorted(P2.rglob("*")) if p.is_file() and not p.as_posix().startswith(ex)}


def load_baseline(path: Path) -> Dict[str, str]:
    out = {}
    for ln in path.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            h, p = ln.split(None, 1)
            out[p.strip().lstrip("*")] = h
    return out


def run_audit(*, junit: Sequence[Tuple[str, Path]], evidence_baseline: Path, git_baseline: Path,
              tracking_uri: str = "http://127.0.0.1:5001", dry_run: bool = False,
              evidence_files: Sequence[Tuple[str, Path]] = ()) -> Dict[str, Any]:
    from . import final_audit_crosscheck as XC
    from .run import phase2_code_fingerprint
    from .scanner_replay import scanner_code_fingerprint
    from .spec import ExecutionSpec

    chk = Checks()
    started = datetime.now(UTC).isoformat()
    # -- evidence unchanged since the pre-audit baseline
    base = load_baseline(evidence_baseline)
    now = snapshot_evidence(OUT)
    changed = sorted(p for p in base if now.get(p) != base[p])
    added = sorted(set(now) - set(base))
    chk.add("Original evidence unchanged since the pre-audit baseline (every file re-hashed)", not changed and not added,
            {"baseline_files": len(base), "changed_or_missing": changed, "added_outside_final_audit_v1": added})
    # -- A
    official = verify_official_outputs(chk)
    outputs = official["top"]["outputs"]
    ret = verify_retrieval(RETRIEVAL, chk)
    sup = verify_supplement(SUPPLEMENT, outputs, chk)
    led_p, out_p = PARENT_DIR / "ledger" / "trade_ledger.jsonl.gz", PARENT_DIR / "ledger" / "outcomes.jsonl.gz"
    chk.add("A retrieved ledger/outcomes = official simulation outputs (SHA-256)",
            sha256_file(led_p) == outputs["execution_ledger/trade_ledger.jsonl.gz"]["sha256"] and
            sha256_file(out_p) == outputs["outcome_labels/outcomes.jsonl.gz"]["sha256"],
            {"ledger": sha256_file(led_p), "outcomes": sha256_file(out_p)})
    rest = MlflowRest(tracking_uri)
    ml = verify_mlflow(rest, chk)
    spec = ExecutionSpec()
    fps = {"scanner": scanner_code_fingerprint(REPO), "phase2": phase2_code_fingerprint(),
           "cost_profile": spec.cost_profile_sha256}
    lin = verify_lineage(ml, chk, fps)
    # attempt manifest artifact hashes == store
    att = json.loads((ATTEMPT_DIR / "phase2_cohort1_simulation_manifest.attempt.json").read_text(encoding="utf-8"))
    store_bad = [rel for rel, sha in att["mlflow_artifacts_sha256"].items() if rest.artifact_sha(PARENT_RUN, rel) != sha]
    chk.add("A2 every parent artifact hash recorded at run time still equals the MLflow store bytes", not store_bad,
            {"artifacts": len(att["mlflow_artifacts_sha256"]), "mismatched": store_bad})
    # -- load records (holdout outcomes are read for state/field invariants only)
    cands = read_jsonl_gz(SUPPLEMENT / "candidate_inventory" / "candidates.jsonl.gz")
    outcomes = read_jsonl_gz(out_p)
    ledger = read_jsonl_gz(led_p)
    cfs = read_jsonl_gz(SUPPLEMENT / "counterfactual" / "counterfactual_outcomes.jsonl.gz")
    part = {c["candidate_id"]: c["partition"] for c in cands}
    dev_ids = {k for k, v in part.items() if v == "DEVELOPMENT"}
    # -- B
    acc = candidate_accounting(cands, outcomes, ledger)
    chk.add("B identifiers unique, categories disjoint, ledger = executed outcomes", not acc["problems"], acc["problems"])
    for k, v in EXPECTED["accounting"].items():
        _cmp(f"B count {k}", acc["counts"][k], v, chk)
    for k, v in EXPECTED["exclusions"].items():
        _cmp(f"B exclusion {k}", acc["exclusion_reasons"][k], v, chk)
    hold = [o for o in outcomes if part[o["candidate_id"]] == "FINAL_HOLDOUT_SEALED"]
    hold_bad = holdout_violations(hold, {r["candidate_id"] for r in ledger}, {c["candidate_id"] for c in cfs})
    chk.add("B/F holdout sealed: 135 SEALED_HOLDOUT records, no outcome fields, decisions >= 2026-01-01, none in ledger "
            "or counterfactuals", len(hold) == 135 and not hold_bad, {"holdout": len(hold), "violations": hold_bad})
    # -- C
    cm = actual_cost_model()
    pr = primary_reconciliation(ledger, outcomes, dev_ids, cm)
    chk.add("C all 215 primary trades: per-share cost/PnL exact, R fields reproduce, total = spread + slippage, "
            "TransactionCostModel agrees, state consistent", not pr["problems"], pr["problems"][:20])
    for k, v in EXPECTED["primary_states"].items():
        _cmp(f"C primary state {k}", pr["states"][k], v, chk)
    _cmp("C audit-only binary TAKE (net R > 0)", pr["binary_audit_only"]["TAKE"], EXPECTED["binary"]["TAKE"], chk)
    _cmp("C audit-only binary SKIP (net R <= 0)", pr["binary_audit_only"]["SKIP"], EXPECTED["binary"]["SKIP"], chk)
    _cmp("C timeout trades with positive net R", pr["timeout_split"]["positive"], EXPECTED["timeout_split"]["positive"], chk)
    _cmp("C timeout trades with negative net R", pr["timeout_split"]["negative"], EXPECTED["timeout_split"]["negative"], chk)
    for k, v in EXPECTED["dev_metrics"].items():
        _cmp(f"C development {k}", pr["metrics"][k], v, chk, EXPECTED["dev_metrics_tol"])
    agg_rep = json.loads((PARENT_DIR / "reports" / "aggregate_report.json").read_text(encoding="utf-8"))
    ta = agg_rep["baselines"]["TAKE_ALL_SCANNER_CANDIDATES"]
    chk.add("C recomputed development aggregates equal the official aggregate report exactly",
            all(D(ta[k]) == pr["metrics"][k] for k in ("gross_r", "net_r", "total_cost_r", "max_drawdown_r")) and
            abs(D(ta["profit_factor"]) - pr["metrics"]["profit_factor"]) <= R_TOL and
            abs(D(ta["net_expectancy_r"]) - pr["metrics"]["net_expectancy_r"]) <= R_TOL,
            {k: ta[k] for k in ("gross_r", "net_r", "total_cost_r", "max_drawdown_r", "profit_factor")})
    # Per share the identity total = spread + slippage is checked exactly for every trade (check_trade). The ledger
    # stores each R field rounded to 28 significant digits independently, so the R sums may differ by <= n * 1e-24.
    pm_ = pr["metrics"]
    r_gap = abs(pm_["spread_cost_r"] + pm_["slippage_cost_r"] - pm_["total_cost_r"])
    chk.add("C spread and slippage are independent profile fields of 1 bp each (no duplication), commission/fees 0",
            str(lin["owner_cost_profile"]["spread_half_bps"]) == "1" and str(lin["owner_cost_profile"]["slippage_bps"]) == "1"
            and str(lin["owner_cost_profile"]["fee_bps"]) == "0" and pm_["spread_cost_r"] == pm_["slippage_cost_r"]
            and r_gap <= R_TOL * pm_["executed_trades"] and pm_["commission_r"] == 0 and pm_["other_fees_r"] == 0,
            {"spread_r": pm_["spread_cost_r"], "slippage_r": pm_["slippage_cost_r"], "total_r": pm_["total_cost_r"],
             "r_sum_rounding_gap": r_gap, "per_share_identity": "exact for every trade (see the C trade check)"})
    # -- D
    cr = counterfactual_reconciliation(cfs, cands, outcomes, ledger, cm)
    chk.add("D counterfactual ids unique, in the inventory, disjoint from executed trades, one per rule rejection; 581 "
            "simulated reproduce; 5 NOT_SIMULATABLE explained by their own fields", not cr["problems"], cr["problems"][:20])
    _cmp("D counterfactual records", cr["records"], 586, chk)
    _cmp("D counterfactual unique ids in the candidate inventory", cr["in_candidate_inventory"], 586, chk)
    _cmp("D simulated counterfactual outcomes", cr["simulated"], 581, chk)
    _cmp("D NOT_SIMULATABLE", cr["not_simulatable"], 5, chk)
    for k, v in EXPECTED["counterfactual_reasons"].items():
        _cmp(f"D counterfactual reason {k}", cr["by_reason"][k], v, chk)
    for k, v in EXPECTED["counterfactual_states"].items():
        _cmp(f"D counterfactual state {k}", cr["by_state"].get(k, 0), v, chk)
    # -- E
    cls = json.loads(CLASSIFICATION.read_text(encoding="utf-8"))["records"]
    im = json.loads(INPUT_MANIFEST.read_text(encoding="utf-8"))
    mi = missing_input_audit(cands, outcomes, {r["candidate_id"] for r in ledger}, {c["candidate_id"] for c in cfs},
                             cls, canonical_bars_present_fn(im))
    chk.add("E eight missing-input windows: recorded counts = gap-classification evidence; no canonical bar exists at a "
            "missing timestamp", not mi["problems"] and mi["count"] == 8, mi["problems"])
    got8 = [(r["symbol"], r["trading_date"], next(iter(r["recorded_missing_bars"])), r["missing_bars"]) for r in mi["records"]]
    _cmp("E eight candidates, classes and bar counts", sorted(got8), sorted(EXPECTED["missing_input"]), chk)
    _cmp("E verified market-wide halt bars", mi["halt_bars"], 24, chk)
    jnj = [r for r in mi["records"] if r["symbol"] == "JNJ"]
    chk.add("E JNJ 2021-10-27: PROVIDER_DATA_GAP 77, primary RR_BELOW_MIN_AT_ENTRY, not an executed trade, QUARANTINED",
            len(jnj) == 1 and jnj[0]["missing_bars"] == 77 and jnj[0]["primary_reason"] == "RR_BELOW_MIN_AT_ENTRY"
            and not jnj[0]["primary_executed_trade"] and jnj[0]["restriction_state"] == QR.QUARANTINED, jnj)
    halts = [r for r in mi["records"] if r["symbol"] != "JNJ"]
    chk.add("E seven verified-halt candidates classified VERIFIED_MARKET_EVENT (not provider failures)",
            len(halts) == 7 and all(r["restriction_state"] == QR.VERIFIED_MARKET_EVENT for r in halts),
            [(r["symbol"], r["trading_date"], r["restriction_state"]) for r in halts])
    reg = QR.build_registry(cands, source={"candidate_inventory": (SUPPLEMENT / "candidate_inventory" /
                                                                   "candidates.jsonl.gz").as_posix(),
                                           "candidate_inventory_sha256": SUPPLEMENT_SHA256["candidate_inventory/candidates.jsonl.gz"],
                                           "gap_classification": CLASSIFICATION.as_posix(),
                                           "gap_classification_sha256": sha256_file(CLASSIFICATION),
                                           "audit": AUDIT_VERSION})
    QR.validate_registry(reg)
    chk.add("E quality-restriction registry quarantines exactly the JNJ candidate; training gate refuses it",
            reg["quarantined_candidate_ids"] == [jnj[0]["candidate_id"]] if jnj else False,
            {"quarantined": reg["quarantined_candidate_ids"]})
    # -- F (development records only)
    fold_summary = json.loads((PARENT_DIR / "reports" / "fold_summary.json").read_text(encoding="utf-8"))
    child_folds = {}
    for i, rid in enumerate(CHILD_RUNS):
        (p,) = list((RETRIEVAL / "folds").glob(f"*__fold_{i}_{rid[:8]}/fold/fold_{i}.json"))
        child_folds[i] = json.loads(p.read_text(encoding="utf-8"))
    dev_out = [o for o in outcomes if o["candidate_id"] in dev_ids]
    fr = fold_reconciliation(dev_out, fold_summary, child_folds, ml["children"])
    chk.add("F folds: membership, windows, ids hash, metrics = child artifacts = MLflow child runs; no overlap; sums = "
            "OOS union", not fr["problems"], fr["problems"])
    for (i, n, t, net, pf), row in zip(EXPECTED["folds"], fr["folds"]):
        m = row["metrics"]
        chk.add(f"F fold {i} benchmark (candidates, trades, net R 4dp, PF 3dp)",
                row["fold"] == i and m["candidates"] == n and m["executed_trades"] == t and
                m["net_r"].quantize(Decimal("0.0001")) == D(net) and
                D(m["profit_factor"]).quantize(Decimal("0.001")) == D(pf),
                {"candidates": m["candidates"], "trades": m["executed_trades"], "net_r": str(m["net_r"]),
                 "pf": str(m["profit_factor"])})
    for k, v in EXPECTED["oos"].items():
        if k in ("candidates", "executed_trades"):
            _cmp(f"F OOS {k}", fr["oos_union"][k], v, chk)
        else:
            _cmp(f"F OOS {k}", fr["oos_union"][k], v, chk, EXPECTED["oos_tol"])
    # -- independent cross-check (pandas + exact fractions; no shared arithmetic)
    xc = XC.crosscheck(cands_path=SUPPLEMENT / "candidate_inventory" / "candidates.jsonl.gz", outcomes_path=out_p,
                       ledger_path=led_p, cf_path=SUPPLEMENT / "counterfactual" / "counterfactual_outcomes.jsonl.gz",
                       fold_summary=fold_summary, classification=cls)
    cmpx = XC.compare(xc, {"accounting": acc, "primary": pr, "counterfactual": cr, "folds": fr, "missing": mi})
    chk.add("Independent pandas/Fraction cross-check agrees with the primary audit on every aggregate", not cmpx["problems"],
            cmpx)
    # -- tests
    tests = [parse_junit(lbl, p) for lbl, p in junit]
    tv = junit_verdicts(tests, dict(junit))
    chk.add("Tests: new regression tests and Phase 2 / label / simulator / provenance tests pass (0 failures, 0 errors)",
            tv["required_ok"], tv["required"])
    chk.add("Tests: full ml_data suite has no regression vs baseline; any failure is a documented out-of-scope "
            "pre-existing defect that passes in its recorded evidence run", tv["full_ok"], tv["full"])
    # -- git
    git_now = subprocess.run(["git", "status", "--porcelain"], cwd=str(REPO), capture_output=True, text=True).stdout
    git_base = git_baseline.read_text(encoding="utf-8")
    nb, nn = set(git_base.splitlines()), set(git_now.splitlines())
    git_new = sorted(nn - nb)
    allowed = ("?? ml_data/phase2/", "?? ml_data/tests/phase2/")
    chk.add("Git: no tracked file changed by the audit; new paths only inside the Phase 2 code/test directories",
            not (nb - nn) and all(any(g.startswith(a) for a in allowed) for g in git_new),
            {"baseline_entries": len(nb), "now_entries": len(nn), "new": git_new, "gone": sorted(nb - nn)})
    status = FINAL_PASS if not chk.failed else FINAL_OPEN
    res = {"audit_version": AUDIT_VERSION, "status": status, "started_utc": started,
           "finished_utc": datetime.now(UTC).isoformat(), "checks": chk.items, "failed_checks": chk.failed,
           "official": official, "retrieval": ret, "supplement": sup, "mlflow": ml, "lineage": lin, "accounting": acc,
           "primary": pr, "counterfactual": cr, "missing": mi, "registry": reg, "folds": fr, "crosscheck": xc,
           "crosscheck_compare": cmpx, "tests": tests, "test_verdicts": tv,
           "git": {"baseline": git_base, "now": git_now, "new": git_new},
           "evidence_snapshot": {"baseline_path": evidence_baseline.as_posix(), "files": len(base)},
           "code_sha256": code_sha256(), "fingerprints": fps,
           "evidence_files": [{"label": lbl, "source_path": Path(fp).as_posix(), "sha256": sha256_file(Path(fp))}
                              for lbl, fp in [*[(f"{t['label']}.junit.xml", Path(t["junit_path"])) for t in tests],
                                              ("evidence_baseline.sha256", evidence_baseline),
                                              ("git_status_baseline.txt", git_baseline), *evidence_files]]}
    if not dry_run:
        from .final_audit_report import write_outputs

        res["outputs"] = write_outputs(res)
    return res


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_data.phase2.final_audit")
    ap.add_argument("--evidence-baseline", required=True)
    ap.add_argument("--git-baseline", required=True)
    ap.add_argument("--junit", action="append", default=[], help="LABEL=path to a pytest junit xml")
    ap.add_argument("--tracking-uri", default="http://127.0.0.1:5001")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--evidence-file", action="append", default=[], help="NAME=path, copied write-once into evidence/")
    a = ap.parse_args(argv)
    if Path.cwd().resolve() != REPO.resolve():
        print(f"run from {REPO}", file=sys.stderr)
        return 2
    junit = [(s.split("=", 1)[0], Path(s.split("=", 1)[1])) for s in a.junit]
    res = run_audit(junit=junit, evidence_baseline=Path(a.evidence_baseline), git_baseline=Path(a.git_baseline),
                    tracking_uri=a.tracking_uri, dry_run=a.dry_run,
                    evidence_files=[(s.split("=", 1)[0], Path(s.split("=", 1)[1])) for s in a.evidence_file])
    print(json.dumps({"status": res["status"], "checks": len(res["checks"]),
                      "failed": [(c["check"], c["detail"]) for c in res["failed_checks"]],
                      "outputs": res.get("outputs")}, indent=1, default=str)[:20000])
    return 0 if res["status"] == FINAL_PASS else 1


if __name__ == "__main__":
    sys.exit(main())

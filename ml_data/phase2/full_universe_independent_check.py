"""Independent verification audit for Phase 2 Full Universe Execution Simulation (93 US equities).

Independently verifies using separate code paths (raw pyarrow Parquet reads, stateless
``scanner_v6_bridge.setups`` replay, ``fractions.Fraction`` exact arithmetic, pandas aggregates,
walk-forward fold reconciliation, MLflow REST API hashes, and a 2-symbol determinism rerun):
  1. Per-symbol raw bars, stateless V6 candidate reproduction, primary + counterfactual trade walks,
     V6 revalidated levels, exclusion reasons (including RTX pre-2020-04-03 CA cutoff), and sealed holdout.
  2. Candidate accounting exhaustiveness, counterfactual separation, cost formula audit, and quality restrictions.
  3. Pandas + Decimal/Fraction aggregates vs ``outcome_state_summary.json`` and 6-fold ``walk_forward_results.json``.
  4. MLflow parent + 6 child runs & SHA-256 artifact re-download verification.
  5. Live 2-symbol determinism rerun (``ABNB``, ``RTX``) against frozen checkpoints.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from . import independent_check as IC
from . import metrics as M
from .bars import sha256_file
from .full_universe_input import INPUT_MANIFEST_VERSION, INPUT_RELEASE_DIR
from .full_universe_run import (
    CKPT_DIR,
    EXPERIMENT,
    FULL_UNIVERSE_OUT,
    PARENT_TAGS,
    REPO,
    _pretty,
    _write_once,
    canonical_json,
    load_frozen_input,
    simulate_full_symbol,
)
from .spec import ExecutionSpec

UTC = timezone.utc
AUDIT_DIR = FULL_UNIVERSE_OUT / "independent_audit_v1"
SYM_AUDIT_DIR = AUDIT_DIR / "symbol_checks"


def _gz_jsonl(path: Path) -> List[Dict[str, Any]]:
    raw = gzip.decompress(path.read_bytes()).decode("utf-8")
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


def _get(url: str, path: str, params: Optional[Mapping[str, Any]] = None) -> bytes:
    q = f"?{urllib.parse.urlencode(params)}" if params else ""
    with urllib.request.urlopen(f"{url.rstrip('/')}{path}{q}", timeout=30) as r:  # noqa: S310
        return r.read()


def check_rtx_cutoff_rule(
    sym: str,
    sym_inputs: Mapping[str, Any],
    cands: Sequence[Mapping[str, Any]],
    outs: Mapping[str, Mapping[str, Any]],
) -> List[str]:
    """Independently verify min_clean_window_start_date cutoff enforcement (e.g., RTX < 2020-04-03)."""
    probs: List[str] = []
    min_clean = sym_inputs.get("min_clean_window_start_date")
    for c in cands:
        cid = c["candidate_id"]
        o = outs[cid]
        if c["partition"] != "DEVELOPMENT":
            continue
        ws = c["source_5m"]["window_start_date"]
        is_pre = bool(min_clean and ws < min_clean)
        reason = o.get("outcome_reason")
        if is_pre:
            if o["outcome_state"] != "EXCLUDED" or reason != "CA_EVENT_COVERAGE_UNVERIFIED_PRE_2020_04_03":
                probs.append(f"RTX_CUTOFF {cid}: window_start={ws} < {min_clean} not excluded properly ({o['outcome_state']}:{reason})")
        elif reason == "CA_EVENT_COVERAGE_UNVERIFIED_PRE_2020_04_03":
            probs.append(f"RTX_CUTOFF {cid}: excluded pre-cutoff despite window_start={ws} >= {min_clean}")
    return probs


def check_aggregates_full(
    cands: Sequence[Mapping[str, Any]],
    outs: Sequence[Mapping[str, Any]],
    cfs: Sequence[Mapping[str, Any]],
    acct: Mapping[str, Any],
    summary: Mapping[str, Any],
    wf: Mapping[str, Any],
    cost_audit: Mapping[str, Any],
) -> Dict[str, Any]:
    """Verify aggregates, fold reconciliation, exhaustive dispositions, and cost identity independently."""
    import pandas as pd

    probs: List[str] = []
    if len(cands) != acct["total_candidates"] or len({c["candidate_id"] for c in cands}) != len(cands):
        probs.append(f"candidate count/unique mismatch: {len(cands)} vs {acct['total_candidates']}")

    df = pd.DataFrame(outs)
    dev_df = df[df["outcome_state"] != "SEALED_HOLDOUT"]
    hold_df = df[df["outcome_state"] == "SEALED_HOLDOUT"]
    if len(hold_df) != acct["holdout_sealed_candidates"]:
        probs.append(f"holdout sealed count {len(hold_df)} != {acct['holdout_sealed_candidates']}")

    # Sealed holdout has zero simulation outcome fields
    for col in ("net_r", "gross_r", "exit_price", "entry_price"):
        if col in hold_df.columns and hold_df[col].notna().any():
            probs.append(f"holdout contains simulated field {col}")

    ex = dev_df[dev_df["outcome_state"].isin(IC.EXECUTED)].copy()
    ex = ex.sort_values(["label_available_ts_utc", "decision_ts_utc", "candidate_id"])

    # Independent cost formula audit on every executed row (120-digit precision)
    with localcontext() as ctx:
        ctx.prec = 120
        for row in ex.to_dict("records"):
            gr = Decimal(str(row["gross_r"]))
            cr = Decimal(str(row["cost_r"]))
            nr = Decimal(str(row["net_r"]))
            if cr < 0 or abs((gr - cr) - nr) > Decimal("1e-24"):
                probs.append(f"cost identity failed on {row['candidate_id']}: {gr} - {cr} != {nr}")

        # Pandas + 120-digit Decimal equity curve / metrics check against development_totals
        nets = [Decimal(str(x)) for x in ex["net_r"].tolist()]
        grosses = [Decimal(str(x)) for x in ex["gross_r"].tolist()]
        net_sum = sum(nets, Decimal(0))
        gross_sum = sum(grosses, Decimal(0))
        cum = peak = dd = Decimal(0)
        for v in nets:
            cum += v
            peak = max(peak, cum)
            dd = max(dd, peak - cum)

        dev_tot = summary["development_totals"]
        for name, mine, rep in (
            ("candidates", len(dev_df), dev_tot["candidates"]),
            ("executed_trades", len(ex), dev_tot["executed_trades"]),
            ("net_r", net_sum, Decimal(dev_tot["net_r"])),
            ("gross_r", gross_sum, Decimal(dev_tot["gross_r"])),
            ("max_drawdown_r", dd, Decimal(dev_tot["max_drawdown_r"])),
        ):
            if str(mine) != str(rep):
                probs.append(f"aggregate {name}: independent {mine} != reported {rep}")

        # Counterfactual isolation
        cf_ids = {c["candidate_id"] for c in cfs}
        exec_ids = set(ex["candidate_id"].tolist())
        if cf_ids & exec_ids:
            probs.append(f"counterfactual overlaps executed ids: {sorted(cf_ids & exec_ids)[:5]}")

        # Walk-forward fold reconciliation
        folds = wf["folds"]
        rec = wf["reconciliation"]
        if len(folds) != 6 or not rec.get("tests_contiguous") or rec.get("problems"):
            probs.append(f"fold structural failure: count={len(folds)} problems={rec.get('problems')}")
        oos_sum = sum((Decimal(f["test_metrics"]["net_r"]) for f in folds), Decimal(0))
        if oos_sum != Decimal(wf["oos_union_metrics"]["net_r"]):
            probs.append(f"fold net_r sum {oos_sum} != oos_union_metrics.net_r {wf['oos_union_metrics']['net_r']}")
    if cost_audit.get("cost_and_net_r_mismatches"):
        probs.append(f"cost_audit reports mismatches: {cost_audit['cost_and_net_r_mismatches']}")

    return {
        "candidates": len(cands),
        "dev_candidates": len(dev_df),
        "holdout_sealed": len(hold_df),
        "executed_trades": len(ex),
        "net_r": str(net_sum),
        "gross_r": str(gross_sum),
        "max_drawdown_r": str(dd),
        "folds_checked": len(folds),
        "problems": probs,
    }


def check_mlflow_full(uri: str, lineage_doc: Mapping[str, Any], expected_metrics: Mapping[str, float]) -> Dict[str, Any]:
    """Verify Full Universe MLflow parent + 6 child runs, metrics, tags, and artifact SHA-256s via HTTP REST API."""
    if urllib.parse.urlparse(uri).hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("loopback tracking URI only")
    ml = lineage_doc["mlflow"]
    pid = ml["parent_run_id"]
    probs: List[str] = []

    run = json.loads(_get(uri, "/api/2.0/mlflow/runs/get", {"run_id": pid}))["run"]
    tags = {t["key"]: t["value"] for t in run["data"].get("tags", [])}
    mets = {m["key"]: m["value"] for m in run["data"].get("metrics", [])}
    exp = json.loads(_get(uri, "/api/2.0/mlflow/experiments/get", {"experiment_id": run["info"]["experiment_id"]}))["experiment"]
    if exp["name"] != EXPERIMENT:
        probs.append(f"experiment name {exp['name']} != {EXPERIMENT}")
    for k, v in {**PARENT_TAGS, "tracking_status": "COMPLETE", "folds_status": "ALL_COMPLETE"}.items():
        if tags.get(k) != v:
            probs.append(f"parent tag {k}={tags.get(k)} != {v}")
    if run["info"]["status"] != "FINISHED":
        probs.append(f"parent status {run['info']['status']} != FINISHED")

    for k, v in expected_metrics.items():
        if k not in mets or abs(mets[k] - v) > 1e-9 * max(1.0, abs(v)):
            probs.append(f"metric {k}: server {mets.get(k)} != expected {v}")
    non_fin = [k for k, v in mets.items() if v != v or v in (float("inf"), float("-inf"))]
    if non_fin:
        probs.append(f"non-finite metrics: {non_fin}")

    srch = json.dumps({
        "experiment_ids": [run["info"]["experiment_id"]],
        "filter": f"tags.mlflow.parentRunId = '{pid}'",
        "max_results": 100,
    }).encode()
    req = urllib.request.Request(f"{uri.rstrip('/')}/api/2.0/mlflow/runs/search", data=srch,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310
        kids = json.loads(r.read()).get("runs", [])
    kid_ids = sorted(k["info"]["run_id"] for k in kids)
    if kid_ids != sorted(ml["child_run_ids"]):
        probs.append(f"child run IDs mismatch: server={kid_ids} != manifest={ml['child_run_ids']}")
    for k in kids:
        kt = {t["key"]: t["value"] for t in k["data"].get("tags", [])}
        if k["info"]["status"] != "FINISHED" or kt.get("tracking_status") != "COMPLETE" or kt.get("model_training") != "false":
            probs.append(f"child {k['info']['run_id']} incomplete or wrong tags")

    rehashed = 0
    for rel, sha in ml["parent_artifacts_sha256"].items():
        got = hashlib.sha256(_get(uri, "/get-artifact", {"path": rel, "run_uuid": pid})).hexdigest()
        rehashed += 1
        if got != sha:
            probs.append(f"artifact {rel} sha256 {got} != {sha}")

    return {
        "parent_run_id": pid,
        "children_verified": len(kid_ids),
        "artifacts_rehashed": rehashed,
        "metrics_compared": len(expected_metrics),
        "problems": probs,
    }


def run_full_universe_independent_check(
    *,
    workers: int = 1,
    determinism_symbols: Sequence[str] = ("ABNB", "RTX"),
    tracking_uri: str = "http://127.0.0.1:5001",
    log: Callable[[str], None] = print,
) -> Dict[str, Any]:
    if workers != 1:
        raise ValueError("Independent check requires serial workers=1 execution")
    if Path.cwd().resolve() != REPO.resolve():
        raise RuntimeError(f"Run from {REPO}")

    spec = ExecutionSpec()
    in_doc = load_frozen_input(INPUT_RELEASE_DIR)
    content = in_doc["content"]
    if in_doc["content"]["dataset"].get("release_id") != "phase2-sim-input-full-universe-v1":
        raise RuntimeError(f"Unexpected input release_id: {in_doc['content']['dataset'].get('release_id')}")

    sim_man = json.loads((FULL_UNIVERSE_OUT / "manifests_v1" / "full_universe_simulation_manifest.json").read_text(encoding="utf-8"))
    acct = json.loads((FULL_UNIVERSE_OUT / "candidate_inventory_v1" / "candidate_accounting.json").read_text(encoding="utf-8"))
    summary = json.loads((FULL_UNIVERSE_OUT / "primary_simulation_v1" / "outcome_state_summary.json").read_text(encoding="utf-8"))
    wf = json.loads((FULL_UNIVERSE_OUT / "walk_forward_v1" / "walk_forward_results.json").read_text(encoding="utf-8"))
    cost_audit = json.loads((FULL_UNIVERSE_OUT / "primary_simulation_v1" / "execution_cost_audit.json").read_text(encoding="utf-8"))
    lineage_doc = json.loads((FULL_UNIVERSE_OUT / "manifests_v1" / "mlflow_run_lineage.json").read_text(encoding="utf-8"))

    cands = _gz_jsonl(FULL_UNIVERSE_OUT / "candidate_inventory_v1" / "candidates.jsonl.gz")
    outs = _gz_jsonl(FULL_UNIVERSE_OUT / "primary_simulation_v1" / "outcomes.jsonl.gz")
    cfs = _gz_jsonl(FULL_UNIVERSE_OUT / "counterfactual_v1" / "counterfactual_outcomes.jsonl.gz")

    by_sym_c: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_sym_o: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)
    by_sym_cf: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)
    for c in cands:
        by_sym_c[c["symbol"]].append(c)
    for o in outs:
        by_sym_o[o["symbol"]][o["candidate_id"]] = o
    for o in cfs:
        by_sym_cf[o["symbol"]][o["candidate_id"]] = o

    from .bars import SessionBook
    sb = SessionBook()

    class _CloseMap(dict):
        def __missing__(self, key):
            ex, d = key
            val = sb.bounds(ex, d)[1]
            self[key] = val
            return val

    closes = _CloseMap()
    bps = spec.cost_profile.spread_half_bps + spec.cost_profile.slippage_bps
    adverse_max = Decimal(str(spec.adverse_gap_max_r))
    min_rr = Decimal(str(spec.min_reward_risk))

    all_syms = sorted(content["symbols"])
    per_sym: Dict[str, Any] = {}
    all_probs: List[str] = []
    SYM_AUDIT_DIR.mkdir(parents=True, exist_ok=True)

    for idx, sym in enumerate(all_syms, 1):
        side_p = CKPT_DIR / f"{sym}.json.gz.sha256"
        ckpt_sha = json.loads(side_p.read_text(encoding="utf-8"))["sha256"]
        audit_p = SYM_AUDIT_DIR / f"{sym}.json"
        if audit_p.exists():
            cached = json.loads(audit_p.read_text(encoding="utf-8"))
            if cached.get("checkpoint_sha256") == ckpt_sha and not cached.get("problems"):
                per_sym[sym] = cached
                log(f"[{idx}/{len(all_syms)}] {sym}: verified independent audit cache reused")
                continue
        res = IC.check_symbol(sym, content["symbols"][sym], by_sym_c[sym], by_sym_o[sym], by_sym_cf[sym],
                              bps, adverse_max, min_rr, closes)
        rtx_probs = check_rtx_cutoff_rule(sym, content["symbols"][sym], by_sym_c[sym], by_sym_o[sym])
        res["problems"] = list(res["problems"]) + rtx_probs
        res["checkpoint_sha256"] = ckpt_sha
        audit_p.write_bytes(_pretty(res))
        per_sym[sym] = res
        all_probs.extend(f"{sym}: {p}" for p in res["problems"])
        log(f"[{idx}/{len(all_syms)}] {sym}: checked counts={res['counts']} probs={len(res['problems'])}")

    agg = check_aggregates_full(cands, outs, cfs, acct, summary, wf, cost_audit)
    all_probs.extend(f"AGG: {p}" for p in agg["problems"])

    # Live determinism rerun on 2 non-Cohort1 boundary symbols
    det: Dict[str, Any] = {}
    cls_cache: Dict[str, List[Dict[str, Any]]] = {}
    for sym in determinism_symbols:
        si = content["symbols"][sym]
        cp = Path(si["classification_source"])
        if str(cp) not in cls_cache:
            if sha256_file(cp) != si["classification_sha256"]:
                all_probs.append(f"DET {sym}: cls sha256 mismatch")
            cls_cache[str(cp)] = json.loads(cp.read_text(encoding="utf-8"))["records"]
        fresh = simulate_full_symbol(sym, si, spec, cls_records=cls_cache[str(cp)])
        saved = json.loads(gzip.decompress((CKPT_DIR / f"{sym}.json.gz").read_bytes()))
        eq = {k: canonical_json(fresh[k]) == canonical_json(saved[k]) for k in ("candidates", "outcomes", "counterfactuals")}
        det[sym] = eq
        if not all(eq.values()):
            all_probs.append(f"DET {sym}: mismatch {eq}")
        log(f"DET {sym}: {eq}")

    ml_expected = M.mlflow_metrics(summary["development_totals"], "dev.")
    ml_expected.update(M.mlflow_metrics(wf["oos_union_metrics"], "oos."))
    ml_expected.update({"candidates_total": float(len(cands)), "holdout_sealed_candidates": float(acct["holdout_sealed_candidates"])})
    ml_res: Optional[Dict[str, Any]] = None
    if lineage_doc.get("mlflow", {}).get("enabled"):
        ml_res = check_mlflow_full(tracking_uri, lineage_doc, ml_expected)
        all_probs.extend(f"MLFLOW: {p}" for p in ml_res["problems"])

    report = {
        "version": "phase2-full-universe-independent-audit-v1",
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "input_manifest_content_sha256": in_doc["content_sha256"],
        "simulation_manifest_sha256": sha256_file(FULL_UNIVERSE_OUT / "manifests_v1" / "full_universe_simulation_manifest.json"),
        "symbols_checked": len(per_sym),
        "per_symbol_problems": sum(len(v["problems"]) for v in per_sym.values()),
        "aggregates": agg,
        "determinism_rerun": det,
        "mlflow": ml_res,
        "verdict": "PASS" if not all_probs else "FAIL",
        "problems": all_probs,
    }
    _write_once(AUDIT_DIR / "independent_verification_report.json", _pretty(report))
    log(f"INDEPENDENT AUDIT VERDICT: {report['verdict']} (problems={len(all_probs)})")
    return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Independent verification for Phase 2 Full Universe (93 equities)")
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--tracking-uri", default="http://127.0.0.1:5001")
    ap.add_argument("--determinism-symbols", nargs="*", default=["ABNB", "RTX"])
    a = ap.parse_args(argv)
    rep = run_full_universe_independent_check(
        workers=a.workers,
        determinism_symbols=a.determinism_symbols,
        tracking_uri=a.tracking_uri,
        log=lambda m: print(f"[{datetime.now(UTC).strftime('%H:%M:%S')}] {m}", flush=True),
    )
    print(json.dumps({k: v for k, v in rep.items() if k != "problems"}, indent=2, default=str))
    return 0 if rep["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())

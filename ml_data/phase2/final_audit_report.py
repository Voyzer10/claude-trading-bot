"""Write the Phase 2 Cohort 1 final-audit deliverables (write-once, provenance + SHA-256 on every file).

Called by ``final_audit.run_audit`` after every check has run. Writes only into ``final_audit_v1/``; an existing file is
never overwritten (``run.write_once`` refuses different bytes). The manifest is written last and hashes every other
deliverable. The Markdown report is checked against ``final_audit.check_report_claims`` before anything is written.
"""
from __future__ import annotations

import json
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence

from . import final_audit as FA
from . import quality_restrictions as QR
from .run import write_once

FILES = ("candidate_accounting.json", "primary_trade_reconciliation.json", "counterfactual_reconciliation.json",
         "missing_input_window_audit.json", "walk_forward_fold_reconciliation.json", "artifact_hash_inventory.json",
         "test_verification_report.json", "candidate_quality_restrictions.v1.json", "independent_crosscheck.json")
REPORT = "PHASE2_COHORT1_FINAL_AUDIT_REPORT.md"
MANIFEST = "phase2_cohort1_final_audit_manifest.json"
BOUNDARIES = ["This is a Cohort 1 execution-simulation audit: not a full-universe validation and not a model-performance "
              "claim.", "Phase 1 is not complete (Batch 2 still awaits owner approval).",
              "This audit does NOT authorise Phase 3, model training, vision/multimodal work or deployment.",
              "No model was trained, no training dataset was built and the 2026 holdout outcomes stay sealed.",
              "The TAKE/SKIP split shown here is audit-only; no binary training label has been approved."]


def jsonable(o: Any) -> Any:
    if isinstance(o, Fraction):
        return {"decimal_40": _fdec(o), "exact": f"{o.numerator}/{o.denominator}" if o.denominator != 1 else str(o.numerator)}
    if isinstance(o, Decimal):
        return str(o)
    if isinstance(o, Path):
        return o.as_posix()
    if isinstance(o, (set, frozenset)):
        return sorted(jsonable(v) for v in o)
    if isinstance(o, dict):
        return {str(k): jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [jsonable(v) for v in o]
    return o


def _fdec(f: Fraction, digits: int = 40) -> str:
    from decimal import localcontext

    with localcontext() as ctx:
        ctx.prec = digits
        return str(Decimal(f.numerator) / Decimal(f.denominator))


def _dump(obj: Any) -> bytes:
    return (json.dumps(jsonable(obj), indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def _checks(res: Mapping[str, Any], prefix: Sequence[str]) -> List[Dict[str, Any]]:
    return [c for c in res["checks"] if any(c["check"].startswith(p) for p in prefix)]


def _r(x: Any, dp: int = 7) -> str:
    if x is None:
        return "n/a"
    return f"{Decimal(str(x)).quantize(Decimal(1).scaleb(-dp)):f}"


def inputs_block(res: Mapping[str, Any]) -> Dict[str, Any]:
    out = res["official"]["top"]["outputs"]
    return {
        "candidate_inventory": {"path": (FA.SUPPLEMENT / "candidate_inventory" / "candidates.jsonl.gz").as_posix(),
                                "sha256": FA.SUPPLEMENT_SHA256["candidate_inventory/candidates.jsonl.gz"]},
        "counterfactual_outcomes": {"path": (FA.SUPPLEMENT / "counterfactual" / "counterfactual_outcomes.jsonl.gz").as_posix(),
                                    "sha256": FA.SUPPLEMENT_SHA256["counterfactual/counterfactual_outcomes.jsonl.gz"]},
        "outcomes": {"path": (FA.PARENT_DIR / "ledger" / "outcomes.jsonl.gz").as_posix(),
                     "sha256": out["outcome_labels/outcomes.jsonl.gz"]["sha256"]},
        "trade_ledger": {"path": (FA.PARENT_DIR / "ledger" / "trade_ledger.jsonl.gz").as_posix(),
                         "sha256": out["execution_ledger/trade_ledger.jsonl.gz"]["sha256"]},
        "fold_summary": {"path": (FA.PARENT_DIR / "reports" / "fold_summary.json").as_posix(),
                         "sha256": FA.sha256_file(FA.PARENT_DIR / "reports" / "fold_summary.json")},
        "gap_classification": {"path": FA.CLASSIFICATION.as_posix(), "sha256": FA.sha256_file(FA.CLASSIFICATION)},
        "simulation_input_manifest": {"path": FA.INPUT_MANIFEST.as_posix(), "sha256": res["lineage"]["input_manifest_sha256"]},
        "owner_decisions": {"path": FA.OWNER_RECORD.as_posix(), "sha256": FA.sha256_file(FA.OWNER_RECORD)},
        "published_simulation_manifest": res["official"]["published_manifest"],
        "retrieval_manifest": res["retrieval"]["manifest"], "supplement_manifest": res["supplement"]["manifest"],
    }


def provenance(res: Mapping[str, Any], what: str) -> Dict[str, Any]:
    return {"generator": "python -m ml_data.phase2.final_audit", "audit_version": FA.AUDIT_VERSION, "content": what,
            "generated_utc": res["finished_utc"], "audit_started_utc": res["started_utc"],
            "code_sha256": res["code_sha256"], "official_attempt": FA.ATTEMPT, "parent_run_id": FA.PARENT_RUN,
            "inputs": inputs_block(res), "audit_status": res["status"],
            "scope": "Phase 2 Cohort 1 execution-simulation audit; read-only over the official evidence"}


def _with(res: Mapping[str, Any], what: str, body: Mapping[str, Any], prefixes: Sequence[str]) -> Dict[str, Any]:
    cs = _checks(res, prefixes)
    return {"provenance": provenance(res, what), "checks": cs, "checks_passed": all(c["pass"] for c in cs), **body}


def build_jsons(res: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    tests = res["tests"]
    base = [t for t in tests if t["label"].startswith("baseline")]
    cur = [t for t in tests if not t["label"].startswith("baseline")]
    full_now = next((t for t in cur if t["label"] == "full-ml_data"), None)
    full_base = next((t for t in base if t["label"].startswith("baseline-full")), None)
    cmp_base = None
    if full_now and full_base:
        cmp_base = {"baseline_passed": full_base["passed"], "baseline_skipped": full_base["skipped"],
                    "now_passed": full_now["passed"], "now_skipped": full_now["skipped"],
                    "new_tests": full_now["tests"] - full_base["tests"],
                    "no_regression": full_now["failed"] == 0 and full_now["errors"] == 0 and
                                     full_now["passed"] >= full_base["passed"]}
    reg = res["registry"]
    return {
        "candidate_accounting.json": _with(res, "B candidate accounting", {
            "accounting": res["accounting"], "expected": {"counts": FA.EXPECTED["accounting"],
                                                          "exclusions": FA.EXPECTED["exclusions"]}}, ("B",)),
        "primary_trade_reconciliation.json": _with(res, "C primary trades, label states, audit-only binary, costs", {
            "cost_rule": {"total_cost_per_share": "(entry_price + exit_price) * 0.0002",
                          "components": "spread 1 bp of each fill price + slippage 1 bp of each fill price "
                                        "(independent profile fields spread_half_bps=1, slippage_bps=1); commission 0; "
                                        "other fees 0", "owner_profile": res["lineage"]["owner_cost_profile"],
                          "cost_profile_sha256": res["lineage"]["cost_config"]["cost_profile_sha256"]},
            "net_r_rule": "net_r = (gross_pnl_per_share - total_cost_per_share) / |entry - stop|",
            "primary": res["primary"], "expected": {k: FA.EXPECTED[k] for k in
                                                    ("primary_states", "binary", "timeout_split", "dev_metrics")}},
            ("C",)),
        "counterfactual_reconciliation.json": _with(res, "D counterfactual reconciliation", {
            "counterfactual": res["counterfactual"],
            "expected": {"records": 586, "simulated": 581, "not_simulatable": 5,
                         "by_reason": FA.EXPECTED["counterfactual_reasons"],
                         "by_state": FA.EXPECTED["counterfactual_states"]}}, ("D",)),
        "missing_input_window_audit.json": _with(res, "E eight missing-input-window candidates", {
            "missing_input": res["missing"], "expected": FA.EXPECTED["missing_input"],
            "quality_restrictions": {"file": "candidate_quality_restrictions.v1.json", "version": reg["version"],
                                     "registry_sha256": reg["registry_sha256"],
                                     "quarantined_candidate_ids": reg["quarantined_candidate_ids"]}}, ("E",)),
        "walk_forward_fold_reconciliation.json": _with(res, "F six walk-forward folds (development only)", {
            "folds": res["folds"], "mlflow_children": res["mlflow"]["children"],
            "expected": {"folds": FA.EXPECTED["folds"], "oos": FA.EXPECTED["oos"]},
            "holdout": "2026 final holdout sealed; holdout outcome records were read only for their state "
                       "(SEALED_HOLDOUT) and field invariants"}, ("F", "B/F")),
        "artifact_hash_inventory.json": _with(res, "A provenance: every evidence file with SHA-256", {
            "retrieval": res["retrieval"], "supplement": res["supplement"],
            "official_outputs": res["official"]["files"], "published_manifest": res["official"]["published_manifest"],
            "mlflow": {"experiment": res["mlflow"]["experiment"], "parent": res["mlflow"]["parent"],
                       "children": [{k: c[k] for k in ("fold", "run_id", "run_name", "status")}
                                    for c in res["mlflow"]["children"]],
                       "artifacts_local_vs_store": res["mlflow"]["artifacts"]},
            "lineage": {"dataset_manifest_sha256": res["lineage"]["lineage"]["dataset"]["dataset_manifest_sha256"],
                        "dataset_release_id": res["lineage"]["dataset_release_id"],
                        "execution_cost_config_sha256": res["lineage"]["cost_config"]["cost_profile_sha256"],
                        "code_fingerprints_now": res["fingerprints"], "run_lineage": res["lineage"]["lineage"]},
            "evidence_snapshot": res["evidence_snapshot"]}, ("A", "Original evidence")),
        "test_verification_report.json": _with(res, "Test runs (pytest junit) and baseline comparison", {
            "runs": tests, "baseline_comparison": cmp_base, "verdicts": res["test_verdicts"],
            "known_out_of_scope_failures": FA.KNOWN_OUT_OF_SCOPE_FAILURES,
            "note": "synthetic regression tests verify the audit logic; historical verification is the audit run itself"},
            ("Tests",)),
        "candidate_quality_restrictions.v1.json": {"provenance": provenance(res, "candidate-level ML-eligibility "
                                                                                 "quality restrictions (overlay)"),
                                                   "registry": reg},
        "independent_crosscheck.json": _with(res, "Independent pandas + exact Fraction recomputation", {
            "crosscheck": res["crosscheck"], "comparison": res["crosscheck_compare"]}, ("Independent",)),
    }


def _tbl(rows: Sequence[Sequence[Any]], head: Sequence[str]) -> str:
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    out += ["| " + " | ".join(str(x) for x in r) + " |" for r in rows]
    return "\n".join(out)


def _failure_lines(res: Mapping[str, Any]) -> List[str]:
    full = res["test_verdicts"]["full"]
    out: List[str] = []
    for n, d in full["documented_failures"].items():
        out += [f"**Full-suite failure, reported and not waived:** `{n}`. Cause: {d['cause']}. Relation to this audit: "
                f"{d['relation_to_audit']}. Evidence: it passes in run `{d['evidence_run']}` (archive module clock frozen "
                f"at the fixture date, no file changed). Action: {d['action']}.", ""]
    for n in full["undocumented_failures"]:
        out += [f"**Unexplained full-suite failure:** `{n}`.", ""]
    return out


def render_markdown(res: Mapping[str, Any], file_sha: Mapping[str, str]) -> str:
    acc, pr, cr, mi, fr = res["accounting"], res["primary"], res["counterfactual"], res["missing"], res["folds"]
    m, ml, lin = pr["metrics"], res["mlflow"], res["lineage"]
    passed = sum(1 for c in res["checks"] if c["pass"])
    L: List[str] = [f"# Phase 2 Cohort 1 — Final Audit Report ({FA.AUDIT_VERSION})", "",
                    f"**Final status: {res['status']}**", "",
                    f"Mandatory checks passed: {passed} / {len(res['checks'])}. Audit run {res['started_utc']} → "
                    f"{res['finished_utc']}.", "",
                    "This is a Cohort 1 execution-simulation audit: not a full-universe validation and not a "
                    "model-performance claim. Phase 1 is not complete. This audit does NOT authorise Phase 3, model "
                    "training or deployment; no model was trained and no training dataset was built.", ""]
    if res["failed_checks"]:
        L += ["## Failed checks", ""] + [f"- {c['check']}: `{json.dumps(jsonable(c['detail']))[:400]}`"
                                         for c in res["failed_checks"]] + [""]
    L += ["## 1. Scope and official run identifiers", "",
          _tbl([["Experiment", f"{ml['experiment']['name']} (id {ml['experiment']['experiment_id']})"],
                ["Official attempt", FA.ATTEMPT], ["Parent run", f"`{FA.PARENT_RUN}` — {ml['parent']['status']}"],
                *[[f"Fold {c['fold']} child", f"`{c['run_id']}` — {c['status']}"] for c in ml["children"]],
                ["Dataset release id", lin["dataset_release_id"]],
                ["Dataset manifest SHA-256", f"`{lin['input_manifest_sha256']}`"],
                ["Execution cost config SHA-256", f"`{lin['cost_config']['cost_profile_sha256']}`"],
                ["Scanner fingerprint", f"`{res['fingerprints']['scanner']}`"],
                ["Simulation code fingerprint", f"`{res['fingerprints']['phase2']}`"],
                ["Superseded attempt", "20261203T150627Z (parent f4cb65a7…) — kept as evidence, not used"]],
               ["Item", "Value"]), "",
          "Scope: read-only audit of the official outputs, the MLflow artifacts retrieved on 2026-12-04, the "
          "supplemental raw evidence and the MLflow store (loopback REST, read-only). Nothing was rerun, retrained or "
          "edited.", "",
          "## 2. Evidence inventory and hashes", ""]
    rows = [[r["path"], f"`{r['sha256_actual'][:16]}…`", "match" if r["match"] else "MISMATCH"] for r in res["retrieval"]["files"]]
    rows += [[r["path"], f"`{r['sha256_actual'][:16]}…`", "match" if r["match"] else "MISMATCH"] for r in res["supplement"]["files"]]
    for z in (res["retrieval"]["zip"], res["supplement"]["zip"]):
        if z.get("present"):
            rows.append([z["path"], f"`{z['sha256'][:16]}…`", f"{z['members']} members, {len(z['mismatches'])} mismatched"])
    L += [_tbl(rows, ["File", "SHA-256 (prefix)", "Result"]), "",
          f"Official outputs/reports re-hashed against the published manifest: {len(res['official']['files'])} files. "
          f"MLflow artifacts compared byte-for-byte with the store: {len(ml['artifacts'])}. Evidence snapshot of "
          f"{res['evidence_snapshot']['files']} files re-hashed against the pre-audit baseline. Full hashes: "
          "`artifact_hash_inventory.json`.", "",
          "## 3. Candidate accounting", "",
          _tbl([[k, v, FA.EXPECTED["accounting"][k]] for k, v in acc["counts"].items()], ["Category", "Recomputed", "Expected"]),
          "", _tbl([[k, v, FA.EXPECTED["exclusions"][k]] for k, v in acc["exclusion_reasons"].items()],
                   ["Primary exclusion reason", "Recomputed", "Expected"]), "",
          f"Identifiers unique (candidates {acc['unique']['candidate_ids']}, outcomes {acc['unique']['outcome_ids']}, ledger "
          f"{acc['unique']['ledger_ids']}); executed / excluded / holdout disjoint; ledger ids = executed outcome ids; all "
          "135 holdout records are SEALED_HOLDOUT with no outcome fields.", "",
          "## 4. Primary trade reconciliation", "",
          f"All {pr['records']} ledger trades rebuilt from entry, exit and stop: per-share cost and PnL exact, every R field "
          f"within 1e-24, ledger record = outcome record field-for-field ({len(pr['field_mismatches'])} differences), "
          f"state consistent with exit reason and net R. Problems: {len(pr['problems'])}.", "",
          _tbl([[k, _r(m[k]), FA.EXPECTED["dev_metrics"].get(k, "—")] for k in
                ("gross_r", "total_cost_r", "net_r", "net_expectancy_r", "profit_factor", "max_drawdown_r")],
               ["Development take-all metric", "Recomputed (7 dp)", "Expected"]), "",
          "Max drawdown is the peak-to-trough of cumulative net R in event order (exit time, decision time, id).", "",
          "## 5. Label-state and cost validation", "",
          _tbl([[k, v, FA.EXPECTED["primary_states"].get(k, "—")] for k, v in pr["states"].items()],
               ["Primary state", "Recomputed", "Expected"]), "",
          f"Audit-only binary split (TAKE iff resolved cost-adjusted net R > 0, else SKIP; never from exit reason or gross "
          f"R): TAKE {pr['binary_audit_only']['TAKE']}, SKIP {pr['binary_audit_only']['SKIP']}. Timeout trades: "
          f"{pr['timeout_split']['positive']} positive, {pr['timeout_split']['negative']} negative net R. This split is not "
          "an approved training label.", "",
          "Cost rule (owner decision D1, unchanged): total_cost_per_share = (entry + exit) × 0.0002 = spread 1 bp per fill "
          "+ slippage 1 bp per fill, two independent profile fields (not one doubled component); commission 0; other "
          f"fees 0. Summed: spread {_r(m['spread_cost_r'])} R + slippage {_r(m['slippage_cost_r'])} R = total "
          f"{_r(m['total_cost_r'])} R. Every trade also agrees with the simulator's TransactionCostModel.", "",
          "## 6. Counterfactual reconciliation", "",
          _tbl([[k, v, FA.EXPECTED["counterfactual_reasons"][k]] for k, v in cr["by_reason"].items()],
               ["Rejected by rule", "Recomputed", "Expected"]), "",
          _tbl([[k, v, FA.EXPECTED["counterfactual_states"].get(k, "—")] for k, v in cr["by_state"].items()],
               ["Counterfactual state", "Recomputed", "Expected"]), "",
          f"{cr['records']} records = {cr['simulated']} simulated + {cr['not_simulatable']} NOT_SIMULATABLE; ids unique, "
          f"all in the candidate inventory, {cr['overlap_with_executed_trades']} overlap with executed trades; one "
          f"counterfactual per rule rejection. The {cr['simulated']} simulated trades reproduce exactly (cost, R, state). "
          "The five NOT_SIMULATABLE records (all LEVEL_REVALIDATION_FAILED) were re-derived from each candidate's own "
          "pools and sweep levels: the nearest opposing pool's target lies on the wrong side of the executable entry. "
          "Counterfactuals are research evidence only and are kept separate from primary trades.", "",
          _tbl([[r["symbol"], r["decision_ts_utc"], r["side"], r["executable_entry_price"], r["recomputed_reason"],
                 "yes" if r["consistent"] else "NO"] for r in cr["not_simulatable_records"]],
               ["Symbol", "Decision (UTC)", "Side", "Exec entry", "Recomputed reason", "Consistent"]), "",
          "## 7. Eight missing-input-window findings", "",
          _tbl([[r["symbol"], r["trading_date"], r["scanner_window_start"],
                 ", ".join(f"{k} {v}" for k, v in r["recorded_missing_bars"].items()),
                 ", ".join(r["evidence_events"]) or "—", f"{r['primary_outcome']} {r['primary_reason'] or ''}".strip(),
                 r["restriction_state"]] for r in mi["records"]],
               ["Symbol", "Decision date", "Window start", "Missing bars", "Evidence event", "Primary outcome",
                "Restriction"]), "",
          f"Verified market-wide halt bars: {mi['halt_bars']} across seven candidates (March 2020 circuit-breaker "
          f"halts); provider-gap bars: {mi['provider_gap_bars']} (JNJ, full session 2021-10-25). Recorded counts equal the "
          "Phase 1 gap-classification evidence and no canonical bar exists at any missing timestamp. No candle was "
          "synthesised. Halts are market events, not provider failures.", "",
          "## 8. Six fold results", "",
          _tbl([[f["fold"], f["window"]["test_start"][:10] + " → " + f["window"]["test_end"][:10], f["test_candidates"],
                 f["metrics"]["executed_trades"], _r(f["metrics"]["net_r"], 4), _r(f["metrics"]["profit_factor"], 3),
                 _r(f["metrics"]["max_drawdown_r"], 4)] for f in fr["folds"]],
               ["Fold", "Test window", "Candidates", "Trades", "Net R", "PF", "Max DD R"]), "",
          f"OOS union: {fr['oos_union']['candidates']} candidates, {fr['oos_union']['executed_trades']} trades, gross "
          f"{_r(fr['oos_union']['gross_r'], 8)} R, cost {_r(fr['oos_union']['total_cost_r'], 8)} R, net "
          f"{_r(fr['oos_union']['net_r'], 8)} R, expectancy {_r(fr['oos_union']['net_expectancy_r'], 8)} R, PF "
          f"{_r(fr['oos_union']['profit_factor'], 8)}, max DD {_r(fr['oos_union']['max_drawdown_r'], 8)} R. Membership "
          "(decision in the test window, label available before the holdout start), windows, ids hash and metrics equal "
          "the child artifacts and the MLflow child runs; test windows contiguous and non-overlapping. Development records "
          "only: the 2026 holdout stays sealed.", "",
          "## 9. Data-quality restrictions", "",
          f"Candidate-level overlay `candidate_quality_restrictions.v1.json` ({QR.RESTRICTIONS_VERSION}, registry SHA-256 "
          f"`{res['registry']['registry_sha256']}`), enforced by `ml_data/phase2/quality_restrictions.py` "
          "(`assert_training_eligible` refuses a quarantined id).", "",
          _tbl([[r["symbol"], r["trading_date"], r["candidate_id"], r["restriction_state"],
                 "no" if not r["ml_training_eligible"] else "yes (calendar/eligibility rules apply)"]
                for r in res["registry"]["records"]], ["Symbol", "Date", "Candidate id", "State", "ML-training eligible"]), "",
          "JNJ 2021-10-27 (77 PROVIDER_DATA_GAP bars, primary outcome RR_BELOW_MIN_AT_ENTRY, not executed) is QUARANTINED "
          "from future ML training eligibility until the window is independently recovered and validated. No record was "
          "deleted; no data, outcome or trade was altered.", "",
          "## 10. Test execution details", "",
          _tbl([[t["label"], t["tests"], t["passed"], t["failed"], t["errors"], t["skipped"], t["time_s"]]
                for t in res["tests"]], ["Run", "Tests", "Passed", "Failed", "Errors", "Skipped", "Seconds"]), "",
          *_failure_lines(res),
          "Skips are the real-server MLflow tests gated behind an opt-in environment flag. Synthetic regression tests verify "
          "the audit logic; the historical verification is this audit run. Junit files and hashes: "
          "`test_verification_report.json`.", "",
          "## 11. Independent verification results", "",
          "A separate path (`ml_data/phase2/final_audit_crosscheck.py`: pandas frames + exact `fractions.Fraction`, no "
          "arithmetic shared with the primary audit or the simulator) recomputed: " +
          ", ".join(res["crosscheck_compare"]["compared"]) + f". Differences: {len(res['crosscheck_compare']['problems'])}"
          + (" — " + "; ".join(res["crosscheck_compare"]["problems"]) if res["crosscheck_compare"]["problems"] else "") + ".",
          "", "## 12. Explicit remaining limitations", "",
          "- Cohort 1 only (the Phase 2 cohort); no full-universe validation.",
          "- Phase 1 is not complete: Batch 2 still awaits owner approval.",
          "- JNJ 2021-10-25 provider gap is unrecovered; the candidate stays quarantined until recovered and validated.",
          "- Costs are a static owner-approved profile (bars only, no quotes); regulatory sell fees not modelled.",
          "- The superseded attempt 20261203T150627Z remains tagged COMPLETE in MLflow (documented, not used).",
          "- The take-all development result is negative (net "
          f"{_r(m['net_r'], 4)} R); this is a simulation baseline, not a strategy or model result.",
          "- No binary meta-label has been approved; the TAKE/SKIP split above is audit-only.",
          *[f"- Out-of-scope test defect (not fixed, needs owner approval): `{n}` — {d['cause']}."
            for n, d in res["test_verdicts"]["full"]["documented_failures"].items()], "",
          "## 13. Final decision and approval boundaries", "",
          f"**{res['status']}**", ""] + [f"- {b}" for b in BOUNDARIES] + [
          "- Next step requires manual review and explicit owner approval.", "",
          "## Deliverables", "", _tbl([[n, f"`{s}`"] for n, s in file_sha.items()], ["File", "SHA-256"]), "",
          f"The report's own SHA-256 is recorded in `{MANIFEST}`.", ""]
    return "\n".join(L)


def write_outputs(res: Dict[str, Any], out_dir: Path = FA.OUT) -> Dict[str, Any]:
    docs = build_jsons(res)
    blobs = {name: _dump(docs[name]) for name in FILES}
    for ev in res.get("evidence_files", []):
        data = Path(ev["source_path"]).read_bytes()
        if FA.sha256_bytes(data) != ev["sha256"]:
            raise ValueError(f"evidence file changed during the audit: {ev['source_path']}")
        blobs[f"evidence/{ev['label']}"] = data
    sha = {name: FA.sha256_bytes(b) for name, b in blobs.items()}
    md = render_markdown(res, sha)
    probs = FA.check_report_claims(md)
    if probs:
        raise ValueError(f"report claims check failed: {probs}")
    written: Dict[str, Dict[str, Any]] = {}
    for name, b in blobs.items():
        written[name] = {"path": (out_dir / name).as_posix(), "sha256": write_once(out_dir / name, b), "bytes": len(b)}
    mdb = md.encode("utf-8")
    written[REPORT] = {"path": (out_dir / REPORT).as_posix(), "sha256": write_once(out_dir / REPORT, mdb), "bytes": len(mdb)}
    man = {"manifest": "phase2-cohort1-final-audit-manifest-v1", "provenance": provenance(res, "final audit manifest"),
           "status": res["status"], "final_statement": f"PHASE 2 COHORT 1 — FINAL AUDIT: {res['status']}",
           "experiment": res["mlflow"]["experiment"], "parent_run_id": FA.PARENT_RUN, "child_run_ids": list(FA.CHILD_RUNS),
           "checks": {"total": len(res["checks"]), "passed": sum(1 for c in res["checks"] if c["pass"]),
                      "failed": [c["check"] for c in res["failed_checks"]]},
           "quality_restrictions": {"version": res["registry"]["version"],
                                    "registry_sha256": res["registry"]["registry_sha256"],
                                    "quarantined_candidate_ids": res["registry"]["quarantined_candidate_ids"]},
           "deliverables": written, "approval_boundaries": BOUNDARIES,
           "evidence_sources": res.get("evidence_files", []),
           "original_evidence": {"modified": False if not any(c["check"].startswith("Original evidence") and not c["pass"]
                                                              for c in res["checks"]) else "SEE FAILED CHECKS",
                                 "baseline_files": res["evidence_snapshot"]["files"]}}
    mb = _dump(man)
    written[MANIFEST] = {"path": (out_dir / MANIFEST).as_posix(), "sha256": write_once(out_dir / MANIFEST, mb), "bytes": len(mb)}
    return written

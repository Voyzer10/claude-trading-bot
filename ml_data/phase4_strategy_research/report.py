"""Phase 4 finalisation: test evidence, research report and the artifact hash inventory (written last)."""
from __future__ import annotations

import shutil
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Mapping

from . import data as DA
from . import spec as S
from .run import OUT, code_fingerprint, load_prereg

KNOWN_FAILURE = ("ml_data.tests.india.test_archive::"
                 "test_option_archive_policy_dry_run_dedup_and_expired_retention")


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


def _j(rel: str) -> Any:
    return DA.jload(OUT / rel)


def _f(x: Any, n: int = 3) -> str:
    if x is None:
        return "—"
    return f"{x:+.{n}f}" if isinstance(x, float) else str(x)


def _ci(c) -> str:
    return f"[{_f(c[0])}, {_f(c[1])}]" if c and c[0] is not None else "—"


def render(outcome: str, pre: Mapping[str, Any], aud: Mapping[str, Any], tests: Mapping[str, Any]) -> str:
    bm = _j("preregistration/existing_v6_baseline_manifest.json")
    feas = _j("economic_feasibility_v1/economic_feasibility_report.json")
    be = _j("economic_feasibility_v1/break_even_analysis.json")
    st_ = _j("hypotheses_v1/signal_structure_report.json")
    reg = _j("hypotheses_v1/strategy_hypothesis_registry.json")
    res = _j("comparison_v1/strategy_variant_results.json")["results"]
    mt = _j("comparison_v1/matched_baseline_comparison.json")["comparisons"]
    yr = _j("comparison_v1/year_performance_comparison.json")["years"]
    fo = _j("comparison_v1/walk_forward_exploratory_comparison.json")["folds"]
    sr = _j("statistical_analysis_v1/statistical_robustness_report.json")
    fr = _j("statistical_analysis_v1/strategy_failure_register.json")
    acc = _j("simulation_runs_v1/strategy_candidate_accounting.json")
    ob = be["observed_payoff_clean"]
    L = ["# PHASE 4 — V6 STRATEGY REDESIGN & ECONOMIC EDGE RESEARCH V1", "", f"**Status: {outcome}**", "",
         f"All outcome numbers: **{S.RETRO_LABEL}**. Holdout: {S.HOLDOUT_LABEL}. Not OOS validation. No scanner, "
         "execution or cost change; no model; no online learning; no orders; no deployment. (Strategy research track; "
         "not the architecture's Vision Model Phase 4.)", "",
         "## 1. Baseline integrity", "",
         f"- Frozen V6 benchmark: scanner `{S.SCANNER_FINGERPRINT[:16]}…`, simulator `{S.SIMULATOR_VERSION}` "
         f"(fingerprint `{bm['simulator']['fingerprint'][:16]}…`), cost `{S.COST_SHA256[:16]}…`; "
         f"{bm['simulation_outputs']} Phase 2 outputs and Phase 3 / 3.1 / 3.2 / 3.3 inventories hash-verified; MLflow "
         "full-universe parent, 6 children and Cohort 1 parent FINISHED.",
         f"- Phase 3.2: CLOSED BY OWNER, collection never started, zero prospective files.",
         f"- CLEAN population {bm['clean_population']['clean']} = {bm['clean_population']['executed']} executed − "
         f"{bm['clean_population']['excluded']} quality-quarantined:"]
    for r in bm["clean_population"]["excluded_records"]:
        L.append(f"  - `{r['candidate_id']}` {r['symbol']} {r['trading_date']}: {r['reason']}")
    L.append(f"- JNJ quarantined candidate `{S.JNJ_QUARANTINED_ID}` (2021-10-27) stays quarantined; it was EXCLUDED "
             "before entry by the frozen V6 simulator (RR_BELOW_MIN_AT_ENTRY), so it is not one of the 985 executed "
             "trades, not among the 5 exclusions above, and cannot appear in any variant ledger.")
    L += ["", "## 2. Pre-registration", "",
          f"`{pre['study_id']}` content SHA-256 `{pre['_sha256']}`, frozen `{pre['_frozen_utc']}` before the "
          "decision-time condition table and before any variant outcome. Prior knowledge disclosed (the three "
          "conditions are related to Phase 3.1 / 3.3 evidence).", "",
          "## 3. Economic feasibility", "",
          f"- Required gross expectancy = mean cost {_f(ob['required_gross_expectancy_R'])}R; observed gross "
          f"{_f(ob['observed_gross_expectancy_R'])}R (CI {_ci(feas['minimum_gross_expectancy']['observed_gross_ci95'])}).",
          f"- Observed payoff: avg gross win {_f(ob['avg_gross_win_R'])}R, avg gross non-win {_f(ob['avg_gross_nonwin_R'])}R "
          f"→ break-even gross win rate {ob['break_even_gross_win_rate']:.3f} vs observed {ob['observed_gross_win_rate']:.3f} "
          f"({ob['gap_pct_points']:+.1f} pts).",
          f"- Timeouts: {feas['timeout_impact']['share']:.1%} of trades, net {_f(feas['timeout_impact']['net_sum'], 2)}R.",
          f"- Ex-ante vs realised cost: mean {_f(feas['ex_ante_vs_realised']['ex_ante_mean'])} vs "
          f"{_f(feas['ex_ante_vs_realised']['realised_mean'])}R (r = {feas['ex_ante_vs_realised']['pearson']:.3f}).", "",
          "| risk bucket | n | required gross R (= cost) | observed gross mean (CI) |", "|---|---|---|---|"]
    for b, v in feas["feasibility_envelope_by_risk_bucket"].items():
        L.append(f"| {b} | {v['n']} | {v['required_gross_R']:.3f} | {_f(v['observed_gross_mean'])} "
                 f"{_ci(v['observed_gross_ci95'])} |")
    L += ["", "Fixed geometry break-even p* = (1 + c)/(1 + rr): "
          + "; ".join(f"{k}: c=0 → {v['c=0.0']:.3f}, c=0.195 → {v['c=0.195']:.3f}, c=0.391 → {v['c=0.391']:.3f}"
                      for k, v in be["fixed_geometry"]["table"].items()) + ".", "",
          "## 4. H1 structure (diagnostic)", "",
          f"Median bars sweep → decision {st_['decision_time_geometry_dev']['bars_sweep_to_decision'].get('p50')}; "
          f"median entry distance from the sweep extreme {st_['decision_time_geometry_dev']['move_sweep_to_close_atr_pre'].get('p50'):.2f} ATR "
          f"(corr with stop distance {st_['identity_check']['corr_move_vs_stop_atr_pre']:.3f}). {st_['reading']}.", "",
          "## 5. Hypothesis registry", "", "| id | name | frozen classification | final status |", "|---|---|---|---|"]
    L += [f"| {h['id']} | {h['name']} | {h['frozen_classification']} | {h['status']} |" for h in reg["hypotheses"]]
    L += ["", "## 6. Implemented variants (3; zero parameter variations)", ""]
    for k, v in S.VARIANTS.items():
        L += [f"- **{k}** `{v['strategy_id']}` {v['version']}: condition `{v['condition']}` — {v['definition']}. "
              f"Entry / stop / exit: unchanged V6 (next-bar open, structural stop, nearest-pool target, flat 15:55 ET)."
              f" Gate status {acc['strategies'][k]['gate_status']}."]
    L += ["", "## 7. Results (CLEAN, development 2020-2025)", "",
          "| strategy | n | gross mean | cost mean | net mean (95% CI) | net R | PF | win | max DD | status |",
          "|---|---|---|---|---|---|---|---|---|---|"]
    for k, r in res.items():
        e = r["economics_clean"]
        status = fr["variants"].get(k, {}).get("status", "BENCHMARK")
        L.append(f"| {k} | {e['n']} | {_f(e['gross_mean'])} | {e['cost_mean']:.3f} | {_f(e['net_mean'])} "
                 f"{_ci(r['net_mean_ci95'])} | {_f(e['net_r'], 1)} | {e['profit_factor']:.3f} | {e['win_rate']:.3f} | "
                 f"{e['max_drawdown_r']:.1f} | {status} |")
    L += ["", "## 8. Matched comparison (variant − matched V6 evaluable)", "",
          "| variant | coverage | Δ net mean (CI) | Δ gross mean (CI) |", "|---|---|---|---|"]
    for k, m in mt.items():
        L.append(f"| {k} | {m['coverage']:.2f} | {_f(m['variant_minus_matched_net_mean']['estimate'])} "
                 f"{_ci(m['variant_minus_matched_net_mean']['ci95'])} | "
                 f"{_f(m['variant_minus_matched_gross_mean']['estimate'])} {_ci(m['variant_minus_matched_gross_mean']['ci95'])} |")
    L += ["", "No-trade baseline: 0R. ", "", "## 9. Statistics (one BH family of 9, q = 0.10; day clusters)", "",
          "| variant | test | estimate | 95% CI | p | q | symbol-cluster p |", "|---|---|---|---|---|---|---|"]
    sym = {(t["variant"], t["test"]): t for t in sr["sensitivity_symbol_cluster"]}
    for t in sr["tests_day_cluster"]:
        L.append(f"| {t['variant']} | {t['test']} | {_f(t['estimate'])} | {_ci(t['ci95'])} | {t['p']:.4f} | "
                 f"{t['q_bh']:.3f}{' *' if t['bh_significant'] else ''} | {sym[(t['variant'], t['test'])]['p']:.4f} |")
    L += ["", "## 10. Years and previously observed folds (exploratory)", ""]
    for k in res:
        L.append(f"- {k} years net: " + ", ".join(f"{y} {_f(v['net_r'], 1)} (n {v['n']})" for y, v in yr[k].items()))
        L.append(f"- {k} folds net: " + ", ".join(f"F{f} {_f(v['net_r'], 1)}" for f, v in fo[k].items()))
    L += ["", "## 11. Failure register", ""]
    for k, f in fr["variants"].items():
        L.append(f"- **{k}** ({f['hypothesis']}): {f['status']} — {f['failure_source']}; gross {_f(f['gross_mean'])} "
                 f"{_ci(f['gross_ci95'])} vs cost {f['cost_mean']:.3f}; gross − cost {_f(f['cost_sensitivity']['gross_minus_cost_per_trade'])}R/trade.")
    for k, f in fr["not_implemented"].items():
        L.append(f"- **{k}**: {f['status']} ({f['classification']}) — {f['reason']}")
    L += ["", "## 12. Independent audit", "", f"Verdict **{aud['verdict']}** — {aud['checks_passed']}/{aud['checks_total']} "
          "checks (raw Parquet conditions for a candidate sample, raw exit paths, loop bootstrap, scipy BH).", "",
          "Disclosure: the first audit attempt (archived unchanged at `independent_audit_v1/superseded/"
          "attempt1_FAIL_verifier_defects.independent_strategy_audit.json`) was FAIL 22/25 because of three defects "
          "in the verifier itself, not in the research outputs: (10) a tz-aware vs naive timestamp comparison made "
          "every sampled sweep bar 'not found'; (20, 22) tolerances of 1e-12 were tighter than the 10-decimal "
          "rounding of published JSON (observed differences ≈ 2e-11). The verifier was fixed (tz-aware match, "
          "TOL = 1e-9, TIMEOUT checked against min(15:55 ET, session close)); no research code, condition table or "
          "result artifact was changed between the attempts.", "",
          "## 13. Tests", ""]
    for k, t in tests["suites"].items():
        L.append(f"- {k}: {t['passed']} passed / {t['failures'] + t['errors']} failed / {t['skipped']} skipped"
                 + (f" (failed: {', '.join(t['failed'])})" if t["failed"] else ""))
    L += ["", "## 14. Confirmations", "", "- 2026 holdout sealed: count only (631), no window, simulation or outcome.",
          "- V6 production scanner, bridge, phase2 execution / bars / spec / scanner_replay unchanged.",
          "- No ML model trained; no MLflow run; no online learning; no registry; no orders; no deployment.", "",
          "## 15. Recommendation", "",
          "Proposals only, for owner decision: " + (
              "the PROMISING variant(s) need a new confirmatory pre-registration with a reachable sample size."
              if outcome == S.OUTCOME_B else
              ("none of the three pre-registered redesigns of the V6 reversal family produced a gross edge that pays "
               "the unchanged cost. " if all((r["economics_clean"].get("net_mean") or 0) <= 0 for r in res.values())
               else "no variant met the pre-registered PROMISING criteria (positive point estimates, if any, are "
               "not distinguishable from zero / not stable). ") +
              "Further filtering of this candidate stream is unlikely to help. The next research "
              "decision is structural: either (a) a genuinely different strategy family (H5 continuation or H7 "
              "retest entry, each needing its own generator / simulator and pre-registration), (b) an instrumented "
              "scanner replay to capture sweep / reclaim events (H4), or (c) pausing the V6 line. Model V2 stays "
              "NOT AUTHORIZED until a strategy shows a credible gross edge."), ""]
    return "\n".join(L)


def finalize(junits: Mapping[str, str], evidence: Mapping[str, str]) -> Dict[str, Any]:
    inv_p = OUT / "artifact_hash_inventory.json"
    if inv_p.exists():
        raise SystemExit(f"{inv_p} exists (write-once)")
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
    problems = [f"{k}: {[f for f in t['failed'] if not (k == 'full' and f == KNOWN_FAILURE)]}"
                for k, t in suites.items() if [f for f in t["failed"] if not (k == "full" and f == KNOWN_FAILURE)]]
    if "new" not in suites:
        problems.append("new-suite junit missing")
    tests = {"suites": suites, "allowed_known_failure": KNOWN_FAILURE + " (full suite only; pre-existing; separate "
             "maintenance task; not modified)", "problems": problems, "ok": not problems,
             "code_fingerprint": code_fingerprint(), "preregistration_sha256": pre["_sha256"]}
    DA.write_once(OUT / "reports_v1/test_verification_report.json", DA.pretty(tests))
    aud = _j("independent_audit_v1/independent_strategy_audit.json")
    if aud["verdict"] != "PASS" or problems:
        raise RuntimeError(f"cannot complete: audit {aud['verdict']}, test problems {problems}")
    outcome = _j("statistical_analysis_v1/statistical_robustness_report.json")["final_outcome_if_audit_pass"]
    md = render(outcome, pre, aud, tests)
    DA.write_once(OUT / "reports_v1/PHASE4_V6_STRATEGY_REDESIGN_RESEARCH_REPORT.md", md.encode("utf-8"))
    files = {p.relative_to(OUT).as_posix(): DA.sha256_file(p) for p in sorted(OUT.rglob("*"))
             if p.is_file() and p != inv_p}
    DA.write_once(inv_p, DA.pretty({"study_id": S.STUDY_ID, "preregistration_sha256": pre["_sha256"],
                                    "status": outcome, "classification": S.RETRO_LABEL, "model_trained": False,
                                    "scanner_modified": False, "orders": False, "holdout": S.HOLDOUT_LABEL,
                                    "variant_fingerprints": pre["_fingerprints"],
                                    "code_fingerprint": code_fingerprint(), "files": files}))
    return {"status": outcome, "files": len(files), "inventory_sha256": DA.sha256_file(inv_p)}

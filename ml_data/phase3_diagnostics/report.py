"""Phase 3.3 finalisation: test evidence, the human report and the artifact hash inventory (written last)."""
from __future__ import annotations

import json
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Mapping

from . import spec as S
from .run import OUT, code_fingerprint, load_prereg, pretty, sha256_file, write_once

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
    return json.loads((OUT / rel).read_text("utf-8"))


def _r(x: Any, n: int = 4) -> str:
    return "—" if x is None else (f"{x:+.{n}f}" if isinstance(x, float) else str(x))


def final_status(aud: Mapping[str, Any], diag: Mapping[str, Any]) -> str:
    if aud["verdict"] != "PASS":
        raise RuntimeError("independent audit not PASS: no completion status may be claimed")
    a = diag["categories"]["A_SIGNAL_QUALITY"]["verdict"] == "SUPPORTED"
    return S.STATUS_VERIFIED if a else S.STATUS_INCONCLUSIVE


def render(status: str, pre: Mapping[str, Any], aud: Mapping[str, Any], tests: Mapping[str, Any]) -> str:
    st = _j("statistical_analysis_v1/statistical_robustness_report.json")
    fun = _j("candidate_funnel_v1/candidate_funnel_report.json")
    cost = _j("primary_trade_diagnostics_v1/execution_cost_diagnostics.json")
    ex = _j("primary_trade_diagnostics_v1/exit_outcome_diagnostics.json")
    geo = _j("primary_trade_diagnostics_v1/risk_geometry_diagnostics.json")
    bc = _j("primary_trade_diagnostics_v1/bos_choch_diagnostics.json")
    liq = _j("primary_trade_diagnostics_v1/liquidity_reclaim_diagnostics.json")
    cf = _j("counterfactual_diagnostics_v1/counterfactual_diagnostics.json")
    yr = _j("symbol_year_fold_analysis_v1/year_performance_diagnostics.json")
    wf = _j("symbol_year_fold_analysis_v1/walk_forward_diagnostics.json")
    con = _j("symbol_year_fold_analysis_v1/signal_concentration_report.json")
    tax = _j("signal_taxonomy_v1/scanner_signal_taxonomy.json")
    clos = _j("preregistration/PHASE3_2_OWNER_CLOSURE_DECISION.r1.json")
    rec, diag, t0 = st["reconciliation"], st["diagnosis"], st["T0_overall_clean"]
    te, tc = cost["totals_executed"], cost["totals_clean"]
    L = [f"# PHASE 3.3 — V6 SCANNER SIGNAL-QUALITY & STRATEGY DIAGNOSTICS V1", "", f"**Status: {status}**", "",
         f"Every outcome-derived number below is **{S.RETRO_LABEL}**. 2026 holdout: {S.HOLDOUT_LABEL}. No scanner, "
         "execution, cost or threshold change; no model trained; no online learning; no deployment.", "",
         "## 1. Phase 3.2 owner closure", "",
         f"- {clos['status']} (addendum r1, `{clos['recorded_utc']}`); original pre-registration "
         f"`{clos['original_preregistration']['content_sha256'][:16]}…` unchanged; "
         f"{clos['frozen_code']['files_verified']} frozen code files and {clos['artifacts']['files_verified']} "
         "artifacts verified unchanged; collection never started.", "",
         "## 2. Pre-registration", "",
         f"- `{pre['study_id']}` content SHA-256 `{pre['_sha256']}`, frozen `{pre['_frozen_utc']}`, before any group, "
         "fold, feature or counterfactual association was computed. Prior knowledge disclosed in the document.", "",
         "## 3. Baseline reconciliation", "", "| check | result |", "|---|---|"]
    L += [f"| {k} | {'PASS' if v else 'FAIL'} |" for k, v in rec["checks"].items()]
    L += ["", f"Gross {_r(float(rec['values']['gross_r']))}R, cost {_r(float(rec['values']['cost_r']))}R, net "
          f"{_r(float(rec['values']['net_r']))}R over {te['n']} trades; expectancy {_r(te['net_mean'], 5)}R; PF "
          f"{te['profit_factor']:.5f}; max DD {te['max_drawdown_r']:.4f}R; win rate {te['win_rate']:.5f}.", "",
          "## 4. Scanner taxonomy (from code)", "",
          "Single setup family `v6_smc_long/short`: CHoCH → reversal-confirming BOS → opposite-side liquidity sweep → "
          "biased candle pattern inside 5 bars → close beyond the pattern range within 3 bars; structural stop "
          "(sweep extreme ± 2 ticks); target = nearest ACTIVE opposing pool − 1 tick. Status counts: "
          + ", ".join(f"{k} {v}" for k, v in tax["status_counts"].items()) + ". Displacement, higher-timeframe "
          "context, volume and premium/discount are NOT_CAPTURED; reclaim, FVG, order blocks and equal-level "
          "clusters are NOT_IMPLEMENTED stubs.", "",
          "## 5. Candidate funnel", "", "| disposition | count |", "|---|---|"]
    L += [f"| {k} | {v} |" for k, v in sorted(fun["dispositions_total"].items(), key=lambda kv: -kv[1])]
    du = fun["duplicates"]
    L += ["", f"Candidate ids unique: {du['candidate_id_unique']}; (instrument, decision, setup) unique: "
          f"{du['instrument_decision_setup_unique']}. Overlapping same-symbol executed trades: "
          f"{fun['overlapping_executed_trades']['count']}. DEV execution rate "
          f"{fun['dispositions_total']['EXECUTABLE_CANDIDATE'] / fun['partition_counts']['DEVELOPMENT']:.1%}; the "
          f"min-R:R rule removes {fun['dispositions_total']['RR_BELOW_MIN_AT_ENTRY']} candidates "
          f"({fun['dispositions_total']['RR_BELOW_MIN_AT_ENTRY'] / fun['partition_counts']['DEVELOPMENT']:.1%} of "
          "DEV).", "",
          "## 6. Primary trade quality (CLEAN = executed minus quality quarantine, n = %d)" % tc["n"], "",
          f"- Mean gross R **{_r(t0['gross_r']['mean'])}** (95 % CI {_r(t0['gross_r']['ci95'][0])} … "
          f"{_r(t0['gross_r']['ci95'][1])}), mean cost **{_r(t0['cost_r']['mean'])}R**, mean net "
          f"**{_r(t0['net_r']['mean'])}** (CI {_r(t0['net_r']['ci95'][0])} … {_r(t0['net_r']['ci95'][1])}).",
          f"- Cost / |gross| over all executed trades: {cost['cost_share']['cost_over_abs_gross']:.1f}×; trades with "
          f"gross > 0 turned non-positive by cost: {cost['cost_flipped_trades']['n']}.",
          f"- Exits: {ex['exit_reasons_executed']}; stop-first collisions {ex['stop_first_collisions']}.",
          f"- Realised payoff: avg win {_r(geo['realised']['avg_win_net'])}R, avg loss "
          f"{_r(geo['realised']['avg_loss_net'])}R, win rate {geo['realised']['win_rate_net']:.3f} vs break-even "
          f"{geo['realised']['breakeven_win_rate_at_realised_payoff']:.3f}.", "",
          "| risk bucket | n | mean cost R | mean gross R | mean net R |", "|---|---|---|---|---|"]
    L += [f"| {k} | {v['n']} | {v['cost_mean']:.3f} | {_r(v['gross_mean'], 3)} | {_r(v['net_mean'], 3)} |"
          for k, v in cost["cost_by_risk_bucket"].items()]
    L += ["", "## 7. BOS / CHoCH", "",
          f"Consistency (n {bc['consistency']['n']}): " + ", ".join(f"{k} {v}" for k, v in bc["consistency"].items()
                                                                    if k != "n") + ". "
          + bc["interpretation"]["not_captured"] + ".", "",
          "## 8. Liquidity sweep / reclaim", "",
          f"Obstacle pools between entry and target: max {liq['obstacle_pools']['max']} (zero by design). "
          f"Spearman(reclaim_atr, stop_atr) = {liq['reclaim_vs_stop']['spearman_reclaim_stop']:.3f}. "
          f"Mechanical check: stop_atr vs cost_r ρ {_r(st['mechanical_check_stop_atr']['cost_r']['rho'], 3)}, vs "
          f"gross_r ρ {_r(st['mechanical_check_stop_atr']['gross_r']['rho'], 3)}, vs net_r ρ "
          f"{_r(st['mechanical_check_stop_atr']['net_r']['rho'], 3)}.", "",
          "## 9. Pre-registered statistics (one BH family, q = %.2f, %d tests)" % (st["bh_q"], st["family_size"]), "",
          "| test | outcome | estimate | 95 % CI | q | fold sign agreement |", "|---|---|---|---|---|---|"]
    for t in st["tests"]:
        if t["bh_significant"] or t["q_bh"] <= 0.25:
            name = t.get("feature") or f"{t['dimension']}={t['group']}"
            est = t.get("rho", t.get("delta"))
            stab = t.get("stability")
            L.append(f"| {name} | {t['outcome']} | {_r(est, 3)} | {_r(t['ci95'][0], 3)} … {_r(t['ci95'][1], 3)} | "
                     f"{t['q_bh']:.3f}{' *' if t['bh_significant'] else ''} | "
                     f"{(str(stab['fold_sign_agreement']) + '/' + str(stab['folds_eligible'])) if stab else '—'} |")
    L += ["", "`*` BH-significant. Rows with q ≤ 0.25 shown; the full table is in "
          "`statistical_analysis_v1/statistical_robustness_report.json`. Small groups (n < 30) are descriptive only: "
          + ", ".join(sorted({f"{t.get('dimension')}={t.get('group')}" for t in st["descriptive_only"]})) + ".", "",
          "## 10. Counterfactuals (separate; never executed trades)", "", "| rule | n resolved | mean gross R | "
          "mean net R (95 % CI) |", "|---|---|---|---|"]
    for k, v in cf["by_rule"].items():
        nc = v["net_mean_ci"]
        L.append(f"| {k} | {v['economics']['n']} | {_r(v['economics']['gross_mean'], 3)} | {_r(nc['mean'], 3)} "
                 f"({_r(nc.get('ci95', [None])[0], 3)} … {_r(nc.get('ci95', [None, None])[1], 3)}) |")
    L += ["", "## 11. Symbol / year / fold / concentration", "",
          f"- Symbols: 93 in universe; zero-trade symbols: {con['zero_trade_symbols']}; traded {con['symbols_traded']}, "
          f"net-negative {con['symbols_net_negative']}, gross-positive {con['symbols_gross_positive']}; top-10 loser "
          f"share of net loss {con['top10_loser_share_of_net_loss']:.2f}; leave-one-symbol-out net mean range "
          f"{_r(con['leave_one_symbol_out_net_mean']['min'], 3)} … {_r(con['leave_one_symbol_out_net_mean']['max'], 3)}.",
          "- Years (CLEAN net mean): " + ", ".join(f"{y} {_r(v['economics']['net_mean'], 3)}"
                                                    for y, v in yr["by_year"].items()),
          "- Folds (net R): " + ", ".join(f"F{k} {_r(v['economics']['net_r'], 2)} (gross {_r(v['economics']['gross_r'], 2)})"
                                           for k, v in wf["folds"].items())
          + f"; OOS union {wf['oos_union']['economics']['n']} trades, net {_r(wf['oos_union']['economics']['net_r'], 2)}R.",
          "", "## 12. Diagnosis (pre-registered rules)", "", "| category | verdict |", "|---|---|"]
    for k, v in diag["categories"].items():
        if k != "E_INCONCLUSIVE":
            L.append(f"| {k} | {v['verdict']} |")
    c = diag["categories"]["C_DATA_MEASUREMENT"]
    L += ["", f"- A: gross mean CI upper {_r(diag['categories']['A_SIGNAL_QUALITY']['gross_ci95'][1])} < mean cost "
          f"{_r(diag['categories']['A_SIGNAL_QUALITY']['mean_cost_r'])}; stable BH gross results: "
          f"{diag['categories']['A_SIGNAL_QUALITY']['clause_2_stable_bh_gross_results']}.",
          f"- C: reconciliation ok {c['reconciliation_ok']}; fold problems {c['fold_problems']}; the verdict is driven "
          f"only by the quality-exclusion sensitivity (net mean change {c['quality_exclusion_net_mean_change']:.4f}R "
          f"> registered tolerance {c['tolerance_r']}R, {len(st['quality_exclusion']['quarantined_executed_ids'])} "
          f"quarantined trades). Materiality: small next to the "
          f"{_r(t0['net_r']['mean'], 3)}R expectancy; no measurement defect was found by reconciliation or the "
          "independent raw-bar recomputation.",
          f"- E (not supported / inconclusive): {diag['categories']['E_INCONCLUSIVE']['categories']}", "",
          "## 13. Recommendations (proposals only — nothing is changed or evaluated here)", "",
          "1. Treat V6 TAKE-ALL as having no demonstrated gross edge; do not spend effort on meta-label filters of the "
          "current signal set (consistent with Phase 3 / 3.1).",
          "2. Execution economics: trades with stops under 20 bps pay ~0.39R per trade in cost. Any minimum-risk or "
          "cost-aware rule must be specified by the owner as a NEW pre-registered strategy version and validated on "
          "data not used here — not tuned on these outcomes.",
          "3. The stop_atr ~ gross_r association is an exploratory hypothesis only (retrospective, small ρ); it is not "
          "a filter recommendation.",
          "4. Signal-definition research (structure / sweep / confirmation semantics) is an owner decision; this study "
          "does not propose new SMC signals.", "",
          "## 14. Independent audit", "",
          f"Verdict **{aud['verdict']}** — {aud['checks_passed']}/{aud['checks_total']} checks (separate calculation "
          "path; raw canonical bars for a deterministic sample of %d trades)." % len(aud["sample_trades"]), "",
          "## 15. Tests", ""]
    for k, t in tests["suites"].items():
        L.append(f"- {k}: {t['passed']} passed / {t['failures'] + t['errors']} failed / {t['skipped']} skipped"
                 + (f" (failed: {', '.join(t['failed'])})" if t["failed"] else ""))
    L += ["", "## 16. Confirmations", "",
          "- Scanner fingerprint unchanged `%s`; no scanner / execution / cost / label code edited." % S.SCANNER_FINGERPRINT,
          "- No model trained, no MLflow run created, no online learning, no registration, no order, no deployment.",
          "- 2026 holdout sealed (count only); Phase 3.2 collector not started; historical sources read-only.",
          "- India archive test untouched (known pre-existing failure, separate maintenance task).", "",
          "## 17. Next approval", "", "Owner review of this diagnosis. Any strategy revision, cost-aware rule or new "
          "research line needs a separate approved task and a new pre-registration. Model V2 remains NOT AUTHORIZED.",
          ""]
    return "\n".join(L)


def finalize(junits: Mapping[str, str], evidence: Mapping[str, str]) -> Dict[str, Any]:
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
             "approved maintenance task; not modified here)", "problems": problems, "ok": not problems,
             "code_fingerprint": code_fingerprint()}
    write_once(OUT / "reports_v1/test_verification_report.json", pretty(tests))
    aud = _j("independent_audit_v1/independent_diagnostic_audit.json")
    diag = _j("statistical_analysis_v1/statistical_robustness_report.json")["diagnosis"]
    status = final_status(aud, diag)
    if problems:
        raise RuntimeError(f"test problems: {problems}")
    md = render(status, pre, aud, tests)
    write_once(OUT / "reports_v1/PHASE3_3_SCANNER_SIGNAL_QUALITY_DIAGNOSTICS_REPORT.md", md.encode("utf-8"))
    files = {p.relative_to(OUT).as_posix(): sha256_file(p) for p in sorted(OUT.rglob("*"))
             if p.is_file() and p != inv_p}
    write_once(inv_p, pretty({"study_id": S.STUDY_ID, "prereg_sha256": pre["_sha256"], "status": status,
                              "classification": S.RETRO_LABEL, "model_trained": False, "scanner_modified": False,
                              "holdout": S.HOLDOUT_LABEL, "code_fingerprint": code_fingerprint(), "files": files}))
    return {"status": status, "files": len(files), "inventory_sha256": sha256_file(inv_p)}

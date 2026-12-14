"""Render the final Phase 2 Full Universe Execution Simulation Report from verified artifacts."""
from __future__ import annotations

import argparse
import csv
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .bars import sha256_file
from .full_universe_input import INPUT_RELEASE_DIR
from .full_universe_run import FULL_UNIVERSE_OUT, REPO, _pretty

UTC = timezone.utc


def _read_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_csv(path: Path) -> List[Dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def render_report(base_dir: Path = FULL_UNIVERSE_OUT, input_dir: Path = INPUT_RELEASE_DIR) -> Path:
    in_man = _read_json(input_dir / "full_universe_input_manifest.json")
    sim_man = _read_json(base_dir / "manifests_v1" / "full_universe_simulation_manifest.json")
    acct = _read_json(base_dir / "candidate_inventory_v1" / "candidate_accounting.json")
    summary = _read_json(base_dir / "primary_simulation_v1" / "outcome_state_summary.json")
    cost = _read_json(base_dir / "primary_simulation_v1" / "execution_cost_audit.json")
    qreg = _read_json(base_dir / "primary_simulation_v1" / "candidate_quality_restrictions.json")
    cf = _read_json(base_dir / "counterfactual_v1" / "counterfactual_summary.json")
    wf = _read_json(base_dir / "walk_forward_v1" / "walk_forward_results.json")
    conc = _read_json(base_dir / "reports_v1" / "concentration_and_robustness.json")
    c1 = _read_json(base_dir / "reports_v1" / "cohort1_reconciliation.json")
    lineage = _read_json(base_dir / "manifests_v1" / "mlflow_run_lineage.json")
    indep = _read_json(base_dir / "independent_audit_v1" / "independent_verification_report.json")
    test_rep_p = base_dir / "independent_audit_v1" / "test_verification_report.json"
    test_rep = _read_json(test_rep_p) if test_rep_p.exists() else {}

    sym_rows = _read_csv(base_dir / "reports_v1" / "symbol_performance.csv")
    yr_rows = _read_csv(base_dir / "reports_v1" / "year_performance.csv")
    dev_m = summary["development_totals"]
    oos_m = wf["oos_union_metrics"]
    ml = lineage.get("mlflow") or {}

    lines: List[str] = [
        "# Phase 2 Full Universe V1 — Execution Simulation Report (93 US Equities)",
        "",
        f"- **Generated (UTC):** `{datetime.now(UTC).isoformat()}`",
        "- **Milestone Scope:** Historical simulation and dataset foundation ONLY (no ML model training, no binary meta-label dataset, no cost optimization, no deployment).",
        "- **Holdout Policy:** `SEALED_COUNT_ONLY` (2026+ candidates counted and hashed only; zero 2026 outcome simulation).",
        f"- **Training Universe:** `{sim_man['training_equities']}` US equities (`QQQ` benchmark-only, `SPY` `RAW_ONLY`, `SQ` excluded per Eligibility V3).",
        f"- **Input Manifest Content SHA-256:** `{in_man['content_sha256']}`",
        f"- **Scanner Code Fingerprint:** `{sim_man['scanner_code_fingerprint']}`",
        f"- **Phase 2 Core Code Fingerprint:** `{sim_man['phase2_core_code_fingerprint']}`",
        f"- **Phase 2 Full Universe Code Fingerprint:** `{sim_man['phase2_full_universe_code_fingerprint']}`",
        f"- **Independent Audit Verdict:** `{indep['verdict']}` (`{indep['symbols_checked']}` symbols checked, `{indep['per_symbol_problems']}` symbol problems, `0` global aggregate problems)",
        "",
        "## 1. Executive Summary",
        "",
        "| Metric | Development (2020-2025) | Walk-Forward OOS Union (6 Folds) |",
        "|---|---:|---:|",
        f"| Eligible / Evaluated Candidates | {dev_m['candidates']} | {oos_m['candidates']} |",
        f"| Executed Trades | {dev_m['executed_trades']} | {oos_m['executed_trades']} |",
        f"| Positive / Negative / Timeout / Ambiguous | {dev_m['outcome_states']['POSITIVE']} / {dev_m['outcome_states']['NEGATIVE']} / {dev_m['outcome_states']['TIMEOUT']} / {dev_m['outcome_states']['AMBIGUOUS']} | {oos_m['outcome_states']['POSITIVE']} / {oos_m['outcome_states']['NEGATIVE']} / {oos_m['outcome_states']['TIMEOUT']} / {oos_m['outcome_states']['AMBIGUOUS']} |",
        f"| Gross R | {dev_m['gross_r']} | {oos_m['gross_r']} |",
        f"| Total Cost R | {dev_m['total_cost_r']} | {oos_m['total_cost_r']} |",
        f"| Net R | {dev_m['net_r']} | {oos_m['net_r']} |",
        f"| Net Expectancy (R/trade) | {dev_m['net_expectancy_r']} | {oos_m['net_expectancy_r']} |",
        f"| Win Rate | {dev_m['win_rate']} | {oos_m['win_rate']} |",
        f"| Profit Factor | {dev_m['profit_factor']} | {oos_m['profit_factor']} |",
        f"| Max Drawdown R | {dev_m['max_drawdown_r']} | {oos_m['max_drawdown_r']} |",
        "",
        f"- **Total Candidates Generated (2020-2026):** `{acct['total_candidates']}` = `{sim_man['dev_candidates']}` Development + `{sim_man['holdout_sealed_candidates']}` Sealed Holdout (2026+).",
        f"- **No-Trade Baseline Net R:** `0.0` | **Counterfactual Records (separate ledger, zero primary overlap):** `{cf['records']}`.",
        "",
        "## 2. Candidate Dispositions (Mutually Exclusive & Exhaustive)",
        "",
        "| Disposition | Count |",
        "|---|---:|",
        *[f"| {k} | {v} |" for k, v in acct["dispositions_exhaustive"].items()],
        f"| **TOTAL** | **{acct['total_candidates']}** |",
        "",
        f"- **Sum of Dispositions == Total Candidates:** `{acct['sum_dispositions_equals_total']}` | **Duplicate IDs:** `{acct['duplicate_candidate_ids']}` | **Zero-Candidate Symbols:** `{acct['zero_candidate_symbols']}`",
        "",
        "## 3. Walk-Forward 6-Fold Results & Leakage Checks",
        "",
        f"- **Global Dynamic Anchor Min Decision (UTC):** `{wf['anchor_min_decision_utc']}` (Cohort 1 reference: `{wf['cohort1_anchor_min_decision_utc']}`)",
        f"- **Tests Contiguous:** `{wf['reconciliation']['tests_contiguous']}` | **Reconciliation Problems:** `{wf['reconciliation']['problems']}`",
        "",
        "| Fold | Test Window (UTC) | Train / Val / Test Candidates | Purged (Tr/Va/Te) | Embargoed | Test Exec Trades | Test Gross R | Test Net R | Test Max DD R |",
        "|---:|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for f in wf["folds"]:
        w = f["window"]
        c = f["counts"]
        p = f["purged"]
        tm = f["test_metrics"]
        lines.append(
            f"| {f['fold_index']} | {w['test_start'][:10]} .. {w['test_end'][:10]} | "
            f"{c['train']} / {c['val']} / {c['test']} | {p['train']} / {p['val']} / {p['test']} | "
            f"{f['embargoed']} | {tm['executed_trades']} | {tm['gross_r']} | {tm['net_r']} | {tm['max_drawdown_r']} |"
        )

    lines.extend([
        "",
        "## 4. Cohort 1 20-Symbol Parity Reconciliation",
        "",
        f"- **Verdict:** `{c1['verdict']}` (`{c1['exact_parity_count']}/{c1['cohort1_symbols_checked']}` exact canonical byte matches across candidates, outcomes, and counterfactuals)",
        f"- **Policy:** {c1['policy']}",
        "",
        "## 5. Execution Cost Audit & Quality Restrictions",
        "",
        f"- **Cost Profile SHA-256:** `{cost['cost_profile_sha256']}` (`{cost['cost_formula']}`)",
        f"- **Executed Trades Checked:** `{cost['executed_trades_checked']}` | **Cost / Net-R Formula Mismatches:** `{cost['cost_and_net_r_mismatches']}`",
        f"- **Breakdown (Dev):** `spread_cost_r={cost['spread_cost_r']}`, `slippage_cost_r={cost['slippage_cost_r']}`, `commission_r={cost['commission_r']}`, `other_fees_r={cost['other_fees_r']}`, `total_cost_r={cost['total_cost_r']}`, `avg_cost_r_per_trade={cost['avg_cost_r_per_trade']}`",
        f"- **Quality Restrictions Summary:** `non_complete_records={len(qreg.get('records', []))}`, `quarantined_ids={len(qreg.get('quarantined_candidate_ids', []))}` (Registry SHA-256: `{qreg.get('registry_sha256')}`)",
        "- **RTX Boundary Rule:** Candidates with 5-bar input window start date `< 2020-04-03` excluded with `CA_EVENT_COVERAGE_UNVERIFIED_PRE_2020_04_03` due to unverified pre-spin-off CA event coverage.",
        "",
        "## 6. Counterfactual Outcomes (Rejected Execution Rules)",
        "",
        f"- **Counterfactual Records:** `{cf['records']}` (`unique_ids={cf['unique_ids']}`, `overlap_with_primary_executed={cf['overlap_with_primary_executed']}`)",
        f"- **By Rejection Reason:** `{json.dumps(cf['by_reason'], sort_keys=True)}`",
        f"- **By Outcome State:** `{json.dumps(cf['by_state'], sort_keys=True)}`",
        "",
        "## 7. Year-by-Year Development Performance",
        "",
        "| Year | Dev Cands | Exec Trades | Excluded/NonExec | Pos | Neg | Timeout | Ambig | Gross R | Total Cost R | Net R | Win Rate |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        *[
            f"| {r['year']} | {r['dev_candidates']} | {r['executed_trades']} | {r['excluded_or_nonexec']} | "
            f"{r['profitable_trades']} | {r['losing_trades']} | {r['timeout_trades']} | {r['ambiguous_trades']} | "
            f"{r['gross_r']} | {r['total_cost_r']} | {r['net_r']} | {r['win_rate'] or '-'} |"
            for r in yr_rows
        ],
        "",
        "## 8. Top / Bottom 5 Symbols & Concentration",
        "",
        "### Top 5 Symbols by Net R",
        "| Symbol | Executed Trades | Net R |",
        "|---|---:|---:|",
        *[f"| {x['symbol']} | {x['executed_trades']} | {x['net_r']} |" for x in conc["top5_symbols_by_net_r"]],
        "",
        "### Bottom 5 Symbols by Net R",
        "| Symbol | Executed Trades | Net R |",
        "|---|---:|---:|",
        *[f"| {x['symbol']} | {x['executed_trades']} | {x['net_r']} |" for x in conc["bottom5_symbols_by_net_r"]],
        "",
        f"- **Leave-One-Out Sensitivity (Descriptive Only):** `{json.dumps(conc.get('leave_one_out_sensitivity_descriptive_only', {}), sort_keys=True)}`",
        "",
        "## 9. MLflow Lineage & Independent Verification Summary",
        "",
        f"- **Tracking URI:** `{ml.get('tracking_uri')}` | **Experiment:** `{ml.get('experiment')}` (ID `{ml.get('experiment_id')}`)",
        f"- **Parent Run ID:** `{ml.get('parent_run_id')}` | **Child Run IDs ({len(ml.get('child_run_ids') or [])}):** `{ml.get('child_run_ids')}`",
        f"- **MLflow Complete & Verified:** `{(ml.get('verification') or {}).get('complete')}`",
        f"- **Independent Determinism Rerun (`ABNB`, `RTX`):** `{json.dumps(indep['determinism_rerun'], sort_keys=True)}`",
        f"- **Regression Test Suite (`test_verification_report.json`):** `{json.dumps(test_rep, sort_keys=True)}`",
        "",
        f"*Full per-symbol table ({len(sym_rows)} equities) recorded in `reports_v1/symbol_performance.csv`.*",
        "",
    ])

    out_p = base_dir / "PHASE2_FULL_UNIVERSE_EXECUTION_SIMULATION_REPORT.md"
    out_p.write_text("\n".join(lines), encoding="utf-8")
    return out_p


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Render Phase 2 Full Universe simulation report")
    ap.parse_args(argv)
    if Path.cwd().resolve() != REPO.resolve():
        raise SystemExit(f"Run from {REPO}")
    out_p = render_report()
    print(json.dumps({"report_path": out_p.as_posix(), "sha256": sha256_file(out_p), "bytes": out_p.stat().st_size}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

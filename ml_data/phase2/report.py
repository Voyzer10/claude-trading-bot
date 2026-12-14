"""Markdown report of a Phase 2 Cohort 1 simulation run (pure rendering of already computed, reconciled results)."""
from __future__ import annotations

from decimal import Decimal
from typing import Any, List, Mapping, Optional, Sequence

from .metrics import to_jsonable

NAV = "V6_Phase2_Cohort1_ExecutionSimulation → Parent Run → Fold Child Runs"


def _f(x: Any, nd: int = 3) -> str:
    if x is None:
        return "n/a"
    try:
        d = Decimal(str(x))
    except Exception:  # noqa: BLE001
        return str(x)
    return f"{d:.{nd}f}"


def _pct(x: Any) -> str:
    return "n/a" if x is None else f"{Decimal(str(x)) * 100:.1f}%"


def _row(cells: Sequence[Any]) -> str:
    return "| " + " | ".join(str(c) for c in cells) + " |"


def _table(head: Sequence[str], rows: Sequence[Sequence[Any]]) -> List[str]:
    return [_row(head), _row(["---"] * len(head))] + [_row(r) for r in rows]


def _mrow(name: str, m: Mapping[str, Any]) -> List[Any]:
    return [name, m["candidates"], m["executed_trades"], m["profitable_trades"], m["losing_trades"], m["timeout_trades"],
            m["ambiguous_trades"], _f(m["gross_r"], 2), _f(m["net_r"], 2), _f(m["net_expectancy_r"], 4),
            _pct(m["win_rate"]), _f(m["profit_factor"], 3), _f(m["max_drawdown_r"], 2)]


MHEAD = ["", "candidates", "executed", "wins", "losses", "timeouts", "ambiguous", "gross R", "net R", "net exp. R/trade",
         "win rate", "profit factor", "max DD (R)"]


def render_report(result: Mapping[str, Any], verification: Optional[Mapping[str, Any]],
                  extras: Optional[Mapping[str, Any]] = None) -> str:
    r = to_jsonable(dict(result))
    ex = to_jsonable(dict(extras or {}))
    c = r["doc"]["content"]
    dev, oos = r["dev_metrics"], r["oos_metrics"]
    cs = r["candidate_summary"]
    status = ex.get("final_status") or ("MLflow COMPLETE (independent verification pending)" if verification and
                                        verification.get("complete") else "IN PROGRESS: written before MLflow completion check")
    L: List[str] = [
        "# Phase 2 — Cohort 1 Execution Simulation (V6 scanner, unfiltered baseline)", "",
        f"**Status:** {status}", "",
        "Simulated historical scanner opportunities, not broker executions and not a model result. No model was trained. "
        "Development partition = decisions before 2026-01-01; the 2026 final holdout is sealed (counted, not simulated). "
        "Phase 1 remains separately tracked and is not complete.", "",
        "## 1. Dataset, scanner and contract versions", "",
    ]
    L += _table(["item", "value"], [
        ["input manifest", "`local_market_data/phase2_simulation_v1/cohort1/manifests/simulation_input_manifest.json`"],
        ["input manifest content SHA-256", f"`{r['doc']['content_sha256']}`"],
        ["dataset", f"{c['dataset']['dataset_version']} ({c['dataset']['cohort_root']}), RAW 5m, REGULAR session, SIP"],
        ["Phase 1 release", c["dataset"]["phase1_release"]],
        ["symbols / segments / Parquet files", f"{c['totals']['symbols']} / {c['totals']['segments']} / {c['totals']['parquet_files']}"],
        ["manifest rows (all sessions)", c["totals"]["manifest_rows_all_sessions"]],
        ["REGULAR bars used", sum(cs["regular_bars_by_symbol"].values())],
        ["calendar", f"{c['calendar']['source']} (`{c['calendar']['sha256'][:16]}`), versions {', '.join(c['calendar']['versions'])}"],
        ["corporate actions", f"{c['corporate_actions']['version']}; audit {c['corporate_actions']['independent_audit']['cohort1_verdict']}; normalized `{c['corporate_actions']['normalized_sha256'][:16]}`"],
        ["gap classification", f"{c['gap_classification']['version']} `{c['gap_classification']['sha256'][:16]}` {c['gap_classification']['counts']}"],
        ["identity / eligibility", f"{c['identity']['eligibility_version']}; 20/20 TRAINING_ELIGIBLE, VERIFIED_IDENTITY"],
        ["scanner", f"scanner_v6 + scanner_v6_bridge, code fingerprint `{c['scanner']['code_fingerprint'][:16]}`"],
        ["scanner window", c["execution"]["scanner_window"]["basis"]],
        ["execution spec", f"{c['execution']['spec_version']} `{c['execution_spec_sha256'][:16]}`"],
        ["cost profile", f"spread_half {c['execution']['cost_profile']['spread_half_bps']} bps + slippage {c['execution']['cost_profile']['slippage_bps']} bps per fill, fee {c['execution']['cost_profile']['fee_bps']} bps (`{c['cost_profile_sha256'][:16]}`)"],
        ["simulator / candidates / label", f"{c['execution']['simulator_version']} / {c['execution']['candidate_generation_version']} / {c['execution']['label_contract_version']}"],
        ["owner decisions", f"{c['owner_decisions']['path']} (`{c['owner_decisions']['sha256'][:16]}`), recorded before any result"],
    ])
    L += ["", "Execution rules: NEXT_BAR_OPEN entry (fill = the actual next-bar open, never rounded); reject if the next-bar open is more than 0.5R adverse; revalidate V6 "
          "levels at the executable entry (min R:R 1.0); FIXED_SL_TP; stop first when SL and TP share a bar (AMBIGUOUS); "
          "a bar opening through the stop fills at that open; a bar opening through the target fills at the target "
          "level; flat at the close of the bar ending 15:55 ET; slippage and spread are costs on both fills.", "",
          "## 2. Candidate inventory", ""]
    L += [f"Total scanner candidates: **{cs['total']}** (development {cs['by_partition'].get('DEVELOPMENT', 0)}, sealed "
          f"holdout {cs['by_partition'].get('FINAL_HOLDOUT_SEALED', 0)}). Duplicate ids: {cs['duplicate_candidate_ids']}; "
          f"invalid: {cs['invalid_candidates']}; same-bar multi-candidates: {cs['same_bar_multi_candidates']}; candidates "
          f"whose 5-session input window had a missing bar: {cs['with_input_window_missing_bars']}; split-reset windows: "
          f"{cs['split_reset_windows']}.", ""]
    st = cs["scanner_replay_stats"]
    L += [f"Scanner replay: {st.get('decision_bars')} decision bars, {st.get('confirmed_setups')} confirmed setups, "
          f"{st.get('scanner_level_rejections')} rejected by the bridge itself (no valid structural level set), "
          f"{st.get('confirmed_suppressed_min_rows', 0)} suppressed below the live 35-row minimum.", ""]
    L += _table(["symbol", "candidates", "REGULAR bars", "coverage"],
                [[s, n, cs["regular_bars_by_symbol"][s], " → ".join(x[:10] for x in cs["coverage_by_symbol"][s])]
                 for s, n in cs["by_symbol"].items()])
    L += ["", "By direction: " + ", ".join(f"{k} {v}" for k, v in cs["by_direction"].items()) +
          ". By setup: " + ", ".join(f"{k} {v}" for k, v in cs["by_setup"].items()) +
          ". By year: " + ", ".join(f"{k} {v}" for k, v in cs["by_year"].items()) + ".", "",
          "By confirmed pattern: " + ", ".join(f"{k} {v}" for k, v in cs["by_pattern_type"].items()) + ".", "",
          "## 3. Executable candidates, exclusions and invalid outcomes (development)", ""]
    exr = r["exclusions"]["by_state_and_reason"]
    L += _table(["state:reason", "count"], [[k, v] for k, v in exr.items()])
    L += ["", f"Executed (simulated) trades: **{dev['executed_trades']}** of {dev['candidates']} development candidates. "
          f"Missing-bar gap classes behind INVALID_DATA: {r['exclusions']['missing_bar_gap_classes'] or 'none'}.", "",
          "RR_BELOW_MIN_AT_ENTRY / LEVEL_REVALIDATION_FAILED / ADVERSE_GAP_EXCEEDS_MAX are the approved execution rules "
          "(paper Agents 3-4) refusing the trade; their hypothetical outcomes are in the counterfactual set (section 9).", "",
          "## 4. Baselines and core metrics", ""]
    L += _table(MHEAD, [["NO_TRADE", 0, 0, 0, 0, 0, 0, "0.00", "0.00", "0.0000", "n/a", "n/a", "0.00"],
                        _mrow("TAKE_ALL (dev 2020-2025)", dev), _mrow("OOS union of fold tests", oos)])
    L += ["", f"Average win {_f(dev['avg_win_r'], 3)}R, average loss {_f(dev['avg_loss_r'], 3)}R, average holding "
          f"{_f(dev['avg_holding_minutes'], 1)} min ({_f(dev['avg_bars_held'], 1)} bars). Gross expectancy "
          f"{_f(dev['gross_expectancy_r'], 4)}R vs net {_f(dev['net_expectancy_r'], 4)}R per trade.", "",
          "## 5. Execution costs (development, in R)", ""]
    L += _table(["spread", "slippage", "commission", "other fees", "total", "avg per trade"],
                [[_f(dev["spread_cost_r"], 2), _f(dev["slippage_cost_r"], 2), _f(dev["commission_r"], 2),
                  _f(dev["other_fees_r"], 2), _f(dev["total_cost_r"], 2), _f(dev["avg_cost_r_per_trade"], 4)]])
    L += ["", "## 6. Walk-forward folds (expanding; each fold's result is its OOS test window)", ""]
    fr = []
    for f in r["folds"]:
        w, m = f["window"], f["test_metrics"]
        fr.append([f["fold_index"], f"{w['train_start'][:10]} → {w['train_end'][:10]}", f"{w['val_start'][:10]} → {w['val_end'][:10]}",
                   f"{w['test_start'][:10]} → {w['test_end'][:10]}", f["counts"]["train"], f["counts"]["val"],
                   f["counts"]["test"], m["executed_trades"], _f(m["gross_r"], 2), _f(m["net_r"], 2),
                   _f(m["net_expectancy_r"], 4), _pct(m["win_rate"]), _f(m["profit_factor"], 3), _f(m["max_drawdown_r"], 2),
                   f"{f['purged']} / {f['embargoed']}", f["status"]])
    L += _table(["fold", "train", "val", "OOS test", "train n", "val n", "test n", "test trades", "gross R", "net R",
                 "net exp.", "win rate", "PF", "max DD", "purged / embargoed", "status"], fr)
    rec = r["reconciliation"]
    L += ["", f"Reconciliation: fold test candidates {rec['fold_test_candidates_sum']} (+{rec['fold_test_purged_sum']} purged) "
          f"= OOS union {rec['oos_union_candidates']}; executed {rec['fold_test_executed_sum']} = {rec['oos_union_executed']}; "
          f"net R {_f(rec['fold_test_net_r_sum'], 6)} = {_f(rec['oos_union_net_r'], 6)}; gross R {_f(rec['fold_test_gross_r_sum'], 6)} = "
          f"{_f(rec['oos_union_gross_r'], 6)}; development partition {rec['dev_partition']}; problems: {rec['problems'] or 'none'}.", ""]
    led = r["files"]["execution_ledger/trade_ledger.jsonl.gz"]
    n_states = sum(r["outcome_counts"]["all_candidates"].values())
    nonexec = dev["excluded"] + dev["invalid_data"] + dev["right_censored"]
    rows = [
        ["sum of fold test candidates + purged", f"{rec['fold_test_candidates_sum']} + {rec['fold_test_purged_sum']}",
         "OOS union candidates", rec["oos_union_candidates"],
         rec["fold_test_candidates_sum"] + rec["fold_test_purged_sum"] == rec["oos_union_candidates"]],
        ["sum of fold test trade outcomes", rec["fold_test_executed_sum"], "OOS union executed trades",
         rec["oos_union_executed"], rec["fold_test_executed_sum"] == rec["oos_union_executed"]],
        ["sum of fold test net R", rec["fold_test_net_r_sum"], "OOS union net R", rec["oos_union_net_r"],
         Decimal(rec["fold_test_net_r_sum"]) == Decimal(rec["oos_union_net_r"])],
        ["trade ledger rows", led["rows"], "take-all executed trades", dev["executed_trades"],
         led["rows"] == dev["executed_trades"]],
        ["development partition (pre-first-test + OOS + after)",
         sum(v for k, v in rec["dev_partition"].items() if k != "dev_total"), "development candidates",
         rec["dev_partition"]["dev_total"],
         sum(v for k, v in rec["dev_partition"].items() if k != "dev_total") == rec["dev_partition"]["dev_total"]],
        ["exclusion report records", r["exclusions"]["count"], "EXCLUDED + INVALID_DATA + RIGHT_CENSORED", nonexec,
         r["exclusions"]["count"] == nonexec],
        ["executed + non-executed development", dev["executed_trades"] + nonexec, "development candidates",
         dev["candidates"], dev["executed_trades"] + nonexec == dev["candidates"]],
        ["outcome states over all candidates", n_states, "candidate inventory", cs["total"], n_states == cs["total"]],
    ]
    for k, v in (ex.get("reconciliation_extra") or {}).items():
        rows.append([k, v["left"], v["right_name"], v["right"], v["ok"]])
    L += ["**Reconciliation (no mismatch accepted)**", ""]
    L += _table(["quantity", "value", "must equal", "value", "match"], rows)
    L += ["", "## 7. Breakdowns (development, take-all)", ""]
    for title, key in (("Symbol", "by_symbol"), ("Year", "by_year"), ("Side", "by_side"), ("Setup", "by_setup"),
                       ("Confirmed pattern", "by_pattern_type"), ("Session (decision time, New York)", "by_session_bucket")):
        L += [f"**{title}**", ""] + _table(MHEAD, [_mrow(k, v) for k, v in r["breakdowns"][key].items()]) + [""]
    L += [f"**Market regime:** {r['breakdowns']['by_market_regime']}", "", "## 8. Outcome and label counts", ""]
    oc = r["outcome_counts"]
    L += _table(["state", "all candidates"], [[k, v] for k, v in oc["all_candidates"].items()])
    L += ["", "Exit reasons (executed): " + ", ".join(f"{k} {v}" for k, v in oc["exit_reasons"].items()) + ".", "",
          f"Ambiguous (SL and TP in one bar, stop first): {dev['ambiguous_trades']}. Right-censored: {dev['right_censored']}. "
          f"Invalid data: {dev['invalid_data']}. Sealed holdout: {r['holdout']['sealed_candidates']} "
          f"({r['holdout']['by_symbol']}).", "",
          "Labels: continuous `net_r` with `label_available_ts_utc` = exit bar end. No binary TAKE/SKIP label was "
          "manufactured (none is approved).", "", "## 9. Counterfactual set (separate; never in the baseline)", ""]
    cf = r["counterfactual"]
    L += [f"{cf['records']} records ({oc['counterfactual']}): candidates refused by an execution rule, re-simulated with "
          "the structural levels at the executable entry and no R:R floor. Source flag "
          "`COUNTERFACTUAL_REJECTED_BY_EXECUTION_RULE`."]
    L += [""] + _table(MHEAD, [_mrow("counterfactual", cf["metrics"])])
    L += ["", "## 10. Reproducibility, tests and independent verification", ""]
    if ex.get("independent"):
        iv = ex["independent"]
        L += [f"Independent verification verdict: **{iv['verdict']}**.", ""]
        L += [f"- {k}: {v}" for k, v in iv.get("summary", {}).items()]
        L += [""]
    else:
        L += ["Independent verification: not yet run when this copy was written.", ""]
    if ex.get("tests"):
        L += [f"- {k}: {v}" for k, v in ex["tests"].items()] + [""]
    L += ["## 11. MLflow", "", f"Navigation: `{NAV}`", "",
          f"- experiment: `{r.get('experiment', 'V6_Phase2_Cohort1_ExecutionSimulation')}` (id {r.get('experiment_id', 'n/a')})",
          f"- parent run: `{r['parent_run_id']}`",
          f"- fold child runs: {', '.join('`' + x + '`' for x in r['child_run_ids'])}"]
    for sa in ex.get("superseded_attempts") or []:
        L += [f"- superseded attempt `{sa['attempt']}` (parent run `{sa['parent_run_id']}`, still tagged COMPLETE in MLflow; "
              f"NOT the official result): {sa['reason']}"]
    if verification:
        L += [f"- post-run verification: parent complete={verification['parent']['complete']} "
              f"(status {verification['parent']['status']}, {verification['parent']['tracking_status']}); "
              f"children complete={all(ch['complete'] for ch in verification['children'])}; problems: "
              f"{verification['parent']['problems'] or 'none'}"]
    L += ["", "## 12. Output files", ""]
    L += _table(["file", "rows", "SHA-256"], [[v["path"], v["rows"], f"`{v['sha256']}`"] for v in r["files"].values()])
    if ex.get("report_files"):
        L += [""] + _table(["report file", "SHA-256"], [[k, f"`{v}`"] for k, v in ex["report_files"].items()])
    L += ["", "## 13. Remaining owner decisions and limitations", "",
          "- **Binary meta-label (required before Phase 3):** no approved TAKE/SKIP definition. Phase 2 provides continuous "
          "net R plus every field needed to build one (net/gross R, exit reason, MFE/MAE, label time).",
          "- Costs are the owner-approved static 2 bps/side (bars only; no quotes, no regulatory sell fees). Gap-through-stop "
          "is modelled at the open; queue position, partial fills and market impact are not.",
          "- Folds use calendar-day windows (24 months = 730 d, 6 months = 182 d) anchored at the first executed decision.",
          "- Scanner history = live-equivalent 4 prior REGULAR sessions + current session (continuous multi-year state is "
          "infeasible with scanner_v6's per-candle snapshots); a different history window would be a new decision.",
          "- No market-regime breakdown: no approved regime labels exist yet.",
          "- Phase 1 is not complete (Batch 2, META, Final55); this experiment uses only the verified Cohort 1 data.", ""]
    return "\n".join(L) + "\n"

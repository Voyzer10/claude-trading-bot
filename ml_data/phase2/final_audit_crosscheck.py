"""Independent recomputation for the Phase 2 Cohort 1 final audit: pandas frames + exact rational arithmetic.

Shares no arithmetic with ``final_audit`` or the simulator: prices are parsed into ``fractions.Fraction``, every trade's
gross / cost / net R is rebuilt from entry, exit and stop with the owner cost rule (2 bps of each fill's price), and
counts come from pandas group-bys. The 2026 holdout is used only for its count and state.
"""
from __future__ import annotations

from fractions import Fraction
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

EXEC = ["POSITIVE", "NEGATIVE", "NEUTRAL", "TIMEOUT", "AMBIGUOUS"]
COST_PER_FILL = Fraction(2, 10000)
TOL = Fraction(1, 10 ** 18)


def _frame(path):
    import pandas as pd

    return pd.read_json(path, lines=True, compression="gzip", dtype=False)


def _count(flags: Iterable[Any]) -> int:
    return sum(1 for f in flags if f)


def _q(x: Any) -> Fraction:
    return Fraction(str(x))


def _trades(df) -> Dict[str, Any]:
    """Exact per-trade rebuild + aggregates in event order (exit time, decision time, id)."""
    if len(df) == 0:
        return {"n": 0, "gross": Fraction(0), "cost": Fraction(0), "net": Fraction(0), "pf": None, "mdd": Fraction(0),
                "exp": None, "record_mismatches": 0}
    d = df.sort_values(["label_available_ts_utc", "decision_ts_utc", "candidate_id"])
    gross = cost = net = Fraction(0)
    wins = losses = Fraction(0)
    cum = peak = mdd = Fraction(0)
    mism = 0
    for side, e, x, s, rec_net, rec_gross in zip(d["side"], d["entry_price"], d["exit_price"], d["stop_loss"],
                                                 d["net_r"], d["gross_r"]):
        e, x, s = _q(e), _q(x), _q(s)
        risk = abs(e - s)
        g = (x - e) if side == "long" else (e - x)
        c = (e + x) * COST_PER_FILL
        gr, cr, nr = g / risk, c / risk, (g - c) / risk
        if abs(nr - _q(rec_net)) > TOL or abs(gr - _q(rec_gross)) > TOL:
            mism += 1
        gross, cost, net = gross + gr, cost + cr, net + nr
        if nr > 0:
            wins += nr
        elif nr < 0:
            losses += nr
        cum += nr
        peak = max(peak, cum)
        mdd = max(mdd, peak - cum)
    n = len(d)
    return {"n": n, "gross": gross, "cost": cost, "net": net, "exp": net / n, "pf": (wins / -losses) if losses else None,
            "mdd": mdd, "record_mismatches": mism}


def crosscheck(*, cands_path, outcomes_path, ledger_path, cf_path, fold_summary: Mapping[str, Any],
               classification: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    import pandas as pd

    cands, outs, led, cf = _frame(cands_path), _frame(outcomes_path), _frame(ledger_path), _frame(cf_path)
    m = outs.merge(cands[["candidate_id", "partition"]], on="candidate_id", how="outer", indicator=True, validate="1:1")
    dev = m[m["partition"] == "DEVELOPMENT"]
    hold = m[m["partition"] == "FINAL_HOLDOUT_SEALED"]
    exe = dev[dev["outcome_state"].isin(EXEC)]
    exc = dev[dev["outcome_state"] == "EXCLUDED"]
    acc = {"total": len(m), "unmatched": _count(x != "both" for x in m["_merge"]), "development": len(dev),
           "executed": len(exe), "excluded": len(exc), "holdout": len(hold),
           "holdout_not_sealed": _count(x != "SEALED_HOLDOUT" for x in hold["outcome_state"]),
           "exclusions": {str(k): int(v) for k, v in exc["outcome_reason"].value_counts().items()},
           "ledger_equals_executed": set(led["candidate_id"]) == set(exe["candidate_id"]),
           "ledger_unique": bool(led["candidate_id"].is_unique)}
    pt = _trades(led)
    states = {str(k): int(v) for k, v in led["outcome_state"].value_counts().items()}
    netf = [_q(x) for x in led["net_r"]]
    take, skip = _count(x > 0 for x in netf), _count(x <= 0 for x in netf)
    to = [_q(x) for x in led[led["outcome_state"] == "TIMEOUT"]["net_r"]]
    cf_ids = set(cf["candidate_id"])
    sim = cf[cf["outcome_state"].isin(EXEC)]
    cft = _trades(sim)
    cfx = {"records": len(cf), "unique": len(cf_ids),
           "in_inventory": len(cf_ids & set(cands["candidate_id"])), "overlap_ledger": len(cf_ids & set(led["candidate_id"])),
           "by_reason": {str(k): int(v) for k, v in cf["counterfactual_of"].value_counts().items()},
           "by_state": {str(k): int(v) for k, v in cf["outcome_state"].value_counts().items()}, "trades": cft}
    # folds (development only)
    hstart = pd.Timestamp(fold_summary["protocol"]["final_holdout_start_utc"])
    dv = dev.copy()
    dv["d"] = pd.to_datetime(dv["decision_ts_utc"], utc=True)
    la = dv["label_available_ts_utc"] if "label_available_ts_utc" in dv else dv["decision_ts_utc"]
    dv["la"] = pd.to_datetime(la.where(la.notna(), dv["decision_ts_utc"]), utc=True)
    folds: List[Dict[str, Any]] = []
    for f in fold_summary["folds"]:
        w = f["window"]
        sel = dv[(dv["d"] >= pd.Timestamp(w["test_start"])) & (dv["d"] < pd.Timestamp(w["test_end"])) & (dv["la"] < hstart)]
        tr = led[led["candidate_id"].isin(sel["candidate_id"])]
        folds.append({"fold": f["fold_index"], "candidates": len(sel), "trades": _trades(tr)})
    t0, t1 = pd.Timestamp(fold_summary["folds"][0]["window"]["test_start"]), pd.Timestamp(fold_summary["folds"][-1]["window"]["test_end"])
    oos_ids = dv[(dv["d"] >= t0) & (dv["d"] < t1)]["candidate_id"]
    oos = {"candidates": len(oos_ids), "trades": _trades(led[led["candidate_id"].isin(oos_ids)])}
    # missing-input windows from the classification records
    cl = pd.DataFrame(list(classification))
    miss = []
    for _, c in cands[cands["input_window_missing_bars"].map(lambda x: isinstance(x, dict) and bool(x))].iterrows():
        sel = cl[(cl["symbol"] == c["symbol"]) & (cl["trading_date"] >= c["source_5m"]["window_start_date"]) &
                 (cl["trading_date"] <= c["trading_date"]) & (cl["timestamp_start_utc"] < c["decision_bar_start_utc"]) &
                 (cl["trading_session"] == "REGULAR")]
        miss.append({"symbol": c["symbol"], "trading_date": c["trading_date"],
                     "classes": {str(k): int(v) for k, v in sel["classification"].value_counts().items()}})
    return {"accounting": acc, "primary": {"trades": pt, "states": states, "take": take, "skip": skip,
                                           "timeout_pos": _count(x > 0 for x in to), "timeout_neg": _count(x < 0 for x in to)},
            "counterfactual": cfx, "folds": folds, "oos": oos, "missing": sorted(miss, key=lambda r: (r["trading_date"], r["symbol"]))}


def _close(a: Optional[Fraction], b: Any) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(a - Fraction(str(b))) <= TOL


def compare(xc: Mapping[str, Any], prim: Mapping[str, Any]) -> Dict[str, Any]:
    probs: List[str] = []
    a, pa = xc["accounting"], prim["accounting"]
    for k in ("total", "development", "executed", "excluded", "holdout"):
        if a[k] != pa["counts"][k]:
            probs.append(f"accounting {k}: {a[k]} vs {pa['counts'][k]}")
    if a["unmatched"] or a["holdout_not_sealed"] or not a["ledger_equals_executed"] or not a["ledger_unique"]:
        probs.append(f"accounting integrity {a}")
    if {k: v for k, v in pa["exclusion_reasons"].items() if v} != a["exclusions"]:
        probs.append(f"exclusions {a['exclusions']} vs {pa['exclusion_reasons']}")

    def tcmp(label: str, t: Mapping[str, Any], m: Mapping[str, Any]) -> None:
        if t["n"] != m["executed_trades"] or t["record_mismatches"]:
            probs.append(f"{label}: n {t['n']} vs {m['executed_trades']}, record mismatches {t['record_mismatches']}")
        for k, mk in (("gross", "gross_r"), ("cost", "total_cost_r"), ("net", "net_r"), ("mdd", "max_drawdown_r"),
                      ("pf", "profit_factor"), ("exp", "net_expectancy_r")):
            if not _close(t[k], m[mk]):
                probs.append(f"{label} {k}: {float(t[k]) if t[k] is not None else None} vs {m[mk]}")

    p = prim["primary"]
    tcmp("primary", xc["primary"]["trades"], p["metrics"])
    if {k: v for k, v in p["states"].items() if v} != xc["primary"]["states"]:
        probs.append(f"primary states {xc['primary']['states']} vs {p['states']}")
    if (xc["primary"]["take"], xc["primary"]["skip"]) != (p["binary_audit_only"]["TAKE"], p["binary_audit_only"]["SKIP"]):
        probs.append("binary audit split differs")
    if (xc["primary"]["timeout_pos"], xc["primary"]["timeout_neg"]) != (p["timeout_split"]["positive"], p["timeout_split"]["negative"]):
        probs.append("timeout split differs")
    c, pc = xc["counterfactual"], prim["counterfactual"]
    if (c["records"], c["unique"], c["in_inventory"], c["overlap_ledger"]) != (pc["records"], pc["unique_ids"],
                                                                                pc["in_candidate_inventory"],
                                                                                pc["overlap_with_executed_trades"]):
        probs.append("counterfactual identity counts differ")
    if c["by_reason"] != {k: v for k, v in pc["by_reason"].items() if v} or c["by_state"] != pc["by_state"]:
        probs.append("counterfactual reason/state counts differ")
    tcmp("counterfactual", c["trades"], pc["metrics"])
    for xf, pf in zip(xc["folds"], prim["folds"]["folds"]):
        if xf["candidates"] != pf["test_candidates"]:
            probs.append(f"fold {xf['fold']} candidates {xf['candidates']} vs {pf['test_candidates']}")
        tcmp(f"fold {xf['fold']}", xf["trades"], pf["metrics"])
    if xc["oos"]["candidates"] != prim["folds"]["oos_union"]["candidates"]:
        probs.append("OOS candidates differ")
    tcmp("OOS", xc["oos"]["trades"], prim["folds"]["oos_union"])
    pm = sorted(({"symbol": r["symbol"], "trading_date": r["trading_date"], "classes": r["gap_classification_evidence"]}
                 for r in prim["missing"]["records"]), key=lambda r: (r["trading_date"], r["symbol"]))
    if pm != xc["missing"]:
        probs.append("missing-input classification evidence differs")
    return {"compared": ["accounting", "exclusions", "primary trades (exact rational rebuild of all 215)",
                         "binary audit split", "timeout split", "counterfactual identity/reasons/states",
                         "counterfactual trades (581 rebuilt)", "six folds", "OOS union", "missing-input evidence"],
            "problems": probs}

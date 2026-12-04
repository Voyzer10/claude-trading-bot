"""Independent verification of a finished Phase 2 Cohort 1 simulation attempt (separate code path).

    python -m ml_data.phase2.independent_check --report-dir local_market_data/phase2_simulation_v1/cohort1/reports/<attempt>

Shares no execution, cost or metric code with the simulator. It re-derives from raw inputs:
  A. every executed trade and every simulated counterfactual: bars read straight from the canonical Parquet files with
     pyarrow, entry = next REGULAR bar open, a fresh bar walk (stop/target/gaps/collision/flat time) and costs from the
     owner decision record's bps values;
  B. every development exclusion / invalid-data outcome: adverse gap, R:R at entry, missing-bar evidence;
  C. stop and target levels: structural stop from the sweep extreme, nearest active opposing pool, tick offsets;
  D. every candidate: the bridge's stateless ``scanner_v6_bridge.setups(rows, i)`` on raw rows of its scanner window;
  E. aggregate, per-fold and baseline totals with pandas from the written outcome files;
  F. output-file hashes against the attempt manifest, and the MLflow server state over its REST API (tags, metrics,
     child runs, artifact bytes re-hashed) without the tracking adapter;
  G. determinism: two symbols simulated again from scratch and compared byte-for-byte with their checkpoints.
Writes ``independent_verification.json`` (write-once) into the attempt's report directory.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

UTC = timezone.utc
NY = ZoneInfo("America/New_York")
TICK = Decimal("0.01")
EXECUTED = {"POSITIVE", "NEGATIVE", "NEUTRAL", "TIMEOUT", "AMBIGUOUS"}
TOL = Decimal("1e-18")


def _sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _jsonl_gz(p: Path) -> List[Dict[str, Any]]:
    return [json.loads(ln) for ln in gzip.decompress(p.read_bytes()).decode("utf-8").splitlines() if ln]


def _close(a: Any, b: Any) -> bool:
    return abs(Decimal(str(a)) - Decimal(str(b))) <= TOL


# ------------------------------------------------------------------------------------------------ raw bars (pyarrow)
COLS = ["timestamp_start_utc", "timestamp_end_utc", "trading_date", "trading_session", "open", "high", "low", "close",
        "volume", "exchange"]


def raw_regular_bars(segments: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    import pyarrow.parquet as pq

    rows: List[Dict[str, Any]] = []
    for seg in segments:
        man = json.loads(Path(seg["manifest"]).read_text(encoding="utf-8"))
        for fp in man["file_paths"]:
            t = pq.read_table(fp, columns=COLS)
            for r in t.to_pylist():
                if r["trading_session"] == "REGULAR":
                    rows.append(r)
    rows.sort(key=lambda r: r["timestamp_start_utc"])
    return rows


def flat_of(day: date, close_utc: datetime) -> datetime:
    return min(datetime.combine(day, time(15, 55), tzinfo=NY).astimezone(UTC), close_utc)


def grid(x: Decimal) -> Decimal:
    q = x / TICK
    return x if q == q.to_integral_value() else q.to_integral_value(rounding=ROUND_HALF_UP) * TICK


def levels_independent(c: Mapping[str, Any], entry: Decimal, min_rr: Decimal) -> Tuple[Optional[Dict[str, Decimal]], str]:
    """Structural stop (sweep extreme -/+ 2 ticks), nearest ACTIVE opposing pool beyond the gridded entry -/+ 1 tick."""
    f = c["feature_snapshot"]
    long_ = c["side"] == "long"
    e = grid(Decimal(repr(float(entry))))
    sl = grid(Decimal(f["sweep_low"]) - 2 * TICK) if long_ else grid(Decimal(f["sweep_high"]) + 2 * TICK)
    if (long_ and e <= sl) or (not long_ and e >= sl):
        return None, "ENTRY_BEYOND_STOP"
    pools = [p for p in c["pools_snapshot_active"] if p["status"] == "ACTIVE"
             and (p["side"] == "BSL" and Decimal(str(p["price"])) > e if long_ else
                  p["side"] == "SSL" and Decimal(str(p["price"])) < e)]
    if not pools:
        return None, "NO_POOL"
    pools.sort(key=lambda p: ((Decimal(str(p["price"])) if long_ else -Decimal(str(p["price"]))),
                              int(p["formed_index"]), p["pool_id"]))
    pp = Decimal(str(pools[0]["price"]))
    tp = grid(pp - TICK) if long_ else grid(pp + TICK)
    if (long_ and tp <= e) or (not long_ and tp >= e):
        return None, "TARGET_WRONG_SIDE"
    rr = abs(tp - e) / abs(e - sl)
    if float(rr) + 1e-9 < float(min_rr):
        return None, "RR_BELOW_MIN"
    return {"grid_entry": e, "stop": sl, "target": tp}, ""


def walk_independent(day: Sequence[Dict[str, Any]], k0: int, long_: bool, sl: Decimal, tp: Decimal,
                     flat: datetime, data_end: datetime) -> Dict[str, Any]:
    t = day[k0]["timestamp_start_utc"]
    for k in range(k0, len(day)):
        b = day[k]
        if b["timestamp_start_utc"] != t:
            return {"state": "INVALID_DATA"}
        if b["timestamp_end_utc"] > flat:
            break
        o, h, lo, c = b["open"], b["high"], b["low"], b["close"]
        if k > k0 and ((long_ and o <= sl) or (not long_ and o >= sl)):
            return {"reason": "STOP_GAP", "px": o, "k": k}
        if k > k0 and ((long_ and o >= tp) or (not long_ and o <= tp)):
            return {"reason": "TARGET_GAP_AT_LEVEL", "px": tp, "k": k}
        s_hit = lo <= sl if long_ else h >= sl
        t_hit = h >= tp if long_ else lo <= tp
        if s_hit and t_hit:
            return {"reason": "AMBIGUOUS_STOP_FIRST", "px": sl, "k": k}
        if s_hit:
            return {"reason": "STOP", "px": sl, "k": k}
        if t_hit:
            return {"reason": "TARGET", "px": tp, "k": k}
        if b["timestamp_end_utc"] == flat:
            return {"reason": "TIMEOUT", "px": c, "k": k}
        t = b["timestamp_end_utc"]
    return {"state": "RIGHT_CENSORED" if t >= data_end else "INVALID_DATA"}


def r_values(long_: bool, entry: Decimal, sl: Decimal, exit_px: Decimal, bps_per_fill: Decimal) -> Dict[str, Decimal]:
    risk = abs(entry - sl)
    gross = (exit_px - entry) if long_ else (entry - exit_px)
    cost = (entry + exit_px) * bps_per_fill / Decimal(10000)
    return {"gross_r": gross / risk, "net_r": (gross - cost) / risk, "cost_r": cost / risk}


# ------------------------------------------------------------------------------------------------ checks A-D per symbol
def check_symbol(sym: str, sym_inputs: Mapping[str, Any], cands: Sequence[Mapping[str, Any]],
                 outs: Mapping[str, Mapping[str, Any]], cfs: Mapping[str, Mapping[str, Any]], bps: Decimal,
                 adverse_max: Decimal, min_rr: Decimal, closes: Mapping[Tuple[str, date], datetime]) -> Dict[str, Any]:
    import scanner_v6_bridge as V6B

    rows = raw_regular_bars(sym_inputs["segments"])
    data_end = rows[-1]["timestamp_end_utc"]
    by_date: Dict[date, List[Dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_date[r["trading_date"]].append(r)
    dates = sorted(by_date)
    end_idx = {r["timestamp_end_utc"].isoformat(): r for r in rows}
    n = Counter()
    probs: List[str] = []

    def trade_check(c, o, label):
        day = by_date[date.fromisoformat(c["trading_date"])]
        k = next(i for i, b in enumerate(day) if b["timestamp_end_utc"].isoformat() == c["decision_ts_utc"])
        nb = day[k + 1]
        entry = nb["open"]
        long_ = c["side"] == "long"
        if not _close(o["entry_price"], entry) or nb["timestamp_start_utc"].isoformat() != o["entry_ts_utc"]:
            probs.append(f"{label} {c['candidate_id']}: entry {o['entry_price']} @ {o['entry_ts_utc']} != raw {entry}")
            return
        sl, tp = Decimal(o["stop_loss"]), Decimal(o["take_profit"])
        flat = flat_of(day[0]["trading_date"], closes[(day[0]["exchange"], day[0]["trading_date"])])
        w = walk_independent(day, k + 1, long_, sl, tp, flat, data_end)
        if "reason" not in w:
            probs.append(f"{label} {c['candidate_id']}: independent walk {w['state']} vs {o['outcome_state']}")
            return
        rv = r_values(long_, entry, sl, w["px"], bps)
        xe = day[w["k"]]["timestamp_end_utc"].isoformat()
        ok = (w["reason"] == o["exit_reason"] and _close(w["px"], o["exit_price"]) and xe == o["exit_ts_utc"]
              and _close(rv["gross_r"], o["gross_r"]) and _close(rv["net_r"], o["net_r"]) and _close(rv["cost_r"], o["cost_r"]))
        if not ok:
            probs.append(f"{label} {c['candidate_id']}: {w['reason']} {w['px']} {xe} gR {rv['gross_r']} nR {rv['net_r']} != "
                         f"{o['exit_reason']} {o['exit_price']} {o['exit_ts_utc']} gR {o['gross_r']} nR {o['net_r']}")
        n[f"{label}_recomputed"] += 1

    for c in cands:
        cid = c["candidate_id"]
        o = outs[cid]
        # D. stateless bridge replay on raw rows of the candidate's scanner window
        ws = date.fromisoformat(c["source_5m"]["window_start_date"])
        d = date.fromisoformat(c["trading_date"])
        win = [r for dd in dates if ws <= dd <= d for r in by_date[dd]
               if r["timestamp_end_utc"].isoformat() <= c["decision_ts_utc"]]
        if len(win) != c["source_5m"]["window_rows"]:
            probs.append(f"D {cid}: window rows {len(win)} != {c['source_5m']['window_rows']}")
        sr = [(r["timestamp_start_utc"], float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]),
               float(r["volume"])) for r in win]
        got = V6B.setups(sr, len(sr) - 1, market="US", tick=TICK)
        # the stateless entry point names its symbol "chart"; the setup id embeds that label (":chart:300s:")
        match = [g for g in got if g["details"]["v6_setup_id"].replace(":chart:", f":{sym}:") == c["v6_setup_id"]
                 and g["side"] == c["side"]]
        if len(match) != 1 or not (_close(repr(match[0]["price"]), c["proposed_entry"]) and
                                   _close(repr(match[0]["stop"]), c["stop_loss"]) and
                                   _close(repr(match[0]["target"]), c["take_profit"])):
            probs.append(f"D {cid}: stateless setups() does not reproduce the candidate ({len(match)} matches)")
        n["D_stateless_replayed"] += 1
        if c["partition"] != "DEVELOPMENT":
            if o["outcome_state"] != "SEALED_HOLDOUT" or "net_r" in o:
                probs.append(f"holdout {cid} not sealed")
            n["holdout_sealed"] += 1
            continue
        st = o["outcome_state"]
        if st in EXECUTED:
            trade_check(c, o, "A")
            lv, why = levels_independent(c, Decimal(o["entry_price"]), min_rr)
            if lv is None or lv["stop"] != Decimal(o["stop_loss"]) or lv["target"] != Decimal(o["take_profit"]):
                probs.append(f"C {cid}: independent levels {lv} {why} != SL {o['stop_loss']} TP {o['take_profit']}")
            n["C_levels_recomputed"] += 1
        elif st == "EXCLUDED":
            reason = o["outcome_reason"]
            if reason in ("ADVERSE_GAP_EXCEEDS_MAX", "RR_BELOW_MIN_AT_ENTRY", "LEVEL_REVALIDATION_FAILED"):
                ex = Decimal(o["executable_entry_price"])
                sig, sl0 = Decimal(c["proposed_entry"]), Decimal(c["stop_loss"])
                adv = (ex - sig) if c["side"] == "long" else (sig - ex)
                gap_rej = abs(sig - sl0) > 0 and adv > adverse_max * abs(sig - sl0)
                if (reason == "ADVERSE_GAP_EXCEEDS_MAX") != gap_rej:
                    probs.append(f"B {cid}: adverse-gap decision differs ({reason}, adverse {adv})")
                if not gap_rej:
                    lv, why = levels_independent(c, ex, min_rr)
                    want = "RR_BELOW_MIN_AT_ENTRY" if why == "RR_BELOW_MIN" else "LEVEL_REVALIDATION_FAILED"
                    if lv is not None or want != reason:
                        probs.append(f"B {cid}: independent revalidation {why or 'OK'} vs {reason}")
                cf = cfs.get(cid)
                if cf is None:
                    probs.append(f"B {cid}: rejected by an execution rule but no counterfactual record")
                elif cf["outcome_state"] in EXECUTED:
                    trade_check(c, cf, "A_cf")
                    lv, why = levels_independent(c, Decimal(cf["entry_price"]), Decimal(0))
                    if lv is None or lv["stop"] != Decimal(cf["stop_loss"]) or lv["target"] != Decimal(cf["take_profit"]):
                        probs.append(f"C_cf {cid}: independent levels {lv} {why} != SL {cf['stop_loss']} TP {cf['take_profit']}")
                    n["C_cf_levels_recomputed"] += 1
                elif cf["outcome_state"] == "NOT_SIMULATABLE":
                    lv, why = levels_independent(c, ex, Decimal(0))
                    if lv is not None:
                        probs.append(f"C_cf {cid}: NOT_SIMULATABLE but independent levels exist {lv}")
            n[f"B_{reason}"] += 1
        elif st == "INVALID_DATA":
            day = by_date[date.fromisoformat(c["trading_date"])]
            ts = [r["timestamp_start_utc"] for r in day]
            contiguous = all(ts[i + 1] - ts[i] == timedelta(minutes=5) for i in range(len(ts) - 1))
            closes_at = closes[(day[0]["exchange"], day[0]["trading_date"])]
            if contiguous and day[-1]["timestamp_end_utc"] >= flat_of(day[0]["trading_date"], closes_at):
                probs.append(f"B {cid}: INVALID_DATA but the session has no missing REGULAR bar")
            n["B_INVALID_DATA"] += 1
        else:
            n[f"B_{st}"] += 1
        if c["decision_ts_utc"] not in end_idx:
            probs.append(f"{cid}: decision bar not in raw data")
    return {"symbol": sym, "counts": dict(n), "problems": probs}


# ------------------------------------------------------------------------------------------------ E. pandas aggregates
def check_aggregates(outs: List[Dict[str, Any]], agg_report: Mapping[str, Any], fold_summary: Mapping[str, Any]) -> Dict[str, Any]:
    import pandas as pd

    df = pd.DataFrame(outs)
    probs: List[str] = []
    dev = df[df["outcome_state"] != "SEALED_HOLDOUT"]
    ex = dev[dev["outcome_state"].isin(EXECUTED)].copy()
    ex = ex.sort_values(["label_available_ts_utc", "decision_ts_utc", "candidate_id"])
    nets: List[Decimal] = [Decimal(str(x)) for x in ex["net_r"].tolist()]
    net = sum(nets, Decimal(0))
    gross = sum((Decimal(str(x)) for x in ex["gross_r"].tolist()), Decimal(0))
    wins, losses = [v for v in nets if v > 0], [v for v in nets if v < 0]
    cum = peak = dd = Decimal(0)
    for v in nets:
        cum += v
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    ta = agg_report["baselines"]["TAKE_ALL_SCANNER_CANDIDATES"]
    mine = {"candidates": len(dev), "executed_trades": len(ex), "net_r": net, "gross_r": gross,
            "profitable_trades": len(wins), "losing_trades": len(losses), "max_drawdown_r": dd,
            "profit_factor": (sum(wins, Decimal(0)) / -sum(losses, Decimal(0))) if losses else None,
            "win_rate": Decimal(len(wins)) / len(ex) if len(ex) else None}
    for k, v in mine.items():
        if v is None or ta.get(k) is None:
            if (v is None) != (ta.get(k) is None):
                probs.append(f"E take-all {k}: {v} vs {ta.get(k)}")
        elif not _close(v, ta[k]):
            probs.append(f"E take-all {k}: pandas {v} != reported {ta[k]}")
    if agg_report["baselines"]["NO_TRADE"]["net_r"] != "0" or agg_report["baselines"]["NO_TRADE"]["trades"] != 0:
        probs.append("E NO_TRADE baseline is not zero")
    dev = dev.copy()
    dev["d"] = dev["decision_ts_utc"].map(datetime.fromisoformat)
    dev["la"] = [datetime.fromisoformat(a) if isinstance(a, str) else d for a, d in zip(dev["label_available_ts_utc"], dev["d"])] \
        if "label_available_ts_utc" in dev else dev["d"]
    holdout = datetime.fromisoformat(fold_summary["protocol"]["final_holdout_start_utc"])
    fold_rows = []
    for f in fold_summary["folds"]:
        w = {k: datetime.fromisoformat(v) for k, v in f["window"].items() if k != "fold_index"}
        sel = dev[(dev["d"] >= w["test_start"]) & (dev["d"] < w["test_end"]) & (dev["la"] < holdout)]
        tr = dev[(dev["d"] >= w["train_start"]) & (dev["d"] < w["train_end"]) & (dev["la"] < w["val_start"])]
        va = dev[(dev["d"] >= w["val_start"]) & (dev["d"] < w["val_end"]) & (dev["la"] < w["test_start"])]
        sx = sel[sel["outcome_state"].isin(EXECUTED)]
        fnet = sum((Decimal(str(x)) for x in sx["net_r"].tolist()), Decimal(0))
        fold_rows.append({"fold": f["fold_index"], "test": len(sel), "executed": len(sx), "net_r": str(fnet)})
        if (len(sel), len(tr), len(va)) != (f["counts"]["test"], f["counts"]["train"], f["counts"]["val"]):
            probs.append(f"E fold {f['fold_index']}: counts {len(tr)}/{len(va)}/{len(sel)} != {f['counts']}")
        if len(sx) != f["test_metrics"]["executed_trades"] or not _close(fnet, f["test_metrics"]["net_r"]):
            probs.append(f"E fold {f['fold_index']}: test executed/net {len(sx)}/{fnet} != reported")
    return {"take_all_recomputed": {k: (str(v) if v is not None else None) for k, v in mine.items()},
            "folds_recomputed": fold_rows, "problems": probs}


# ------------------------------------------------------------------------------------------------ F. MLflow REST
def _get(uri: str, path: str, params: Mapping[str, str]) -> Any:
    url = f"{uri}{path}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(url, timeout=30) as r:  # noqa: S310 (loopback only)
        data = r.read()
    return data if path.startswith("/get-artifact") else json.loads(data)


def check_mlflow(uri: str, man: Mapping[str, Any], expected_metrics: Mapping[str, float]) -> Dict[str, Any]:
    if urllib.parse.urlparse(uri).hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("loopback tracking URI only")
    probs: List[str] = []
    pid = man["parent_run_id"]
    run = _get(uri, "/api/2.0/mlflow/runs/get", {"run_id": pid})["run"]
    tags = {t["key"]: t["value"] for t in run["data"].get("tags", [])}
    mets = {m["key"]: m["value"] for m in run["data"].get("metrics", [])}
    exp = _get(uri, "/api/2.0/mlflow/experiments/get", {"experiment_id": run["info"]["experiment_id"]})["experiment"]
    if exp["name"] != "V6_Phase2_Cohort1_ExecutionSimulation":
        probs.append(f"F experiment name {exp['name']}")
    want = {"project": "V6", "phase": "Phase2_ExecutionSimulation", "experiment_type": "HistoricalScannerSimulation",
            "model_training": "false", "run_purpose": "cohort1_execution_simulation", "dataset_type": "historical_cohort1",
            "result_validity": "SIMULATION_RESULT_NOT_MODEL_RESULT", "tracking_status": "COMPLETE"}
    probs += [f"F parent tag {k}={tags.get(k)}" for k, v in want.items() if tags.get(k) != v]
    if run["info"]["status"] != "FINISHED":
        probs.append(f"F parent status {run['info']['status']}")
    for k, v in expected_metrics.items():
        if k not in mets or abs(mets[k] - v) > 1e-9 * max(1.0, abs(v)):
            probs.append(f"F metric {k}: server {mets.get(k)} != recomputed {v}")
    bad = [k for k, v in mets.items() if v != v or v in (float("inf"), float("-inf"))]
    probs += [f"F non-finite metric {k}" for k in bad]
    srch = json.dumps({"experiment_ids": [run["info"]["experiment_id"]],
                       "filter": f"tags.mlflow.parentRunId = '{pid}'", "max_results": 100}).encode()
    req = urllib.request.Request(f"{uri}/api/2.0/mlflow/runs/search", data=srch, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310
        kids = json.loads(r.read()).get("runs", [])
    kid_ids = sorted(k["info"]["run_id"] for k in kids)
    if kid_ids != sorted(man["child_run_ids"]):
        probs.append(f"F children {kid_ids} != manifest {man['child_run_ids']}")
    for k in kids:
        kt = {t["key"]: t["value"] for t in k["data"].get("tags", [])}
        if k["info"]["status"] != "FINISHED" or kt.get("tracking_status") != "COMPLETE" or kt.get("model_training") != "false":
            probs.append(f"F child {k['info']['run_id']} not complete or wrong tags")
    rehashed = 0
    for rel, sha in man["mlflow_artifacts_sha256"].items():
        got = hashlib.sha256(_get(uri, "/get-artifact", {"path": rel, "run_uuid": pid})).hexdigest()
        rehashed += 1
        if got != sha:
            probs.append(f"F artifact {rel} sha {got} != {sha}")
    return {"parent_run_id": pid, "children": len(kid_ids), "artifacts_rehashed": rehashed, "metrics_compared": len(expected_metrics),
            "problems": probs}


# ------------------------------------------------------------------------------------------------ main
def run_check(rdir: Path, *, determinism_symbols: Sequence[str] = ("JPM", "NVDA"),
              tracking_uri: str = "http://127.0.0.1:5001", out_name: str = "independent_verification.json") -> Dict[str, Any]:
    from . import run as R  # only for paths and the determinism re-run (G)
    from .spec import ExecutionSpec, canonical_json

    man = json.loads((rdir / "phase2_cohort1_simulation_manifest.attempt.json").read_text(encoding="utf-8"))
    out = R.OUT
    probs: List[str] = []
    for relp, meta in man["outputs"].items():
        if _sha(out / relp) != meta["sha256"]:
            probs.append(f"F output {relp} hash mismatch")
    for name, meta in man["reports"].items():
        if _sha(Path(meta["path"])) != meta["sha256"]:
            probs.append(f"F report {name} hash mismatch")
    doc = json.loads(R.INPUT_MANIFEST.read_text(encoding="utf-8"))
    if _sha(R.INPUT_MANIFEST) != man["input_manifest"]["sha256"]:
        probs.append("F input manifest changed since the run")
    owner = json.loads(R.OWNER_RECORD.read_text(encoding="utf-8"))["decisions"]
    cp = owner["D1_cost_profile"]["cost_profile"]
    bps = Decimal(cp["spread_half_bps"]) + Decimal(cp["slippage_bps"]) + Decimal(cp["fee_bps"]) + Decimal(cp.get("tax_bps", "0"))
    adverse_max = Decimal("0.5")
    min_rr = Decimal("1.0")
    cands = _jsonl_gz(out / "candidate_inventory" / "candidates.jsonl.gz")
    outs = _jsonl_gz(out / "outcome_labels" / "outcomes.jsonl.gz")
    cfl = _jsonl_gz(out / "outcome_labels" / "counterfactual_outcomes.jsonl.gz")
    ledger = _jsonl_gz(out / "execution_ledger" / "trade_ledger.jsonl.gz")
    by_out = {o["candidate_id"]: o for o in outs}
    by_cf = {o["candidate_id"]: o for o in cfl}
    if len(by_out) != len(outs) or len(cands) != len(outs) or set(by_out) != {c["candidate_id"] for c in cands}:
        probs.append("E candidates/outcomes are not one-to-one")
    if {o["candidate_id"] for o in ledger} != {o["candidate_id"] for o in outs if o["outcome_state"] in EXECUTED}:
        probs.append("E trade ledger != executed outcomes")
    if any(o.get("source") != "COUNTERFACTUAL_REJECTED_BY_EXECUTION_RULE" for o in cfl):
        probs.append("E counterfactual record without the counterfactual source flag")
    if {o["candidate_id"] for o in cfl} & {o["candidate_id"] for o in ledger}:
        probs.append("E counterfactual set overlaps executed trades")
    from ..calendars.us_equity import USEquityCalendarAdapter

    cals = {m: USEquityCalendarAdapter(calendar_id=m) for m in ("XNAS", "XNYS")}
    closes: Dict[Tuple[str, date], datetime] = {}
    for c in cands:
        d = date.fromisoformat(c["trading_date"])
        if (c["exchange"], d) not in closes:
            b = cals[c["exchange"]].inner.session_bounds(d, require_verified=True)
            if b is None:
                raise RuntimeError(f"{c['exchange']} {d}: candidate on a non-trading day")
            closes[(c["exchange"], d)] = b[1].astimezone(UTC)
    per_symbol = []
    by_sym: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for c in cands:
        by_sym[c["symbol"]].append(c)
    for sym in doc["content"]["symbols"]:
        r = check_symbol(sym, doc["content"]["symbols"][sym], by_sym.get(sym, []), by_out, by_cf, bps, adverse_max, min_rr,
                         closes)
        per_symbol.append(r)
        probs += r["problems"]
        print(f"[independent] {sym}: {r['counts']} problems={len(r['problems'])}", flush=True)
    agg_report = json.loads((rdir / "aggregate_report.json").read_text(encoding="utf-8"))
    fold_summary = json.loads((rdir / "fold_summary.json").read_text(encoding="utf-8"))
    e = check_aggregates(outs, agg_report, fold_summary)
    probs += e["problems"]
    ta = e["take_all_recomputed"]
    exp_metrics = {"dev.candidates": float(ta["candidates"]), "dev.executed_trades": float(ta["executed_trades"]),
                   "dev.net_r": float(Decimal(ta["net_r"])), "dev.gross_r": float(Decimal(ta["gross_r"])),
                   "candidates_total": float(len(cands)),
                   "holdout_sealed_candidates": float(sum(1 for o in outs if o["outcome_state"] == "SEALED_HOLDOUT")),
                   "folds": float(len(fold_summary["folds"]))}
    f = check_mlflow(tracking_uri, man, exp_metrics)
    probs += f["problems"]
    det = {}
    spec = ExecutionSpec()
    for sym in determinism_symbols:
        ck = json.loads(gzip.decompress((out / "checkpoints" / f"{sym}.json.gz").read_bytes()))
        again = R.simulate_symbol(sym, doc["content"]["symbols"][sym], spec)
        same = all(canonical_json(again[k]) == canonical_json(ck[k]) for k in ("candidates", "outcomes", "counterfactuals"))
        det[sym] = {"identical": same, "candidates": len(again["candidates"])}
        if not same:
            probs.append(f"G {sym}: re-simulation differs from its checkpoint")
        print(f"[independent] determinism {sym}: identical={same}", flush=True)
    tot = Counter()
    for r in per_symbol:
        tot.update(r["counts"])
    summary = {
        "executed_trades_recomputed_from_raw_parquet": f"{tot['A_recomputed']}/{len(ledger)}",
        "counterfactual_trades_recomputed": tot["A_cf_recomputed"],
        "stop_target_levels_recomputed": tot["C_levels_recomputed"],
        "candidates_reproduced_by_stateless_setups": f"{tot['D_stateless_replayed']}/{len(cands)}",
        "exclusion_decisions_rechecked": sum(v for k, v in tot.items() if k.startswith("B_")),
        "holdout_sealed_checked": tot["holdout_sealed"],
        "aggregate_and_fold_totals_pandas": "match" if not e["problems"] else "MISMATCH",
        "mlflow_rest": f"{f['children']} child runs, {f['artifacts_rehashed']} artifacts re-hashed, "
                       f"{f['metrics_compared']} metrics compared",
        "determinism_rerun": {k: v["identical"] for k, v in det.items()},
        "problems": len(probs),
    }
    res = {"verdict": "PASS" if not probs else "FAIL", "checked_at_utc": datetime.now(UTC).isoformat(), "summary": summary,
           "problems": probs[:500], "per_symbol": per_symbol, "aggregates": e, "mlflow": f, "determinism": det,
           "attempt": man["attempt"]}
    res["output_file"] = out_name
    data = (json.dumps(res, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")
    R.write_once(rdir / out_name, data)
    return res


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml_data.phase2.independent_check")
    ap.add_argument("--report-dir", required=True)
    ap.add_argument("--tracking-uri", default="http://127.0.0.1:5001")
    ap.add_argument("--out-name", default="independent_verification.json",
                    help="write-once result file in the report dir (earlier results are never overwritten)")
    a = ap.parse_args(argv)
    res = run_check(Path(a.report_dir), tracking_uri=a.tracking_uri, out_name=a.out_name)
    print(json.dumps({"verdict": res["verdict"], "summary": res["summary"]}, indent=1, default=str))
    return 0 if res["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())

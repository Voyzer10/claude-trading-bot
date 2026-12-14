"""Phase 3.3 independent diagnostic audit: a SEPARATE calculation path.

Nothing from ``diagnostics.py`` / ``stats.py`` is imported. Sources are re-read with gzip + json and pandas; totals are
re-summed with Decimal; fold windows, per-symbol / per-year aggregates and dispositions are recounted; the day-cluster
bootstrap is re-implemented as an explicit loop over the documented draw matrix; Spearman uses scipy.stats.spearmanr
and BH uses scipy.stats.false_discovery_control. A deterministic sample of executed trades is re-derived from the raw
canonical Parquet day files: the decision window (row count), decision-time features and the exit trigger path.
MLflow is read via REST only (to prove no run was created).
"""
from __future__ import annotations

import csv
import gzip
import hashlib
import json
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from scipy.stats import false_discovery_control, spearmanr

from . import spec as S

VERSION = "phase3.3-independent-diagnostic-audit-v1"
NY = ZoneInfo("America/New_York")
OUT = S.REPO / S.OUT_DIR
P2 = S.REPO / S.P2_DIR
SAMPLE_EVERY = 41
EXEC = ("POSITIVE", "NEGATIVE", "NEUTRAL", "TIMEOUT", "AMBIGUOUS")


def _sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _j(p: Path) -> Any:
    return json.loads(p.read_text("utf-8"))


def _rows(p: Path) -> List[Dict[str, Any]]:
    out = []
    with gzip.open(p, "rb") as fh:
        for line in fh:
            if line.strip():
                out.append(json.loads(line))
    return out


# ============================================================================================== raw bars (pandas path)
def raw_bars(manifests: List[str], d0: datetime, d1: datetime) -> pd.DataFrame:
    days = set()
    d = d0.astimezone(NY).date() - timedelta(days=1)
    while d <= d1.astimezone(NY).date() + timedelta(days=1):
        days.add(d.isoformat())
        d += timedelta(days=1)
    frames = []
    for mp in manifests:
        for fp in _j(S.REPO / mp)["file_paths"]:
            fp = fp.replace("\\", "/")
            if fp.split("trading_date=")[1][:10] in days:
                frames.append(pd.read_parquet(S.REPO / fp, columns=[
                    "timestamp_start_utc", "timestamp_end_utc", "trading_date", "trading_session", "open", "high",
                    "low", "close", "volume"]))
    df = pd.concat(frames, ignore_index=True)
    df = df[df.trading_session == "REGULAR"].copy()
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = df[c].astype(str).astype(float)
    df["trading_date"] = df["trading_date"].astype(str)
    return df.drop_duplicates("timestamp_start_utc").sort_values("timestamp_start_utc").reset_index(drop=True)


def window_features(w: pd.DataFrame, side: str, entry: float, stop: float) -> Dict[str, float]:
    sgn = 1.0 if side == "long" else -1.0
    h, l, c, o = (w[k].to_numpy() for k in ("high", "low", "close", "open"))
    td = w["trading_date"].to_numpy()
    tr = np.array([h[0] - l[0]] + [max(h[i], c[i - 1]) - min(l[i], c[i - 1]) if td[i] == td[i - 1] else h[i] - l[i]
                                   for i in range(1, len(w))])
    atr = tr[-14:].mean() if len(w) >= 15 else np.nan
    et = w["timestamp_start_utc"].dt.tz_convert(NY)
    slot = ((et.dt.hour * 60 + et.dt.minute - 570) // 5).to_numpy()
    hour_close: Dict[Any, Dict[int, float]] = defaultdict(dict)
    for d_, s_, c_ in zip(td, slot, c):
        hour_close[(d_, s_ // 12)][int(s_)] = c_
    closes = []
    for (d_, q) in sorted(hour_close):
        need = range(q * 12, min(q * 12 + 12, 78))
        if all(x in hour_close[(d_, q)] for x in need):
            closes.append(hour_close[(d_, q)][max(need)])
    return {"stop_atr": abs(entry - stop) / atr,
            "displacement_atr_6": float(np.abs(c[-6:] - o[-6:]).max() / atr),
            "decision_body_frac": abs(c[-1] - o[-1]) / (h[-1] - l[-1]) if h[-1] != l[-1] else np.nan,
            "htf1h_ret_atr_signed": sgn * (closes[-1] - closes[-4]) / atr if len(closes) >= 4 else np.nan}


def exit_path_check(bars: pd.DataFrame, t: Mapping[str, Any]) -> List[str]:
    """Raw-bar consistency of the recorded exit: the exit bar triggers the recorded reason and no earlier bar after
    entry touched stop or target."""
    probs = []
    long_ = t["side"] == "long"
    sl, tp = float(t["stop_loss"]), float(t["take_profit"])
    e0 = pd.Timestamp(t["entry_bar"].split(":", 2)[2])
    x0 = pd.Timestamp(t["exit_bar"].split(":", 2)[2])
    path = bars[(bars.timestamp_start_utc >= e0) & (bars.timestamp_start_utc <= x0)]
    if path.empty or path.iloc[-1].timestamp_start_utc != x0:
        return ["exit bar missing in raw bars"]
    before, last = path.iloc[:-1], path.iloc[-1]
    hit_stop = (before.low <= sl) if long_ else (before.high >= sl)
    hit_tp = (before.high >= tp) if long_ else (before.low <= tp)
    if hit_stop.any() or hit_tp.any():
        probs.append("an earlier bar touched stop / target")
    r = t["exit_reason"]
    if r.startswith("STOP") or r == "AMBIGUOUS_STOP_FIRST":
        if not ((last.low <= sl) if long_ else (last.high >= sl)):
            probs.append("exit bar does not reach the stop")
    elif r.startswith("TARGET"):
        if not ((last.high >= tp) if long_ else (last.low <= tp)):
            probs.append("exit bar does not reach the target")
    elif r == "TIMEOUT":
        if pd.Timestamp(t["exit_ts_utc"]).tz_convert(NY).strftime("%H:%M") != "15:55":
            probs.append("timeout exit not at 15:55 ET")
    mfe_px = (path.high.max() - float(t["entry_price"])) if long_ else (float(t["entry_price"]) - path.low.min())
    if r == "TIMEOUT" and abs(mfe_px / float(t["risk_per_share"]) - float(t["mfe_r"])) > 1e-6:
        probs.append("timeout MFE mismatch")
    return probs


# ============================================================================================== statistics (loop path)
def loop_boot_mean(y: np.ndarray, days: List[str], mask: Optional[np.ndarray] = None) -> List[float]:
    uniq = sorted(set(days))
    rows = defaultdict(list)
    for i, d in enumerate(days):
        rows[d].append(i)
    dr = np.random.default_rng(S.SEED).integers(0, len(uniq), size=(S.N_BOOT, len(uniq)))
    m = np.ones(len(y), bool) if mask is None else mask
    vals = []
    for row in dr:
        s = n = 0.0
        for j in row:
            for i in rows[uniq[j]]:
                if m[i]:
                    s += y[i]
                    n += 1
        vals.append(s / n if n else np.nan)
    v = np.array(vals)
    v = v[~np.isnan(v)]
    return [float(np.percentile(v, 2.5)), float(np.percentile(v, 97.5))]


def loop_boot_spearman_p(x: np.ndarray, y: np.ndarray, days: List[str]) -> float:
    uniq = sorted(set(days))
    rows = defaultdict(list)
    for i, d in enumerate(days):
        rows[d].append(i)
    dr = np.random.default_rng(S.SEED).integers(0, len(uniq), size=(S.N_BOOT, len(uniq)))
    vals = []
    for row in dr:
        idx = [i for j in row for i in rows[uniq[j]] if not (np.isnan(x[i]) or np.isnan(y[i]))]
        vals.append(spearmanr(x[idx], y[idx]).statistic)
    v = np.array(vals)
    lo, hi = (int((v <= 0).sum()) + 1) / (len(v) + 1), (int((v >= 0).sum()) + 1) / (len(v) + 1)
    return float(min(1.0, 2 * min(lo, hi)))


def mlflow_runs_since(ms: int) -> List[str]:
    def post(ep, body):
        req = urllib.request.Request(f"{S.MLFLOW_URI}/api/2.0/mlflow/{ep}", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 - loopback
            return json.loads(r.read().decode())
    exps = [e["experiment_id"] for e in post("experiments/search", {"max_results": 1000}).get("experiments", [])]
    runs = post("runs/search", {"experiment_ids": exps, "filter": f"attributes.start_time >= {ms}",
                                "max_results": 1000}).get("runs", [])
    return [r["info"]["run_id"] for r in runs]


# ============================================================================================== audit
def run() -> Dict[str, Any]:
    dst = OUT / "independent_audit_v1/independent_diagnostic_audit.json"
    if dst.exists():
        raise SystemExit(f"{dst} exists (write-once)")
    checks: Dict[str, Any] = {}
    probs: List[str] = []

    def chk(name: str, ok: bool, detail: Any = None) -> None:
        checks[name] = {"ok": bool(ok), "detail": detail}
        if not ok:
            probs.append(name)

    pre_man = _j(OUT / "preregistration/preregistration_manifest.v1.json")
    body = _j(OUT / "preregistration/preregistration_body.v1.json")
    sha = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                                    default=str).encode("utf-8")).hexdigest()
    chk("01_prereg_hash", sha == pre_man["content_sha256"], sha)

    # ---------------------------------------------------------------- sources
    man = _j(P2 / "manifests_v1/full_universe_simulation_manifest.json")
    bad = [k for k, v in man["outputs"].items() if _sha(S.REPO / v["path"]) != v["sha256"]]
    chk("02_phase2_outputs_unchanged", not bad, {"verified": len(man["outputs"]), "changed": bad})
    files = sorted((S.REPO / "scanner_v6").rglob("*.py")) + [S.REPO / "scanner_v6_bridge.py"]
    h = hashlib.sha256()
    for p in files:
        h.update(p.relative_to(S.REPO).as_posix().encode() + b"\0" + p.read_bytes())
    chk("03_scanner_fingerprint", h.hexdigest() == S.SCANNER_FINGERPRINT, h.hexdigest())
    stubs = {r: "NOT IMPLEMENTED" in (S.REPO / r).read_text("utf-8") for r in
             ("scanner_v6/liquidity/reclaim.py", "scanner_v6/fvg/__init__.py", "scanner_v6/order_blocks/__init__.py")}
    chk("04_stub_modules_unimplemented", all(stubs.values()), stubs)
    p32 = S.REPO / S.P32_DIR
    coll = p32 / "collection_v1"
    parts = list(coll.rglob("*.parquet")) if coll.exists() else []
    chk("05_phase32_untouched", _sha(p32 / "artifact_hash_inventory.json") == S.P32_INVENTORY_SHA256 and not parts,
        {"collected_partitions": len(parts)})
    clos = _j(OUT / "preregistration/PHASE3_2_OWNER_CLOSURE_DECISION.r1.json")
    chk("06_phase32_closure_record", clos["status"] == S.P32_CLOSURE_STATUS and not clos["collection"]["started"]
        and clos["original_preregistration"]["content_sha256"] == S.P32_PREREG_CONTENT_SHA256)

    # ---------------------------------------------------------------- raw sources (second load)
    cands = _rows(P2 / "candidate_inventory_v1/candidates.jsonl.gz")
    outs = _rows(P2 / "primary_simulation_v1/outcomes.jsonl.gz")
    led = _rows(P2 / "primary_simulation_v1/trade_ledger.jsonl.gz")
    cfs = _rows(P2 / "counterfactual_v1/counterfactual_outcomes.jsonl.gz")
    hold = {c["candidate_id"] for c in cands if c["decision_ts_utc"] >= S.HOLDOUT_START}
    chk("07_holdout_isolation", len(hold) == S.BASELINE["holdout_sealed"] and
        not any(t["candidate_id"] in hold for t in led + cfs) and
        all(o["outcome_state"] == "SEALED_HOLDOUT" and "net_r" not in o for o in outs if o["candidate_id"] in hold))
    with localcontext() as ctx:
        ctx.prec = 60
        tot = {k: sum(Decimal(t[k]) for t in led) for k in ("gross_r", "cost_r", "net_r")}
    rec = _j(OUT / "statistical_analysis_v1/statistical_robustness_report.json")["reconciliation"]["values"]
    chk("08_totals_decimal", all(Decimal(rec[k]) == tot[k] for k in tot) and
        abs(float(tot["net_r"]) - S.BASELINE["net_r"]) < 1e-3, {k: str(v) for k, v in tot.items()})
    disp = Counter()
    for o in outs:
        st = o["outcome_state"]
        disp["EXECUTABLE_CANDIDATE" if st in EXEC else "FINAL_HOLDOUT_SEALED" if st == "SEALED_HOLDOUT" else
             "INVALID_DATA" if st == "INVALID_DATA" else o["outcome_reason"]] += 1
    fun = _j(OUT / "candidate_funnel_v1/candidate_funnel_report.json")
    chk("09_dispositions", dict(disp) == S.BASELINE["dispositions"] == fun["dispositions_total"], dict(disp))
    led_ids = {t["candidate_id"] for t in led}
    cfr = _j(OUT / "counterfactual_diagnostics_v1/counterfactual_diagnostics.json")
    chk("10_counterfactual_separation", not (led_ids & {c["candidate_id"] for c in cfs}) and
        dict(Counter(c["counterfactual_of"] for c in cfs)) == S.BASELINE["counterfactual_of"] ==
        cfr["counts"]["by_rule"] and cfr["separation"]["counterfactual_ids_in_trade_ledger"] == 0)

    # ---------------------------------------------------------------- aggregates
    q = set(_j(P2 / "primary_simulation_v1/candidate_quality_restrictions.json")["quarantined_candidate_ids"])
    clean = [t for t in led if t["candidate_id"] not in q]
    chk("11_jnj_quarantine", S.JNJ_QUARANTINED_ID in q and all(t["candidate_id"] != S.JNJ_QUARANTINED_ID
                                                               for t in clean), len(clean))
    with open(OUT / "symbol_year_fold_analysis_v1/symbol_performance_diagnostics.csv", encoding="utf-8") as fh:
        csv_rows = list(csv.DictReader(fh))
    by_sym = defaultdict(float)
    n_sym = Counter()
    for t in led:
        by_sym[t["symbol"]] += float(t["net_r"])
        n_sym[t["symbol"]] += 1
    universe = _j(P2 / "input_release_v1/full_universe_input_manifest.json")["content"]["symbols"]
    sym_bad = [r["symbol"] for r in csv_rows if int(r["executed"]) != n_sym.get(r["symbol"], 0) or
               (r["net_r"] and abs(float(r["net_r"]) - by_sym[r["symbol"]]) > 1e-5)]
    chk("12_symbol_aggregates", len(csv_rows) == len(universe) == 93 and not sym_bad and
        sum(int(r["executed"]) for r in csv_rows) == len(led),
        {"rows": len(csv_rows), "zero_trade": [r["symbol"] for r in csv_rows if r["zero_trade_symbol"] == "1"],
         "bad": sym_bad})
    yr = _j(OUT / "symbol_year_fold_analysis_v1/year_performance_diagnostics.json")["by_year"]
    y_net = defaultdict(float)
    for t in clean:
        y_net[t["trading_date"][:4]] += float(t["net_r"])
    chk("13_year_aggregates", set(yr) == set(y_net) and "2026" not in yr and
        all(abs(yr[y]["economics"]["net_r"] - v) < 1e-6 for y, v in y_net.items()),
        {y: round(v, 4) for y, v in sorted(y_net.items())})
    wf = _j(P2 / "walk_forward_v1/walk_forward_results.json")
    fr = _j(OUT / "symbol_year_fold_analysis_v1/walk_forward_diagnostics.json")["folds"]
    f_ok, oos_n, oos_net = True, 0, 0.0
    for f in wf["folds"]:
        a, b = pd.Timestamp(f["window"]["test_start"]), pd.Timestamp(f["window"]["test_end"])
        mem = [t for t in led if a <= pd.Timestamp(t["decision_ts_utc"]) < b]
        net = sum(float(t["net_r"]) for t in mem)
        oos_n += len(mem)
        oos_net += net
        f_ok &= (len(mem) == f["test_metrics"]["executed_trades"] == fr[str(f["fold_index"])]["economics"]["n"] and
                 abs(net - float(f["test_metrics"]["net_r"])) < 1e-6)
    chk("14_fold_aggregates", f_ok and oos_n == 501 and abs(oos_net - S.BASELINE["oos_net_r"]) < 0.01,
        {"oos_trades": oos_n, "oos_net_r": oos_net})

    # ---------------------------------------------------------------- statistics (loop path)
    snap = pd.read_parquet(S.REPO / S.P31_SNAPSHOT, columns=["candidate_id", "stop_atr", "displacement_atr_6",
                                                             "decision_body_frac", "htf1h_ret_atr_signed"])
    sm = snap.set_index("candidate_id")
    days = [t["trading_date"] for t in clean]
    net = np.array([float(t["net_r"]) for t in clean])
    gross = np.array([float(t["gross_r"]) for t in clean])
    st = _j(OUT / "statistical_analysis_v1/statistical_robustness_report.json")
    t0 = st["T0_overall_clean"]
    ci_g, ci_n = loop_boot_mean(gross, days), loop_boot_mean(net, days)
    chk("15_T0_bootstrap_loop", np.allclose(ci_g, t0["gross_r"]["ci95"], atol=1e-9) and
        np.allclose(ci_n, t0["net_r"]["ci95"], atol=1e-9) and abs(gross.mean() - t0["gross_r"]["mean"]) < 1e-9,
        {"gross_ci": ci_g, "net_ci": ci_n})
    stop = np.array([sm.loc[t["candidate_id"], "stop_atr"] if t["candidate_id"] in sm.index else np.nan
                     for t in clean], dtype=float)
    ok = ~np.isnan(stop)
    rho_g = spearmanr(stop[ok], gross[ok]).statistic
    p_g = loop_boot_spearman_p(stop, gross, days)
    f2 = {(t["feature"], t["outcome"]): t for t in st["tests"] if t["family"] == "F2"}
    ref = f2[("stop_atr", "gross_r")]
    chk("16_spearman_bootstrap_loop", abs(rho_g - ref["rho"]) < 1e-9 and abs(p_g - ref["p"]) < 1e-9,
        {"rho": rho_g, "p": p_g})
    qs = false_discovery_control([t["p"] for t in st["tests"]], method="bh")
    chk("17_bh_scipy", np.allclose(qs, [t["q_bh"] for t in st["tests"]], atol=1e-9) and
        len(st["tests"]) == st["family_size"], {"family": len(st["tests"])})
    small = st["descriptive_only"]
    chk("18_small_samples_descriptive", all("p" not in t and "q_bh" not in t for t in small) and
        all(min(t.get("n_group", t.get("n", 0)), t.get("n_rest", 10 ** 9)) >= S.MIN_N_INFERENCE
            for t in st["tests"]), {"descriptive": len(small)})

    # ---------------------------------------------------------------- raw-bar recomputation (sample)
    cmap = {c["candidate_id"]: c for c in cands}
    sample = sorted(clean, key=lambda t: t["candidate_id"])[::SAMPLE_EVERY]
    feat_bad, path_bad, win_bad = [], [], []
    for t in sample:
        c = cmap[t["candidate_id"]]
        segs = [s["manifest"] for s in universe[c["symbol"]]["segments"]]
        first = datetime.fromisoformat(c["source_5m"]["window_first"].split(":", 2)[2])
        exit_end = datetime.fromisoformat(t["exit_ts_utc"])
        bars = raw_bars(segs, first, exit_end)
        dec = pd.Timestamp(c["decision_bar_start_utc"])
        w = bars[(bars.timestamp_start_utc >= pd.Timestamp(first)) & (bars.timestamp_start_utc <= dec)]
        if len(w) != c["source_5m"]["window_rows"]:
            win_bad.append(t["candidate_id"])
            continue
        f = window_features(w, c["side"], float(c["proposed_entry"]), float(c["stop_loss"]))
        for k, v in f.items():
            s = float(sm.at[t["candidate_id"], k])  # type: ignore[arg-type]
            if not ((np.isnan(v) and np.isnan(s)) or abs(v - s) <= 1e-9 * max(1.0, abs(s))):
                feat_bad.append((t["candidate_id"], k, v, s))
        pb = exit_path_check(bars, t)
        if pb:
            path_bad.append((t["candidate_id"], t["exit_reason"], pb))
    chk("19_raw_window_rows", not win_bad, {"sample": len(sample), "bad": win_bad})
    chk("20_raw_feature_recompute", not feat_bad, {"features": 4, "bad": feat_bad[:10]})
    chk("21_raw_exit_path", not path_bad, {"bad": path_bad[:10]})

    # ---------------------------------------------------------------- governance
    frozen_ms = int(datetime.fromisoformat(pre_man["frozen_utc"]).timestamp() * 1000)
    runs = mlflow_runs_since(frozen_ms)
    chk("22_no_mlflow_run_no_model", not runs and not list((S.REPO / "ml_data/phase3_diagnostics").rglob("*.pkl")),
        {"runs_since_freeze": runs})
    src = "\n".join(p.read_text("utf-8") for p in sorted((S.REPO / "ml_data/phase3_diagnostics").glob("*.py"))
                    if p.name != "independent_check.py")
    forbidden = [w for w in ("import mlflow", "lightgbm", "catboost", "LogisticRegression", "RandomForest",
                             "sklearn.linear_model", "torch") if w in src]
    chk("23_no_training_code", not forbidden, forbidden)
    prov_bad = []
    for p in sorted(OUT.rglob("*.json")):
        rel = p.relative_to(OUT).as_posix()
        if rel.startswith(("preregistration/", "independent_audit_v1/", "reports_v1/")) or \
                rel == "artifact_hash_inventory.json":
            continue
        if _j(p).get("provenance", {}).get("preregistration_sha256") != pre_man["content_sha256"]:
            prov_bad.append(rel)
    chk("24_outputs_bound_to_prereg", not prov_bad, prov_bad)

    rep = {"version": VERSION, "verdict": "PASS" if not probs else "FAIL", "checks_total": len(checks),
           "checks_passed": sum(1 for v in checks.values() if v["ok"]), "problems": probs, "checks": checks,
           "sample_trades": [t["candidate_id"] for t in sample], "classification": S.RETRO_LABEL,
           "method": __doc__.strip().splitlines()[0]}
    dst.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(rep, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")
    tmp = dst.with_name(dst.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(dst)
    return {"verdict": rep["verdict"], "passed": rep["checks_passed"], "total": rep["checks_total"], "problems": probs}

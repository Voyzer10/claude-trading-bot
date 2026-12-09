"""Phase 4 independent strategy audit: a SEPARATE calculation path.

Does not import analysis.py, gates.py or data.py. Sources are re-read with gzip + json / pandas; decision-time
conditions are recomputed from the RAW canonical Parquet day files for a deterministic candidate sample (and from the
candidate records for the cost gate on every candidate); strategy candidate ids, dispositions, ledgers, cost / gross /
net arithmetic, exit paths, aggregates, cluster-bootstrap intervals (explicit loops) and BH (scipy) are recomputed.
MLflow is read via REST only.
"""
from __future__ import annotations

import csv
import gzip
import hashlib
import json
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from scipy.stats import false_discovery_control

from . import spec as S

VERSION = "phase4-independent-strategy-audit-v1"
NY = ZoneInfo("America/New_York")
OUT = S.REPO / S.OUT_DIR
P2 = S.REPO / S.P2_DIR
SAMPLE_EVERY = 60
EXEC = ("POSITIVE", "NEGATIVE", "NEUTRAL", "TIMEOUT", "AMBIGUOUS")
COL = {"P4-H6-CA": "ca", "P4-H2-DX": "dx", "P4-H3-HTF": "htf"}


def _sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _j(p: Path) -> Any:
    return json.loads(Path(p).read_text("utf-8"))


def _rows(p: Path) -> List[Dict[str, Any]]:
    with gzip.open(p, "rb") as fh:
        return [json.loads(x) for x in fh if x.strip()]


def _canon(o: Any) -> bytes:
    return json.dumps(o, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")


TOL = 1e-9   # published JSON floats are rounded to 10 decimals (data.pretty): max rounding error 5e-11

# ============================================================================================== raw recomputation
def raw_bars(manifests: List[str], d0: datetime, d1: datetime) -> pd.DataFrame:
    days, d = set(), d0.astimezone(NY).date() - timedelta(days=1)
    while d <= d1.astimezone(NY).date() + timedelta(days=1):
        days.add(d.isoformat())
        d += timedelta(days=1)
    frames = []
    for mp in manifests:
        for fp in _j(S.REPO / mp)["file_paths"]:
            fp = fp.replace("\\", "/")
            if fp.split("trading_date=")[1][:10] in days:
                frames.append(pd.read_parquet(S.REPO / fp, columns=["timestamp_start_utc", "trading_date",
                                                                    "trading_session", "open", "high", "low",
                                                                    "close"]))
    df = pd.concat(frames, ignore_index=True)
    df = df[df.trading_session == "REGULAR"].copy()
    for c in ("open", "high", "low", "close"):
        df[c] = df[c].astype(str).astype(float)
    df["trading_date"] = df["trading_date"].astype(str)
    return df.drop_duplicates("timestamp_start_utc").sort_values("timestamp_start_utc").reset_index(drop=True)


def conditions(w: pd.DataFrame, c: Mapping[str, Any]) -> Dict[str, Any]:
    sd = 1.0 if c["side"] == "long" else -1.0
    o, h, l, cl = (w[k].to_numpy() for k in ("open", "high", "low", "close"))
    td = w.trading_date.to_numpy()
    prev = np.r_[np.nan, cl[:-1]]
    same = np.r_[False, td[1:] == td[:-1]]
    tr = np.where(same, np.maximum(h, prev) - np.minimum(l, prev), h - l)
    out: Dict[str, Any] = {}
    ts = pd.to_datetime(w.timestamp_start_utc, utc=True)
    hit = np.flatnonzero((ts == pd.Timestamp(c["feature_snapshot"]["sweep_at"]).tz_convert("UTC")).to_numpy())
    if len(hit) == 0 or hit[-1] < 14:
        out["dx_status"], out["dx_value"] = "GATE_UNAVAILABLE", None
    else:
        s = int(hit[-1])
        atr = tr[s - 14:s].mean()
        r = (sd * (cl[s + 1:] - o[s + 1:])).max() / atr
        out["dx_status"], out["dx_value"] = ("PASS" if r >= 1.0 else "GATE_REJECTED"), float(r)
    et = w.timestamp_start_utc.dt.tz_convert(NY)
    slot = ((et.dt.hour * 60 + et.dt.minute - 570) // 5).to_numpy()
    grp = pd.DataFrame({"d": td, "q": slot // 12, "s": slot, "c": cl})
    closes = []
    for (d, q), g in grp.groupby(["d", "q"], sort=True):
        need = set(range(q * 12, min(q * 12 + 12, 78)))
        if need <= set(g.s):
            closes.append(float(g.loc[g.s == max(need), "c"].iloc[0]))
    if len(closes) < 4:
        out["htf_status"], out["htf_value"] = "GATE_UNAVAILABLE", None
    else:
        v = sd * (closes[-1] - closes[-4])
        out["htf_status"], out["htf_value"] = ("PASS" if v > 0 else "GATE_REJECTED"), float(v)
    return out


def exit_path(bars: pd.DataFrame, t: Mapping[str, Any]) -> List[str]:
    long_ = t["side"] == "long" if "side" in t else float(t["take_profit"]) > float(t["entry_price"])
    sl, tp = float(t["stop_loss"]), float(t["take_profit"])
    e0 = pd.Timestamp(t["entry_bar"].split(":", 2)[2])
    x0 = pd.Timestamp(t["exit_bar"].split(":", 2)[2])
    path = bars[(bars.timestamp_start_utc >= e0) & (bars.timestamp_start_utc <= x0)]
    if path.empty or path.iloc[-1].timestamp_start_utc != x0:
        return ["exit bar missing"]
    before, last = path.iloc[:-1], path.iloc[-1]
    probs = []
    if ((before.low <= sl) if long_ else (before.high >= sl)).any() or \
            ((before.high >= tp) if long_ else (before.low <= tp)).any():
        probs.append("earlier bar touched stop / target")
    r = t["exit_reason"]
    if (r.startswith("STOP") or r == "AMBIGUOUS_STOP_FIRST") and not ((last.low <= sl) if long_ else (last.high >= sl)):
        probs.append("exit bar does not reach stop")
    if r.startswith("TARGET") and not ((last.high >= tp) if long_ else (last.low <= tp)):
        probs.append("exit bar does not reach target")
    if r == "TIMEOUT":
        xd = pd.Timestamp(t["exit_ts_utc"]).tz_convert(NY)
        day = bars[bars.trading_date == str(t["trading_date"])]
        close_ny = (pd.to_datetime(day.timestamp_start_utc, utc=True).max() + pd.Timedelta(minutes=5)).tz_convert(NY)
        flat = min(xd.normalize() + pd.Timedelta(hours=15, minutes=55), close_ny)   # min(15:55 ET, session close)
        if xd != flat:
            probs.append("timeout not at min(15:55 ET, session close)")
    return probs


def loop_boot(y: np.ndarray, clusters: List[str], mask: np.ndarray, mask_b: Optional[np.ndarray] = None) -> np.ndarray:
    uniq = sorted(set(clusters))
    rows = defaultdict(list)
    for i, d in enumerate(clusters):
        rows[d].append(i)
    dr = np.random.default_rng(S.SEED).integers(0, len(uniq), size=(S.N_BOOT, len(uniq)))
    vals = []
    for r in dr:
        sa = na = sb = nb = 0.0
        for j in r:
            for i in rows[uniq[j]]:
                if mask[i]:
                    sa += y[i]
                    na += 1
                if mask_b is not None and mask_b[i]:
                    sb += y[i]
                    nb += 1
        a = sa / na if na else np.nan
        vals.append(a - (sb / nb if nb else np.nan) if mask_b is not None else a)
    return np.array(vals)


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
    dst = OUT / "independent_audit_v1/independent_strategy_audit.json"
    if dst.exists():
        raise SystemExit(f"{dst} exists (write-once)")
    checks: Dict[str, Any] = {}
    probs: List[str] = []

    def chk(name: str, ok: bool, detail: Any = None) -> None:
        checks[name] = {"ok": bool(ok), "detail": detail}
        if not ok:
            probs.append(name)

    man = _j(OUT / "preregistration/preregistration_manifest.v1.json")
    body = _j(OUT / "preregistration/preregistration_body.v1.json")
    chk("01_prereg_hash", hashlib.sha256(_canon(body)).hexdigest() == man["content_sha256"])
    gsha = hashlib.sha256((S.REPO / "ml_data/phase4_strategy_research/gates.py").read_bytes()
                          .replace(b"\r\n", b"\n")).hexdigest()
    fps = {k: hashlib.sha256(_canon({"id": k, "spec": body["variants"][k], "common": body["common_execution"]}) +
                             b"|" + gsha.encode()).hexdigest() for k in body["variants"]}
    chk("02_variant_fingerprints_unique_and_frozen", fps == man["variant_fingerprints"] and
        len(set(fps.values())) == 3 and len(body["variants"]) <= 3, fps)

    # ---------------------------------------------------------------- source preservation
    pman = _j(P2 / "manifests_v1/full_universe_simulation_manifest.json")
    bad = [k for k, v in pman["outputs"].items() if _sha(S.REPO / v["path"]) != v["sha256"]]
    chk("03_phase2_sources_unchanged", not bad, {"verified": len(pman["outputs"]), "changed": bad})
    files = sorted((S.REPO / "scanner_v6").rglob("*.py")) + [S.REPO / "scanner_v6_bridge.py"]
    h = hashlib.sha256()
    for p in files:
        h.update(p.relative_to(S.REPO).as_posix().encode() + b"\0" + p.read_bytes())
    chk("04_scanner_fingerprint", h.hexdigest() == S.SCANNER_FINGERPRINT, h.hexdigest())
    inv_ok = {}
    for d, sha in ((S.P31_DIR, S.P31_INVENTORY_SHA256), (S.P32_DIR, S.P32_INVENTORY_SHA256),
                   (S.P33_DIR, S.P33_INVENTORY_SHA256)):
        inv_p = S.REPO / d / "artifact_hash_inventory.json"
        inv = _j(inv_p)
        inv_ok[str(d)] = _sha(inv_p) == sha and all(_sha(S.REPO / d / k) == (v if isinstance(v, str) else v["sha256"])
                                                     for k, v in inv["files"].items())
    chk("05_prior_phase_artifacts_unchanged", all(inv_ok.values()), inv_ok)
    bm = _j(OUT / "preregistration/existing_v6_baseline_manifest.json")
    sim_now = {rel: hashlib.sha256((S.REPO / rel).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
               for rel in S.SIMULATOR_FILES}
    chk("06_simulator_and_cost_unchanged", sim_now == bm["simulator"]["files"] and
        bm["cost_profile_sha256"] == S.COST_SHA256, sim_now)

    # ---------------------------------------------------------------- sources (second load)
    cands = _rows(P2 / "candidate_inventory_v1/candidates.jsonl.gz")
    dev = [c for c in cands if c["partition"] == "DEVELOPMENT" and c["decision_ts_utc"] < S.HOLDOUT_START]
    hold = {c["candidate_id"] for c in cands if c not in dev}
    cmap = {c["candidate_id"]: c for c in dev}
    outs = {o["candidate_id"]: o for o in _rows(P2 / "primary_simulation_v1/outcomes.jsonl.gz")
            if o["candidate_id"] in cmap}
    led = {t["candidate_id"]: t for t in _rows(P2 / "primary_simulation_v1/trade_ledger.jsonl.gz")}
    cf_ids = {r["candidate_id"] for r in _rows(P2 / "counterfactual_v1/counterfactual_outcomes.jsonl.gz")}
    q = set(_j(P2 / "primary_simulation_v1/candidate_quality_restrictions.json")["quarantined_candidate_ids"])
    gates = pd.read_parquet(OUT / "simulation_runs_v1/decision_time_conditions.parquet")
    gm = _j(OUT / "simulation_runs_v1/decision_time_conditions_manifest.json")
    chk("07_condition_table_frozen", _sha(OUT / "simulation_runs_v1/decision_time_conditions.parquet") ==
        gm["parquet_sha256"] and set(gates.candidate_id) == set(cmap))
    ledgers = {v: pd.read_parquet(OUT / f"simulation_runs_v1/{v}/strategy_trade_ledger.parquet") for v in COL}
    chk("08_holdout_sealed", len(hold) == 631 and not (set(gates.candidate_id) & hold) and
        all(not (set(L.candidate_id) & hold) and (L.decision_ts_utc < S.HOLDOUT_START).all() for L in ledgers.values())
        and not any(t["decision_ts_utc"] >= S.HOLDOUT_START for t in led.values()),
        {"holdout_candidates": len(hold)})

    # ---------------------------------------------------------------- cost gate on every candidate
    ca_bad = []
    gi = gates.set_index("candidate_id")
    for cid, c in cmap.items():
        e, sl = float(c["proposed_entry"]), float(c["stop_loss"])
        v = 2 * e * 0.0002 / abs(e - sl)
        st = "PASS" if v <= 0.10 else "GATE_REJECTED"
        if st != gi.at[cid, "ca_status"] or abs(v - gi.at[cid, "ex_ante_cost_r"]) > 1e-12:
            ca_bad.append(cid)
    chk("09_cost_gate_all_candidates", not ca_bad, {"checked": len(cmap), "bad": ca_bad[:5]})

    # ---------------------------------------------------------------- raw-bar conditions (sample)
    uni = _j(P2 / "input_release_v1/full_universe_input_manifest.json")["content"]["symbols"]
    sample = sorted(cmap)[::SAMPLE_EVERY]
    cond_bad, skipped = [], 0
    for cid in sample:
        c = cmap[cid]
        if not gi.at[cid, "window_verified"]:
            skipped += 1
            continue
        first = datetime.fromisoformat(c["source_5m"]["window_first"].split(":", 2)[2])
        dec = pd.Timestamp(c["decision_bar_start_utc"])
        b = raw_bars([s["manifest"] for s in uni[c["symbol"]]["segments"]], first, dec.to_pydatetime())
        w = b[(b.timestamp_start_utc >= pd.Timestamp(first)) & (b.timestamp_start_utc <= dec)].reset_index(drop=True)
        if len(w) != c["source_5m"]["window_rows"]:
            cond_bad.append((cid, "window rows"))
            continue
        r = conditions(w, c)
        for k in ("dx", "htf"):
            a, ref = r[f"{k}_value"], gi.at[cid, f"{k}_value"]
            if r[f"{k}_status"] != gi.at[cid, f"{k}_status"] or (a is not None and abs(a - ref) > 1e-9 * max(1, abs(ref))):
                cond_bad.append((cid, k, r[f"{k}_status"], gi.at[cid, f"{k}_status"]))
    chk("10_raw_bar_conditions_sample", not cond_bad, {"sample": len(sample), "skipped_unverified": skipped,
                                                       "bad": cond_bad[:10]})

    # ---------------------------------------------------------------- ids, dispositions, ledgers
    acc = _j(OUT / "simulation_runs_v1/strategy_candidate_accounting.json")["strategies"]
    disp_ok, id_ok, led_ok, arith_bad = True, True, True, []
    for v, col in COL.items():
        sv = body["variants"][v]
        L = ledgers[v]
        exp_ids = {hashlib.sha256(_canon({"strategy_id": sv["strategy_id"], "version": sv["version"],
                                          "v6_candidate_id": cid})).hexdigest()[:32]: cid for cid in L.candidate_id}
        id_ok &= set(exp_ids) == set(L.strategy_candidate_id) and L.strategy_candidate_id.is_unique
        cnt = Counter()
        for cid, o in outs.items():
            st = gi.at[cid, f"{col}_status"]
            if st != "PASS":
                cnt[st] += 1
            else:
                s_ = o["outcome_state"]
                cnt["EXECUTABLE_CANDIDATE" if s_ in EXEC else "INVALID_DATA" if s_ == "INVALID_DATA"
                    else o["outcome_reason"]] += 1
        disp_ok &= dict(cnt) == acc[v]["dispositions"] and sum(cnt.values()) == 3645
        want = {cid for cid in led if gi.at[cid, f"{col}_status"] == "PASS"}
        led_ok &= want == set(L.candidate_id)
        for t in L.itertuples():
            ref = led[t.candidate_id]
            e, x, risk = float(ref["entry_price"]), float(ref["exit_price"]), float(ref["risk_per_share"])
            sd = 1.0 if ref["side"] == "long" else -1.0
            cost = (e + x) * 0.0002 / risk
            gross = sd * (x - e) / risk
            if not (abs(cost - t.cost_r) < 1e-9 and abs(float(ref["cost_r"]) - t.cost_r) < 1e-12 and
                    abs(gross - t.gross_r) < 1e-9 and abs(t.gross_r - t.cost_r - t.net_r) < 1e-9 and
                    t.entry_price == ref["entry_price"] and t.stop_loss == ref["stop_loss"] and
                    t.take_profit == ref["take_profit"]):
                arith_bad.append((v, t.candidate_id))
    chk("11_strategy_candidate_ids", id_ok)
    chk("12_dispositions_exhaustive", disp_ok)
    chk("13_ledger_membership", led_ok, {v: len(L) for v, L in ledgers.items()})
    chk("14_entry_stop_target_cost_gross_net_arithmetic", not arith_bad, arith_bad[:5])
    chk("15_counterfactual_disjoint", all(not (set(L.candidate_id) & cf_ids) for L in ledgers.values()))

    # ---------------------------------------------------------------- exit paths (raw bars)
    allv = pd.concat(ledgers.values()).drop_duplicates("candidate_id").sort_values("candidate_id")
    samp = allv.iloc[::25]
    path_bad = []
    for t in samp.itertuples():
        ref = led[t.candidate_id]
        c = cmap[t.candidate_id]
        b = raw_bars([s["manifest"] for s in uni[c["symbol"]]["segments"]], datetime.fromisoformat(ref["entry_ts_utc"]),
                     datetime.fromisoformat(ref["exit_ts_utc"]))
        pb = exit_path(b, ref)
        if pb:
            path_bad.append((t.candidate_id, ref["exit_reason"], pb))
    chk("16_raw_exit_paths", not path_bad, {"sample": len(samp), "bad": path_bad[:5]})

    # ---------------------------------------------------------------- aggregates
    clean_ids = {cid for cid in led if cid not in q}
    with open(OUT / "comparison_v1/symbol_performance_comparison.csv", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    sym_ok = len(rows) == 93
    for v in COL:
        L = ledgers[v][ledgers[v].candidate_id.isin(clean_ids)]
        s_net = L.groupby("symbol").net_r.sum()
        for r in rows:
            sym_ok &= int(r[f"{v}:n"]) == int((L.symbol == r["symbol"]).sum()) and \
                abs(float(r[f"{v}:net_r"]) - float(s_net.get(r["symbol"], 0.0))) < 1e-5
    chk("17_symbol_aggregates", sym_ok)
    yr = _j(OUT / "comparison_v1/year_performance_comparison.json")["years"]
    fo = _j(OUT / "comparison_v1/walk_forward_exploratory_comparison.json")["folds"]
    wf = _j(P2 / "walk_forward_v1/walk_forward_results.json")
    y_ok = f_ok = True
    for v in COL:
        L = ledgers[v][ledgers[v].candidate_id.isin(clean_ids)]
        for y, g in L.groupby(L.trading_date.str[:4]):
            y_ok &= abs(yr[v][y]["net_r"] - g.net_r.sum()) < 1e-6 and yr[v][y]["n"] == len(g)
        y_ok &= "2026" not in yr[v]
        for f in wf["folds"]:
            a, b = pd.Timestamp(f["window"]["test_start"]), pd.Timestamp(f["window"]["test_end"])
            g = L[(pd.to_datetime(L.decision_ts_utc) >= a) & (pd.to_datetime(L.decision_ts_utc) < b)]
            k = str(f["fold_index"])
            f_ok &= (len(g) == 0 and k not in fo[v]) or (k in fo[v] and fo[v][k]["n"] == len(g) and
                                                          abs(fo[v][k]["net_r"] - g.net_r.sum()) < 1e-6)
    chk("18_year_aggregates", y_ok)
    chk("19_fold_aggregates", f_ok)

    # ---------------------------------------------------------------- statistics (loop path)
    st = _j(OUT / "statistical_analysis_v1/statistical_robustness_report.json")
    clean = [led[c] for c in sorted(led, key=lambda c: (led[c]["label_available_ts_utc"], led[c]["decision_ts_utc"],
                                                         c)) if c not in q]
    days = [t["trading_date"] for t in clean]
    net = np.array([float(t["net_r"]) for t in clean])
    gross = np.array([float(t["gross_r"]) for t in clean])
    stat_ok, det = True, {}
    for v, col in COL.items():
        sel = np.array([gi.at[t["candidate_id"], f"{col}_status"] == "PASS" for t in clean])
        rej = np.array([gi.at[t["candidate_id"], f"{col}_status"] == "GATE_REJECTED" for t in clean])
        d1 = loop_boot(net, days, sel)
        t1 = next(t for t in st["tests_day_cluster"] if t["variant"] == v and t["test"].startswith("T1"))
        p1 = (int((d1 <= 0).sum()) + 1) / (len(d1) + 1)
        ci1 = [float(np.percentile(d1, 2.5)), float(np.percentile(d1, 97.5))]
        d2 = loop_boot(gross, days, sel, rej)
        t2 = next(t for t in st["tests_day_cluster"] if t["variant"] == v and t["test"].startswith("T2"))
        ci2 = [float(np.percentile(d2, 2.5)), float(np.percentile(d2, 97.5))]
        ok = (abs(p1 - t1["p"]) < TOL and np.allclose(ci1, t1["ci95"], atol=TOL, rtol=0) and
              np.allclose(ci2, t2["ci95"], atol=TOL, rtol=0) and abs(net[sel].mean() - t1["estimate"]) < TOL)
        stat_ok &= ok
        det[v] = {"t1_p": p1, "t1_ci": ci1, "t2_ci": ci2, "ok": ok}
    chk("20_bootstrap_loop_reproduction", stat_ok, det)
    qs = false_discovery_control([t["p"] for t in st["tests_day_cluster"]], method="bh")
    chk("21_bh_scipy", np.allclose(qs, [t["q_bh"] for t in st["tests_day_cluster"]], atol=1e-12) and
        len(st["tests_day_cluster"]) == 9)

    # ---------------------------------------------------------------- economics reproduction
    be = _j(OUT / "economic_feasibility_v1/break_even_analysis.json")
    fixed_ok = all(abs(be["fixed_geometry"]["table"][f"rr={rr}"][f"c={c}"] - (1 + c) / (1 + rr)) < TOL
                   for rr in (1.0, 1.5, 2.0, 3.0) for c in (0.0, 0.035, 0.076, 0.143, 0.195, 0.391))
    W, Lw = gross[gross > 0].mean(), gross[gross <= 0].mean()
    cbar = np.mean([float(t["cost_r"]) for t in clean])
    pstar = (-Lw + cbar) / (W - Lw)
    ob = be["observed_payoff_clean"]
    chk("22_economic_feasibility_reproduced", fixed_ok and abs(pstar - ob["break_even_gross_win_rate"]) < TOL and
        abs(cbar - ob["required_gross_expectancy_R"]) < TOL, {"p_star": pstar, "mean_cost": cbar})

    # ---------------------------------------------------------------- governance
    frozen_ms = int(datetime.fromisoformat(man["frozen_utc"]).timestamp() * 1000)
    runs = mlflow_runs_since(frozen_ms)
    src = "\n".join(p.read_text("utf-8") for p in sorted((S.REPO / "ml_data/phase4_strategy_research").glob("*.py"))
                    if p.name != "independent_check.py")
    banned = [w for w in ("import mlflow", "lightgbm", "catboost", "sklearn", "torch", "submit_order",
                          "TradingClient", "place_order", "alpaca.trading") if w in src]
    pkls = list((S.REPO / "ml_data/phase4_strategy_research").rglob("*.pkl")) + list(OUT.rglob("*.pkl")) + \
        list(OUT.rglob("*.joblib"))
    chk("23_no_model_no_run_no_orders", not runs and not banned and not pkls,
        {"runs_since_freeze": runs, "banned": banned, "model_files": [str(p) for p in pkls]})
    prod = [p for p in list((S.REPO / "scanner_v6").rglob("*.py")) + [S.REPO / "scanner_v6_bridge.py"] +
            sorted(S.REPO.glob("*.py")) + sorted((S.REPO / "ml_data/phase2").glob("*.py"))
            if "phase4_strategy_research" in p.read_text("utf-8", errors="ignore")]
    chk("24_no_leak_into_production_path", not prod, [str(p) for p in prod])
    prov_bad = []
    for p in sorted(OUT.rglob("*.json")):
        rel = p.relative_to(OUT).as_posix()
        if rel.startswith(("preregistration/", "independent_audit_v1/", "reports_v1/")) or \
                rel == "artifact_hash_inventory.json":
            continue
        pv = _j(p).get("provenance", {})
        if pv.get("preregistration_sha256") != man["content_sha256"] or pv.get("cost_profile_sha256") != S.COST_SHA256:
            prov_bad.append(rel)
    chk("25_artifact_provenance", not prov_bad, prov_bad)

    rep = {"version": VERSION, "verdict": "PASS" if not probs else "FAIL", "checks_total": len(checks),
           "checks_passed": sum(v["ok"] for v in checks.values()), "problems": probs, "checks": checks,
           "condition_sample": sample, "exit_path_sample": list(samp.candidate_id), "classification": S.RETRO_LABEL}
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    tmp.write_bytes((json.dumps(rep, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8"))
    tmp.replace(dst)
    return {"verdict": rep["verdict"], "passed": rep["checks_passed"], "total": rep["checks_total"], "problems": probs}

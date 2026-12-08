"""Phase 4 pipeline (no model, no scanner change, no orders).

    python -m ml_data.phase4_strategy_research.run register   # pre-flight, baseline manifest, FREEZE pre-registration
    python -m ml_data.phase4_strategy_research.run gates      # label-free decision-time conditions for every DEV
                                                              # candidate from verified windows (frozen by hash)
    python -m ml_data.phase4_strategy_research.run analyze    # feasibility, variants, comparison, statistics
    python -m ml_data.phase4_strategy_research.run audit      # independent verification (separate path)
    python -m ml_data.phase4_strategy_research.run finalize --junit LABEL=path ... [--evidence-file NAME=path]
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

import pandas as pd

from . import data as DA
from . import spec as S

OUT = S.REPO / S.OUT_DIR
PRE = OUT / "preregistration"
PREREG_JSON = PRE / "preregistration_body.v1.json"
PREREG_MD = PRE / "V6_STRATEGY_REDESIGN_PREREGISTRATION.v1.md"
GATES_PARQUET = OUT / "simulation_runs_v1/decision_time_conditions.parquet"
GATES_MANIFEST = OUT / "simulation_runs_v1/decision_time_conditions_manifest.json"
CODE_FILES = tuple(f"ml_data/phase4_strategy_research/{n}" for n in (
    "__init__.py", "spec.py", "gates.py", "data.py", "analysis.py", "run.py", "independent_check.py", "report.py"))


def code_fingerprint() -> str:
    h = hashlib.sha256()
    for rel in CODE_FILES:
        p = S.REPO / rel
        h.update(f"#{rel}\n".encode())
        h.update(p.read_bytes().replace(b"\r\n", b"\n") if p.is_file() else b"<absent>")
    return h.hexdigest()


def provenance(pre_sha: str, stage: str, **extra: Any) -> Dict[str, Any]:
    return {"study_id": S.STUDY_ID, "stage": stage, "preregistration_sha256": pre_sha,
            "data_release_id": S.DATA_RELEASE_ID, "source_manifest_sha256": S.INPUT_CONTENT_SHA256,
            "scanner_fingerprint": S.SCANNER_FINGERPRINT, "simulator_fingerprint": DA.simulator_fingerprint()[
                "fingerprint"], "simulator_version": S.SIMULATOR_VERSION, "cost_profile_sha256": S.COST_SHA256,
            "code_fingerprint": code_fingerprint(), "classification": S.RETRO_LABEL, "holdout": S.HOLDOUT_LABEL,
            "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"), **extra}


# ============================================================================================== register
def stage_register() -> Dict[str, Any]:
    if PREREG_JSON.exists():
        raise SystemExit("pre-registration already frozen (write-once)")
    pf = DA.preflight()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    body = S.preregistration_body()
    sha = S.prereg_sha256(body)
    out = {"preflight": DA.write_once(PRE / "preflight_verification.json", DA.pretty(pf))}
    bm = DA.baseline_manifest(pf)
    out["baseline_manifest"] = DA.write_once(PRE / "existing_v6_baseline_manifest.json", DA.pretty(
        {**bm, "provenance": provenance(sha, "register")}))
    out["prereg_json"] = DA.write_once(PREREG_JSON, DA.pretty(body))
    out["prereg_md"] = DA.write_once(PREREG_MD, S.render_prereg_md(body, sha, now).encode("utf-8"))
    fps = {k: S.variant_fingerprint(k) for k in S.VARIANTS}
    out["prereg_manifest"] = DA.write_once(PRE / "preregistration_manifest.v1.json", DA.pretty(
        {"study_id": S.STUDY_ID, "content_sha256": sha, "frozen_utc": now, "md_sha256": out["prereg_md"],
         "body_file_sha256": out["prereg_json"], "variant_fingerprints": fps,
         "gates_code_sha256": DA.sha256_file(S.REPO / "ml_data/phase4_strategy_research/gates.py"),
         "code_fingerprint_at_freeze": code_fingerprint(), "variant_outcomes_computed_before_freeze": False}))
    pre_files = {p.relative_to(OUT).as_posix(): DA.sha256_file(p) for p in sorted(PRE.glob("*")) if p.is_file()}
    out["preflight_inventory"] = DA.write_once(PRE / "preflight_hash_inventory.json", DA.pretty(
        {"files": pre_files, "git": pf["git"], "recorded_utc": now}))
    return {"prereg_content_sha256": sha, "frozen_utc": now, "variant_fingerprints": fps, **out}


def load_prereg() -> Dict[str, Any]:
    body = DA.jload(PREREG_JSON)
    man = DA.jload(PRE / "preregistration_manifest.v1.json")
    sha = S.prereg_sha256(body)
    if sha != man["content_sha256"] or sha != S.prereg_sha256():
        raise RuntimeError("pre-registration differs from the frozen record or from spec.py")
    if DA.sha256_file(PREREG_MD) != man["md_sha256"]:
        raise RuntimeError("pre-registration markdown changed")
    now_fp = {k: S.variant_fingerprint(k) for k in S.VARIANTS}
    if now_fp != man["variant_fingerprints"]:
        raise RuntimeError("variant specification / gate code changed after the freeze")
    return {**body, "_sha256": sha, "_frozen_utc": man["frozen_utc"], "_fingerprints": now_fp}


# ============================================================================================== gates (label-free)
def decision_time_row(c: Mapping[str, Any], w: Optional[List[Any]], problems: List[str]) -> Dict[str, Any]:
    from . import gates as G

    e, sl, tp = float(c["proposed_entry"]), float(c["stop_loss"]), float(c["take_profit"])
    row: Dict[str, Any] = {"candidate_id": c["candidate_id"], "symbol": c["symbol"], "side": c["side"],
                           "trading_date": c["trading_date"], "decision_ts_utc": c["decision_ts_utc"],
                           "risk_bps": abs(e - sl) / e * 1e4, "reward_bps": abs(tp - e) / e * 1e4,
                           "signal_rr": float(c["feature_snapshot"]["rr"]),
                           "window_verified": w is not None and not problems,
                           "window_problem": "; ".join(problems) if problems else None}
    ca = G.gate_ca(c)
    row.update({"ca_status": ca["status"], "ex_ante_cost_r": ca["value"]})
    if not row["window_verified"]:
        for k in ("dx", "htf"):
            row[f"{k}_status"], row[f"{k}_value"] = G.UNAVAILABLE, None
            row[f"{k}_reason"] = "window not verified"
        return row
    dx = G.gate_dx(w, c)
    htf = G.gate_htf(w, c)
    row.update({"dx_status": dx["status"], "dx_value": dx["value"], "dx_reason": dx.get("reason"),
                "htf_status": htf["status"], "htf_value": htf["value"], "htf_reason": htf.get("reason"),
                "complete_hours": htf.get("complete_hours")})
    s = dx.get("sweep_index")
    atr = dx.get("atr_pre")
    sd = 1.0 if c["side"] == "long" else -1.0
    ext = float(c["feature_snapshot"]["sweep_low"] if sd > 0 else c["feature_snapshot"]["sweep_high"])
    if s is not None and atr:
        row.update({"bars_sweep_to_decision": len(w) - 1 - s, "stop_atr_pre": abs(e - sl) / atr,
                    "target_atr_pre": abs(tp - e) / atr, "move_sweep_to_close_atr_pre": sd * (w[-1].c - ext) / atr})
    return row


def stage_gates(log=print) -> Dict[str, Any]:
    from ..phase2.bars import load_regular_bars
    from ..phase3_research import features as F

    pre = load_prereg()
    if GATES_PARQUET.exists():
        raise SystemExit("decision-time conditions already frozen (write-once)")
    dev = DA.development_candidates()                              # holdout dropped before any window is built
    inp = DA.jload(DA.P2 / "input_release_v1/full_universe_input_manifest.json")["content"]["symbols"]
    by: Dict[str, List[Dict[str, Any]]] = {}
    for c in dev:
        by.setdefault(c["symbol"], []).append(c)
    rows, t0 = [], time.time()
    for n, sym in enumerate(sorted(by)):
        cs = sorted(by[sym], key=lambda c: (c["decision_ts_utc"], c["candidate_id"]))
        lo = min(datetime.fromisoformat(c["source_5m"]["window_first"].split(":", 2)[2]) for c in cs)
        hi = max(datetime.fromisoformat(c["decision_ts_utc"]) for c in cs)
        bars, _ = load_regular_bars(F.segments_for(inp[sym]["segments"], lo, hi))
        starts = [b.start for b in bars]
        for c in cs:
            w = F.window_from_bars(bars, starts, c)
            probs = F.verify_window(w, c)
            rows.append(decision_time_row(c, None if probs else F.to_wbars(w), probs))
        del bars, starts
        log(f"[{n + 1}/{len(by)}] {sym}: {len(cs)} candidates, {time.time() - t0:.0f}s")
    df = pd.DataFrame(rows).sort_values(["decision_ts_utc", "candidate_id"]).reset_index(drop=True)
    if df["candidate_id"].duplicated().any() or (df["decision_ts_utc"] >= S.HOLDOUT_START).any():
        raise RuntimeError("duplicate or holdout candidate in the decision-time table")
    buf = io.BytesIO()
    df.to_parquet(buf, index=False)
    sha = DA.write_once(GATES_PARQUET, buf.getvalue())
    summ = {s: df[f"{s}_status"].value_counts().to_dict() for s in ("ca", "dx", "htf")}
    DA.write_once(GATES_MANIFEST, DA.pretty({"parquet_sha256": sha, "rows": len(df), "status_counts": summ,
                                             "windows_verified": int(df["window_verified"].sum()),
                                             "label_free": True, "columns": list(df.columns),
                                             "provenance": provenance(pre["_sha256"], "gates")}))
    return {"rows": len(df), "sha256": sha, "status_counts": summ}


def load_gates() -> pd.DataFrame:
    man = DA.jload(GATES_MANIFEST)
    if DA.sha256_file(GATES_PARQUET) != man["parquet_sha256"]:
        raise RuntimeError("decision-time condition table changed after freeze")
    return pd.read_parquet(GATES_PARQUET)


# ============================================================================================== analyze
def stage_analyze(log=print) -> Dict[str, Any]:
    from . import analysis as A

    pre = load_prereg()
    res = A.run_all(pre, load_gates(), log=log)
    prov = provenance(pre["_sha256"], "analyze", variant_fingerprints=pre["_fingerprints"])
    shas = {}
    for rel, obj in sorted(res["json"].items()):
        shas[rel] = DA.write_once(OUT / rel, DA.pretty({**obj, "provenance": prov}))
    for rel, text in sorted(res["text"].items()):
        shas[rel] = DA.write_once(OUT / rel, text.encode("utf-8"))
    for rel, df in sorted(res["parquet"].items()):
        buf = io.BytesIO()
        df.to_parquet(buf, index=False)
        shas[rel] = DA.write_once(OUT / rel, buf.getvalue())
    return {"written": shas, "summary": res["summary"]}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="ml_data.phase4_strategy_research.run")
    ap.add_argument("stage", choices=["register", "gates", "analyze", "audit", "finalize"])
    ap.add_argument("--junit", action="append", default=[])
    ap.add_argument("--evidence-file", action="append", default=[])
    a = ap.parse_args(argv)
    if a.stage == "register":
        res = stage_register()
    elif a.stage == "gates":
        res = stage_gates()
    elif a.stage == "analyze":
        res = stage_analyze()
    elif a.stage == "audit":
        from . import independent_check as I
        res = I.run()
    else:
        from . import report as R
        res = R.finalize(dict(x.split("=", 1) for x in a.junit), dict(x.split("=", 1) for x in a.evidence_file))
    sys.stdout.write(json.dumps(DA._clean(res), indent=2, default=str)[:20000] + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

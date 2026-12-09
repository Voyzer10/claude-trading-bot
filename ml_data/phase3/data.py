"""Phase 3 source audit, binary meta-label dataset and decision-time features.

Label contract ``v6_binary_meta_label_net_r_v1.0.0``: one row per PRIMARY executed development trade whose outcome is
resolved (POSITIVE / NEGATIVE / TIMEOUT), whose cost-adjusted net R reproduces from the ledger, whose timing obeys the
delayed-label rules and which passes the data-quality / corporate-action gates. ``meta_label = 1`` iff net_R > 0.
Everything else is kept in an exclusion report with its reason; nothing is dropped silently.

The 2026 holdout is never read beyond its partition tag and count (its outcome records carry no values).
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
from collections import Counter
from datetime import datetime
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from ..phase2 import quality_restrictions as QR
from . import spec as S

NY = ZoneInfo("America/New_York")
ZERO = Decimal(0)
MAX_VISIBLE_SESSIONS = 5
MAX_VISIBLE_ROWS = MAX_VISIBLE_SESSIONS * 78


class SourceIntegrityError(RuntimeError):
    """An accepted source artifact does not match its recorded hash or status."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_json(obj: Any) -> str:
    return hashlib.sha256(S.canonical(obj)).hexdigest()


def read_jsonl_gz(path: Path) -> List[Dict[str, Any]]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def ts(x: str) -> datetime:
    return datetime.fromisoformat(x)


# ============================================================================================ source audit
def source_audit(repo: Path = S.REPO) -> Dict[str, Any]:
    """Verify every accepted source before use. Raises SourceIntegrityError on the first failing check list."""
    from ..phase2.full_universe_input import verify_phase1_preflight

    p2 = repo / S.P2_DIR
    problems: List[str] = []
    checks: Dict[str, Any] = {}
    try:
        checks["phase1_release"] = verify_phase1_preflight()
    except Exception as exc:  # noqa: BLE001 - reported, then raised below
        problems.append(f"phase1 preflight: {exc}")
    man_p = p2 / "manifests_v1/full_universe_simulation_manifest.json"
    man_sha = sha256_file(man_p)
    checks["simulation_manifest_sha256"] = man_sha
    if man_sha != S.P2_SIM_MANIFEST_SHA256:
        problems.append(f"simulation manifest sha {man_sha} != accepted {S.P2_SIM_MANIFEST_SHA256}")
    man = json.loads(man_p.read_text(encoding="utf-8"))
    bad_outputs = []
    for rel, meta in man["outputs"].items():
        got = sha256_file(repo / meta["path"]) if (repo / meta["path"]).is_file() else "<missing>"
        if got != meta["sha256"]:
            bad_outputs.append(rel)
    checks["simulation_outputs_verified"] = len(man["outputs"]) - len(bad_outputs)
    if bad_outputs:
        problems.append(f"{len(bad_outputs)} Phase 2 outputs changed: {bad_outputs[:5]}")
    if man["mlflow"]["parent_run_id"] != S.P2_PARENT_RUN_ID or not man["mlflow"]["complete"]:
        problems.append("simulation manifest MLflow parent mismatch / incomplete")
    if man["input_manifest_content_sha256"] != S.P2_INPUT_CONTENT_SHA256:
        problems.append("input manifest content sha mismatch")
    inp_p = p2 / "input_release_v1/full_universe_input_manifest.json"
    inp = json.loads(inp_p.read_text(encoding="utf-8"))
    side = (p2 / "input_release_v1/full_universe_input_manifest.json.sha256").read_text(encoding="utf-8").split()[0]
    checks["input_manifest_file_sha256"] = sha256_file(inp_p)
    if inp["content_sha256"] != S.P2_INPUT_CONTENT_SHA256 or side not in (checks["input_manifest_file_sha256"],
                                                                         inp["content_sha256"]):
        problems.append("input manifest sha / sidecar mismatch")
    ind = json.loads((p2 / "independent_audit_v1/independent_verification_report.json").read_text(encoding="utf-8"))
    checks["phase2_independent_audit"] = {"verdict": ind["verdict"], "problems": len(ind["problems"]),
                                          "symbols_checked": ind["symbols_checked"]}
    if ind["verdict"] != "PASS" or ind["problems"] or ind["simulation_manifest_sha256"] != S.P2_SIM_MANIFEST_SHA256:
        problems.append("Phase 2 independent audit is not PASS for the accepted manifest")
    cost = json.loads((p2 / "manifests_v1/cost_config.json").read_text(encoding="utf-8"))
    if cost["cost_profile_sha256"] != S.COST_PROFILE_SHA256:
        problems.append("cost profile sha changed")
    reg = load_registry(repo)
    checks["registry_sha256"] = reg["registry_sha256"]
    checks["registry_quarantined"] = len(reg["quarantined_candidate_ids"])
    c1 = json.loads((repo / S.P2C1_FINAL_AUDIT / "candidate_quality_restrictions.v1.json").read_text(encoding="utf-8"))
    c1 = c1.get("registry", c1)                  # final_audit_v1 wraps the registry with provenance
    QR.validate_registry(c1)
    if S.JNJ_QUARANTINED_ID not in c1["quarantined_candidate_ids"]:
        problems.append("JNJ not quarantined in the Cohort 1 registry")
    for name, sha in S.COHORT1_FROZEN.items():
        if sha256_file(repo / S.P2C1_FINAL_AUDIT / name) != sha:
            problems.append(f"Cohort 1 frozen artifact changed: {name}")
    checks["cohort1_frozen_verified"] = len(S.COHORT1_FROZEN)
    checks["problems"] = problems
    if problems:
        raise SourceIntegrityError("; ".join(problems))
    return checks


def load_registry(repo: Path = S.REPO) -> Dict[str, Any]:
    reg = json.loads((repo / S.P2_DIR / "primary_simulation_v1/candidate_quality_restrictions.json").read_text("utf-8"))
    QR.validate_registry(reg)
    if reg["registry_sha256"] != S.P2_REGISTRY_SHA256:
        raise SourceIntegrityError(f"registry sha {reg['registry_sha256']} != accepted {S.P2_REGISTRY_SHA256}")
    if S.JNJ_QUARANTINED_ID not in reg["quarantined_candidate_ids"]:
        raise SourceIntegrityError("JNJ candidate is not quarantined in the full-universe registry")
    return reg


def load_sources(repo: Path = S.REPO) -> Dict[str, Any]:
    """Development candidates / outcomes, primary ledger, counterfactual ids; holdout as count + id hash only."""
    p2 = repo / S.P2_DIR
    dev_c: Dict[str, Dict[str, Any]] = {}
    holdout_ids: List[str] = []
    for c in read_jsonl_gz(p2 / "candidate_inventory_v1/candidates.jsonl.gz"):
        if c["partition"] == "DEVELOPMENT":
            dev_c[c["candidate_id"]] = c
        else:
            holdout_ids.append(c["candidate_id"])           # partition tag + id only; nothing else is used
    dev_o: Dict[str, Dict[str, Any]] = {}
    holdout_outcome_states: Counter = Counter()
    holdout_value_fields = 0
    for o in read_jsonl_gz(p2 / "primary_simulation_v1/outcomes.jsonl.gz"):
        if o["candidate_id"] in dev_c:
            dev_o[o["candidate_id"]] = o
        else:
            holdout_outcome_states[o["outcome_state"]] += 1
            holdout_value_fields += sum(1 for k in ("net_r", "gross_r", "exit_price") if k in o)
    trades = read_jsonl_gz(p2 / "primary_simulation_v1/trade_ledger.jsonl.gz")
    cf_ids = sorted({r["candidate_id"] for r in read_jsonl_gz(p2 / "counterfactual_v1/counterfactual_outcomes.jsonl.gz")})
    elig = json.loads((repo / "local_market_data/phase1_closure_v1/universe_eligibility_v3/instrument_eligibility_v3.json")
                      .read_text(encoding="utf-8"))
    return {"dev_candidates": dev_c, "dev_outcomes": dev_o, "trades": trades, "counterfactual_ids": cf_ids,
            "holdout": {"policy": S.HOLDOUT_POLICY, "candidates": len(holdout_ids),
                        "candidate_ids_sha256": hashlib.sha256(",".join(sorted(holdout_ids)).encode()).hexdigest(),
                        "outcome_states": dict(holdout_outcome_states), "outcome_value_fields_present": holdout_value_fields},
            "training_universe": sorted(elig["training_universe"]),
            "unsupported_ca": {s: v for s, v in (_restrictions(repo)).items()}}


def _restrictions(repo: Path) -> Dict[str, Any]:
    d = json.loads((repo / S.P2_DIR / "input_release_v1/data_quality_restrictions.json").read_text(encoding="utf-8"))
    return d.get("instrument_and_interval_restrictions", {})


# ============================================================================================ labels
def _D(x: Any) -> Decimal:
    return Decimal(str(x))


def verify_trade_arithmetic(t: Mapping[str, Any]) -> List[str]:
    """Recompute per-share PnL, cost and R values from prices (exact Decimal)."""
    probs: List[str] = []
    tol = Decimal(S.R_TOLERANCE)
    with localcontext() as ctx:
        ctx.prec = 120
        sign = Decimal(1) if t["side"] == "long" else Decimal(-1)
        e, x, risk = _D(t["entry_price"]), _D(t["exit_price"]), _D(t["risk_per_share"])
        gross_ps = (x - e) * sign
        cost_ps = (e + x) * Decimal(S.COST_RATE_PER_FILL_SIDE_TOTAL)
        if gross_ps != _D(t["gross_pnl_per_share"]):
            probs.append("gross_pnl_per_share")
        if cost_ps != _D(t["total_cost_per_share"]):
            probs.append("total_cost_per_share")
        if _D(t["commission_per_share"]) != 0 or _D(t["other_fees_per_share"]) != 0:
            probs.append("commission/fees not zero")
        if risk <= 0 or risk != abs(e - _D(t["stop_loss"])):
            probs.append("risk_per_share")
        else:
            if abs(gross_ps / risk - _D(t["gross_r"])) > tol:
                probs.append("gross_r")
            if abs(cost_ps / risk - _D(t["cost_r"])) > tol:
                probs.append("cost_r")
            if abs((gross_ps - cost_ps) / risk - _D(t["net_r"])) > tol:
                probs.append("net_r")
            if abs(_D(t["gross_r"]) - _D(t["cost_r"]) - _D(t["net_r"])) > tol * 3:
                probs.append("net_r != gross_r - cost_r")
    return probs


def verify_timing(t: Mapping[str, Any]) -> List[str]:
    d, en, ex, la = (ts(t[k]) for k in ("decision_ts_utc", "entry_ts_utc", "exit_ts_utc", "label_available_ts_utc"))
    probs = []
    if not d <= en:
        probs.append("decision after entry")
    if not en < ex:
        probs.append("entry not before exit")
    if not ex <= la:
        probs.append("label available before exit")
    if not la < ts(S.HOLDOUT_START_UTC):
        probs.append("label available inside holdout")
    return probs


def binary_label(net_r: Any) -> int:
    """Contract v6_binary_meta_label_net_r_v1.0.0: TAKE (1) iff cost-adjusted net_R > 0, SKIP (0) iff net_R <= 0."""
    return 1 if _D(net_r) > 0 else 0


def trade_id(t: Mapping[str, Any]) -> str:
    """Deterministic primary trade id (the Phase 2 ledger has one trade per candidate and no id field)."""
    return hashlib.sha256(f"{t['simulator_version']}|primary|{t['candidate_id']}|{t['entry_bar']}".encode()).hexdigest()[:32]


def fold_tag(decision_ts: str, windows: Sequence[Mapping[str, str]]) -> str:
    d = ts(decision_ts)
    for w in windows:
        if ts(w["test_start"]) <= d < ts(w["test_end"]):
            return f"TEST_FOLD_{w['fold_index']}"
    if d < ts(windows[0]["test_start"]):
        return "PRE_FIRST_TEST"
    return "AFTER_LAST_TEST"


def build_label_dataset(src: Mapping[str, Any], reg: Mapping[str, Any], windows: Sequence[Mapping[str, str]],
                        source_manifest_sha256: str) -> Dict[str, Any]:
    """Rows (one per eligible resolved primary trade) + per-trade exclusion records + reconciliation."""
    cands, outs = src["dev_candidates"], src["dev_outcomes"]
    cf = set(src["counterfactual_ids"])
    universe = set(src["training_universe"])
    rows: List[Dict[str, Any]] = []
    excluded: List[Dict[str, Any]] = []
    seen: set = set()
    for t in sorted(src["trades"], key=lambda r: (r["decision_ts_utc"], r["candidate_id"])):
        cid = t["candidate_id"]
        reasons: List[str] = []
        c = cands.get(cid)
        if cid in seen:
            reasons.append("DUPLICATE_TRADE")
        seen.add(cid)
        if c is None:
            reasons.append("NOT_A_DEVELOPMENT_CANDIDATE")
        if t.get("source") != S.PRIMARY_SOURCE:
            reasons.append("NOT_PRIMARY_SOURCE")
        if cid in cf:
            reasons.append("COUNTERFACTUAL_OVERLAP")
        if ts(t["decision_ts_utc"]) >= ts(S.HOLDOUT_START_UTC):
            reasons.append("HOLDOUT_SEALED")
        if t["symbol"] not in universe:
            reasons.append("NOT_IN_ELIGIBILITY_V3_TRAINING_UNIVERSE")
        if t.get("simulator_version") != S.SIMULATOR_VERSION:
            reasons.append("SIMULATOR_VERSION_MISMATCH")
        o = outs.get(cid)
        if o is None or o["outcome_state"] != t["outcome_state"]:
            reasons.append("OUTCOME_RECORD_MISMATCH")
        if not QR.ml_training_eligible(cid, reg):
            reasons.append("QUALITY_RESTRICTED_QUARANTINED_INPUT_WINDOW")
        if c is not None and c.get("unsupported_ca_in_window"):
            reasons.append("CORPORATE_ACTION_RESTRICTED_WINDOW")
        if t["outcome_state"] not in S.RESOLVED_STATES:
            reasons.append(f"UNLABELED_OUTCOME_{t['outcome_state']}")
        arith = verify_trade_arithmetic(t)
        if arith:
            reasons.append("NET_R_UNVERIFIED:" + ",".join(arith))
        timing = verify_timing(t)
        if timing:
            reasons.append("TIMING_INVALID:" + ",".join(timing))
        if reasons:
            excluded.append({"candidate_id": cid, "symbol": t["symbol"], "decision_ts_utc": t["decision_ts_utc"],
                             "outcome_state": t["outcome_state"], "reasons": reasons, "primary_reason": reasons[0]})
            continue
        rows.append({
            "candidate_id": cid, "trade_id": trade_id(t), "symbol": t["symbol"], "exchange": c["exchange"],
            "decision_timestamp": t["decision_ts_utc"], "entry_timestamp": t["entry_ts_utc"],
            "exit_timestamp": t["exit_ts_utc"], "label_available_timestamp": t["label_available_ts_utc"],
            "trading_date": t["trading_date"], "year": int(t["trading_date"][:4]),
            "source_dataset_release_id": S.P2_INPUT_RELEASE_ID, "source_manifest_sha256": source_manifest_sha256,
            "scanner_version": S.SCANNER_VERSION, "simulator_version": t["simulator_version"],
            "execution_contract_version": S.EXECUTION_CONTRACT_VERSION,
            "quality_eligibility_status": _quality_status(cid, reg), "fold_id": fold_tag(t["decision_ts_utc"], windows),
            "label_contract_version": S.LABEL_CONTRACT_VERSION, "meta_label": binary_label(t["net_r"]),
            "gross_R": t["gross_r"], "total_cost_R": t["cost_r"], "net_R": t["net_r"], "spread_cost_R": t["spread_cost_r"],
            "slippage_cost_R": t["slippage_cost_r"], "exit_reason": t["exit_reason"], "outcome_state": t["outcome_state"],
            "side": t["side"], "feature_snapshot_sha256": c["feature_snapshot_sha256"],
            "input_snapshot_sha256": c["input_snapshot_sha256"], "entry_bar": t["entry_bar"], "exit_bar": t["exit_bar"],
        })
    QR.assert_training_eligible([r["candidate_id"] for r in rows], reg)   # the approved gate, fail closed
    take = sum(r["meta_label"] for r in rows)
    recon = {
        "primary_development_trades": len(src["trades"]),
        "labelled_rows": len(rows), "take": take, "skip": len(rows) - take, "unlabeled_excluded": len(excluded),
        "identity_holds": len(src["trades"]) == take + (len(rows) - take) + len(excluded),
        "excluded_by_primary_reason": dict(Counter(e["primary_reason"] for e in excluded)),
        "excluded_by_any_reason": dict(Counter(r for e in excluded for r in e["reasons"])),
    }
    return {"rows": rows, "excluded": excluded, "reconciliation": recon}


def _quality_status(cid: str, reg: Mapping[str, Any]) -> str:
    for r in reg["records"]:
        if r["candidate_id"] == cid:
            return r["restriction_state"]
    return QR.COMPLETE


# ============================================================================================ features
def _f(x: Any) -> float:
    if x is None or x == "":
        return math.nan
    return float(x)


def _minutes(later: str, earlier: Optional[str]) -> float:
    if not earlier:
        return math.nan
    return (ts(later) - ts(earlier)).total_seconds() / 60.0


def extract_features(c: Mapping[str, Any]) -> Dict[str, float]:
    """Decision-time features from ONE scanner candidate record (no ledger, no outcome, no executable entry)."""
    fs = c["feature_snapshot"]
    e, sl, tp = _f(c["proposed_entry"]), _f(c["stop_loss"]), _f(c["take_profit"])
    risk = abs(e - sl)
    rc = fs.get("raw_counts") or {}
    d_ny = ts(c["decision_ts_utc"]).astimezone(NY)
    fam = S.PATTERN_FAMILIES.get(fs.get("pattern_type"), "UNKNOWN")
    lg = math.log1p
    return {
        "log_signal_rr": lg(_f(fs.get("rr"))),
        "log_risk_bps": lg(risk / e * 1e4) if e else math.nan,
        "log_reward_bps": lg(abs(tp - e) / e * 1e4) if e else math.nan,
        "log_est_cost_in_risk": lg(e * 2 * 0.0002 / risk) if risk > 0 else math.nan,
        "pools_active": _f(fs.get("pools_active")),
        "pools_total": _f(fs.get("pools_total")),
        "raw_patterns": _f(rc.get("raw_patterns")),
        "raw_sweeps": _f(rc.get("raw_sweeps")),
        "setup_sweeps": _f(rc.get("setup_sweeps")),
        "log_minutes_since_sweep": lg(max(_minutes(c["decision_ts_utc"], fs.get("sweep_at")), 0.0)),
        "log_minutes_since_pattern": lg(max(_minutes(c["decision_ts_utc"], fs.get("pattern_at")), 0.0)),
        "log_sweep_range_bps": lg(max((_f(fs.get("sweep_high")) - _f(fs.get("sweep_low"))) / e * 1e4, 0.0)) if e else math.nan,
        "minutes_since_open_et": float(d_ny.hour * 60 + d_ny.minute - (9 * 60 + 30)),
        "is_long": 1.0 if c["side"] == "long" else 0.0,
        "pattern_family_hammer": 1.0 if fam == "HAMMER" else 0.0,
        "pattern_family_doji": 1.0 if fam == "DOJI" else 0.0,
        "pattern_family_star": 1.0 if fam == "STAR" else 0.0,
    }


def leakage_audit_candidate(c: Mapping[str, Any]) -> List[str]:
    """Decision-time checks on the record the features come from."""
    probs: List[str] = []
    d = ts(c["decision_ts_utc"])
    fs = c["feature_snapshot"]
    if sha256_json(fs) != c["feature_snapshot_sha256"]:
        probs.append("feature_snapshot_sha256 mismatch")
    for k in ("sweep_at", "pattern_at"):
        if fs.get(k) and ts(fs[k]) > d:
            probs.append(f"{k} after decision")
    if ts(c["decision_bar_start_utc"]) >= d:
        probs.append("decision bar does not close at the decision timestamp")
    src5 = c.get("source_5m") or {}
    db = src5.get("decision_bar", "")
    if not db.endswith(c["decision_bar_start_utc"]):
        probs.append("source window does not end at the decision bar")
    rows = int(src5.get("window_rows") or 0)
    # scanner_v6 visibility contract (Phase 2 spec scanner_window): previous 4 regular sessions + the current one,
    # i.e. at most 5 sessions x 78 regular 5m bars, ending at the decision bar
    if rows <= 0 or rows > MAX_VISIBLE_ROWS or int(src5.get("window_sessions") or 0) > MAX_VISIBLE_SESSIONS:
        probs.append("visible window out of the 5-session scanner contract")
    for p in c.get("pools_snapshot_active") or []:
        if int(p["formed_index"]) > rows - 1:
            probs.append("pool formed after the decision bar")
            break
    if fs.get("pattern_type") not in S.PATTERN_FAMILIES:
        probs.append(f"unknown pattern_type {fs.get('pattern_type')}")
    return probs


def feature_name_audit(names: Iterable[str]) -> List[str]:
    return [n for n in names for tok in S.PROHIBITED_FEATURE_TOKENS if tok in n.lower()]

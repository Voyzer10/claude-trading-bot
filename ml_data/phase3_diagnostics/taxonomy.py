"""Stage B: taxonomy of the ACTUAL V6 scanner, built from its source files (read-only).

Every concept carries a status and code evidence: the file, its SHA-256 and literal marker strings that must be present
in that file when the taxonomy is built (a missing marker raises, so the table cannot drift from the code). Concepts the
scanner does not compute are NOT_IMPLEMENTED (stub module) or NOT_CAPTURED (no code and no snapshot field); any measure
of them in this study is a new RETROSPECTIVE calculation, labelled as such.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence

from . import spec as S

IMPLEMENTED = "IMPLEMENTED"
NOT_IMPLEMENTED = "NOT_IMPLEMENTED"
NOT_CAPTURED = "NOT_CAPTURED"
EXECUTION_RULE = "EXECUTION_RULE (phase2 simulator, not the scanner)"

# (concept, status, file, markers, definition, snapshot fields, retrospective measure in this study)
CONCEPTS: Sequence[Dict[str, Any]] = (
    {"concept": "SWING", "status": IMPLEMENTED, "file": "scanner_v6/structure/swings.py",
     "markers": ["L = 2, R = 2", "strict comparison", 'PROFILE_ID = "fixed-window-strict"'],
     "definition": "fixed L2/R2 window, strict pivot; confirmed at i + R; equal levels unresolved (not swings)",
     "snapshot_fields": ["choch_id / bos_id / target_pool embed swing ids 'swing:<kind>:<window index>:...'"],
     "retrospective": None},
    {"concept": "BOS", "status": IMPLEMENTED, "file": "scanner_v6/structure/bos.py",
     "markers": ["BOS-001", "a candle CLOSE strictly beyond the reference price", "A wick alone is never a BOS"],
     "definition": "close strictly beyond the LATEST confirmed swing of that kind; one BOS per reference swing; "
                   "swings usable from confirmation + 1",
     "snapshot_fields": ["feature_snapshot.bos_id = bos:<direction>:<broken swing id>"],
     "retrospective": "bos_ref_age_bars (decision window index - broken swing index)"},
    {"concept": "CHOCH", "status": IMPLEMENTED, "file": "scanner_v6/structure/choch.py",
     "markers": ["A6     CHoCH = a candle CLOSE beyond the protected swing", "TRANSITION", "REVERSAL_CONFIRMING"],
     "definition": "close beyond the protected swing against the established structure (HH+HL / LH+LL); state -> "
                   "TRANSITION; a LATER BOS in the CHoCH direction (role REVERSAL_CONFIRMING) confirms the reversal",
     "snapshot_fields": ["feature_snapshot.choch_id = choch:<direction>:<protected swing id>"],
     "retrospective": "choch_ref_age_bars; the CHoCH / BOS event candles themselves are NOT_CAPTURED in the snapshot"},
    {"concept": "BOS_ROLE_GATE", "status": IMPLEMENTED, "file": "scanner_v6/structure/choch.py",
     "markers": ["SETUP_ELIGIBLE_BOS_ROLES = (REVERSAL_CONFIRMING,)"],
     "definition": "only a REVERSAL_CONFIRMING BOS may start a setup; continuation BOS never does",
     "snapshot_fields": [], "retrospective": None},
    {"concept": "LIQUIDITY_POOL", "status": IMPLEMENTED, "file": "scanner_v6/liquidity/liquidity_pools.py",
     "markers": ["every confirmed L2/R2 swing creates exactly one pool", "no expiry by elapsed time"],
     "definition": "one pool per confirmed swing at its exact wick extreme (BSL above / SSL below); ACTIVE -> SWEPT -> "
                   "TAKEN; no zones, no equal-level clusters, no major/minor",
     "snapshot_fields": ["pools_snapshot_active", "feature_snapshot.pools_active / pools_total"],
     "retrospective": "target pool age, stop-side pool distance"},
    {"concept": "LIQUIDITY_SWEEP", "status": IMPLEMENTED, "file": "scanner_v6/liquidity/sweep.py",
     "markers": ["high > P, close <= P -> sweep", "low < P, close >= P   -> sweep"],
     "definition": "wick beyond an ACTIVE pool with the close back at or inside it (close beyond = TAKEN, not a sweep)",
     "snapshot_fields": ["feature_snapshot.sweep_at / sweep_low / sweep_high", "raw_counts.raw_sweeps"],
     "retrospective": "sweep_range_atr; sweep PENETRATION depth beyond the swept pool is NOT_CAPTURED (the swept pool "
                      "id / price is not in the snapshot)"},
    {"concept": "SETUP_SWEEP_LINK", "status": IMPLEMENTED, "file": "scanner_v6/liquidity/setup_sweep.py",
     "markers": ["bullish reversal-confirming BOS -> BUY -> SSL sweep", "strictly after the BOS candle"],
     "definition": "after a reversal-confirming BOS, the first eligible opposite-side sweep group on a later candle "
                   "starts the setup; one pending candidate per BOS",
     "snapshot_fields": ["raw_counts.setup_sweeps"], "retrospective": None},
    {"concept": "RECLAIM", "status": NOT_IMPLEMENTED, "file": "scanner_v6/liquidity/reclaim.py",
     "markers": ["NOT IMPLEMENTED."],
     "definition": "stub module; the sweep rule already requires the close back inside the pool on the sweep candle",
     "snapshot_fields": [],
     "retrospective": "reclaim_atr (Phase 3.1): (decision close - sweep low) / ATR (long); ~ stop distance by "
                      "construction (stop = sweep extreme - 2 ticks)"},
    {"concept": "CANDLE_PATTERN", "status": IMPLEMENTED, "file": "scanner_v6/entry/candlesticks.py",
     "markers": ["PATTERN_TYPES = (CLASSIC_DOJI", "the 10 canonical families"],
     "definition": "10 families (doji x4, hammer/hanging man, inverted hammer, shooting star, engulfing, morning / "
                   "evening star); bias must match the setup side",
     "snapshot_fields": ["feature_snapshot.pattern_id / pattern_type / pattern_at", "raw_counts.raw_patterns"],
     "retrospective": "pattern_family grouping (phase3.spec PATTERN_FAMILIES)"},
    {"concept": "PATTERN_CONFIRMATION", "status": IMPLEMENTED, "file": "scanner_v6/entry/confirmation.py",
     "markers": ["SWEEP_WINDOW = 5", "CONFIRMATION_WINDOW = 3", "bullish: close > pattern_high + eps"],
     "definition": "pattern wholly inside the 5 candles after the sweep; confirmed by a close beyond the pattern range "
                   "within the next 3 candles; the decision is the confirmation candle close",
     "snapshot_fields": ["decision_ts_utc (confirmation close)"], "retrospective": "minutes_since_sweep"},
    {"concept": "STRUCTURAL_STOP", "status": IMPLEMENTED, "file": "scanner_v6/exit/stop_loss.py",
     "markers": ["BUY SL = SSL sweep candle low - buffer"],
     "definition": "sweep candle extreme -/+ sl_buffer_ticks (bridge default 2)",
     "snapshot_fields": ["stop_loss"], "retrospective": "stop_atr, log_risk_bps"},
    {"concept": "POOL_TARGET", "status": IMPLEMENTED, "file": "scanner_v6/exit/targets.py",
     "markers": ["nearest eligible ACTIVE", "a farther pool is never tried"],
     "definition": "nearest ACTIVE opposing pool beyond the entry, minus tp_offset_ticks (1); no R-multiple fallback",
     "snapshot_fields": ["target_pool", "target_pool_price", "take_profit", "feature_snapshot.rr"],
     "retrospective": "rr buckets"},
    {"concept": "MIN_RR_AT_ENTRY", "status": EXECUTION_RULE, "file": "scanner_v6_bridge.py",
     "markers": ["min_rr: float = 1.0"],
     "definition": "candidate rejected when R:R at the executable entry is below 1.0 (RR_BELOW_MIN_AT_ENTRY)",
     "snapshot_fields": ["outcome_reason"], "retrospective": "counterfactual_diagnostics (separate)"},
    {"concept": "DISPLACEMENT", "status": NOT_CAPTURED, "file": None, "markers": [],
     "definition": "no displacement / impulse rule exists in scanner_v6",
     "snapshot_fields": [],
     "retrospective": "displacement_atr_6, decision_body_frac, compression_12_atr, efficiency_ratio_24 (Phase 3.1 "
                      "decision-time window calculations)"},
    {"concept": "FAIR_VALUE_GAP", "status": NOT_IMPLEMENTED, "file": "scanner_v6/fvg/__init__.py",
     "markers": ["NOT IMPLEMENTED."], "definition": "stub package", "snapshot_fields": [],
     "retrospective": None},
    {"concept": "ORDER_BLOCK", "status": NOT_IMPLEMENTED, "file": "scanner_v6/order_blocks/__init__.py",
     "markers": ["NOT IMPLEMENTED."], "definition": "stub package", "snapshot_fields": [],
     "retrospective": None},
    {"concept": "HIGHER_TIMEFRAME_CONTEXT", "status": NOT_CAPTURED, "file": None, "markers": [],
     "definition": "the scanner runs on 5m bars only; candidate fields context_15m / context_1h = "
                   "NOT_USED_BY_SCANNER_V6",
     "snapshot_fields": ["context_15m", "context_1h"],
     "retrospective": "htf15_ret_atr_signed, htf1h_ret_atr_signed, trend_slope_atr_78_signed (completed buckets only)"},
    {"concept": "VOLUME_CONFIRMATION", "status": NOT_CAPTURED, "file": None, "markers": [],
     "definition": "volume is validated as data (>= 0) but never used by a rule", "snapshot_fields": [],
     "retrospective": None},
    {"concept": "SESSION_TIME_FILTER", "status": EXECUTION_RULE, "file": None, "markers": [],
     "definition": "the scanner has no time-of-day rule; the simulator rejects entries at/after the 15:55 ET flat "
                   "time and forces flat at 15:55", "snapshot_fields": ["decision_ts_utc"],
     "retrospective": "session_phase grouping"},
    {"concept": "PREMIUM_DISCOUNT_EQUILIBRIUM", "status": NOT_CAPTURED, "file": None, "markers": [],
     "definition": "no premium / discount rule", "snapshot_fields": [], "retrospective": None},
    {"concept": "EQUAL_HIGHS_LOWS_CLUSTER", "status": NOT_IMPLEMENTED, "file": "scanner_v6/structure/swings.py",
     "markers": ["equal-level clusters are not approved"], "definition": "equal levels are unresolved diagnostics",
     "snapshot_fields": [], "retrospective": None},
)

SETUP_TYPES = {"v6_smc_long": "BUY: bullish CHoCH -> bullish reversal-confirming BOS -> SSL sweep -> bullish pattern "
                              "-> confirmation; SL below sweep low; TP nearest ACTIVE BSL",
               "v6_smc_short": "SELL: mirror image (BSL sweep, bearish pattern, TP nearest ACTIVE SSL)"}


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def build(repo: Path = S.REPO) -> Dict[str, Any]:
    from ..phase2.scanner_replay import scanner_code_fingerprint

    fp = scanner_code_fingerprint(repo)
    if fp != S.SCANNER_FINGERPRINT:
        raise RuntimeError(f"scanner fingerprint {fp} != accepted {S.SCANNER_FINGERPRINT}")
    rows = []
    for c in CONCEPTS:
        ev: Dict[str, Any] = {"file": c["file"], "file_sha256": None, "markers_verified": []}
        if c["file"]:
            p = repo / c["file"]
            text = p.read_text("utf-8")
            ev["file_sha256"] = _sha(p)
            for m in c["markers"]:
                if m not in text:
                    raise RuntimeError(f"taxonomy marker missing in {c['file']}: {m!r}")
                ev["markers_verified"].append(m)
        rows.append({k: c[k] for k in ("concept", "status", "definition", "snapshot_fields", "retrospective")}
                    | {"evidence": ev})
    absent = _absence_scan(repo)
    return {"study_id": S.STUDY_ID, "scanner_fingerprint": fp, "setup_types": SETUP_TYPES,
            "pattern_families": _pattern_families(), "concepts": rows, "absence_scan": absent,
            "status_counts": {s: sum(1 for r in rows if r["status"] == s)
                              for s in sorted({r["status"] for r in rows})}}


def _pattern_families() -> Dict[str, str]:
    from ..phase3.spec import PATTERN_FAMILIES

    return dict(sorted(PATTERN_FAMILIES.items()))


def _absence_scan(repo: Path) -> Dict[str, Any]:
    """Code search proving the NOT_CAPTURED concepts have no rule in scanner_v6 (identifiers only, docstrings aside)."""
    pats = {"DISPLACEMENT": r"\bdisplacement\b", "HIGHER_TIMEFRAME_CONTEXT": r"\b(htf|higher_timeframe|resample)\b",
            "PREMIUM_DISCOUNT_EQUILIBRIUM": r"\b(premium|discount|equilibrium)\b"}
    out: Dict[str, Any] = {}
    files = sorted((repo / "scanner_v6").rglob("*.py")) + [repo / "scanner_v6_bridge.py"]
    for name, pat in pats.items():
        rx = re.compile(pat, re.I)
        hits = []
        for p in files:
            for i, line in enumerate(p.read_text("utf-8").splitlines(), 1):
                code = line.split("#", 1)[0]
                if rx.search(code) and not code.strip().startswith(('"', "'")):
                    hits.append(f"{p.relative_to(repo).as_posix()}:{i}")
        out[name] = {"pattern": pat, "code_hits": hits}
    return out


def logic_inventory(repo: Path = S.REPO) -> Dict[str, Any]:
    from ..phase2.scanner_replay import scanner_code_fingerprint

    files = sorted((repo / "scanner_v6").rglob("*.py")) + [repo / "scanner_v6_bridge.py"]
    inv = []
    for p in files:
        text = p.read_text("utf-8")
        rel = p.relative_to(repo).as_posix()
        inv.append({"file": rel, "sha256": _sha(p), "lines": text.count("\n"),
                    "not_implemented_stub": text.strip().endswith("NOT IMPLEMENTED.\n\"\"\"") or
                    ("NOT IMPLEMENTED." in text and text.count("\n") < 8),
                    "rule_ids": sorted(set(re.findall(r"\b(?:BOS|CK|LQ|SW|CS|OQ|SR|MD|UQ-C|D|A|G)-?\d+(?:\.\d+)?\b",
                                                      text)))[:60]})
    return {"study_id": S.STUDY_ID, "scanner_fingerprint": scanner_code_fingerprint(repo),
            "fingerprint_rule": "sha256 over sorted scanner_v6/**/*.py + scanner_v6_bridge.py (relative path NUL bytes)",
            "files": inv, "modified_by_this_study": False}


def render_md(t: Mapping[str, Any]) -> str:
    L = ["# V6 scanner signal taxonomy (from code)", "", f"Scanner fingerprint `{t['scanner_fingerprint']}`", "",
         "## Setup types", ""] + [f"- `{k}`: {v}" for k, v in t["setup_types"].items()]
    L += ["", "## Concepts", "", "| concept | status | definition | retrospective measure in Phase 3.3 |",
          "|---|---|---|---|"]
    for r in t["concepts"]:
        L.append(f"| {r['concept']} | {r['status']} | {r['definition']} | {r['retrospective'] or '—'} |")
    L += ["", "## Absence scan (identifiers in scanner code)", ""]
    L += [f"- {k}: {len(v['code_hits'])} code hits" for k, v in t["absence_scan"].items()]
    L += ["", "NOT_IMPLEMENTED = stub module; NOT_CAPTURED = no rule and no snapshot field. Any measure of those "
          "concepts in this study is a new retrospective calculation from decision-time bars and never a scanner "
          "rule.", ""]
    return "\n".join(L)

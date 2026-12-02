"""Phase 1 Task 2: intended-universe approval and per-instrument eligibility (offline, no network).

Membership and eligibility are separate decisions:

* The INTENDED universe (93 common/ADR equities + 2 ETF benchmarks; SQ excluded) is approved as membership. Approval
  never makes an instrument usable.
* Each instrument carries independent state fields:
    - identity:   VERIFIED_IDENTITY | PENDING_EVIDENCE | EXCLUDED
    - data:       VERIFIED_DATA | PENDING_EVIDENCE        (VERIFIED_DATA only from a verified canonical-v2 release input)
    - adjustment: ADJUSTMENT_ELIGIBLE | ADJUSTMENT_RESTRICTED | PENDING_EVIDENCE
    - training:   TRAINING_ELIGIBLE only if identity is VERIFIED_IDENTITY *and* data is VERIFIED_DATA; else NOT_ELIGIBLE
  plus the listing-start policy (ACTIVE_AT_BOUNDARY, or LISTED_AFTER_BOUNDARY with no bar expected before the first
  SIP session on/after the 12(b) registration).

Nothing here fabricates history: instruments listed after 2020-01-01 start at their real first session.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

UTC = timezone.utc
ELIGIBILITY_VERSION = "phase1-eligibility-v1"
IDENTITY_STATES = ("VERIFIED_IDENTITY", "PENDING_EVIDENCE", "EXCLUDED")
DATA_STATES = ("VERIFIED_DATA", "PENDING_EVIDENCE")
ADJUSTMENT_STATES = ("ADJUSTMENT_ELIGIBLE", "ADJUSTMENT_RESTRICTED", "PENDING_EVIDENCE")


class EligibilityError(ValueError):
    pass


def _sha(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()


def instrument_state(*, symbol: str, instrument_id: str, asset_type: str, identity: Mapping[str, Any],
                     data_verified: bool, data_note: str, adjustment: Mapping[str, Any]) -> Dict[str, Any]:
    ident = "VERIFIED_IDENTITY" if identity["status"] == "VERIFIED" else "PENDING_EVIDENCE"
    data = "VERIFIED_DATA" if data_verified else "PENDING_EVIDENCE"
    adj = adjustment["state"]
    if adj not in ADJUSTMENT_STATES:
        raise EligibilityError(f"{symbol}: unknown adjustment state {adj!r}")
    train = ident == "VERIFIED_IDENTITY" and data == "VERIFIED_DATA"
    reasons: List[str] = []
    if ident != "VERIFIED_IDENTITY":
        reasons += [f"identity: {r}" for r in (identity.get("pending") or identity.get("failed") or ["not verified"])]
    if data != "VERIFIED_DATA":
        reasons.append(f"data: {data_note}")
    return {"symbol": symbol, "instrument_id": instrument_id, "asset_type": asset_type,
            "identity_state": ident, "data_state": data, "adjustment_state": adj,
            "adjustment_detail": adjustment.get("detail"),
            "training_state": "TRAINING_ELIGIBLE" if train else "NOT_ELIGIBLE",
            "raw_series_training_eligible": train,
            "adjusted_series_training_eligible": train and adj == "ADJUSTMENT_ELIGIBLE",
            "listing": identity.get("listing") or {"basis": "ACTIVE_AT_BOUNDARY"},
            "reasons_not_eligible": reasons}


def build(*, master_v4_dir: Path, equity_draft: Path, etf_draft: Path, data_verified: Mapping[str, str],
          adjustment: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    """Approve intended membership and compute eligibility. ``data_verified``: symbol -> canonical-v2 evidence ref for
    instruments whose data passed verification (empty until Task 4); ``adjustment``: symbol -> {state, detail}."""
    from .security_master import load_security_master_artifacts

    man = json.loads((master_v4_dir / "security_master_v4_manifest.json").read_text(encoding="utf-8"))
    for rel, h in man["files"].items():
        if hashlib.sha256((master_v4_dir / rel).read_bytes()).hexdigest() != h:
            raise EligibilityError(f"security_master_v4 file hash mismatch: {rel}")
    master = load_security_master_artifacts(str(master_v4_dir / "equity_master"), verify_hashes=True)
    adj = json.loads((master_v4_dir / "identity_adjudication_v4.json").read_text(encoding="utf-8"))
    etf_reg = {r["symbol"]: r for r in json.loads((master_v4_dir / "etf_benchmark_registry.json").read_text(encoding="utf-8"))["records"]}
    eq = json.loads(equity_draft.read_text(encoding="utf-8"))
    et = json.loads(etf_draft.read_text(encoding="utf-8"))
    by_id = master.securities
    problems = []
    if eq["member_count"] != 93 or et["member_count"] != 2:
        problems.append("intended universe is not 93 + 2")
    excl = {e["symbol"] for e in eq.get("candidate_exclusions", [])}
    states: List[Dict[str, Any]] = []
    for m in eq["members"]:
        s = by_id.get(m["instrument_id"])
        if s is None:
            problems.append(f"{m['symbol']}: not in security_master_v4")
            continue
        if s.current_ticker != m["symbol"]:
            problems.append(f"{m['symbol']}: ticker mismatch with master ({s.current_ticker})")
        a = adj["equities_53"].get(m["symbol"]) or {"status": "VERIFIED" if s.source_verified else "UNVERIFIED",
                                                  "listing": {"basis": "ACTIVE_AT_BOUNDARY"}}
        if s.source_verified != (a["status"] == "VERIFIED"):
            problems.append(f"{m['symbol']}: master verification flag disagrees with adjudication")
        states.append(instrument_state(symbol=m["symbol"], instrument_id=m["instrument_id"], asset_type="EQUITY", identity=a,
                                       data_verified=m["symbol"] in data_verified,
                                       data_note=data_verified.get(m["symbol"], "canonical v2 dataset not yet verified"),
                                       adjustment=adjustment.get(m["symbol"], {"state": "PENDING_EVIDENCE",
                                                                              "detail": "corporate-action evidence not yet verified"})))
    for m in et["members"]:
        r = etf_reg.get(m["symbol"])
        if r is None:
            problems.append(f"{m['symbol']}: not in the ETF registry")
            continue
        a = adj["etfs"][m["symbol"]]
        states.append(instrument_state(symbol=m["symbol"], instrument_id=m["instrument_id"], asset_type="ETF", identity=a,
                                       data_verified=m["symbol"] in data_verified,
                                       data_note=data_verified.get(m["symbol"], "historical bars not yet retrieved"),
                                       adjustment=adjustment.get(m["symbol"], {"state": "PENDING_EVIDENCE",
                                                                              "detail": "corporate-action evidence not yet verified"})))
    syms = [x["symbol"] for x in states]
    if len(states) != 95 or len(set(syms)) != 95 or excl & set(syms):
        problems.append(f"universe reconciliation failed: {len(states)} records, excluded present {sorted(excl & set(syms))}")
    if problems:
        raise EligibilityError("; ".join(problems))
    from collections import Counter

    counts = {f: dict(Counter(x[f] for x in states)) for f in ("identity_state", "data_state", "adjustment_state", "training_state")}
    return {"eligibility_version": ELIGIBILITY_VERSION, "generated_at_utc": datetime.now(UTC).isoformat(),
            "security_master": {"version": man["master_version"], "manifest_sha256":
                                hashlib.sha256((master_v4_dir / "security_master_v4_manifest.json").read_bytes()).hexdigest(),
                                "equity_master_content_sha256": man["equity_master_content_sha256"]},
            "intended_universe": {"status": "APPROVED_INTENDED_MEMBERSHIP", "equities": 93, "etfs": 2, "total": 95,
                                  "equity_universe_id": eq["universe_id"], "etf_universe_id": et["universe_id"],
                                  "equity_members_sha256": _sha(eq["members"]), "etf_members_sha256": _sha(et["members"]),
                                  "excluded": eq.get("candidate_exclusions", []),
                                  "note": "membership approval only; usability is decided per instrument below"},
            "training_universe": sorted(x["symbol"] for x in states if x["training_state"] == "TRAINING_ELIGIBLE"),
            "counts": counts, "instruments": sorted(states, key=lambda x: (x["asset_type"], x["symbol"]))}


def write(out_dir: Path, result: Mapping[str, Any]) -> Dict[str, str]:
    if out_dir.exists() and any(out_dir.iterdir()):
        raise FileExistsError(f"{out_dir} already holds files")
    out_dir.mkdir(parents=True)
    data = json.dumps(result, indent=2, sort_keys=True, default=str) + "\n"
    (out_dir / "instrument_eligibility.json").write_text(data, encoding="utf-8")
    return {"instrument_eligibility.json": hashlib.sha256(data.encode("utf-8")).hexdigest()}


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="Intended-universe approval + per-instrument eligibility (offline)")
    ap.add_argument("--master-v4-dir", required=True)
    ap.add_argument("--universe-dir", required=True, help="dir with the two draft universe contract manifests")
    ap.add_argument("--data-verified", default=None, help="JSON {symbol: evidence ref} of canonical-v2 verified data")
    ap.add_argument("--adjustment", default=None, help="JSON {symbol: {state, detail}}")
    ap.add_argument("--output-dir", required=True)
    a = ap.parse_args(argv)
    dv = json.loads(Path(a.data_verified).read_text(encoding="utf-8")) if a.data_verified else {}
    ad = json.loads(Path(a.adjustment).read_text(encoding="utf-8")) if a.adjustment else {}
    u = Path(a.universe_dir)
    res = build(master_v4_dir=Path(a.master_v4_dir), equity_draft=u / "us_core_common_adr_v1.draft.json",
                etf_draft=u / "us_etf_benchmarks_v1.draft.json", data_verified=dv, adjustment=ad)
    print(json.dumps({"hashes": write(Path(a.output_dir), res), "counts": res["counts"],
                      "training_universe": len(res["training_universe"])}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

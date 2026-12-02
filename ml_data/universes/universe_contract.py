"""Approved final-universe contract (Phase 1 decision 3): 93 common/ADR equities + 2 ETF benchmarks, kept separate.

Splits the 95-member candidate manifest into two DRAFT manifests. They are marked APPROVED only by
``approve_after_identity`` once every member's identity adjudication is VERIFIED; nothing here downloads data or edits the
security master.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

CONTRACT_VERSION = "phase1-universe-contract-v1"
EQUITY_UNIVERSE_ID = "us_core_common_adr_v1"
ETF_UNIVERSE_ID = "us_etf_benchmarks_v1"
ETF_BENCHMARKS = ("QQQ", "SPY")
EQUITY_POLICY = {"instrument_type": "common_adr", "historical_membership": "point_in_time", "market_data_feed": "sip",
                 "eligible_security_types": ["COMMON_STOCK", "ADR"], "dcg_scope": "main_stock_dcg"}
ETF_POLICY = {"instrument_type": "ETF", "historical_membership": "point_in_time", "market_data_feed": "sip",
              "eligible_security_types": ["ETF"], "dcg_scope": "benchmark_only_not_in_stock_eligibility",
              "data_partition": "etf_benchmarks"}


class UniverseContractError(ValueError):
    pass


def _sha(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def split_candidate_universe(candidate: Mapping[str, Any], master_types: Mapping[str, str]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """(equity manifest, ETF manifest) as DRAFTs. ``master_types``: instrument_id -> security type from the master."""
    members = list(candidate["members"])
    ids = [m["instrument_id"] for m in members]
    syms = [m["symbol"] for m in members]
    problems: List[str] = []
    if len(set(ids)) != len(ids):
        problems.append(f"duplicate instrument ids: {[k for k, n in Counter(ids).items() if n > 1]}")
    if len(set(syms)) != len(syms):
        problems.append(f"duplicate symbols: {[k for k, n in Counter(syms).items() if n > 1]}")
    etfs = [m for m in members if m["symbol"] in ETF_BENCHMARKS]
    equities = [m for m in members if m["symbol"] not in ETF_BENCHMARKS]
    for m in etfs:
        if str(m.get("asset_type")).upper() != "ETF":
            problems.append(f"{m['symbol']}: benchmark not typed ETF in the candidate manifest")
        if m["instrument_id"] in master_types:
            problems.append(f"{m['symbol']}: ETF present in the common-stock security master")
    for m in equities:
        t = master_types.get(m["instrument_id"])
        if t not in EQUITY_POLICY["eligible_security_types"]:
            problems.append(f"{m['symbol']}: security type {t!r} not in {EQUITY_POLICY['eligible_security_types']}")
        if str(m.get("asset_type")).upper() != "EQUITY":
            problems.append(f"{m['symbol']}: candidate asset_type {m.get('asset_type')!r}")
    if len(equities) != 93 or len(etfs) != 2:
        problems.append(f"expected 93 equities + 2 ETFs, found {len(equities)} + {len(etfs)}")
    if problems:
        raise UniverseContractError("; ".join(problems))
    base = {"contract_version": CONTRACT_VERSION, "status": "DRAFT_PENDING_IDENTITY_VERIFICATION",
            "source_candidate_universe": {"universe_id": candidate.get("universe_id"),
                                          "universe_version": candidate.get("universe_version"),
                                          "universe_sha256": candidate.get("universe_sha256"),
                                          "content_sha256": _sha(candidate)},
            "candidate_exclusions": candidate.get("exclusions", [])}
    eq = {**base, "universe_id": EQUITY_UNIVERSE_ID, "policy": EQUITY_POLICY, "member_count": len(equities),
          "members": sorted(equities, key=lambda m: m["symbol"])}
    et = {**base, "universe_id": ETF_UNIVERSE_ID, "policy": ETF_POLICY, "member_count": len(etfs),
          "members": sorted(etfs, key=lambda m: m["symbol"])}
    if {m["instrument_id"] for m in equities} & {m["instrument_id"] for m in etfs}:
        raise UniverseContractError("equity and ETF universes overlap")
    return eq, et


def approve_after_identity(manifest: Mapping[str, Any], adjudication: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    """APPROVED only if every member has a VERIFIED identity adjudication; otherwise raises with the failing members."""
    bad = [m["symbol"] for m in manifest["members"] if (adjudication.get(m["symbol"]) or {}).get("status") != "VERIFIED"]
    if bad:
        raise UniverseContractError(f"{len(bad)} members without VERIFIED identity: {bad[:20]}")
    return {**manifest, "status": "APPROVED",
            "identity_adjudication_sha256": _sha({m["symbol"]: adjudication[m["symbol"]] for m in manifest["members"]})}


def build_draft_manifests(*, candidate_path: Path, security_master_dir: Path, output_dir: Path) -> Dict[str, str]:
    from .security_master import load_security_master_artifacts

    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError(f"{output_dir} already holds files")
    cand = json.loads(candidate_path.read_text(encoding="utf-8"))
    master = load_security_master_artifacts(str(security_master_dir), verify_hashes=True)
    types = {iid: str(getattr(s.security_type, "value", s.security_type)) for iid, s in master.securities.items()}
    eq, et = split_candidate_universe(cand, types)
    output_dir.mkdir(parents=True, exist_ok=True)
    out = {}
    for name, obj in (("us_core_common_adr_v1.draft.json", eq), ("us_etf_benchmarks_v1.draft.json", et)):
        data = json.dumps(obj, indent=2, sort_keys=True) + "\n"
        (output_dir / name).write_text(data, encoding="utf-8")
        out[name] = hashlib.sha256(data.encode("utf-8")).hexdigest()
    return out

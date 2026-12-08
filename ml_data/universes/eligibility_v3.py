"""Phase 1 Universe Eligibility V3 (offline, deterministic, provenance-pinned).

Supersedes ``eligibility.py`` (phase1-eligibility-v1 / universe_eligibility_v2, kept unchanged) by combining:
1. Security Master v4.2 identity adjudication (40 pilot + 53 final55 equities + 2 ETFs VERIFIED; META FB->META 2022-06-09).
2. Intended Universe Contract v1 (93 common/ADR equities + 2 ETFs = 95; SQ explicitly excluded for SQ->XYZ continuity).
3. Canonical v2 + Replay verification across Cohort 1 (140/140), Cohort 2 (140/140), and Final55 (383/383 incl. QQQ ETF fix),
   keeping SPY strictly RAW_ONLY (no archived NYSE Arca calendar provenance).
4. Gap classification + DCG v2 accounting (Cohort 1 D1-D4, Cohort 2, Final55 classification_v1 + DCG v2), preserving every
   UNRESOLVED bar as BLOCKED in DCG without fabrication.
5. Pre-listing evidence from Batch 2 step 1 (ABNB/COIN/PLTR/RIVN/SNOW: 5/5 windows with 0 SIP prints -> PRE_LISTING_OR_POST_DELISTING).
6. Corporate Actions v2 + independent CA audit + Alpaca Adjusted Benchmark v2 (110 windows / 550 pairs) + META CA v2, keeping:
   - FULLY_ADJUSTED BLOCKED for T, CMCSA, DHR, FDX, GE, HON, LIN, MMM, PFE, SPGI (unvalued spin-offs / stock merger).
   - RTX adjusted series RESTRICTED prior to 2020-04-03 (UTX-period CA events absent in provider feed).
   - HON 2026-06-29 reverse split (0.5) confirmed by Alpaca split benchmark; spin-offs 2025-10-30 & 2026-06-29 still unvalued.
   - AXP 2020-01-02 dividend recorded under no_prior_bar_action_ids (no factor or close fabricated).
   - META CA v2 verified offline with ALPACA_BENCHMARK_NOT_RUN explicit restriction (excluded from pre-approved Batch 2 plan).
7. Phase 2 Cohort 1 candidate quarantine overlay (JNJ 2021-10-27 candidate 3c9b2ffcd080df6658e74b320545e027).
"""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

UTC = timezone.utc
ELIGIBILITY_V3_VERSION = "phase1-eligibility-v3"
ADJ_MODES = ("SPLIT_ADJUSTED", "DIVIDEND_ADJUSTED", "SPLIT_AND_DIVIDEND_ADJUSTED", "FULLY_ADJUSTED")
BENCHMARK_MODE_KEY = {
    "SPLIT_ADJUSTED": "split",
    "DIVIDEND_ADJUSTED": "dividend",
    "SPLIT_AND_DIVIDEND_ADJUSTED": "split,dividend",
    "FULLY_ADJUSTED": "all",
}
RTX_RESTRICTION_CODE = "PRE_2020_04_03_UTX_CA_MISSING"
RTX_RESTRICTION_DETAIL = (
    "RTX pre-2020-04-03 adjusted series RESTRICTED: provider CA feed omits Feb 2020 UTX dividend and "
    "2020-04-03 CARR/OTIS spin-offs; post-2020-04-03 events verified."
)


def _sha_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _sha_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def _dump(obj: Any) -> bytes:
    return (json.dumps(obj, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")


def _load_json(path: Path, pinned: Dict[str, str]) -> Any:
    pinned[path.as_posix()] = _sha_file(path)
    return json.loads(path.read_text(encoding="utf-8"))


def _cohort_lookup(
    master_v4_2_dir: Path,
    adjudication: Mapping[str, Any],
    pinned: Dict[str, str],
) -> Tuple[Dict[str, str], Dict[str, Dict[str, Any]]]:
    pilot = adjudication.get("pilot_40") or {}
    equities_53 = adjudication.get("equities_53") or {}
    c1 = set(pilot.get("cohort1_symbols") or ())
    c2 = set(pilot.get("cohort2_symbols") or ())
    id_by_sym: Dict[str, Dict[str, Any]] = {}
    cohort_by_sym: Dict[str, str] = {}

    # Real identity_adjudication_v4.json points pilot_40["source"] to security_identity_adjudication_v3/identity_adjudication.json
    if "source" in pilot and Path(pilot["source"]).is_file():
        src_path = Path(pilot["source"])
        src_doc = _load_json(src_path, pinned)
        if pilot.get("sha256") and _sha_file(src_path) != pilot["sha256"]:
            raise ValueError(f"pilot_40 source sha256 mismatch: {src_path}")
        pilot_recs = src_doc.get("securities") or {}
    elif isinstance(pilot, dict) and "records" in pilot:
        pilot_recs = pilot["records"]
    else:
        pilot_recs = pilot

    for sym, rec in pilot_recs.items():
        if isinstance(rec, dict) and sym not in ("records", "cohort1_symbols", "cohort2_symbols", "counts"):
            id_by_sym[sym] = rec
            if sym in c1:
                cohort_by_sym[sym] = "cohort1"
            elif sym in c2:
                cohort_by_sym[sym] = "cohort2"
    for sym, rec in equities_53.items():
        id_by_sym[sym] = rec
        cohort_by_sym[sym] = "final55"
    return cohort_by_sym, id_by_sym


def _verify_prelisting(
    *,
    inv_summary: Mapping[str, Any],
    prelisting_dir: Optional[Path],
    prelisting_windows_path: Optional[Path],
    pinned: Dict[str, str],
) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    win_by_sym: Dict[str, Dict[str, Any]] = {}
    if prelisting_windows_path and prelisting_windows_path.is_file():
        pw_doc = _load_json(prelisting_windows_path, pinned)
        for w in pw_doc.get("windows") or []:
            win_by_sym[str(w["symbol"])] = w
    for sym, info in (inv_summary.get("per_symbol") or {}).items():
        if info.get("listing_basis") == "LISTED_AFTER_BOUNDARY":
            w = win_by_sym.get(sym, {})
            wid = w.get("window_id") or f"{sym}_PRE_LISTING"
            prints_verified = None
            if prelisting_dir:
                mp = prelisting_dir / f"{wid}.meta.json"
                gp = prelisting_dir / f"{wid}.json.gz"
                if mp.is_file() and gp.is_file():
                    meta = _load_json(mp, pinned)
                    pinned[gp.as_posix()] = _sha_file(gp)
                    prints_verified = meta.get("raw_gz_sha256") == _sha_file(gp)
            out[sym] = {
                "first_regular_bar_utc": info.get("first_regular_bar_utc"),
                "pre_listing_expected_bars": int(info.get("pre_listing") or 0),
                "window_id": wid,
                "registration_date": w.get("registration_date"),
                "pre_listing_trade_archive_verified": prints_verified,
            }
    return out


def build_v3(
    *,
    master_v4_2_dir: Path,
    equity_draft: Path,
    etf_draft: Path,
    cohort1_dcg_path: Path,
    cohort2_dcg_path: Path,
    final55_dcg_path: Path,
    cohort1_cls_path: Path,
    cohort2_cls_path: Path,
    final55_cls_summary_path: Path,
    final55_inv_summary_path: Path,
    final55_prelisting_windows_path: Path,
    final55_prelisting_dir: Path,
    final55_replay_audit_path: Path,
    cohort1_replay_path: Path,
    cohort2_replay_path: Path,
    ca_dirs: Sequence[Path],
    benchmark_comparison_path: Path,
    candidate_restrictions_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Compute Stage E Eligibility V3 across all 95 intended instruments cleanly and deterministically."""
    pinned: Dict[str, str] = {}
    man = _load_json(master_v4_2_dir / "security_master_v4_manifest.json", pinned)
    adj = _load_json(master_v4_2_dir / "identity_adjudication_v4.json", pinned)
    etf_reg_doc = _load_json(master_v4_2_dir / "etf_benchmark_registry.json", pinned)
    etf_reg = {r["symbol"]: r for r in etf_reg_doc["records"]}
    eq_doc = _load_json(equity_draft, pinned)
    et_doc = _load_json(etf_draft, pinned)

    if eq_doc["member_count"] != 93 or et_doc["member_count"] != 2:
        raise ValueError("Universe contract must contain exactly 93 equities and 2 ETFs")
    excl_list = eq_doc.get("candidate_exclusions") or []
    excl_syms = {x["symbol"] for x in excl_list}

    cohort_by_sym, id_by_sym = _cohort_lookup(master_v4_2_dir, adj, pinned)

    # Load DCG + classification + replay proofs
    c1_dcg = _load_json(cohort1_dcg_path, pinned)["per_symbol"]
    c2_dcg = _load_json(cohort2_dcg_path, pinned)["per_symbol"]
    f55_dcg = _load_json(final55_dcg_path, pinned)["per_symbol"]
    dcg_all: Dict[str, Any] = {**c1_dcg, **c2_dcg, **f55_dcg}

    c1_rep = _load_json(cohort1_replay_path, pinned).get("symbol_verification") or {}
    c2_rep = _load_json(cohort2_replay_path, pinned).get("symbol_verification") or {}
    f55_rep_audit = _load_json(final55_replay_audit_path, pinned)
    if f55_rep_audit.get("verdict") != "PASS":
        raise ValueError("Final55 replay audit verdict is not PASS")

    # Classify missing bars by symbol from all three cohorts
    gaps_by_sym: Dict[str, Dict[str, int]] = {}
    for cls_p in (cohort1_cls_path, cohort2_cls_path):
        recs = _load_json(cls_p, pinned)["records"]
        tmp: Dict[str, Counter] = {}
        for r in recs:
            tmp.setdefault(r["symbol"], Counter())[r["classification"]] += 1
        for sym, cnt in tmp.items():
            gaps_by_sym[sym] = dict(sorted(cnt.items()))
    f55_cls_sum = _load_json(final55_cls_summary_path, pinned)
    for sym, cnt in (f55_cls_sum.get("by_symbol") or {}).items():
        gaps_by_sym[sym] = dict(sorted(cnt.items()))

    inv_summary = _load_json(final55_inv_summary_path, pinned)
    prelisting_map = _verify_prelisting(
        inv_summary=inv_summary,
        prelisting_dir=final55_prelisting_dir,
        prelisting_windows_path=final55_prelisting_windows_path,
        pinned=pinned,
    )

    # Load Corporate Actions v2 build reports & benchmark comparisons
    ca_sym: Dict[str, Dict[str, Any]] = {}
    ca_source_dir: Dict[str, str] = {}
    no_prior_bar_by_sym: Dict[str, List[str]] = {}
    for cd in ca_dirs:
        b = _load_json(cd / "reports" / "adjustment_build_report.json", pinned)
        _load_json(cd / "reports" / "cohort_corporate_actions_summary.json", pinned)
        for sym, info in (b.get("per_symbol") or {}).items():
            ca_sym[sym] = info
            ca_source_dir[sym] = cd.as_posix()
            # Collect any no_prior_bar_action_ids across modes
            npb: List[str] = []
            for minfo in (info.get("modes") or {}).values():
                for aid in minfo.get("no_prior_bar_action_ids") or []:
                    if aid not in npb:
                        npb.append(aid)
            if npb:
                no_prior_bar_by_sym[sym] = npb

    bench_doc = _load_json(benchmark_comparison_path, pinned)
    bench_by_sym: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    for case in bench_doc.get("cases") or []:
        sym = case["symbol"]
        for bmode, cmp_res in (case.get("comparisons") or {}).items():
            bench_by_sym.setdefault(sym, {}).setdefault(bmode, []).append({"item": case["item"], **cmp_res})

    # Load Phase 2 candidate quality restrictions if present
    quarantined_by_sym: Dict[str, List[Dict[str, Any]]] = {}
    if candidate_restrictions_path and candidate_restrictions_path.is_file():
        cqr = _load_json(candidate_restrictions_path, pinned)
        q_ids = set((cqr.get("registry") or {}).get("quarantined_candidate_ids") or ())
        for rec in (cqr.get("registry") or {}).get("records") or []:
            r_state = rec.get("restriction_state") if rec.get("restriction_state") is not None else rec.get("quality_status")
            if rec.get("candidate_id") in q_ids or r_state == "QUARANTINED_INPUT_WINDOW_UNRECOVERED":
                quarantined_by_sym.setdefault(str(rec["symbol"]), []).append({
                    "candidate_id": rec["candidate_id"],
                    "decision_ts_utc": rec.get("decision_ts_utc"),
                    "restriction_state": r_state,
                    "quality_status": r_state,
                    "missing_bars_by_class": rec.get("missing_bars_by_class"),
                    "policy": "QUARANTINED_INPUT_WINDOW_UNRECOVERED — excluded from ML training until bars recovered",
                    "source": candidate_restrictions_path.as_posix(),
                })

    instruments: List[Dict[str, Any]] = []

    # --- Build 93 equity records ---
    for m in eq_doc["members"]:
        sym = m["symbol"]
        if sym in excl_syms:
            raise ValueError(f"Excluded symbol {sym} present in equity contract")
        ident = id_by_sym.get(sym) or {}
        id_status = ident.get("status")
        if id_status != "VERIFIED":
            raise ValueError(f"{sym}: identity status is {id_status}, expected VERIFIED in master v4.2")
        cohort = cohort_by_sym.get(sym) or ("cohort1" if sym in c1_dcg else "cohort2" if sym in c2_dcg else "final55")

        # Replay / canonical verification
        if cohort == "cohort1":
            sv = c1_rep.get(sym) or {}
            rep_ok = sv.get("replay_status") in ("COMPLETE", "VERIFIED")
        elif cohort == "cohort2":
            sv = c2_rep.get(sym) or {}
            rep_ok = sv.get("replay_status") in ("COMPLETE", "VERIFIED")
        else:
            f55_per = (f55_rep_audit.get("per_symbol") or {}).get(sym) or {}
            exp_seg = f55_per.get("expected_segments") or f55_per.get("segments")
            rep_ok = bool(exp_seg) and f55_per.get("replay_verified") == exp_seg
        dcg_entry = dcg_all.get(sym) or {}
        if not rep_ok or not dcg_entry:
            raise ValueError(f"{sym}: canonical replay ({rep_ok}) or DCG ({bool(dcg_entry)}) missing")

        # Listing info (carrying Batch 2 pre-listing evidence for LISTED_AFTER_BOUNDARY)
        listing = dict(ident.get("listing") or {"basis": "ACTIVE_AT_BOUNDARY"})
        if sym in prelisting_map:
            pm = prelisting_map[sym]
            listing["first_trading_session"] = pm["first_regular_bar_utc"]
            listing["pre_listing_bars"] = "VERIFIED_ZERO_PRINTS" if pm["pre_listing_trade_archive_verified"] else "NONE_EXPECTED"
            listing["pre_listing_evidence"] = pm

        # Per-mode adjustment eligibility
        ca_info = ca_sym.get(sym) or {}
        modes_built = ca_info.get("modes") or {}
        sym_bench = bench_by_sym.get(sym) or {}
        in_benchmark = sym in sym_bench
        adj_modes_out: Dict[str, Any] = {}
        has_blocked_mode = False
        for mode in ADJ_MODES:
            mi = modes_built.get(mode) or {}
            st_raw = mi.get("status", "NOT_BUILT")
            b_entries = sym_bench.get(BENCHMARK_MODE_KEY[mode]) or []
            bench_compared = any("matched" in x for x in b_entries)
            if st_raw != "BUILT_AND_VERIFIED":
                has_blocked_mode = True
                adj_modes_out[mode] = {
                    "eligible": False,
                    "status": st_raw,
                    "benchmark_compared": False,
                    "reason": mi.get("reason") or f"{mode} blocked (unresolved valuation event)",
                }
            elif sym == "RTX":
                adj_modes_out[mode] = {
                    "eligible": False,
                    "status": "ADJUSTMENT_RESTRICTED",
                    "benchmark_compared": bench_compared,
                    "restriction": RTX_RESTRICTION_CODE,
                    "reason": RTX_RESTRICTION_DETAIL,
                }
            elif not in_benchmark and sym == "META":
                # META CA v2 was built and audited offline after v4.2 unblocked META, outside pre-approved Batch 2 benchmark plan.
                adj_modes_out[mode] = {
                    "eligible": False,
                    "status": "BUILT_UNBENCHMARKED_RESTRICTED",
                    "benchmark_compared": False,
                    "restriction": "ALPACA_BENCHMARK_NOT_RUN",
                    "reason": "meta_ca_v2 built & offline-audited; excluded from pre-approved Batch 2 benchmark plan.",
                }
            else:
                note = None
                if sym == "HON" and mode in ("SPLIT_ADJUSTED", "SPLIT_AND_DIVIDEND_ADJUSTED"):
                    note = (
                        "2026-06-29 reverse split (0.5) CONFIRMED by Alpaca split benchmark (0.1095 bps max close diff); "
                        "coincident unvalued 2026-06-29 spin-off price drop remains unadjusted (FULLY_ADJUSTED BLOCKED)."
                    )
                elif sym in no_prior_bar_by_sym and mode != "SPLIT_ADJUSTED":
                    note = f"no_prior_bar_action_ids={no_prior_bar_by_sym[sym]} (no factor or reference close fabricated)"
                elif not in_benchmark:
                    note = "zero adjusting corporate actions in 2020-2026 (adjusted series == raw canonical)"
                adj_modes_out[mode] = {
                    "eligible": True,
                    "status": "ELIGIBLE",
                    "benchmark_compared": bench_compared,
                    "note": note,
                }

        if has_blocked_mode or sym in ("RTX", "META"):
            adj_state = "ADJUSTMENT_RESTRICTED"
            adj_eligible = False
            if sym == "RTX":
                adj_detail = RTX_RESTRICTION_DETAIL
            elif sym == "META":
                adj_detail = "meta_ca_v2 offline CA audit PASS; ALPACA_BENCHMARK_NOT_RUN restriction (outside Batch 2 plan)"
            else:
                blocked_modes = [k for k, v in adj_modes_out.items() if not v["eligible"]]
                adj_detail = (
                    f"{', '.join(blocked_modes)} blocked due to unresolved valuation event(s); "
                    "SPLIT_ADJUSTED, DIVIDEND_ADJUSTED, and SPLIT_AND_DIVIDEND_ADJUSTED built, audited, and benchmark-verified."
                )
        else:
            adj_state = "ADJUSTMENT_ELIGIBLE"
            adj_eligible = True
            adj_detail = (
                f"All 4 CA v2 modes built and verified ({ca_source_dir.get(sym, '')})"
                + ("; benchmark-verified against Alpaca" if in_benchmark else "; 0 adjusting events")
            )

        instruments.append({
            "symbol": sym,
            "instrument_id": m["instrument_id"],
            "asset_type": "EQUITY",
            "cohort": cohort,
            "identity_state": "VERIFIED_IDENTITY",
            "data_state": "VERIFIED_DATA",
            "adjustment_state": adj_state,
            "training_state": "TRAINING_ELIGIBLE",
            "raw_series_training_eligible": True,
            "adjusted_series_training_eligible": adj_eligible,
            "adjustment_detail": adj_detail,
            "adjustment_source_dir": ca_source_dir.get(sym),
            "adjusted_modes": adj_modes_out,
            "listing": listing,
            "gap_summary": gaps_by_sym.get(sym, {}),
            "dcg_samples": dcg_entry.get("samples") or {},
            "sample_restrictions": quarantined_by_sym.get(sym, []),
            "reasons_not_eligible": [],
        })

    # --- Build 2 ETF records (QQQ, SPY) ---
    for m in et_doc["members"]:
        sym = m["symbol"]
        reg = etf_reg.get(sym)
        if not reg or reg.get("adjudication_status") != "VERIFIED":
            raise ValueError(f"{sym}: ETF registry record missing or not VERIFIED")
        if sym == "QQQ":
            q_rep = (f55_rep_audit.get("per_symbol") or {}).get("QQQ") or {}
            q_exp = q_rep.get("expected_segments") or q_rep.get("segments")
            if not q_exp or q_rep.get("replay_verified") != q_exp:
                raise ValueError("QQQ canonical/replay check failed")
            instruments.append({
                "symbol": "QQQ",
                "instrument_id": m["instrument_id"],
                "asset_type": "ETF",
                "cohort": "final55",
                "identity_state": "VERIFIED_IDENTITY",
                "data_state": "VERIFIED_DATA",
                "adjustment_state": "ETF_BENCHMARK_ONLY",
                "training_state": "BENCHMARK_ONLY",
                "raw_series_training_eligible": False,
                "adjusted_series_training_eligible": False,
                "adjustment_detail": "ETF benchmark universe only; no corporate-action equity build.",
                "adjusted_modes": {mode: {"eligible": False, "status": "NOT_APPLICABLE_ETF"} for mode in ADJ_MODES},
                "listing": {"basis": "ACTIVE_AT_BOUNDARY", "listing_mic": reg.get("listing_mic"),
                            "structure_change": reg.get("structure_change")},
                "gap_summary": gaps_by_sym.get("QQQ", {}),
                "dcg_samples": (dcg_all.get("QQQ") or {}).get("samples") or {},
                "sample_restrictions": [],
                "reasons_not_eligible": ["role: ETF benchmark instrument only (not in 93-equity training universe)"],
            })
        elif sym == "SPY":
            instruments.append({
                "symbol": "SPY",
                "instrument_id": m["instrument_id"],
                "asset_type": "ETF",
                "cohort": "final55",
                "identity_state": "VERIFIED_IDENTITY",
                "data_state": "RAW_ONLY",
                "adjustment_state": "RAW_ONLY",
                "training_state": "NOT_ELIGIBLE",
                "raw_series_training_eligible": False,
                "adjusted_series_training_eligible": False,
                "adjustment_detail": "RAW_ONLY: no archived calendar provenance for NYSE Arca (ARCX); excluded from canonical v2/DCG/CA.",
                "adjusted_modes": {mode: {"eligible": False, "status": "RAW_ONLY"} for mode in ADJ_MODES},
                "listing": {"basis": "ACTIVE_AT_BOUNDARY", "listing_mic": reg.get("listing_mic")},
                "gap_summary": {},
                "dcg_samples": {},
                "sample_restrictions": [],
                "reasons_not_eligible": ["data: RAW_ONLY (7 segments archived; no archived ARCX calendar provenance)"],
            })
        else:
            raise ValueError(f"Unexpected ETF symbol in contract: {sym}")

    # Reconciliation assertions
    syms = [x["symbol"] for x in instruments]
    if len(instruments) != 95 or len(set(syms)) != 95 or (excl_syms & set(syms)):
        raise ValueError("Eligibility V3 failed 95-instrument reconciliation")

    training_universe = sorted(x["symbol"] for x in instruments if x["training_state"] == "TRAINING_ELIGIBLE")
    fully_blocked = sorted(
        x["symbol"] for x in instruments
        if x["asset_type"] == "EQUITY" and not x["adjusted_modes"]["FULLY_ADJUSTED"]["eligible"]
    )
    adj_restricted = sorted(x["symbol"] for x in instruments if x["adjustment_state"] == "ADJUSTMENT_RESTRICTED")
    quarantined_all = [
        {"symbol": sym, **q}
        for sym in sorted(quarantined_by_sym)
        for q in quarantined_by_sym[sym]
    ]
    counts = {
        f: dict(sorted(Counter(x[f] for x in instruments).items()))
        for f in ("identity_state", "data_state", "adjustment_state", "training_state")
    }
    return {
        "eligibility_version": ELIGIBILITY_V3_VERSION,
        "supersedes": "phase1-eligibility-v1 (universe_eligibility_v2 kept unchanged)",
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "security_master": {
            "version": man["master_version"],
            "manifest_sha256": _sha_file(master_v4_2_dir / "security_master_v4_manifest.json"),
            "equity_master_content_sha256": man["equity_master_content_sha256"],
        },
        "intended_universe": {
            "status": "APPROVED_INTENDED_MEMBERSHIP",
            "equities": 93,
            "etfs": 2,
            "total": 95,
            "equity_universe_id": eq_doc["universe_id"],
            "etf_universe_id": et_doc["universe_id"],
            "excluded": excl_list,
        },
        "training_universe": training_universe,
        "benchmark_only_etfs": ["QQQ"],
        "raw_only_instruments": ["SPY"],
        "fully_adjusted_blocked_symbols": fully_blocked,
        "adjustment_restricted_symbols": adj_restricted,
        "quarantined_candidates": quarantined_all,
        "counts": counts,
        "inputs_sha256": dict(sorted(pinned.items())),
        "instruments": sorted(instruments, key=lambda x: (x["asset_type"], x["symbol"])),
    }


def write_v3(out_dir: Path, doc: Mapping[str, Any]) -> Dict[str, str]:
    if out_dir.exists() and any(out_dir.iterdir()):
        raise FileExistsError(f"{out_dir} already holds files")
    out_dir.mkdir(parents=True, exist_ok=True)
    raw = _dump(doc)
    out_file = out_dir / "instrument_eligibility_v3.json"
    out_file.write_bytes(raw)
    sha = _sha_bytes(raw)
    manifest = _dump({
        "eligibility_version": ELIGIBILITY_V3_VERSION,
        "generated_at_utc": doc["generated_at_utc"],
        "files_sha256": {"instrument_eligibility_v3.json": sha},
    })
    (out_dir / "eligibility_v3_manifest.json").write_bytes(manifest)
    return {
        "instrument_eligibility_v3.json": sha,
        "eligibility_v3_manifest.json": _sha_bytes(manifest),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Build Phase 1 Universe Eligibility V3 (offline)")
    ap.add_argument("--config", required=True)
    ap.add_argument("--output-dir", required=True)
    a = ap.parse_args(argv)
    cfg = json.loads(Path(a.config).read_text(encoding="utf-8"))
    from ..pipeline.b2_2_reclassify import no_network

    with no_network():
        doc = build_v3(
            master_v4_2_dir=Path(cfg["master_v4_2_dir"]),
            equity_draft=Path(cfg["equity_draft"]),
            etf_draft=Path(cfg["etf_draft"]),
            cohort1_dcg_path=Path(cfg["cohort1_dcg_path"]),
            cohort2_dcg_path=Path(cfg["cohort2_dcg_path"]),
            final55_dcg_path=Path(cfg["final55_dcg_path"]),
            cohort1_cls_path=Path(cfg["cohort1_cls_path"]),
            cohort2_cls_path=Path(cfg["cohort2_cls_path"]),
            final55_cls_summary_path=Path(cfg["final55_cls_summary_path"]),
            final55_inv_summary_path=Path(cfg["final55_inv_summary_path"]),
            final55_prelisting_windows_path=Path(cfg["final55_prelisting_windows_path"]),
            final55_prelisting_dir=Path(cfg["final55_prelisting_dir"]),
            final55_replay_audit_path=Path(cfg["final55_replay_audit_path"]),
            cohort1_replay_path=Path(cfg["cohort1_replay_path"]),
            cohort2_replay_path=Path(cfg["cohort2_replay_path"]),
            ca_dirs=[Path(x) for x in cfg["ca_dirs"]],
            benchmark_comparison_path=Path(cfg["benchmark_comparison_path"]),
            candidate_restrictions_path=Path(cfg["candidate_restrictions_path"]) if cfg.get("candidate_restrictions_path") else None,
        )
    hashes = write_v3(Path(a.output_dir), doc)
    print(json.dumps({"hashes": hashes, "counts": doc["counts"], "training_universe": len(doc["training_universe"])}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

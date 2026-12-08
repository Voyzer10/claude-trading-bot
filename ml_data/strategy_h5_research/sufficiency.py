"""Aggregate 2020-2025 development candidate-sufficiency runner for Gate 1 (`workers=1`).

Strictly read-only over Phase 1/Phase 2 frozen manifests:
- Enforces `workers=1`.
- Excludes every 2026+ segment BEFORE opening any Parquet file (`actual_start_utc < 2026-01-01`).
- Filters any boundary timestamp strictly to `trading_date <= 2025-12-31` and `bar.end <= 2026-01-01T00:00:00Z`.
- Never computes tick rounding, stops, entries, outcomes, labels, `N_required`, or `Theta_upper,95`.
- Persists ZERO historical candidate Parquet or candidate JSONL inventories.
"""
from __future__ import annotations

import json
import statistics
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..phase2 import quality_restrictions as QR
from ..phase2.bars import GapIndex, InputIntegrityError, SessionBook, load_regular_bars, sha256_file
from ..phase2.full_universe_input import FULL_UNIVERSE_OUT, INPUT_MANIFEST_VERSION, INPUT_RELEASE_DIR, verify_phase1_preflight
from . import (
    CANDIDATE_SCHEMA_VERSION,
    DEVELOPMENT_CUTOFF_UTC,
    EXTRACTOR_VERSION,
    HoldoutBoundaryViolation,
    PRE_TICK_BOUNDARY_STATUS,
)
from .candidate_builder import STATUS_PRE_TICK_ELIGIBLE, build_symbol_pre_tick_candidates

UTC = timezone.utc
DEFAULT_INPUT_MANIFEST = INPUT_RELEASE_DIR / "full_universe_input_manifest.json"


def _load_verified_dev_manifest(manifest_path: Path = DEFAULT_INPUT_MANIFEST) -> Dict[str, Any]:
    preflight = verify_phase1_preflight()
    doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    content = doc["content"]
    if content.get("manifest_version") != INPUT_MANIFEST_VERSION:
        raise InputIntegrityError(f"unexpected manifest_version {content.get('manifest_version')!r}")
    # Verify content hash via phase2 canonical serialization
    from ..phase2.spec import sha256_json

    if sha256_json(content) != doc["content_sha256"]:
        raise InputIntegrityError("full_universe_input_manifest.json content_sha256 mismatch")
    if len(content.get("symbols") or {}) != 93:
        raise InputIntegrityError(f"expected 93 symbols, got {len(content.get('symbols') or {})}")
    return {
        "manifest_path": manifest_path.as_posix(),
        "manifest_file_sha256": sha256_file(manifest_path),
        "content_sha256": doc["content_sha256"],
        "preflight": preflight,
        "content": content,
    }


def _dev_segments_only(segments: Sequence[Mapping[str, Any]]) -> Tuple[List[Mapping[str, Any]], int]:
    """Select strictly pre-2026 segments (`actual_start_utc < 2026-01-01`); count skipped 2026+ segments."""
    dev: List[Mapping[str, Any]] = []
    skipped_2026 = 0
    for seg in segments:
        start_utc = datetime.fromisoformat(str(seg["actual_start_utc"]))
        if start_utc >= DEVELOPMENT_CUTOFF_UTC:
            skipped_2026 += 1
            continue
        dev.append(seg)
    return dev, skipped_2026


def run_dev_candidate_sufficiency(
    *,
    workers: int = 1,
    manifest_path: Path = DEFAULT_INPUT_MANIFEST,
    symbols: Optional[Sequence[str]] = None,
    compute_snapshot_sha256: bool = True,
    log: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Compute aggregate pre-tick H5 structural candidate-sufficiency counts on 2020-2025 development data.

    Returns aggregate counts and per-year / per-exchange / exclusion / distributional summaries only.
    Zero candidate rows or Parquet inventories are saved.
    """
    if workers != 1:
        raise ValueError(f"Gate 1 requires serial execution (workers=1), got workers={workers}")

    loaded = _load_verified_dev_manifest(manifest_path)
    content = loaded["content"]
    sym_map = content["symbols"]
    target_syms = sorted(sym_map) if symbols is None else list(symbols)

    sessions = SessionBook()
    bounds_cache: Dict[Any, Any] = {}
    cls_cache: Dict[str, List[Dict[str, Any]]] = {}

    tot = Counter()
    excl_counts = Counter()
    prot_counts_all = Counter()
    prot_counts_elig = Counter()
    prot_counts_clean = Counter()
    q_counts_elig = Counter()
    htf_counts_elig = Counter()
    year_counts: Dict[str, Counter] = defaultdict(Counter)
    exch_counts: Dict[str, Counter] = defaultdict(Counter)
    dir_counts_elig = Counter()
    rtx_stats: Dict[str, Any] = {}

    per_sym_elig_counts: List[int] = []
    per_sym_clean_counts: List[int] = []
    per_sym_clean_non_flat_counts: List[int] = []

    max_dev_bar_end: Optional[datetime] = None
    holdout_segments_opened = 0

    for idx, sym in enumerate(target_syms, 1):
        sinfo = sym_map[sym]
        cls_src = str(sinfo["classification_source"])
        if cls_src not in cls_cache:
            cp = Path(cls_src)
            if sha256_file(cp) != sinfo["classification_sha256"]:
                raise InputIntegrityError(f"classification sha256 mismatch for {cls_src}")
            cls_cache[cls_src] = json.loads(cp.read_text(encoding="utf-8"))["records"]
        gaps = GapIndex.from_classification(cls_cache[cls_src], sym)

        dev_segs, skipped_2026 = _dev_segments_only(sinfo["segments"])
        tot["segments_dev_loaded"] += len(dev_segs)
        tot["segments_2026_skipped_unopened"] += skipped_2026

        for seg in dev_segs:
            if datetime.fromisoformat(str(seg["actual_start_utc"])) >= DEVELOPMENT_CUTOFF_UTC:
                holdout_segments_opened += 1
                raise HoldoutBoundaryViolation(f"refused to open 2026+ segment for {sym}")

        bars_raw, _ = load_regular_bars(dev_segs)
        # Filter strictly to REGULAR sessions closing <= 2025-12-31
        bars_dev = [b for b in bars_raw if b.trading_date < date(2026, 1, 1) and b.end < DEVELOPMENT_CUTOFF_UTC]
        if bars_dev:
            last_end = bars_dev[-1].end
            if max_dev_bar_end is None or last_end > max_dev_bar_end:
                max_dev_bar_end = last_end

        split_dates = [date.fromisoformat(d) for d in sinfo["split_ex_dates"]]
        unsup_dates = [date.fromisoformat(d) for d in sinfo["unsupported_ca_dates"]]
        min_clean = (
            date.fromisoformat(str(sinfo["min_clean_window_start_date"]))
            if sinfo.get("min_clean_window_start_date")
            else None
        )

        cands, sstats = build_symbol_pre_tick_candidates(
            sym,
            bars_dev,
            split_dates=split_dates,
            unsupported_ca_dates=unsup_dates,
            min_clean_window_start_date=min_clean,
            sessions=sessions,
            gaps=gaps,
            bounds_cache=bounds_cache,
            allow_holdout=False,
            compute_snapshot_sha256=compute_snapshot_sha256,
        )

        la = sstats["layer_a"]
        tot["symbols_processed"] += 1
        tot["dev_regular_bars"] += len(bars_dev)
        tot["dev_trading_dates"] += la["trading_dates"]
        tot["split_reset_days"] += la["split_reset_days"]
        tot["decision_bars_post_warmup"] += la["decision_bars"]
        tot["raw_continuation_bos_events"] += la["continuation_events"]
        tot["below_min_scan_rows_events"] += la["below_min_scan_rows_events"]

        s_elig = 0
        s_clean = 0
        s_clean_non_flat = 0
        for c in cands:
            yr = str(c.trading_date.year)
            year_counts[yr]["raw_continuation_bos"] += 1
            exch_counts[c.exchange]["raw_continuation_bos"] += 1
            prot_counts_all[c.protected_source] += 1

            if c.candidate_status != STATUS_PRE_TICK_ELIGIBLE:
                excl_counts[str(c.exclusion_reason)] += 1
                year_counts[yr][f"excluded:{c.exclusion_reason}"] += 1
                continue

            tot["pre_tick_structural_eligible"] += 1
            s_elig += 1
            year_counts[yr]["pre_tick_structural_eligible"] += 1
            exch_counts[c.exchange]["pre_tick_structural_eligible"] += 1
            prot_counts_elig[c.protected_source] += 1
            q_counts_elig[c.quality_restriction_state] += 1
            htf_counts_elig[c.htf1h_alignment_status] += 1
            dir_counts_elig[c.direction] += 1

            if c.at_or_after_calendar_flat_cutoff:
                tot["pre_tick_eligible_at_or_after_calendar_flat_cutoff"] += 1
            else:
                tot["pre_tick_eligible_before_calendar_flat_cutoff"] += 1

            if c.raw_close_exact_equal_protected:
                tot["pre_tick_eligible_exact_equal_protected_diagnostic"] += 1

            if c.quality_restriction_state != QR.QUARANTINED:
                tot["pre_tick_clean_eligible"] += 1
                s_clean += 1
                year_counts[yr]["pre_tick_clean_eligible"] += 1
                exch_counts[c.exchange]["pre_tick_clean_eligible"] += 1
                prot_counts_clean[c.protected_source] += 1
                if not c.at_or_after_calendar_flat_cutoff:
                    tot["pre_tick_clean_non_flat_eligible"] += 1
                    s_clean_non_flat += 1
                    year_counts[yr]["pre_tick_clean_non_flat_eligible"] += 1
                    exch_counts[c.exchange]["pre_tick_clean_non_flat_eligible"] += 1
            else:
                tot["pre_tick_eligible_quarantined_window"] += 1

        if sym == "RTX":
            rtx_stats = {
                "min_clean_window_start_date": min_clean.isoformat() if min_clean else None,
                "raw_continuation_bos_events": la["continuation_events"],
                "excluded_pre_2020_04_03": sum(
                    1 for c in cands if c.exclusion_reason == "CA_EVENT_COVERAGE_UNVERIFIED_PRE_2020_04_03"
                ),
                "pre_tick_structural_eligible": s_elig,
                "pre_tick_clean_eligible": s_clean,
                "pre_tick_clean_non_flat_eligible": s_clean_non_flat,
            }

        per_sym_elig_counts.append(s_elig)
        per_sym_clean_counts.append(s_clean)
        per_sym_clean_non_flat_counts.append(s_clean_non_flat)
        if log is not None:
            log(f"[{idx}/{len(target_syms)}] {sym}: bars={len(bars_dev)} raw={la['continuation_events']} elig={s_elig} clean={s_clean}")

    def _dist(vals: Sequence[int]) -> Dict[str, Any]:
        if not vals:
            return {"count": 0}
        s = sorted(vals)
        return {
            "symbols": len(s),
            "min": s[0],
            "p10": s[max(0, int(0.10 * (len(s) - 1)))],
            "median": float(statistics.median(s)),
            "mean": round(sum(s) / len(s), 2),
            "p90": s[min(len(s) - 1, int(0.90 * (len(s) - 1)))],
            "max": s[-1],
            "zero_count_symbols": sum(1 for v in s if v == 0),
        }

    return {
        "gate1_mode": PRE_TICK_BOUNDARY_STATUS,
        "extractor_version": EXTRACTOR_VERSION,
        "candidate_schema_version": CANDIDATE_SCHEMA_VERSION,
        "workers": workers,
        "scope": "DEVELOPMENT_2020_2025_WATCHLIST_93_AGGREGATE_ONLY",
        "historical_candidate_parquet_persisted": False,
        "holdout_2026_plus": {
            "status": "SEALED_UNAVAILABLE_PENDING_LATER_GATE_AUTHORIZATION",
            "holdout_segments_opened": holdout_segments_opened,
            "holdout_segments_skipped": tot["segments_2026_skipped_unopened"],
            "note": (
                "No Layer A/B extraction was executed on >= 2026-01-01 shards in Gate 1. "
                "Existing Phase 2 V6 reversal holdout counts (631) are from a different setup definition and do not represent H5 CONTINUATION candidates."
            ),
        },
        "source_manifest": {
            "path": loaded["manifest_path"],
            "manifest_file_sha256": loaded["manifest_file_sha256"],
            "content_sha256": loaded["content_sha256"],
            "phase1_preflight": loaded["preflight"],
        },
        "max_dev_bar_end_utc": max_dev_bar_end.isoformat() if max_dev_bar_end else None,
        "totals": dict(sorted(tot.items())),
        "exclusions_by_reason": dict(sorted(excl_counts.items())),
        "protected_source_counts": {
            "all_raw_events": dict(sorted(prot_counts_all.items())),
            "pre_tick_structural_eligible": dict(sorted(prot_counts_elig.items())),
            "pre_tick_clean_eligible": dict(sorted(prot_counts_clean.items())),
        },
        "quality_restriction_counts_among_structural_eligible": dict(sorted(q_counts_elig.items())),
        "direction_counts_among_structural_eligible": dict(sorted(dir_counts_elig.items())),
        "htf1h_diagnostic_counts_among_structural_eligible": dict(sorted(htf_counts_elig.items())),
        "by_year": {yr: dict(sorted(c.items())) for yr, c in sorted(year_counts.items())},
        "by_exchange": {ex: dict(sorted(c.items())) for ex, c in sorted(exch_counts.items())},
        "per_symbol_distribution": {
            "pre_tick_structural_eligible": _dist(per_sym_elig_counts),
            "pre_tick_clean_eligible": _dist(per_sym_clean_counts),
            "pre_tick_clean_non_flat_eligible": _dist(per_sym_clean_non_flat_counts),
        },
        "rtx_cutoff_summary": rtx_stats,
        "non_power_notice": (
            "Gate 1 structural counts reflect raw 2020-2025 development candidate availability ONLY. "
            "They exclude unresolved HQ-07 tick/stop rules, Layer C execution attrition (0.5R gap / RR>=1 / overlap), "
            "and must NOT be interpreted as HQ-20C N_required or statistical power."
        ),
    }

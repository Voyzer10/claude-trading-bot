"""Cohort-neutral gap-recovery report text (Phase 1 Stage B2.2 / D5).

Every sentence and table is derived from the classified rows of the cohort being reported: no symbol, date or event
text is fixed in code. Used by ``gap_recovery._write_all_reports`` and by the B2.2 derived reclassification.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any, Dict, List, Mapping, Optional, Sequence

CLASS_ORDER = (
    "VERIFIED_MARKET_WIDE_HALT", "VERIFIED_SYMBOL_SPECIFIC_HALT", "VERIFIED_NO_TRADE", "PROVIDER_DATA_GAP",
    "UNRESOLVED", "RECOVERED_FROM_ALPACA", "CONFLICTING_SOURCE_DATA", "CALENDAR_MISMATCH",
    "PRE_LISTING_OR_POST_DELISTING",
)

CLASS_DEFINITIONS = {
    "VERIFIED_MARKET_WIDE_HALT": "bar inside a documented market-wide circuit-breaker halt window (registry window, or "
                                 "an evidenced partial-overlap / symbol reopening extension) with zero OHLC-eligible prints",
    "VERIFIED_SYMBOL_SPECIFIC_HALT": "bar inside a documented halt of this symbol with zero OHLC-eligible prints",
    "VERIFIED_NO_TRADE": "the bar's own trade window holds SIP prints, but none is OHLC-eligible under the condition "
                         "rules, and the rules reproduced the provider's regular-session context bars; this is zero "
                         "OHLC-eligible prints, NOT zero raw prints",
    "PROVIDER_DATA_GAP": "no bar returned on re-query and zero OHLC-eligible prints in the evidence used, with no "
                         "registry halt matched; a registry miss is not evidence that no halt occurred",
    "UNRESOLVED": "evidence insufficient or inconsistent; never promoted to satisfy a gate",
    "RECOVERED_FROM_ALPACA": "bar returned on selective re-query and validated",
    "CONFLICTING_SOURCE_DATA": "re-queried bar conflicts with the stored baseline or fails validation",
    "CALENDAR_MISMATCH": "timestamp not in a verified regular session",
    "PRE_LISTING_OR_POST_DELISTING": "timestamp outside the security-master listing period",
}


def _ts_key(r: Mapping[str, Any]) -> str:
    return str(r.get("timestamp_start_ny") or r.get("timestamp_start_utc") or "")


def class_breakdown(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Per class: bar count, bars per symbol, bars per trading date, and per evidence basis (when recorded)."""
    out: Dict[str, Dict[str, Any]] = {c: {"bars": 0, "symbols": Counter(), "dates": Counter(), "basis": Counter()}
                                      for c in CLASS_ORDER}
    for r in rows:
        c = out.setdefault(r["classification"], {"bars": 0, "symbols": Counter(), "dates": Counter(), "basis": Counter()})
        c["bars"] += 1
        c["symbols"][r["symbol"]] += 1
        c["dates"][str(r.get("trading_date"))] += 1
        if r.get("evidence_basis"):
            c["basis"][str(r["evidence_basis"])] += 1
    return out


def _top(counter: Counter, n: int) -> str:
    items = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))
    s = ", ".join(f"{k} {v}" for k, v in items[:n])
    return s + (f" (+{len(items) - n} more)" if len(items) > n else "") if items else "none"


def residual_policy(rows: Sequence[Mapping[str, Any]]) -> Dict[str, str]:
    """Downstream handling per class, naming only this cohort's own dates and symbols."""
    br = class_breakdown(rows)
    pdg_dates: Dict[str, set] = defaultdict(set)
    for r in rows:
        if r["classification"] == "PROVIDER_DATA_GAP":
            pdg_dates[str(r.get("trading_date"))].add(str(r["symbol"]))
    pdg = "; ".join(f"{d}: {', '.join(sorted(s))}" for d, s in sorted(pdg_dates.items())) or "none"
    return {
        "VERIFIED_MARKET_WIDE_HALT": "Valid exchange-wide halt window; DO NOT forward-fill; keep masked out of "
                                     "return/volume denominators.",
        "VERIFIED_SYMBOL_SPECIFIC_HALT": "Valid single-stock halt window; DO NOT forward-fill; exclude from execution "
                                         "inside the halted bar.",
        "VERIFIED_NO_TRADE": "Zero OHLC-eligible SIP prints (raw ineligible prints may exist); DO NOT fabricate OHLC; "
                             "treat as zero bar-eligible volume.",
        "PROVIDER_DATA_GAP": "Provider holds no bar and no eligible print; DO NOT forward-fill; mask in research. "
                             f"Affected dates in this cohort: {pdg}.",
        "UNRESOLVED": f"Unexplained ({br['UNRESOLVED']['bars']} bars: {_top(br['UNRESOLVED']['symbols'], 20)}); "
                      "DO NOT forward-fill; exclude from training windows until resolved.",
    }


def render_gap_recovery_markdown(*, title: str, cohort_label: str, source_pilot_dir: str,
                                 rows: Sequence[Mapping[str, Any]], interval_count: int,
                                 baseline_after: Optional[Mapping[str, Mapping[str, Any]]] = None,
                                 baseline_intact: Optional[bool] = None,
                                 notes: Sequence[str] = ()) -> str:
    total = len(rows)
    br = class_breakdown(rows)
    L: List[str] = [f"# {title}", "",
                    f"- **Cohort:** `{cohort_label}`; **source dataset:** `{source_pilot_dir}`"
                    + (f" (baseline intact: `{baseline_intact}`)" if baseline_intact is not None else ""),
                    f"- **Missing expected regular-session 5m bars:** `{total}` in `{interval_count}` contiguous intervals; "
                    f"symbols with missing bars: {len({r['symbol'] for r in rows})}",
                    f"- **Class totals sum to:** `{sum(b['bars'] for b in br.values())}`", ""]
    L += [f"- {n}" for n in notes]
    L += ["", "## Classification summary", "",
          "| Classification | Bars | Share (%) | Symbols (bars) | Trading dates (bars) |", "|---|---:|---:|---|---|"]
    for c in CLASS_ORDER:
        b = br[c]
        share = (b["bars"] / total * 100) if total else 0.0
        L.append(f"| `{c}` | {b['bars']} | {share:.2f}% | {_top(b['symbols'], 12)} | {_top(b['dates'], 6)} |")
    if any(br[c]["basis"] for c in CLASS_ORDER):
        L += ["", "## Evidence basis", "", "| Classification | Basis (bars) |", "|---|---|"]
        L += [f"| `{c}` | {_top(br[c]['basis'], 8)} |" for c in CLASS_ORDER if br[c]["basis"]]
    L += ["", "## Class definitions", ""] + [f"- `{c}`: {CLASS_DEFINITIONS[c]}." for c in CLASS_ORDER]
    if baseline_after:
        L += ["", "## Baseline dataset integrity (file count + bytes, before vs after)", "",
              "| Directory | File Count | Total Bytes | Intact |", "|---|---:|---:|---|"]
        L += [f"| `{d}` | {st['file_count']} | {st['total_bytes']} | {baseline_intact} |" for d, st in baseline_after.items()]
    return "\n".join(L) + "\n"

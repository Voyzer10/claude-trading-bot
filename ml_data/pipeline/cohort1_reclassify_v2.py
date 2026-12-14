"""Phase 1 closure: Cohort 1 missing-bar classification under the approved D1-D4 rules (offline, no network).

Runs the same derived-classification chain that produced the approved Cohort 2 result
(``b2_2_reclassify.reclassify`` with cancel-aware eligibility semantics v2) on the Cohort 1 evidence retrieved by the
closure network batch:

* ``--evidence-dir``      Cohort 1 gap-recovery output with v2 full-window trade evidence (batch step 4);
* ``--full-session-dir``  Cohort 1 FULL_SESSION evidence for whole-session intervals (batch step 5);
* ``--source-pilot-dir``  the original Cohort 1 pilot dataset (canonical context bars; read only).

D2 for Cohort 1 is the WMT 2023-01-24 09:35 ET correction (``WMT_CORRECTION``): the registry cites SEC Release
34-104934, which names no security, so the bar cannot stay VERIFIED_SYMBOL_SPECIFIC_HALT. Zero prints in the window do
not establish a halt either, so it is UNRESOLVED (the same rule as MCD in Cohort 2).

Output: a NEW versioned directory; every input file is fingerprinted in ``B2_2_manifest.json``.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence

from . import trade_evidence as TE
from .b2_2_reclassify import no_network, reclassify

WMT_CORRECTION: Dict[str, Any] = {
    "symbol": "WMT",
    "timestamp_start_utc": "2023-01-24T14:35:00+00:00",
    "new_classification": "UNRESOLVED",
    "forbidden_outcome": "VERIFIED_SYMBOL_SPECIFIC_HALT",
    "approval": "Phase 1 closure: the B2.2/D2 rule (MCD, Cohort 2) applied to the identical Cohort 1 WMT case",
    "reason": "The registry event NYSE_2023_01_24_PILLAR_LULD_WMT cites SEC Release 34-104934 (NYSE opening-auction "
              "failure), whose archived text names no individual security. No per-symbol halt record for WMT is "
              "archived, and zero SIP prints in the window do not establish a symbol halt.",
    "missing_authoritative_evidence": "A per-symbol halt / LULD pause record for WMT on 2023-01-24 (the listing "
                                      "exchange's or CTA's halt history).",
}
TITLE = "Phase 1 closure: Cohort 1 Missing-Candle Classification (D1-D4, cancel-aware, derived, versioned)"


def run(*, evidence_dir: str, full_session_dir: str, source_pilot_dir: str, output_dir: str,
        sec_order_text: Optional[str], cohort1_evidence_dir: Optional[str] = None,
        corrections: Sequence[Mapping[str, Any]] = (WMT_CORRECTION,)) -> Dict[str, Any]:
    with no_network() as attempts:
        res = reclassify(evidence_dir=evidence_dir, source_pilot_dir=source_pilot_dir, output_dir=output_dir,
                         full_session_dir=full_session_dir, cohort1_evidence_dir=cohort1_evidence_dir or evidence_dir,
                         sec_order_text=sec_order_text, corrections_spec=corrections,
                         eligibility_semantics=TE.ELIGIBILITY_SEMANTICS_V2, report_title=TITLE)
    if attempts["connect_attempts"]:
        raise RuntimeError("network access attempted during an offline reclassification")
    return res


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Cohort 1 D1-D4 reclassification (offline)")
    ap.add_argument("--evidence-dir", default="local_market_data/phase1_stageB_v1/cohort1_trade_evidence_v2")
    ap.add_argument("--full-session-dir", default="local_market_data/phase1_stageB_v1/cohort1_full_session_evidence_v1")
    ap.add_argument("--source-pilot-dir", default="pilot_sip_desktop_v1")
    ap.add_argument("--output-dir", required=True, help="new versioned directory")
    ap.add_argument("--sec-order-text", default=None, help="text extracted from the archived SEC Release 34-104934")
    a = ap.parse_args(argv)
    res = run(evidence_dir=a.evidence_dir, full_session_dir=a.full_session_dir, source_pilot_dir=a.source_pilot_dir,
              output_dir=a.output_dir, sec_order_text=a.sec_order_text)
    print(json.dumps({k: res["summary"][k] for k in ("total_missing_bars", "counts", "transitions",
                                                     "full_session_intervals_used", "rules_status_regular_only")}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

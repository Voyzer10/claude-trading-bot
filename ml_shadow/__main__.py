"""CLI entrypoint for ml_shadow service (--once, --score-now, --loop)."""
from __future__ import annotations

import argparse
import json
from typing import Optional, Sequence

from .service import MlShadowService


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Shadow-only ML live scoring worker (Cohort 1 US 5m)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Run a single shadow cycle and print status JSON.")
    mode.add_argument("--loop", action="store_true", help="Run continuously every 5 minutes (honors ml_control.json).")
    parser.add_argument("--score-now", action="store_true", help="Score latest available regular bars even if market closed.")
    parser.add_argument("--ml-dir", default=None, help="Override runtime state directory (default: trader/live/ml).")
    args = parser.parse_args(argv)

    svc = MlShadowService(ml_dir=args.ml_dir)
    if args.loop:
        svc.run_loop()
        return 0

    state = svc.run_once(force_score=bool(args.score_now))
    summary = {k: state[k] for k in (
        "status", "market_open", "shadow_only_locked", "heartbeat_utc", "last_prediction_utc",
        "next_expected_utc", "model", "error_count", "rejected_rows"
    ) if k in state}
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


"""Phase 2: historical V6 scanner replay, deterministic execution simulation and outcome labelling (no model training).

Modules:
    spec            frozen execution/cost/fold specification built from the owner decision record
    bars            verified canonical-v2 REGULAR 5m bars and gap-window lookup per symbol
    scanner_replay  V6 scanner candidates (scanner_v6_bridge, live-equivalent 4+1 session window, split reset)
    execution       NEXT_BAR_OPEN execution of one candidate on RAW bars (paper-US exit policy, approved costs)
    folds           expanding walk-forward partitioning (same arithmetic as research.validation) and reconciliation
    metrics         unfiltered scanner baseline metrics
    run             resumable orchestrator with MLflow tracking (required)
"""

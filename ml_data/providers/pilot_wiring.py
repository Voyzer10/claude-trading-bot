"""Phase 2.4 (R4-01, R4-02): bind the bounded-pilot request plan to the controls that enforce it.

Nothing here sends a request. A pilot runner calls :func:`open_plan_budget` to open the persistent request budget whose
ledger path and run id are derived from the plan hash, then :func:`verify_pilot_stack` before the first request, and
:func:`chunk_request` for each chunk (it sets the adapter's page cap to that chunk's cap). ``verify_pilot_stack`` returns
the binding record to store in the run manifest.

Controls:

* the ledger path is ``pilot_<plan sha[:16]>.budget.json`` under the ledger directory; the run id is ``pilot-<sha[:24]>``;
* a ledger directory holds the ledger of one plan only: a second plan in the same directory is refused, so editing the
  plan cannot open a fresh budget next to a spent one;
* the plan is pinned write-once beside the ledger (``pilot_<sha[:16]>.plan.json``);
* the stack must match the plan: client retries, shared gate present, budget path/run id/cap, adapter asof
  enforcement and page cap.

Known limitation (documented, not enforced here): the ledger hash chain is unkeyed, so an operator who deletes the
ledger directory, or truncates and re-chains the ledger, can obtain a fresh budget. The runbook forbids both and the
binding record (plan sha, ledger name, consumed at start) is written to the run manifest for audit.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Union

from .account_rate_limit import AlpacaAccountRateGate
from .contracts import ProviderPolicyError
from .policy import authorize_bars_request, require_persistent_storage
from .request_budget import PersistentRequestBudget
from .request_plan import PilotRequestPlan

PILOT_WIRING_VERSION = "pilot_wiring_v1"


def _sha(plan: PilotRequestPlan) -> str:
    if not isinstance(plan, PilotRequestPlan):
        raise ProviderPolicyError("a PilotRequestPlan is required")
    return plan.sha256


def plan_budget_path(plan: PilotRequestPlan, ledger_dir: Path) -> Path:
    return Path(ledger_dir) / f"pilot_{_sha(plan)[:16]}.budget.json"


def plan_run_id(plan: PilotRequestPlan) -> str:
    return f"pilot-{_sha(plan)[:24]}"


def _pin_plan(plan: PilotRequestPlan, ledger_dir: Path) -> Path:
    pin = Path(ledger_dir) / f"pilot_{_sha(plan)[:16]}.plan.json"
    body = json.dumps({"plan_sha256": plan.sha256, "plan": plan.to_dict()}, sort_keys=True, indent=1)
    if pin.exists():
        if pin.read_text(encoding="utf-8") != body:
            raise ProviderPolicyError(f"{pin.name} exists with different content (plan pin is write-once)")
        return pin
    fd = os.open(str(pin), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(body)
    return pin


def open_plan_budget(plan: PilotRequestPlan, ledger_dir: Path, **budget_kw: Any) -> PersistentRequestBudget:
    """Open (create on first use, resume afterwards) the budget bound to this plan."""
    d = Path(ledger_dir)
    d.mkdir(parents=True, exist_ok=True)
    path = plan_budget_path(plan, d)
    others = sorted(p.name for p in d.glob("pilot_*.budget.json") if p.name != path.name)
    if others:
        raise ProviderPolicyError(f"ledger directory already holds another plan's budget ({others}); one plan per "
                                  "directory (R4-02)")
    _pin_plan(plan, d)
    mode = "resume" if path.exists() else "create"
    return PersistentRequestBudget(path, run_id=plan_run_id(plan), max_requests=plan.budget, mode=mode, **budget_kw)


def verify_pilot_stack(
    plan: PilotRequestPlan,
    adapter: Any,
    ledger_dir: Path,
    *,
    identities: Any,
    storage_root: Optional[Union[str, Path]] = None,
    now_utc: Optional[datetime] = None,
    evidence_base_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Fail closed unless the adapter/client/limiter/budget stack enforces this plan and the identity resolver is the
    frozen pilot roster (positives resolvable in every chunk; negative controls absent). Returns the manifest record."""
    sha = _sha(plan)
    from .pilot_roster import ROSTER_ROLES, assert_negative_controls_absent, roster_record
    assert_negative_controls_absent(identities)
    if sorted({c.symbol for c in plan.chunks}) != sorted(ROSTER_ROLES):
        raise ProviderPolicyError("plan symbols differ from the frozen pilot roster")
    for c in plan.chunks:
        if ROSTER_ROLES[c.symbol] != "negative_control" and \
                identities.resolve(c.symbol, c.window.start_utc, c.window.end_utc) is None:
            raise ProviderPolicyError(f"{c.chunk_id}: no single identity covers the chunk")
    from .alpaca_adapter import AlpacaBarsAdapter
    if not isinstance(adapter, AlpacaBarsAdapter):
        raise ProviderPolicyError("an AlpacaBarsAdapter is required")
    client = adapter._h.client
    if client.max_retries != plan.max_retries:
        raise ProviderPolicyError(f"client max_retries={client.max_retries} but the plan assumes {plan.max_retries}")
    if any(c.attempts_per_page != plan.max_retries + 1 for c in plan.chunks):
        raise ProviderPolicyError("plan chunks disagree with the plan's retry count")
    lim = client.rate_limiter
    gate, budget = getattr(lim, "account_gate", None), getattr(lim, "request_budget", None)
    if not isinstance(gate, AlpacaAccountRateGate):
        raise ProviderPolicyError("the shared account gate is not wired")
    if not isinstance(budget, PersistentRequestBudget):
        raise ProviderPolicyError("the persistent request budget is not wired")
    want = plan_budget_path(plan, ledger_dir).resolve()
    if Path(budget.path).resolve() != want:
        raise ProviderPolicyError(f"budget ledger {Path(budget.path).name} is not the plan-bound ledger {want.name}")
    if budget.run_id != plan_run_id(plan) or budget.max_requests != plan.budget:
        raise ProviderPolicyError("budget run id / cap do not match the plan")
    if plan.worst_case_requests > budget.max_requests:
        raise ProviderPolicyError("plan worst case exceeds the budget cap")
    if adapter.require_asof is not True:
        raise ProviderPolicyError("adapter must enforce asof")
    cap = adapter.max_pages_per_request
    if cap is None or cap > max(c.page_cap for c in plan.chunks):
        raise ProviderPolicyError(f"adapter page cap {cap} is not bounded by the plan")
    check_now = now_utc if now_utc is not None else getattr(adapter, "_now", lambda: datetime.now(timezone.utc))()
    eff_storage_root = storage_root if storage_root is not None else getattr(adapter._h, "checkpoint_dir", None)
    o2 = require_persistent_storage(
        adapter.descriptor,
        purpose="bounded pilot storage",
        now_utc=check_now,
        storage_root=eff_storage_root,
        storage_formats=("parquet", "sqlite_normalized", "json_raw_envelope"),
        evidence_base_dir=evidence_base_dir,
    )
    for c in plan.chunks:
        authorize_bars_request(
            adapter.descriptor,
            c.bars_request(timeframe=plan.timeframe, feed=plan.feed, adjustment=plan.adjustment),
            now_utc=check_now,
            require_storage_rights=True,
            storage_root=eff_storage_root,
            storage_formats=("parquet", "sqlite_normalized", "json_raw_envelope"),
            evidence_base_dir=evidence_base_dir,
        )
    out = {"version": PILOT_WIRING_VERSION, "plan_sha256": sha, "budget_ledger": want.name,
           "budget_run_id": budget.run_id, "budget_cap": budget.max_requests, "budget_consumed_at_start": budget.consumed,
           "client_max_retries": client.max_retries, "gate_scope": gate.config.scope,
           "gate_state_file": gate.state_path.name, "chunks": len(plan.chunks),
           "worst_case_requests": plan.worst_case_requests, "roster": roster_record(identities)}
    if o2 is not None:
        out["o2_authorization"] = {
            "authorization_id": o2.authorization_id,
            "canonical_json_sha256": o2.canonical_json_sha256,
            "retention_policy": o2.retention_policy,
            "storage_rights": o2.storage_rights.value,
        }
    return out


def chunk_request(plan: PilotRequestPlan, chunk_id: str, adapter: Any):
    """The BarsRequest for one planned chunk, with the adapter's page cap set to that chunk's cap."""
    for c in plan.chunks:
        if c.chunk_id == chunk_id:
            adapter.max_pages_per_request = c.page_cap
            return c.bars_request(timeframe=plan.timeframe, feed=plan.feed, adjustment=plan.adjustment)
    raise ProviderPolicyError(f"chunk {chunk_id!r} is not in the plan")

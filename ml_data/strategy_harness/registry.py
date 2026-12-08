"""Hypothesis registry: one frozen spec hash per (strategy_id, version); closed hypotheses are refused.

Every registered version and every run attempt is counted, so reports disclose how many specifications of a
strategy family were evaluated (multiple-testing disclosure). The registry is in memory; ``to_dict`` gives an
auditable snapshot for evidence packages.
"""
from __future__ import annotations

from typing import Any, Dict, List, Tuple

from .spec import CLOSED_HYPOTHESES, FrozenSpec, SpecValidationError


class RegistryError(RuntimeError):
    pass


class HypothesisRegistry:
    def __init__(self) -> None:
        self._specs: Dict[Tuple[str, str], str] = {}
        self._runs: List[Dict[str, str]] = []

    def register(self, frozen: FrozenSpec) -> None:
        frozen.verify()
        sid, ver = frozen.spec.strategy_id, frozen.spec.version
        if sid in CLOSED_HYPOTHESES:
            raise RegistryError(f"{sid} is {CLOSED_HYPOTHESES[sid]}")
        prev = self._specs.get((sid, ver))
        if prev is not None and prev != frozen.sha256:
            raise RegistryError(f"{sid} {ver} is already frozen with a different spec hash; publish a new version instead")
        self._specs[(sid, ver)] = frozen.sha256

    def assert_runnable(self, frozen: FrozenSpec) -> None:
        try:
            frozen.verify()
        except SpecValidationError as exc:
            raise RegistryError(str(exc)) from exc
        key = (frozen.spec.strategy_id, frozen.spec.version)
        if self._specs.get(key) != frozen.sha256:
            raise RegistryError(f"{key} is not registered with this frozen hash")

    def record_run(self, frozen: FrozenSpec, run_id: str, verdict: str) -> None:
        self._runs.append({"strategy_id": frozen.spec.strategy_id, "version": frozen.spec.version,
                           "spec_sha256": frozen.sha256, "run_id": run_id, "verdict": verdict})

    def family_disclosure(self, strategy_id: str) -> Dict[str, int]:
        return {"versions_registered": sum(1 for (s, _) in self._specs if s == strategy_id),
                "runs_recorded": sum(1 for r in self._runs if r["strategy_id"] == strategy_id),
                "all_versions_registered": len(self._specs), "all_runs_recorded": len(self._runs)}

    def to_dict(self) -> Dict[str, Any]:
        return {"closed_hypotheses": dict(CLOSED_HYPOTHESES),
                "specs": [{"strategy_id": s, "version": v, "spec_sha256": h} for (s, v), h in sorted(self._specs.items())],
                "runs": list(self._runs)}

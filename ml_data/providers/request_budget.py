"""Persistent hard HTTP request budget for one bounded run (Phase 2.4, Workstream C; closes R2-06).

* ``MAX_HTTP_REQUESTS = 150`` is a hard ceiling. A budget may be smaller, never larger.
* Every HTTP attempt consumes one unit *before* it is sent: first pages, pagination pages and retries alike (the
  Alpaca client calls the limiter once per attempt, and ``SharedAlpacaRateLimiter.acquire`` consumes here first).
  A crash after the send still counts, so the count can only over-state real traffic.
* The count lives in a JSON ledger under an OS file lock, replaced atomically. Each entry is hash-chained to the
  previous one; on every load the chain, the entry count and the run id are verified. A lowered count, an edited
  entry, a foreign run id or a cap above 150 raises ``RequestBudgetIntegrityError`` (fail closed).
* Restarts resume the same ledger (``mode="resume"``). ``mode="create"`` refuses an existing ledger, and
  ``mode="resume"`` refuses a missing one, so a restart cannot silently start again from zero.
* Exhaustion raises ``RequestBudgetExhaustedError`` before the request; the budget is never refilled by code.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from ._filelock import FileLock, FileLockError, read_state, write_state

REQUEST_BUDGET_VERSION = "persistent-request-budget-1.0.0"
MAX_HTTP_REQUESTS = 150


class RequestBudgetError(RuntimeError):
    pass


class RequestBudgetExhaustedError(RequestBudgetError):
    pass


class RequestBudgetIntegrityError(RequestBudgetError):
    pass


def _entry_hash(prev: str, seq: int, kind: str, detail: str, ts: float) -> str:
    raw = json.dumps([prev, seq, kind, detail, round(ts, 6)], separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


_GENESIS = "0" * 64


class PersistentRequestBudget:
    def __init__(self, path: Path, *, run_id: str, max_requests: int = MAX_HTTP_REQUESTS, mode: str = "resume",
                 wall_clock: Callable[[], float] = time.time, lock_timeout_s: float = 10.0,
                 lock_clock: Callable[[], float] = time.monotonic, sleeper: Callable[[float], None] = time.sleep) -> None:
        if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", run_id):
            raise RequestBudgetError("run_id must be [A-Za-z0-9_.-]{1,80}")
        if isinstance(max_requests, bool) or not isinstance(max_requests, int) or not (1 <= max_requests <= MAX_HTTP_REQUESTS):
            raise RequestBudgetError(f"max_requests must be an int in [1, {MAX_HTTP_REQUESTS}]")
        if mode not in ("create", "resume"):
            raise RequestBudgetError("mode must be 'create' or 'resume'")
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self.run_id, self.max_requests = run_id, max_requests
        self._wall = wall_clock
        self._lock_args = dict(timeout_s=lock_timeout_s, clock=lock_clock, sleeper=sleeper)
        with self._lock():
            st = self._read_raw()
            if mode == "create":
                if st is not None:
                    raise RequestBudgetError(f"{self.path.name} already exists; use mode='resume' (no silent reset)")
                self._write({"version": REQUEST_BUDGET_VERSION, "run_id": run_id, "max_requests": max_requests,
                             "consumed": 0, "head": _GENESIS, "ledger": []})
            else:
                if st is None:
                    raise RequestBudgetIntegrityError(f"{self.path.name} is missing; a resumed run cannot restart at 0")
                self._verify(st)

    def _lock(self) -> FileLock:
        return FileLock(self.lock_path, **self._lock_args)

    def _read_raw(self) -> Optional[Dict[str, Any]]:
        try:
            return read_state(self.path)
        except FileLockError as exc:
            raise RequestBudgetIntegrityError(str(exc)) from exc

    def _write(self, st: Dict[str, Any]) -> None:
        try:
            write_state(self.path, st)
        except FileLockError as exc:
            raise RequestBudgetIntegrityError(str(exc)) from exc

    def _verify(self, st: Dict[str, Any]) -> None:
        if st.get("version") != REQUEST_BUDGET_VERSION:
            raise RequestBudgetIntegrityError("ledger version mismatch")
        if st.get("run_id") != self.run_id:
            raise RequestBudgetIntegrityError(f"ledger belongs to run {st.get('run_id')!r}, not {self.run_id!r}")
        mx = st.get("max_requests")
        if isinstance(mx, bool) or not isinstance(mx, int) or not (1 <= mx <= MAX_HTTP_REQUESTS) or mx != self.max_requests:
            raise RequestBudgetIntegrityError(f"ledger cap {mx!r} differs from {self.max_requests} or exceeds {MAX_HTTP_REQUESTS}")
        ledger = st.get("ledger")
        consumed = st.get("consumed")
        if not isinstance(ledger, list) or isinstance(consumed, bool) or not isinstance(consumed, int) \
                or consumed != len(ledger) or consumed > mx:
            raise RequestBudgetIntegrityError("ledger count does not match its entries")
        prev = _GENESIS
        for i, e in enumerate(ledger):
            try:
                ok = (e["seq"] == i + 1 and e["prev"] == prev
                      and e["hash"] == _entry_hash(prev, e["seq"], e["kind"], e["detail"], e["ts"]))
            except (KeyError, TypeError):
                ok = False
            if not ok:
                raise RequestBudgetIntegrityError(f"ledger entry {i + 1} fails the hash chain")
            prev = e["hash"]
        if st.get("head") != prev:
            raise RequestBudgetIntegrityError("ledger head does not match the last entry")

    def consume(self, kind: str, detail: str = "") -> int:
        """Record one HTTP attempt before it is sent. Returns its sequence number (1-based)."""
        if not isinstance(kind, str) or not kind.strip():
            raise RequestBudgetError("kind is required")
        detail = str(detail)[:200]
        with self._lock():
            st = self._read_raw()
            if st is None:
                raise RequestBudgetIntegrityError(f"{self.path.name} disappeared during the run")
            self._verify(st)
            if st["consumed"] >= self.max_requests:
                raise RequestBudgetExhaustedError(
                    f"request budget exhausted: {st['consumed']}/{self.max_requests} HTTP requests used (no request sent)")
            seq = st["consumed"] + 1
            ts = float(self._wall())
            h = _entry_hash(st["head"], seq, kind, detail, ts)
            st["ledger"].append({"seq": seq, "kind": kind, "detail": detail, "ts": round(ts, 6), "prev": st["head"],
                                 "hash": h})
            st["consumed"], st["head"] = seq, h
            self._write(st)
            return seq

    def state(self) -> Dict[str, Any]:
        with self._lock():
            st = self._read_raw()
            if st is None:
                raise RequestBudgetIntegrityError(f"{self.path.name} is missing")
            self._verify(st)
        return {"run_id": st["run_id"], "max_requests": st["max_requests"], "consumed": st["consumed"],
                "remaining": st["max_requests"] - st["consumed"], "head": st["head"], "version": REQUEST_BUDGET_VERSION}

    @property
    def consumed(self) -> int:
        return int(self.state()["consumed"])

    @property
    def remaining(self) -> int:
        return int(self.state()["remaining"])

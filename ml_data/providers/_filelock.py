"""Cross-process exclusive file lock and atomic JSON state files (stdlib only).

Used by the account-wide Alpaca rate gate and the persistent request budget: every process on this machine that
talks to the same Alpaca account serialises its bookkeeping through one lock file, and the state file is replaced
atomically (temp, fsync, replace) while the lock is held.

* Windows: ``msvcrt.locking`` on byte 0 of the lock file (non-blocking attempt, polled).
* POSIX: ``fcntl.flock(LOCK_EX | LOCK_NB)`` (polled).

A lock that cannot be obtained within ``timeout_s`` raises ``LockTimeoutError``: callers treat that as fail closed
(no request is sent). Two ``FileLock`` objects on the same path exclude each other inside one process as well.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional


class FileLockError(RuntimeError):
    """Lock or state-file problem; callers fail closed."""


class LockTimeoutError(FileLockError):
    pass


class StateFileCorruptError(FileLockError):
    pass


class FileLock:
    def __init__(self, path: Path, *, timeout_s: float = 10.0, poll_s: float = 0.01,
                 clock: Callable[[], float] = time.monotonic, sleeper: Callable[[float], None] = time.sleep) -> None:
        if not (timeout_s > 0):
            raise FileLockError("lock timeout must be > 0")
        self.path = Path(path)
        self.timeout_s, self.poll_s = float(timeout_s), float(poll_s)
        self._clock, self._sleeper = clock, sleeper
        self._fh: Optional[Any] = None

    def _try_lock(self) -> bool:
        fh = self._fh
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                return False
        import fcntl
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    @staticmethod
    def _unlock(fh: Any) -> None:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def __enter__(self) -> "FileLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")
        try:
            if fh.seek(0, os.SEEK_END) == 0:
                fh.write(b"\0")
                fh.flush()
        except OSError:
            pass
        self._fh = fh
        deadline = self._clock() + self.timeout_s
        while not self._try_lock():
            if self._clock() >= deadline:
                self._fh = None
                fh.close()
                raise LockTimeoutError(f"could not lock {self.path.name} within {self.timeout_s}s (fail closed)")
            self._sleeper(self.poll_s)
        return self

    def __exit__(self, *exc: Any) -> None:
        fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            self._unlock(fh)
        finally:
            fh.close()


def read_state(path: Path) -> Optional[Dict[str, Any]]:
    """Return the JSON object at ``path``, None if absent. Anything unreadable raises (fail closed)."""
    if not path.exists():
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError) as exc:
        raise StateFileCorruptError(f"state file {path.name} is unreadable: {type(exc).__name__}") from exc
    if not isinstance(doc, dict):
        raise StateFileCorruptError(f"state file {path.name} is not a JSON object")
    return doc


def write_state(path: Path, doc: Dict[str, Any], *, retries: int = 20, retry_sleep_s: float = 0.02) -> None:
    """Atomic replace (temp, fsync, replace). Must be called with the lock held."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(doc, fh, sort_keys=True, indent=1)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    last: Optional[Exception] = None
    for _ in range(max(1, retries)):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as exc:      # Windows: a scanner may hold the target briefly
            last = exc
            time.sleep(retry_sleep_s)
    try:
        os.remove(tmp)
    except OSError:
        pass
    raise FileLockError(f"could not replace state file {path.name}: {last}")

"""Immutable append-only Stage A storage contracts with canonical path, lock, & merge safety.

Enforces storage limits BEFORE every write or partition creation:
- Canonical resolved path containment (rejects '..' traversal and symlink/junction escapes)
- Process-wide per-root RLock + OS-level single-writer exclusive lock (Windows msvcrt / POSIX fcntl)
- Initial pilot target <= 5 GiB, hard stop < 10 GiB, >= 30 GiB reserve incl. peak .tmp bytes
- Deterministic monthly Parquet merge/dedup failing closed on conflicting records
- Unique temporary filenames with atomic fsync + os.replace()
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import shutil
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, is_dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

import pyarrow as pa
import pyarrow.parquet as pq

from . import SCHEMA_VERSION
from .aggregator import AggregatedBar5m
from .config import ShadowSafetyError
from .health import HealthEvent

if os.name == "nt":
    import msvcrt
else:
    import fcntl

GIB = 1024 ** 3
DEFAULT_PILOT_MAX_BYTES = 5 * GIB
DEFAULT_HARD_STOP_BYTES = 10 * GIB
DEFAULT_MIN_FREE_RESERVE_BYTES = 30 * GIB
_YEAR_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_LOCK_FILENAME = ".shadow_writer.lock"
_QUANT12 = Decimal("0.000000000001")

def _norm_realpath(path: pathlib.Path | str) -> pathlib.Path:
    rp = os.path.realpath(path)
    if rp.startswith("\\\\?\\UNC\\"):
        rp = "\\\\" + rp[8:]
    elif rp.startswith("\\\\?\\"):
        rp = rp[4:]
    return pathlib.Path(rp)


_PROSPECTIVE_PARTITION_CANONICAL = _norm_realpath(
    pathlib.Path(__file__).resolve().parents[2] / "local_market_data" / "prospective_shadow_v1"
)

SHADOW_BAR_ARROW_SCHEMA = pa.schema([
    ("schema_version", pa.string()),
    ("symbol", pa.string()),
    ("exchange", pa.string()),
    ("feed_identity", pa.string()),
    ("timeframe", pa.string()),
    ("session_identity", pa.string()),
    ("trading_date_ny", pa.date32()),
    ("timestamp_start_utc", pa.timestamp("us", tz="UTC")),
    ("timestamp_end_utc", pa.timestamp("us", tz="UTC")),
    ("event_timestamp_utc", pa.timestamp("us", tz="UTC")),
    ("received_timestamp_utc", pa.timestamp("us", tz="UTC")),
    ("source_sequence_id", pa.string()),
    ("provenance_metadata_json", pa.string()),
    ("open", pa.decimal128(38, 12)),
    ("high", pa.decimal128(38, 12)),
    ("low", pa.decimal128(38, 12)),
    ("close", pa.decimal128(38, 12)),
    ("volume", pa.decimal128(38, 12)),
    ("observed_sub_bars", pa.int64()),
    ("quality_state", pa.string()),
    ("late_revision_count", pa.int64()),
])

_SECRET_FIELD_SUBSTRINGS = ("secret", "api_key", "key_id", "apca-api", "password", "token")

# Process-wide synchronization registry keyed by canonical resolved root string
_REGISTRY_LOCK = threading.Lock()
_ROOT_THREAD_LOCKS: Dict[str, threading.RLock] = {}
_ROOT_COMMITTED_DEBT: Dict[str, int] = {}
_ROOT_ACTIVE_TEMP_RESERVED: Dict[str, int] = {}
_ROOT_LAST_FREE: Dict[str, Optional[int]] = {}
_PROCESS_SESSION_LOCK_COUNTS: Dict[str, int] = {}


class StorageCapExceededError(RuntimeError):
    """Raised BEFORE write if new prospective output would reach pilot or hard cap."""


class StorageReserveBreachError(RuntimeError):
    """Raised BEFORE write if remaining disk free space is or would drop below 30 GiB reserve."""


class StorageConflictError(ValueError):
    """Raised fail-closed when an incoming bar conflicts with an existing canonical bar key."""


class StorageLockError(RuntimeError):
    """Raised when another OS process holds the single-writer lock on the target root."""


def _canonical_key(path: pathlib.Path) -> str:
    return os.path.normcase(str(_norm_realpath(path)))


def _get_root_rlock(resolved_root: pathlib.Path) -> threading.RLock:
    key = _canonical_key(resolved_root)
    with _REGISTRY_LOCK:
        lock = _ROOT_THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _ROOT_THREAD_LOCKS[key] = lock
            _ROOT_COMMITTED_DEBT.setdefault(key, 0)
            _ROOT_ACTIVE_TEMP_RESERVED.setdefault(key, 0)
            _ROOT_LAST_FREE.setdefault(key, None)
        return lock


def reset_process_storage_accounting_for_root(root_dir: pathlib.Path | str) -> None:
    """Reset intra-process committed debt & active temp reservation counters for an isolated root (test setup)."""
    key = _canonical_key(pathlib.Path(root_dir))
    with _REGISTRY_LOCK:
        _ROOT_COMMITTED_DEBT[key] = 0
        _ROOT_ACTIVE_TEMP_RESERVED[key] = 0
        _ROOT_LAST_FREE[key] = None


def scrub_secrets(obj: Any) -> Any:
    """Recursively mask any field name resembling credentials so logs stay secret-free."""
    if isinstance(obj, dict):
        cleaned: Dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if any(sub in kl for sub in _SECRET_FIELD_SUBSTRINGS):
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = scrub_secrets(v)
        return cleaned
    if isinstance(obj, (list, tuple)):
        return [scrub_secrets(x) for x in obj]
    return obj


def canonical_json_bytes(payload: Any) -> bytes:
    def _default(val: Any) -> Any:
        if isinstance(val, Decimal):
            return str(val)
        if isinstance(val, datetime):
            return val.astimezone(timezone.utc).isoformat()
        if hasattr(val, "isoformat"):
            return val.isoformat()
        if is_dataclass(val):
            return asdict(val)
        return str(val)

    safe_payload = scrub_secrets(payload)
    text = json.dumps(safe_payload, sort_keys=True, separators=(",", ":"), default=_default)
    return (text + "\n").encode("utf-8")


def _dir_bytes(root: pathlib.Path) -> int:
    if not root.exists():
        return 0
    total = 0
    for p in root.rglob("*"):
        if p.name == _LOCK_FILENAME:
            continue
        if p.is_file():
            total += p.stat().st_size
    return total


def _default_free_bytes(path: pathlib.Path) -> int:
    probe = path if path.exists() else path.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    anchor = probe.resolve().anchor or str(probe.resolve())
    return int(shutil.disk_usage(anchor).free)


def _acquire_os_lock_fd(lock_path: pathlib.Path) -> int:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "nt":
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        raise StorageLockError(f"Another process already holds the single-writer lock on {lock_path.parent}") from exc
    return fd


def _release_os_lock_fd(fd: int) -> None:
    try:
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@dataclass
class WriteReservation:
    """Two-stage disk write reservation distinguishing temporary peak space from committed net growth."""

    reserved_peak_bytes: int
    committed: bool = False
    net_delta: int = 0
    leftover_orphan_bytes: int = 0


class StorageCircuitBreaker:
    """Fail-closed thread-safe pre-write guard enforcing caps and 30 GiB reserve."""

    def __init__(
        self,
        root_dir: pathlib.Path | str,
        *,
        pilot_target_bytes: int = DEFAULT_PILOT_MAX_BYTES,
        hard_stop_bytes: int = DEFAULT_HARD_STOP_BYTES,
        min_free_reserve_bytes: int = DEFAULT_MIN_FREE_RESERVE_BYTES,
        enforce_pilot_cap: bool = True,
        free_bytes_fn: Optional[Callable[[pathlib.Path], int]] = None,
    ) -> None:
        self.root_dir = pathlib.Path(root_dir)
        self._resolved_root = _norm_realpath(self.root_dir)
        self._root_key = _canonical_key(self._resolved_root)
        self._thread_lock = _get_root_rlock(self._resolved_root)

        self.pilot_target_bytes = int(pilot_target_bytes)
        self.hard_stop_bytes = int(hard_stop_bytes)
        self.min_free_reserve_bytes = int(min_free_reserve_bytes)
        self.enforce_pilot_cap = bool(enforce_pilot_cap)
        self._free_bytes_fn = free_bytes_fn or _default_free_bytes
        self.pilot_warning_emitted: bool = False

        initial_free = self._free_bytes_fn(self._resolved_root)
        self.persistent_writes_enabled: bool = initial_free >= self.min_free_reserve_bytes
        with self._thread_lock:
            if _ROOT_LAST_FREE.get(self._root_key) is None:
                _ROOT_LAST_FREE[self._root_key] = initial_free

    def current_output_bytes(self) -> int:
        return _dir_bytes(self._resolved_root)

    def current_ledger_snapshot(self) -> Dict[str, int]:
        """Inspect tracked committed debt and active temporary reservations for this root."""
        with self._thread_lock:
            eff_free = self._effective_free_locked()
            return {
                "effective_free_bytes": eff_free,
                "committed_debt_bytes": _ROOT_COMMITTED_DEBT.get(self._root_key, 0),
                "active_temp_reserved_bytes": _ROOT_ACTIVE_TEMP_RESERVED.get(self._root_key, 0),
            }

    def _effective_free_locked(self) -> int:
        raw_free = int(self._free_bytes_fn(self._resolved_root))
        last_free = _ROOT_LAST_FREE.get(self._root_key)
        debt = _ROOT_COMMITTED_DEBT.get(self._root_key, 0)
        if last_free is not None:
            os_drop = last_free - raw_free
            if os_drop > 0:
                # OS disk free dropped (e.g. deferred writes/mock step-down); retire matching committed debt
                debt = max(0, debt - os_drop)
        _ROOT_COMMITTED_DEBT[self._root_key] = debt
        _ROOT_LAST_FREE[self._root_key] = raw_free
        active_tmp = _ROOT_ACTIVE_TEMP_RESERVED.get(self._root_key, 0)
        return raw_free - debt - active_tmp

    def _reconcile_disk_change_locked(self, net_applied_delta: int) -> None:
        raw_after = int(self._free_bytes_fn(self._resolved_root))
        last_free = _ROOT_LAST_FREE.get(self._root_key)
        os_drop = (last_free - raw_after) if last_free is not None else 0
        debt = _ROOT_COMMITTED_DEBT.get(self._root_key, 0)
        _ROOT_COMMITTED_DEBT[self._root_key] = max(0, debt + int(net_applied_delta) - os_drop)
        _ROOT_LAST_FREE[self._root_key] = raw_after

    def check_before_write(
        self,
        planned_write_bytes: int,
        *,
        peak_temp_bytes: Optional[int] = None,
        net_output_delta: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Must run BEFORE creating any file or temp staging artifact; fails closed cleanly."""
        n_bytes = int(planned_write_bytes)
        if n_bytes < 0:
            raise ValueError(f"planned_write_bytes cannot be negative: {n_bytes}")
        peak_disk_need = max(n_bytes, int(peak_temp_bytes)) if peak_temp_bytes is not None else n_bytes
        cap_delta = n_bytes if net_output_delta is None else int(net_output_delta)

        with self._thread_lock:
            free_before = self._effective_free_locked()
            if not self.persistent_writes_enabled or free_before < self.min_free_reserve_bytes:
                self.persistent_writes_enabled = False
                raise StorageReserveBreachError(
                    f"Persistent writes disabled: effective free space {free_before} B < {self.min_free_reserve_bytes} B reserve"
                )
            if (free_before - peak_disk_need) < self.min_free_reserve_bytes:
                raise StorageReserveBreachError(
                    f"Write needing peak {peak_disk_need} B would breach minimum reserve "
                    f"({free_before - peak_disk_need} B < {self.min_free_reserve_bytes} B)"
                )

            accumulated = self.current_output_bytes()
            projected = max(0, accumulated + cap_delta)
            if projected >= self.hard_stop_bytes:
                raise StorageCapExceededError(
                    f"Hard stop reached before 10 GiB limit: projected={projected} B >= {self.hard_stop_bytes} B"
                )
            if self.enforce_pilot_cap and projected > self.pilot_target_bytes:
                self.pilot_warning_emitted = True
                raise StorageCapExceededError(
                    f"Pilot target cap exceeded: projected={projected} B > {self.pilot_target_bytes} B"
                )
            return {
                "free_before_bytes": free_before,
                "projected_free_after_bytes": free_before - peak_disk_need,
                "accumulated_bytes": accumulated,
                "projected_output_bytes": projected,
                "peak_temp_bytes": peak_disk_need,
                "cap_delta_bytes": cap_delta,
            }

    @contextmanager
    def reserve_for_write(
        self,
        planned_write_bytes: int,
        *,
        peak_temp_bytes: Optional[int] = None,
        net_output_delta: Optional[int] = None,
    ) -> Iterator[WriteReservation]:
        """Acquire transient peak-space reservation before writing and reconcile net delta in finally."""
        with self._thread_lock:
            checked = self.check_before_write(
                planned_write_bytes,
                peak_temp_bytes=peak_temp_bytes,
                net_output_delta=net_output_delta,
            )
            peak_need = int(checked["peak_temp_bytes"])
            _ROOT_ACTIVE_TEMP_RESERVED[self._root_key] = (
                _ROOT_ACTIVE_TEMP_RESERVED.get(self._root_key, 0) + peak_need
            )
            reservation = WriteReservation(reserved_peak_bytes=peak_need)
        try:
            yield reservation
        finally:
            with self._thread_lock:
                cur_active = _ROOT_ACTIVE_TEMP_RESERVED.get(self._root_key, 0)
                _ROOT_ACTIVE_TEMP_RESERVED[self._root_key] = max(0, cur_active - reservation.reserved_peak_bytes)
                applied = reservation.net_delta if reservation.committed else reservation.leftover_orphan_bytes
                self._reconcile_disk_change_locked(applied)


def _bar_canonical_key(bar: AggregatedBar5m) -> Tuple[str, datetime, str]:
    return (bar.symbol, bar.timestamp_start_utc.astimezone(timezone.utc), bar.feed_identity)


def _bar_comparison_tuple(bar: AggregatedBar5m) -> Tuple[Any, ...]:
    return (
        bar.exchange,
        bar.timeframe,
        bar.session_identity,
        bar.trading_date_ny,
        bar.timestamp_end_utc.astimezone(timezone.utc),
        bar.event_timestamp_utc.astimezone(timezone.utc),
        bar.source_sequence_id,
        bar.open.quantize(_QUANT12),
        bar.high.quantize(_QUANT12),
        bar.low.quantize(_QUANT12),
        bar.close.quantize(_QUANT12),
        bar.volume.quantize(_QUANT12),
        int(bar.observed_sub_bars),
        bar.quality_state,
        int(bar.late_revision_count),
    )


def _bars_from_arrow_table(table: pa.Table) -> Dict[Tuple[str, datetime, str], AggregatedBar5m]:
    cols = table.to_pydict()
    rows: Dict[Tuple[str, datetime, str], AggregatedBar5m] = {}
    n = table.num_rows
    for i in range(n):
        bar = AggregatedBar5m(
            schema_version=cols["schema_version"][i],
            symbol=cols["symbol"][i],
            exchange=cols["exchange"][i],
            feed_identity=cols["feed_identity"][i],
            timeframe=cols["timeframe"][i],
            session_identity=cols["session_identity"][i],
            trading_date_ny=cols["trading_date_ny"][i],
            timestamp_start_utc=cols["timestamp_start_utc"][i].astimezone(timezone.utc),
            timestamp_end_utc=cols["timestamp_end_utc"][i].astimezone(timezone.utc),
            event_timestamp_utc=cols["event_timestamp_utc"][i].astimezone(timezone.utc),
            received_timestamp_utc=cols["received_timestamp_utc"][i].astimezone(timezone.utc),
            source_sequence_id=cols["source_sequence_id"][i],
            provenance_metadata_json=cols["provenance_metadata_json"][i],
            open=Decimal(cols["open"][i]),
            high=Decimal(cols["high"][i]),
            low=Decimal(cols["low"][i]),
            close=Decimal(cols["close"][i]),
            volume=Decimal(cols["volume"][i]),
            observed_sub_bars=int(cols["observed_sub_bars"][i]),
            quality_state=cols["quality_state"][i],
            late_revision_count=int(cols["late_revision_count"][i]),
        )
        rows[_bar_canonical_key(bar)] = bar
    return rows


class ShadowStorageWriter:
    """Thread/process-safe append-only JSONL, monthly merged Parquet, & checksum writer."""

    def __init__(
        self,
        root_dir: pathlib.Path | str,
        *,
        circuit_breaker: Optional[StorageCircuitBreaker] = None,
        allow_prospective_partition_write: bool = False,
    ) -> None:
        self.root_dir = pathlib.Path(root_dir)
        self._resolved_root = _norm_realpath(self.root_dir)
        self._root_key = _canonical_key(self._resolved_root)

        # F-04 canonical resolved containment check against inactive prospective_shadow_v1 partition
        is_repo_prospective = (
            self._resolved_root == _PROSPECTIVE_PARTITION_CANONICAL
            or self._resolved_root.is_relative_to(_PROSPECTIVE_PARTITION_CANONICAL)
        )
        has_prospective_part = any(p.lower() == "prospective_shadow_v1" for p in self._resolved_root.parts)
        if is_repo_prospective or has_prospective_part:
            tpl_path = _PROSPECTIVE_PARTITION_CANONICAL / "MANIFEST_TEMPLATE.json"
            tpl_inactive = True
            if tpl_path.exists():
                tpl = json.loads(tpl_path.read_text(encoding="utf-8"))
                tpl_inactive = (
                    tpl.get("status") == "INACTIVE_TEMPLATE_ONLY"
                    or not tpl.get("live_ingestion_enabled")
                    or tpl.get("t_shadow_start_utc") is None
                )
            if not allow_prospective_partition_write or tpl_inactive:
                raise PermissionError(
                    "Writes to inactive prospective_shadow_v1/ are blocked under Stage A governance."
                )

        if circuit_breaker is not None:
            if circuit_breaker._root_key != self._root_key:
                raise ShadowSafetyError("StorageCircuitBreaker root does not match ShadowStorageWriter resolved root")
            self.breaker = circuit_breaker
        else:
            self.breaker = StorageCircuitBreaker(self._resolved_root)

    @property
    def resolved_root(self) -> pathlib.Path:
        return self._resolved_root

    def _resolve_contained_path(self, rel_path: str) -> pathlib.Path:
        """Canonically resolve destination inside root_dir, blocking traversal & symlink escapes."""
        if not isinstance(rel_path, str) or not rel_path.strip():
            raise ShadowSafetyError("Target relative path cannot be empty")
        rel_obj = pathlib.Path(rel_path)
        if rel_obj.is_absolute() or rel_obj.drive:
            raise ShadowSafetyError(f"Absolute paths prohibited in storage writer: {rel_path!r}")
        if ".." in rel_obj.parts or any(part == _LOCK_FILENAME for part in rel_obj.parts):
            raise ShadowSafetyError(f"Path traversal or reserved lock path prohibited: {rel_path!r}")

        # Walk intermediate existing directories/links before computing final realpath
        cur = self._resolved_root
        for part in rel_obj.parts:
            cur = cur / part
            if cur.is_symlink():
                link_real = _norm_realpath(cur)
                if not link_real.is_relative_to(self._resolved_root):
                    raise ShadowSafetyError(f"Symlink escape prohibited at {cur} -> {link_real}")

        resolved_target = _norm_realpath(self._resolved_root / rel_obj)
        if resolved_target == self._resolved_root or not resolved_target.is_relative_to(self._resolved_root):
            raise ShadowSafetyError(f"Resolved destination {resolved_target} escapes root {self._resolved_root}")
        return resolved_target

    @contextmanager
    def acquire_exclusive_process_lock(self) -> Iterator[None]:
        """Hold OS-level single-writer lock on resolved_root across an entire writer session."""
        with self.breaker._thread_lock:
            lock_fd = _acquire_os_lock_fd(self._resolved_root / _LOCK_FILENAME)
            with _REGISTRY_LOCK:
                _PROCESS_SESSION_LOCK_COUNTS[self._root_key] = _PROCESS_SESSION_LOCK_COUNTS.get(self._root_key, 0) + 1
            try:
                yield
            finally:
                with _REGISTRY_LOCK:
                    cur = _PROCESS_SESSION_LOCK_COUNTS.get(self._root_key, 1) - 1
                    if cur <= 0:
                        _PROCESS_SESSION_LOCK_COUNTS.pop(self._root_key, None)
                    else:
                        _PROCESS_SESSION_LOCK_COUNTS[self._root_key] = cur
                _release_os_lock_fd(lock_fd)

    @contextmanager
    def _critical_write_guard(self) -> Iterator[None]:
        """Hold shared per-root RLock + OS process lock (reentrant if session lock active)."""
        with self.breaker._thread_lock:
            with _REGISTRY_LOCK:
                already_held = _PROCESS_SESSION_LOCK_COUNTS.get(self._root_key, 0) > 0
            if already_held:
                yield
            else:
                lock_fd = _acquire_os_lock_fd(self._resolved_root / _LOCK_FILENAME)
                try:
                    yield
                finally:
                    _release_os_lock_fd(lock_fd)

    def _unique_tmp_path(self, target_path: pathlib.Path) -> pathlib.Path:
        token = uuid.uuid4().hex[:12]
        return target_path.with_name(f".{target_path.name}.{os.getpid()}.{threading.get_ident()}.{token}.tmp")

    def _atomic_write_bytes_locked(
        self,
        target_path: pathlib.Path,
        data: bytes,
        *,
        peak_temp_bytes: Optional[int] = None,
        net_output_delta: Optional[int] = None,
        before_replace_hook: Optional[Callable[[pathlib.Path, pathlib.Path], None]] = None,
    ) -> str:
        existing_bytes = target_path.stat().st_size if target_path.exists() else 0
        eff_net_delta = (len(data) - existing_bytes) if net_output_delta is None else int(net_output_delta)
        with self.breaker.reserve_for_write(
            len(data),
            peak_temp_bytes=peak_temp_bytes,
            net_output_delta=eff_net_delta,
        ) as reservation:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self._unique_tmp_path(target_path)
            staging_done = False
            try:
                with open(tmp_path, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                staging_done = True
            except BaseException:
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)
                raise

            if before_replace_hook is not None:
                try:
                    before_replace_hook(tmp_path, target_path)
                except BaseException:
                    # Preserves intentionally staged .tmp on crash hook; track physical orphan bytes cleanly
                    if staging_done and tmp_path.exists():
                        reservation.leftover_orphan_bytes = tmp_path.stat().st_size
                    raise

            try:
                os.replace(tmp_path, target_path)
            except BaseException:
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)
                raise
            reservation.committed = True
            reservation.net_delta = eff_net_delta
        return hashlib.sha256(data).hexdigest()

    def _append_jsonl_locked(self, target: pathlib.Path, record: Mapping[str, Any]) -> Dict[str, Any]:
        raw_line = canonical_json_bytes(dict(record))
        with self.breaker.reserve_for_write(
            len(raw_line),
            peak_temp_bytes=len(raw_line),
            net_output_delta=len(raw_line),
        ) as reservation:
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "ab") as fh:
                fh.write(raw_line)
                fh.flush()
                os.fsync(fh.fileno())
            reservation.committed = True
            reservation.net_delta = len(raw_line)
        return {
            "path": str(target),
            "bytes_appended": len(raw_line),
            "line_sha256": hashlib.sha256(raw_line).hexdigest(),
        }

    def append_jsonl_record(self, rel_path: str, record: Mapping[str, Any]) -> Dict[str, Any]:
        """Append one deterministic secret-scrubbed JSON line inside atomic thread/process guard."""
        target = self._resolve_contained_path(rel_path)
        with self._critical_write_guard():
            return self._append_jsonl_locked(target, record)

    def append_health_event(self, event: HealthEvent) -> Dict[str, Any]:
        day_str = event.event_ts_utc.astimezone(timezone.utc).strftime("%Y-%m-%d")
        return self.append_jsonl_record(
            f"feed_health/health_{day_str}.jsonl",
            {
                "schema_version": SCHEMA_VERSION,
                "event_timestamp_utc": event.event_ts_utc.isoformat(),
                "received_timestamp_utc": event.received_timestamp_utc.isoformat(),
                "feed_identity": event.feed_identity,
                "event_kind": event.event_kind,
                "severity": event.severity,
                "message": event.message,
                "details": event.details,
            },
        )

    @staticmethod
    def _validate_monthly_partition_inputs(year_month: str, bars: Sequence[AggregatedBar5m]) -> str:
        """Strictly verify calendar YYYY-MM and timezone-aware UTC bar partition membership before I/O."""
        if not bars:
            raise ValueError("Cannot write empty monthly bar batch")
        if not isinstance(year_month, str) or not _YEAR_MONTH_RE.match(year_month):
            raise ShadowSafetyError(f"Invalid year_month format (expected calendar-valid YYYY-MM): {year_month!r}")
        try:
            datetime.strptime(year_month, "%Y-%m")
        except ValueError as exc:
            raise ShadowSafetyError(f"Invalid calendar year_month {year_month!r}: {exc}") from exc

        for idx, bar in enumerate(bars):
            for attr_name in ("timestamp_start_utc", "timestamp_end_utc", "event_timestamp_utc", "received_timestamp_utc"):
                ts_val = getattr(bar, attr_name, None)
                if not isinstance(ts_val, datetime) or ts_val.tzinfo is None or ts_val.utcoffset() is None:
                    raise ShadowSafetyError(
                        f"Bar[{idx}] ({getattr(bar, 'symbol', '?')}) {attr_name} must be timezone-aware (UTC); got {ts_val!r}"
                    )
            ts_utc = bar.timestamp_start_utc.astimezone(timezone.utc)
            bar_ym = ts_utc.strftime("%Y-%m")
            if bar_ym != year_month:
                raise ShadowSafetyError(
                    f"Monthly partition mismatch at bar[{idx}] ({bar.symbol}): UTC month {bar_ym!r} "
                    f"({ts_utc.isoformat()}) does not belong to target partition {year_month!r}"
                )
        return year_month

    def write_monthly_bars_parquet(
        self,
        *,
        year_month: str,
        feed_subdir: str,
        bars: Sequence[AggregatedBar5m],
        before_replace_hook: Optional[Callable[[pathlib.Path, pathlib.Path], None]] = None,
    ) -> Dict[str, Any]:
        """Deterministically merge, deduplicate, conflict-check, and atomically replace monthly Zstd Parquet."""
        validated_ym = self._validate_monthly_partition_inputs(year_month, bars)

        target_rel = f"{feed_subdir}/{validated_ym}/bars_5m_{validated_ym}.parquet"
        target_path = self._resolve_contained_path(target_rel)
        checksum_path = self._resolve_contained_path("daily_checksums.jsonl")

        with self._critical_write_guard():
            existing_rows: Dict[Tuple[str, datetime, str], AggregatedBar5m] = {}
            existing_bytes = 0
            if target_path.exists():
                existing_bytes = target_path.stat().st_size
                existing_rows = _bars_from_arrow_table(pq.read_table(target_path))
                for ex_key in existing_rows:
                    ex_ym = ex_key[1].astimezone(timezone.utc).strftime("%Y-%m")
                    if ex_ym != validated_ym:
                        raise StorageConflictError(
                            f"Existing monthly file {target_path} contains bar outside {validated_ym!r}: {ex_key}"
                        )

            merged_rows = dict(existing_rows)
            duplicate_count = 0
            for bar in bars:
                key = _bar_canonical_key(bar)
                prev = merged_rows.get(key)
                if prev is not None:
                    if _bar_comparison_tuple(prev) == _bar_comparison_tuple(bar):
                        duplicate_count += 1
                        continue
                    raise StorageConflictError(
                        f"Conflicting observation for canonical key {key}: existing={_bar_comparison_tuple(prev)} "
                        f"vs incoming={_bar_comparison_tuple(bar)}"
                    )
                merged_rows[key] = bar

            ordered = sorted(merged_rows.values(), key=lambda b: (b.symbol, b.timestamp_start_utc, b.feed_identity))
            table = pa.table(
                {
                    "schema_version": [b.schema_version for b in ordered],
                    "symbol": [b.symbol for b in ordered],
                    "exchange": [b.exchange for b in ordered],
                    "feed_identity": [b.feed_identity for b in ordered],
                    "timeframe": [b.timeframe for b in ordered],
                    "session_identity": [b.session_identity for b in ordered],
                    "trading_date_ny": [b.trading_date_ny for b in ordered],
                    "timestamp_start_utc": [b.timestamp_start_utc for b in ordered],
                    "timestamp_end_utc": [b.timestamp_end_utc for b in ordered],
                    "event_timestamp_utc": [b.event_timestamp_utc for b in ordered],
                    "received_timestamp_utc": [b.received_timestamp_utc for b in ordered],
                    "source_sequence_id": [b.source_sequence_id for b in ordered],
                    "provenance_metadata_json": [b.provenance_metadata_json for b in ordered],
                    "open": [b.open.quantize(_QUANT12) for b in ordered],
                    "high": [b.high.quantize(_QUANT12) for b in ordered],
                    "low": [b.low.quantize(_QUANT12) for b in ordered],
                    "close": [b.close.quantize(_QUANT12) for b in ordered],
                    "volume": [b.volume.quantize(_QUANT12) for b in ordered],
                    "observed_sub_bars": [b.observed_sub_bars for b in ordered],
                    "quality_state": [b.quality_state for b in ordered],
                    "late_revision_count": [b.late_revision_count for b in ordered],
                },
                schema=SHADOW_BAR_ARROW_SCHEMA,
            )

            sink = pa.BufferOutputStream()
            pq.write_table(table, sink, compression="ZSTD")
            raw_parquet = sink.getvalue().to_pybytes()

            # Pre-check peak concurrent space (existing monthly file + unique temp file coexist until os.replace)
            net_delta = len(raw_parquet) - existing_bytes
            file_sha = self._atomic_write_bytes_locked(
                target_path,
                raw_parquet,
                peak_temp_bytes=len(raw_parquet),
                net_output_delta=net_delta,
                before_replace_hook=before_replace_hook,
            )

            checksum_entry = self._append_jsonl_locked(
                checksum_path,
                {
                    "recorded_utc": datetime.now(timezone.utc).isoformat(),
                    "partition_path": target_rel,
                    "row_count": len(ordered),
                    "duplicates_skipped": duplicate_count,
                    "bytes": len(raw_parquet),
                    "file_sha256": file_sha,
                    "schema_version": SCHEMA_VERSION,
                    "feed_identity": ordered[0].feed_identity,
                },
            )
            return {
                "partition_path": str(target_path),
                "row_count": len(ordered),
                "duplicates_skipped": duplicate_count,
                "bytes": len(raw_parquet),
                "file_sha256": file_sha,
                "checksum_record_sha256": checksum_entry["line_sha256"],
            }

    def cleanup_stale_temp_files(self, *, max_age_seconds: int = 86400, now_epoch: Optional[float] = None) -> List[str]:
        """Safely remove ONLY stale .tmp staging artifacts older than max_age_seconds and reconcile ledger."""
        if not self._resolved_root.exists():
            return []
        cutoff = (now_epoch if now_epoch is not None else time.time()) - float(max_age_seconds)
        expire_all_now = (max_age_seconds <= 0 and now_epoch is None)
        removed: List[str] = []
        freed_bytes = 0
        with self._critical_write_guard():
            for p in self._resolved_root.rglob("*.tmp"):
                if p.is_file() and (expire_all_now or p.stat().st_mtime <= cutoff):
                    sz = p.stat().st_size
                    p.unlink()
                    freed_bytes += sz
                    removed.append(str(p))
            if freed_bytes > 0:
                self.breaker._reconcile_disk_change_locked(-freed_bytes)
        return removed

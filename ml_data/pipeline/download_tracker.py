"""Milestone C: Persistent Download Integrity Tracker (DIT) & Raw-to-Normalized Reconciliation."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..storage.canonical_schema import CanonicalCandle
from ..storage.manifests import DatasetManifest, verify_manifest
from ..storage.parquet import read_candles_parquet, win_long_path
from ..us.exceptions import AlpacaInputError, AlpacaPaginationIncompleteError
from .quality import QualityReport
from .storage_layers import RawArchiveRecord, _sanitize_request_metadata

UTC = timezone.utc


class ChunkState(str, Enum):
    PENDING = "PENDING"
    REQUESTING = "REQUESTING"
    PAGINATION_IN_PROGRESS = "PAGINATION_IN_PROGRESS"
    PAGINATION_EXHAUSTED = "PAGINATION_EXHAUSTED"
    RAW_ARCHIVED = "RAW_ARCHIVED"
    NORMALIZED = "NORMALIZED"
    RECONCILED = "RECONCILED"
    VALIDATED = "VALIDATED"
    COMPLETE = "COMPLETE"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"


ALLOWED_CHUNK_TRANSITIONS: Dict[ChunkState, frozenset[ChunkState]] = {
    ChunkState.PENDING: frozenset({ChunkState.REQUESTING, ChunkState.PARTIAL, ChunkState.FAILED}),
    ChunkState.REQUESTING: frozenset(
        {ChunkState.PAGINATION_IN_PROGRESS, ChunkState.PAGINATION_EXHAUSTED, ChunkState.PARTIAL, ChunkState.FAILED}
    ),
    ChunkState.PAGINATION_IN_PROGRESS: frozenset(
        {ChunkState.PAGINATION_IN_PROGRESS, ChunkState.PAGINATION_EXHAUSTED, ChunkState.PARTIAL, ChunkState.FAILED}
    ),
    ChunkState.PAGINATION_EXHAUSTED: frozenset({ChunkState.RAW_ARCHIVED, ChunkState.PARTIAL, ChunkState.FAILED}),
    ChunkState.RAW_ARCHIVED: frozenset({ChunkState.NORMALIZED, ChunkState.FAILED}),
    ChunkState.NORMALIZED: frozenset({ChunkState.RECONCILED, ChunkState.FAILED}),
    ChunkState.RECONCILED: frozenset({ChunkState.VALIDATED, ChunkState.PARTIAL, ChunkState.FAILED}),
    ChunkState.VALIDATED: frozenset({ChunkState.COMPLETE, ChunkState.PARTIAL, ChunkState.FAILED}),
    ChunkState.COMPLETE: frozenset({ChunkState.COMPLETE}),
    ChunkState.PARTIAL: frozenset({ChunkState.REQUESTING, ChunkState.FAILED}),
    ChunkState.FAILED: frozenset({ChunkState.REQUESTING}),
}


class ChunkStateTransitionError(ValueError):
    """Raised when an invalid or unverified chunk state transition is attempted."""


@dataclass(frozen=True)
class DownloadPageRecord:
    execution_id: str
    chunk_id: str
    instrument_id: str
    historical_symbol: str
    timeframe: str
    requested_start_utc: str
    requested_end_utc: str
    feed: str
    adjustment_mode: str
    endpoint: str
    query_params: Dict[str, Any]
    request_timestamp_utc: str
    response_status: int
    response_timestamp_utc: str
    page_index: int
    page_token_sent: Optional[str]
    next_page_token: Optional[str]
    returned_record_count: int
    retry_count: int
    rate_limit_remaining: Optional[int]
    rate_limit_reset: Optional[str]
    response_sha256: str
    raw_archive_path: str
    error_message: Optional[str] = None


@dataclass(frozen=True)
class ReconciliationReport:
    chunk_id: str
    dataset_id: str
    dataset_version: str
    passed: bool
    retrieved_records: int
    accepted_records: int
    explicitly_rejected_records: int
    verified_duplicates: int
    outside_scope_excluded: int
    normalized_row_count: int
    parquet_row_count: int
    manifest_row_count: int
    unique_canonical_keys: int
    raw_pages_expected: int
    raw_pages_verified: int
    pagination_exhausted: bool
    raw_hashes_verified: bool
    manifest_verified: bool
    exclusion_breakdown: Dict[str, int]
    discrepancies: Tuple[str, ...]


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    w_path = Path(win_long_path(str(path)))
    w_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(f"{w_path}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, w_path)


def _atomic_write_json(path: Path, payload: Any) -> str:
    raw = (json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")
    _atomic_write_bytes(path, raw)
    return _sha256_bytes(raw)


class DownloadIntegrityTracker:
    """Persistent crash-safe ledger of Alpaca SIP requests, pages, chunk state transitions, and page archives."""

    def __init__(self, root_dir: str, *, db_filename: str = "download_integrity_ledger.sqlite3") -> None:
        self.root_dir = Path(root_dir)
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.pages_dir = self.root_dir / "pages"
        self.pages_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root_dir / db_filename
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        with self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS chunks (
                    chunk_id TEXT PRIMARY KEY,
                    execution_id TEXT NOT NULL,
                    instrument_id TEXT NOT NULL,
                    historical_symbol TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    requested_start_utc TEXT NOT NULL,
                    requested_end_utc TEXT NOT NULL,
                    feed TEXT NOT NULL,
                    adjustment_mode TEXT NOT NULL,
                    state TEXT NOT NULL,
                    pages_fetched INTEGER NOT NULL DEFAULT 0,
                    pagination_exhausted INTEGER NOT NULL DEFAULT 0,
                    last_next_page_token TEXT,
                    returned_records_total INTEGER NOT NULL DEFAULT 0,
                    raw_archived INTEGER NOT NULL DEFAULT 0,
                    normalized INTEGER NOT NULL DEFAULT 0,
                    reconciled INTEGER NOT NULL DEFAULT 0,
                    validated INTEGER NOT NULL DEFAULT 0,
                    retry_total INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT,
                    updated_at_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS page_ledger (
                    chunk_id TEXT NOT NULL,
                    page_index INTEGER NOT NULL,
                    execution_id TEXT NOT NULL,
                    instrument_id TEXT NOT NULL,
                    historical_symbol TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    requested_start_utc TEXT NOT NULL,
                    requested_end_utc TEXT NOT NULL,
                    feed TEXT NOT NULL,
                    adjustment_mode TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    query_params_json TEXT NOT NULL,
                    request_timestamp_utc TEXT NOT NULL,
                    response_status INTEGER NOT NULL,
                    response_timestamp_utc TEXT NOT NULL,
                    page_token_sent TEXT,
                    next_page_token TEXT,
                    returned_record_count INTEGER NOT NULL,
                    retry_count INTEGER NOT NULL,
                    rate_limit_remaining INTEGER,
                    rate_limit_reset TEXT,
                    response_sha256 TEXT NOT NULL,
                    raw_archive_path TEXT NOT NULL,
                    error_message TEXT,
                    PRIMARY KEY (chunk_id, page_index)
                );

                CREATE TABLE IF NOT EXISTS chunk_state_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chunk_id TEXT NOT NULL,
                    from_state TEXT,
                    to_state TEXT NOT NULL,
                    reason TEXT,
                    changed_at_utc TEXT NOT NULL
                );
                """
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def register_chunk(
        self,
        *,
        chunk_id: str,
        execution_id: str,
        instrument_id: str,
        historical_symbol: str,
        timeframe: str,
        requested_start_utc: str,
        requested_end_utc: str,
        feed: str = "sip",
        adjustment_mode: str = "raw",
    ) -> ChunkState:
        if feed.strip().lower() != "sip":
            raise AlpacaInputError(f"DownloadIntegrityTracker enforces feed='sip' (got {feed!r})")
        if adjustment_mode.strip().lower() != "raw":
            raise AlpacaInputError(f"DownloadIntegrityTracker enforces adjustment='raw' (got {adjustment_mode!r})")
        now = datetime.now(tz=UTC).isoformat()
        with self._lock, self._conn:
            row = self._conn.execute("SELECT state FROM chunks WHERE chunk_id = ?", (chunk_id,)).fetchone()
            if row is not None:
                return ChunkState(str(row["state"]))
            self._conn.execute(
                """
                INSERT INTO chunks (
                    chunk_id, execution_id, instrument_id, historical_symbol, timeframe,
                    requested_start_utc, requested_end_utc, feed, adjustment_mode, state, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chunk_id,
                    execution_id,
                    instrument_id,
                    historical_symbol,
                    timeframe,
                    requested_start_utc,
                    requested_end_utc,
                    "sip",
                    "raw",
                    ChunkState.PENDING.value,
                    now,
                ),
            )
            self._conn.execute(
                "INSERT INTO chunk_state_history (chunk_id, from_state, to_state, reason, changed_at_utc) VALUES (?, ?, ?, ?, ?)",
                (chunk_id, None, ChunkState.PENDING.value, "registered", now),
            )
        return ChunkState.PENDING

    def transition_chunk(self, chunk_id: str, to_state: ChunkState, *, reason: str = "") -> ChunkState:
        now = datetime.now(tz=UTC).isoformat()
        with self._lock, self._conn:
            row = self._conn.execute("SELECT * FROM chunks WHERE chunk_id = ?", (chunk_id,)).fetchone()
            if row is None:
                raise ChunkStateTransitionError(f"Unknown chunk_id: {chunk_id!r}")
            cur_state = ChunkState(str(row["state"]))
            allowed = ALLOWED_CHUNK_TRANSITIONS[cur_state]
            if to_state not in allowed:
                raise ChunkStateTransitionError(f"Invalid transition for {chunk_id}: {cur_state.value} -> {to_state.value}")

            # Gate invariants for terminal COMPLETE transition
            if to_state is ChunkState.COMPLETE:
                if not int(row["pagination_exhausted"]):
                    raise ChunkStateTransitionError(f"Cannot mark {chunk_id} COMPLETE: pagination_exhausted is False")
                if not int(row["raw_archived"]):
                    raise ChunkStateTransitionError(f"Cannot mark {chunk_id} COMPLETE: raw_archived is False")
                if not int(row["reconciled"]):
                    raise ChunkStateTransitionError(f"Cannot mark {chunk_id} COMPLETE: reconciled is False")
                if not int(row["validated"]):
                    raise ChunkStateTransitionError(f"Cannot mark {chunk_id} COMPLETE: validated is False")

            extra_cols = ""
            if to_state is ChunkState.PAGINATION_EXHAUSTED:
                extra_cols = ", pagination_exhausted = 1"
            elif to_state is ChunkState.RAW_ARCHIVED:
                extra_cols = ", raw_archived = 1"
            elif to_state is ChunkState.NORMALIZED:
                extra_cols = ", normalized = 1"
            elif to_state is ChunkState.RECONCILED:
                extra_cols = ", reconciled = 1"
            elif to_state is ChunkState.VALIDATED:
                extra_cols = ", validated = 1"

            self._conn.execute(
                f"UPDATE chunks SET state = ?, error_message = COALESCE(?, error_message), updated_at_utc = ? {extra_cols} WHERE chunk_id = ?",
                (
                    to_state.value,
                    reason if to_state in (ChunkState.FAILED, ChunkState.PARTIAL) and reason else None,
                    now,
                    chunk_id,
                ),
            )
            self._conn.execute(
                "INSERT INTO chunk_state_history (chunk_id, from_state, to_state, reason, changed_at_utc) VALUES (?, ?, ?, ?, ?)",
                (chunk_id, cur_state.value, to_state.value, reason, now),
            )
        return to_state

    def record_page(
        self,
        *,
        chunk_id: str,
        execution_id: str,
        instrument_id: str,
        historical_symbol: str,
        timeframe: str,
        requested_start_utc: str,
        requested_end_utc: str,
        feed: str,
        adjustment_mode: str,
        endpoint: str,
        query_params: Mapping[str, Any],
        request_timestamp_utc: str,
        response_status: int,
        response_timestamp_utc: str,
        page_index: int,
        page_token_sent: Optional[str],
        next_page_token: Optional[str],
        response_body: Mapping[str, Any],
        returned_record_count: int,
        retry_count: int = 0,
        headers: Optional[Mapping[str, Any]] = None,
    ) -> DownloadPageRecord:
        if feed.strip().lower() != "sip":
            raise AlpacaInputError(f"IEX or non-SIP feed forbidden in page ledger: {feed!r}")
        resp_feed = response_body.get("feed")
        if resp_feed is not None and str(resp_feed).strip().lower() != "sip":
            raise AlpacaInputError(f"Provider returned non-SIP feed {resp_feed!r}")

        sanitized_params = _sanitize_request_metadata(dict(query_params))
        sanitized_headers = _sanitize_request_metadata(dict(headers or {}))
        canonical_body_bytes = json.dumps(dict(response_body), sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        response_sha = _sha256_bytes(canonical_body_bytes)

        # Detect repeated pagination token loops
        with self._lock:
            seen_rows = self._conn.execute(
                "SELECT page_index, page_token_sent, next_page_token, response_sha256, raw_archive_path FROM page_ledger WHERE chunk_id = ? ORDER BY page_index",
                (chunk_id,),
            ).fetchall()

        seen_tokens: Set[str] = {str(r["page_token_sent"]) for r in seen_rows if r["page_token_sent"]}
        for r in seen_rows:
            if int(r["page_index"]) == page_index:
                # Duplicate delivery check across retries
                if str(r["response_sha256"]) != response_sha:
                    raise ValueError(
                        f"Page conflict on retry for {chunk_id} page {page_index}: "
                        f"existing {r['response_sha256']} != {response_sha}"
                    )
                return self._row_to_page_record(chunk_id, page_index)

        if next_page_token:
            npt_str = str(next_page_token)
            if page_token_sent and npt_str == str(page_token_sent):
                raise AlpacaPaginationIncompleteError(
                    f"Pagination loop detected for {chunk_id} at page {page_index}: next_page_token repeats page_token_sent"
                )
            if npt_str in seen_tokens:
                raise AlpacaPaginationIncompleteError(
                    f"Pagination loop detected for {chunk_id} at page {page_index}: next_page_token already visited"
                )

        # Persist raw gzip page atomically before recording ledger metadata
        safe_cid = hashlib.sha256(chunk_id.encode("utf-8")).hexdigest()[:16]
        page_gz = self.pages_dir / f"{safe_cid}_p{page_index:05d}.json.gz"
        compressed = gzip.compress(canonical_body_bytes, mtime=0)
        _atomic_write_bytes(page_gz, compressed)

        rl_rem: Optional[int] = None
        for hk in ("x-ratelimit-remaining", "X-RateLimit-Remaining"):
            if hk in sanitized_headers:
                try:
                    rl_rem = int(sanitized_headers[hk])
                except Exception:
                    pass
                break
        rl_reset: Optional[str] = None
        for hk in ("x-ratelimit-reset", "X-RateLimit-Reset"):
            if hk in sanitized_headers:
                rl_reset = str(sanitized_headers[hk])
                break

        now = datetime.now(tz=UTC).isoformat()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO page_ledger (
                    chunk_id, page_index, execution_id, instrument_id, historical_symbol,
                    timeframe, requested_start_utc, requested_end_utc, feed, adjustment_mode,
                    endpoint, query_params_json, request_timestamp_utc, response_status,
                    response_timestamp_utc, page_token_sent, next_page_token,
                    returned_record_count, retry_count, rate_limit_remaining, rate_limit_reset,
                    response_sha256, raw_archive_path, error_message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chunk_id,
                    page_index,
                    execution_id,
                    instrument_id,
                    historical_symbol,
                    timeframe,
                    requested_start_utc,
                    requested_end_utc,
                    "sip",
                    "raw",
                    endpoint,
                    json.dumps(sanitized_params, sort_keys=True, separators=(",", ":")),
                    request_timestamp_utc,
                    int(response_status),
                    response_timestamp_utc,
                    page_token_sent,
                    next_page_token,
                    int(returned_record_count),
                    int(retry_count),
                    rl_rem,
                    rl_reset,
                    response_sha,
                    str(page_gz).replace("\\", "/"),
                    None,
                ),
            )
            cur_chunk = self._conn.execute("SELECT state FROM chunks WHERE chunk_id = ?", (chunk_id,)).fetchone()
            cur_st = ChunkState(str(cur_chunk["state"])) if cur_chunk else ChunkState.PENDING
            target_st = ChunkState.PAGINATION_EXHAUSTED if not next_page_token else ChunkState.PAGINATION_IN_PROGRESS
            if cur_st in (ChunkState.PENDING, ChunkState.PARTIAL, ChunkState.FAILED):
                self._conn.execute(
                    "UPDATE chunks SET state = ?, updated_at_utc = ? WHERE chunk_id = ?",
                    (ChunkState.REQUESTING.value, now, chunk_id),
                )
            self._conn.execute(
                """
                UPDATE chunks
                SET state = ?,
                    pages_fetched = pages_fetched + 1,
                    pagination_exhausted = ?,
                    last_next_page_token = ?,
                    returned_records_total = returned_records_total + ?,
                    retry_total = retry_total + ?,
                    updated_at_utc = ?
                WHERE chunk_id = ?
                """,
                (
                    target_st.value,
                    1 if not next_page_token else 0,
                    next_page_token,
                    int(returned_record_count),
                    int(retry_count),
                    now,
                    chunk_id,
                ),
            )

        return DownloadPageRecord(
            execution_id=execution_id,
            chunk_id=chunk_id,
            instrument_id=instrument_id,
            historical_symbol=historical_symbol,
            timeframe=timeframe,
            requested_start_utc=requested_start_utc,
            requested_end_utc=requested_end_utc,
            feed="sip",
            adjustment_mode="raw",
            endpoint=endpoint,
            query_params=sanitized_params,
            request_timestamp_utc=request_timestamp_utc,
            response_status=int(response_status),
            response_timestamp_utc=response_timestamp_utc,
            page_index=page_index,
            page_token_sent=page_token_sent,
            next_page_token=next_page_token,
            returned_record_count=int(returned_record_count),
            retry_count=int(retry_count),
            rate_limit_remaining=rl_rem,
            rate_limit_reset=rl_reset,
            response_sha256=response_sha,
            raw_archive_path=str(page_gz).replace("\\", "/"),
            error_message=None,
        )

    def _row_to_page_record(self, chunk_id: str, page_index: int) -> DownloadPageRecord:
        with self._lock:
            r = self._conn.execute(
                "SELECT * FROM page_ledger WHERE chunk_id = ? AND page_index = ?",
                (chunk_id, page_index),
            ).fetchone()
        if r is None:
            raise KeyError(f"Page not found: {chunk_id}#{page_index}")
        return DownloadPageRecord(
            execution_id=r["execution_id"],
            chunk_id=r["chunk_id"],
            instrument_id=r["instrument_id"],
            historical_symbol=r["historical_symbol"],
            timeframe=r["timeframe"],
            requested_start_utc=r["requested_start_utc"],
            requested_end_utc=r["requested_end_utc"],
            feed=r["feed"],
            adjustment_mode=r["adjustment_mode"],
            endpoint=r["endpoint"],
            query_params=json.loads(r["query_params_json"]),
            request_timestamp_utc=r["request_timestamp_utc"],
            response_status=int(r["response_status"]),
            response_timestamp_utc=r["response_timestamp_utc"],
            page_index=int(r["page_index"]),
            page_token_sent=r["page_token_sent"],
            next_page_token=r["next_page_token"],
            returned_record_count=int(r["returned_record_count"]),
            retry_count=int(r["retry_count"]),
            rate_limit_remaining=r["rate_limit_remaining"],
            rate_limit_reset=r["rate_limit_reset"],
            response_sha256=r["response_sha256"],
            raw_archive_path=r["raw_archive_path"],
            error_message=r["error_message"],
        )

    def get_resume_cursor(self, chunk_id: str) -> Dict[str, Any]:
        """Inspect verified persisted pages for crash recovery & duplicate-free resume."""
        with self._lock:
            c = self._conn.execute("SELECT * FROM chunks WHERE chunk_id = ?", (chunk_id,)).fetchone()
            pages = self._conn.execute(
                "SELECT page_index, next_page_token, response_sha256, raw_archive_path, returned_record_count "
                "FROM page_ledger WHERE chunk_id = ? ORDER BY page_index",
                (chunk_id,),
            ).fetchall()
        verified_pages = []
        for idx, r in enumerate(pages, start=1):
            p_path = Path(r["raw_archive_path"])
            if not p_path.is_file():
                break
            raw_body = gzip.decompress(p_path.read_bytes())
            if _sha256_bytes(raw_body) != r["response_sha256"]:
                break
            verified_pages.append(
                {
                    "page_index": int(r["page_index"]),
                    "next_page_token": r["next_page_token"],
                    "response_sha256": r["response_sha256"],
                    "raw_archive_path": r["raw_archive_path"],
                    "returned_record_count": int(r["returned_record_count"]),
                }
            )
        next_tok = verified_pages[-1]["next_page_token"] if verified_pages else None
        exhausted = bool(c and int(c["pagination_exhausted"]) == 1 and len(verified_pages) == len(pages) and next_tok is None)
        return {
            "chunk_id": chunk_id,
            "state": str(c["state"]) if c else None,
            "verified_page_count": len(verified_pages),
            "total_recorded_pages": len(pages),
            "next_page_token": next_tok,
            "pagination_exhausted": exhausted,
            "verified_pages": verified_pages,
        }

    def get_chunk_summary(self, chunk_id: str) -> Dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM chunks WHERE chunk_id = ?", (chunk_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown chunk_id: {chunk_id!r}")
        return dict(row)

    def summarize_all_chunks(self) -> Dict[str, Any]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM chunks ORDER BY chunk_id").fetchall()
            pg_count = self._conn.execute("SELECT COUNT(*) FROM page_ledger").fetchone()[0]
        state_counts: Dict[str, int] = {}
        retries = 0
        rows_total = 0
        exhausted = 0
        for r in rows:
            st = str(r["state"])
            state_counts[st] = state_counts.get(st, 0) + 1
            retries += int(r["retry_total"] or 0)
            rows_total += int(r["returned_records_total"] or 0)
            exhausted += int(r["pagination_exhausted"] or 0)
        return {
            "chunks_total": len(rows),
            "chunks_by_state": state_counts,
            "pages_total": int(pg_count),
            "pagination_exhausted_chunks": exhausted,
            "pagination_exhaustion_pct": round((exhausted / len(rows)) * 100.0, 4) if rows else 0.0,
            "returned_records_total": rows_total,
            "retry_total": retries,
        }


def reconcile_raw_to_canonical(
    *,
    chunk_id: str,
    raw_record: RawArchiveRecord,
    quality_report: QualityReport,
    rejected_records: Sequence[Mapping[str, Any]],
    normalized_candles: Sequence[CanonicalCandle],
    canonical_manifest_path: str,
    tracker: Optional[DownloadIntegrityTracker] = None,
) -> ReconciliationReport:
    """Enforce Retrieved == Accepted + Explicitly Rejected + Verified Duplicates across raw -> Parquet -> manifest."""
    discrepancies: List[str] = []
    exclusion_counts: Dict[str, int] = {}
    outside_scope_cnt = 0

    for rej in rejected_records:
        reason = str(rej.get("reason") or "UNKNOWN_REJECTION")
        exclusion_counts[reason] = exclusion_counts.get(reason, 0) + 1
        if "OUTSIDE" in reason.upper() or "SCOPE" in reason.upper():
            outside_scope_cnt += 1

    if quality_report.duplicate_count > 0:
        exclusion_counts["DUPLICATE_IDENTICAL_RECORD"] = (
            exclusion_counts.get("DUPLICATE_IDENTICAL_RECORD", 0) + quality_report.duplicate_count
        )

    retrieved = int(quality_report.original_row_count)
    accepted = int(quality_report.valid_unique_row_count)
    rejected_cnt = len(rejected_records)
    dup_cnt = int(quality_report.duplicate_count)
    if retrieved != accepted + rejected_cnt + dup_cnt:
        discrepancies.append(
            f"Reconciliation count mismatch: retrieved={retrieved} != accepted({accepted}) + rejected({rejected_cnt}) + duplicates({dup_cnt})"
        )

    # Verify raw archive payload hashes on disk
    raw_hashes_ok = True
    pagination_ok = bool(raw_record.pagination_complete)
    if not pagination_ok:
        discrepancies.append(f"Chunk {chunk_id} pagination_complete is False")

    if not os.path.isfile(win_long_path(raw_record.raw_gz_path)):
        raw_hashes_ok = False
        discrepancies.append(f"Raw archive missing: {raw_record.raw_gz_path}")
    else:
        raw_bytes = gzip.decompress(Path(win_long_path(raw_record.raw_gz_path)).read_bytes())
        actual_raw_sha = _sha256_bytes(raw_bytes)
        if actual_raw_sha != raw_record.raw_sha256:
            raw_hashes_ok = False
            discrepancies.append(f"Raw archive SHA-256 mismatch: expected {raw_record.raw_sha256}, got {actual_raw_sha}")
        else:
            decoded_bars = json.loads(raw_bytes.decode("utf-8"))
            if len(decoded_bars) != raw_record.row_count or len(decoded_bars) != retrieved:
                discrepancies.append(
                    f"Raw bar count mismatch: raw_gz={len(decoded_bars)}, meta={raw_record.row_count}, quality={retrieved}"
                )

    raw_pages_expected = int(raw_record.pages_fetched)
    raw_pages_verified = 0
    if raw_record.raw_pages_gz_path and raw_record.raw_pages_sha256:
        if not os.path.isfile(win_long_path(raw_record.raw_pages_gz_path)):
            raw_hashes_ok = False
            discrepancies.append(f"RECONCILIATION_FAILURE: raw pages archive missing: {raw_record.raw_pages_gz_path}")
        else:
            pages_raw = gzip.decompress(Path(win_long_path(raw_record.raw_pages_gz_path)).read_bytes())
            if _sha256_bytes(pages_raw) != raw_record.raw_pages_sha256:
                raw_hashes_ok = False
                discrepancies.append("RECONCILIATION_FAILURE: raw pages SHA-256 mismatch")
            else:
                pages_obj = json.loads(pages_raw.decode("utf-8"))
                raw_pages_verified = len(pages_obj)
                if pages_obj and pages_obj[-1].get("next_page_token") is not None:
                    pagination_ok = False
                    discrepancies.append("RECONCILIATION_FAILURE: last raw page still has non-null next_page_token")
    elif tracker is not None:
        try:
            cur_trk = tracker.get_resume_cursor(chunk_id)
            raw_pages_verified = int(cur_trk["verified_page_count"])
            if not cur_trk["pagination_exhausted"]:
                pagination_ok = False
                discrepancies.append(f"RECONCILIATION_FAILURE: tracker pagination not exhausted for {chunk_id}")
        except Exception as exc:
            raw_hashes_ok = False
            discrepancies.append(f"RECONCILIATION_FAILURE: tracker page ledger check failed: {exc}")
    elif raw_pages_expected > 0:
        raw_hashes_ok = False
        discrepancies.append(
            "RECONCILIATION_FAILURE: missing raw page archive evidence (raw_pages_gz_path/sha256 and tracker page ledger absent)"
        )

    if raw_pages_verified != raw_pages_expected:
        discrepancies.append(f"Raw page count mismatch: verified={raw_pages_verified} != expected={raw_pages_expected}")

    # Verify manifest, Parquet hashes, Parquet row counts, and unique keys
    manifest_verified = False
    parquet_rows_cnt = 0
    unique_keys_cnt = 0
    manifest_row_cnt = 0
    dataset_id = ""
    dataset_version = ""
    try:
        man: DatasetManifest = verify_manifest(canonical_manifest_path)
        manifest_verified = True
        dataset_id = man.dataset_id
        dataset_version = man.dataset_version
        manifest_row_cnt = int(man.row_count)

        parquet_candles: List[CanonicalCandle] = []
        for fp in man.file_paths:
            parquet_candles.extend(read_candles_parquet(fp))
        parquet_rows_cnt = len(parquet_candles)
        unique_keys = {
            (c.instrument_id, c.timeframe, c.adjustment_mode, c.timestamp_start_utc) for c in parquet_candles
        }
        unique_keys_cnt = len(unique_keys)
        if parquet_rows_cnt != unique_keys_cnt:
            discrepancies.append(f"Duplicate keys found inside canonical Parquet: rows={parquet_rows_cnt}, unique={unique_keys_cnt}")
        if parquet_rows_cnt != manifest_row_cnt:
            discrepancies.append(f"Parquet row count {parquet_rows_cnt} != manifest row_count {manifest_row_cnt}")
        if len(normalized_candles) != accepted:
            discrepancies.append(f"Normalized list {len(normalized_candles)} != quality accepted {accepted}")
        if parquet_rows_cnt != len(normalized_candles):
            discrepancies.append(f"Parquet row count {parquet_rows_cnt} != normalized row count {len(normalized_candles)}")
    except Exception as exc:
        discrepancies.append(f"Manifest/Parquet verification failed: {exc}")

    if tracker is not None:
        try:
            cur_chunk = tracker.get_chunk_summary(chunk_id)
            if not int(cur_chunk.get("pagination_exhausted") or 0):
                discrepancies.append(f"RECONCILIATION_FAILURE: chunk {chunk_id} pagination_exhausted is False in tracker")
            if int(cur_chunk["returned_records_total"]) != retrieved:
                discrepancies.append(
                    f"Download tracker record total {cur_chunk['returned_records_total']} != quality retrieved {retrieved}"
                )
        except KeyError:
            discrepancies.append(f"RECONCILIATION_FAILURE: chunk {chunk_id!r} missing from DownloadIntegrityTracker")

    passed = len(discrepancies) == 0
    return ReconciliationReport(
        chunk_id=chunk_id,
        dataset_id=dataset_id,
        dataset_version=dataset_version,
        passed=passed,
        retrieved_records=retrieved,
        accepted_records=accepted,
        explicitly_rejected_records=rejected_cnt,
        verified_duplicates=dup_cnt,
        outside_scope_excluded=outside_scope_cnt,
        normalized_row_count=len(normalized_candles),
        parquet_row_count=parquet_rows_cnt,
        manifest_row_count=manifest_row_cnt,
        unique_canonical_keys=unique_keys_cnt,
        raw_pages_expected=raw_pages_expected,
        raw_pages_verified=raw_pages_verified,
        pagination_exhausted=pagination_ok,
        raw_hashes_verified=raw_hashes_ok,
        manifest_verified=manifest_verified,
        exclusion_breakdown=exclusion_counts,
        discrepancies=tuple(discrepancies),
    )


def complete_chunk_lifecycle(
    tracker: DownloadIntegrityTracker,
    *,
    chunk_id: str,
    raw_record: RawArchiveRecord,
    quality_report: QualityReport,
    rejected_records: Sequence[Mapping[str, Any]],
    normalized_candles: Sequence[CanonicalCandle],
    canonical_manifest_path: str,
) -> ReconciliationReport:
    """Drive verified chunk transitions RAW_ARCHIVED -> NORMALIZED -> RECONCILED -> VALIDATED -> COMPLETE."""
    cur_state = str(tracker.get_chunk_summary(chunk_id)["state"])
    if cur_state == ChunkState.COMPLETE.value:
        rep = reconcile_raw_to_canonical(
            chunk_id=chunk_id,
            raw_record=raw_record,
            quality_report=quality_report,
            rejected_records=rejected_records,
            normalized_candles=normalized_candles,
            canonical_manifest_path=canonical_manifest_path,
            tracker=tracker,
        )
        if not rep.passed:
            raise ValueError(f"Resumed chunk {chunk_id} failed raw-to-canonical reconciliation: {list(rep.discrepancies)}")
        return rep

    tracker.transition_chunk(chunk_id, ChunkState.RAW_ARCHIVED, reason=f"raw_sha256={raw_record.raw_sha256}")
    tracker.transition_chunk(chunk_id, ChunkState.NORMALIZED, reason=f"normalized_rows={len(normalized_candles)}")
    rep = reconcile_raw_to_canonical(
        chunk_id=chunk_id,
        raw_record=raw_record,
        quality_report=quality_report,
        rejected_records=rejected_records,
        normalized_candles=normalized_candles,
        canonical_manifest_path=canonical_manifest_path,
        tracker=tracker,
    )
    if not rep.passed:
        tracker.transition_chunk(chunk_id, ChunkState.FAILED, reason="; ".join(rep.discrepancies)[:250])
        raise ValueError(f"Chunk {chunk_id} failed raw-to-canonical reconciliation: {list(rep.discrepancies)}")
    tracker.transition_chunk(chunk_id, ChunkState.RECONCILED, reason=f"parquet_rows={rep.parquet_row_count}")
    if (
        quality_report.invalid_ohlcv_count > 0
        or quality_report.impossible_ohlc_count > 0
        or quality_report.feed_mismatch_count > 0
    ):
        tracker.transition_chunk(chunk_id, ChunkState.FAILED, reason="candle quality violations detected")
        raise ValueError(f"Chunk {chunk_id} failed candle quality validation")
    tracker.transition_chunk(chunk_id, ChunkState.VALIDATED, reason=f"quality_sha={quality_report.report_sha256}")
    tracker.transition_chunk(chunk_id, ChunkState.COMPLETE, reason=f"manifest_verified={rep.manifest_verified}")
    return rep

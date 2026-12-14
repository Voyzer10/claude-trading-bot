"""Workstream 9, 10, 11 & 13: 15m/1h Context Aggregation, 3-Layer Immutable Storage, Compaction, and Replay."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..calendars.us_equity import USEquityCalendarAdapter
from ..storage.canonical_schema import CanonicalCandle, resample_candles
from ..storage.candle_store import CanonicalCandleStore, _partition_content_hash
from ..storage.manifests import DatasetManifest, compute_file_sha256, verify_manifest
from ..storage.parquet import read_candles_parquet, win_long_path, write_candles_parquet
from .corporate_actions import (
    CORPORATE_ACTION_POLICY_VERSION,
    AdjustmentMode,
    CorporateActionEvent,
    apply_corporate_actions,
)
from .quality import NORMALIZATION_SEMANTICS_V1_LEGACY, QualityReport, measure_and_normalize_raw_bars

RAW_ARCHIVE_SCHEMA_VERSION = "2.0.0"
_FORBIDDEN_SECRET_KEYS = frozenset({"authorization", "apca-api-key-id", "apca-api-secret-key", "api_key", "api_secret", "secret", "password"})


def _sanitize_request_metadata(meta: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    if not meta:
        return {}
    clean: Dict[str, Any] = {}
    for k, v in meta.items():
        kl = k.lower()
        if any(sk in kl for sk in _FORBIDDEN_SECRET_KEYS):
            continue
        if isinstance(v, Mapping):
            clean[k] = _sanitize_request_metadata(v)
        else:
            clean[k] = v
    return clean


@dataclass(frozen=True)
class RawArchiveRecord:
    symbol: str
    instrument_id: str
    feed: str
    timeframe: str
    requested_start_utc: str
    requested_end_utc: str
    raw_gz_path: str
    meta_path: str
    raw_sha256: str
    row_count: int
    provider: str = "alpaca"
    endpoint: str = "/v2/stocks/bars"
    schema_version: str = RAW_ARCHIVE_SCHEMA_VERSION
    retrieval_timestamp_utc: str = ""
    pagination_complete: bool = True
    pages_fetched: int = 1
    response_status: int = 200
    request_ids: Tuple[str, ...] = ()
    page_tokens: Tuple[str, ...] = ()
    raw_pages_gz_path: Optional[str] = None
    raw_pages_sha256: Optional[str] = None


class RawProviderArchive:
    """Immutable RAW LAYER storing exact provider JSON responses and request metadata (never overwrites)."""

    def __init__(self, raw_root: str = os.path.join("data", "raw", "us", "alpaca", "bars_5m")) -> None:
        self.raw_root = raw_root

    def write_raw(
        self,
        *,
        symbol: str,
        instrument_id: str,
        feed: str,
        timeframe: str,
        requested_start_utc: datetime,
        requested_end_utc: datetime,
        raw_bars: Sequence[Mapping[str, Any]],
        request_metadata: Optional[Mapping[str, Any]] = None,
        raw_pages: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> RawArchiveRecord:
        if feed != "sip":
            raise ValueError(f"RawProviderArchive enforces feed='sip' (got {feed!r})")
        os.makedirs(win_long_path(self.raw_root), exist_ok=True)
        key_payload = {
            "instrument_id": instrument_id,
            "symbol": symbol,
            "feed": feed,
            "timeframe": timeframe,
            "start": requested_start_utc.astimezone(timezone.utc).isoformat(),
            "end": requested_end_utc.astimezone(timezone.utc).isoformat(),
        }
        key_hash = hashlib.sha256(json.dumps(key_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]
        gz_path = os.path.join(self.raw_root, f"{symbol}_{timeframe}_{feed}_{key_hash}.json.gz")
        meta_path = os.path.join(self.raw_root, f"{symbol}_{timeframe}_{feed}_{key_hash}.meta.json")
        pages_gz_path: Optional[str] = None
        pages_sha: Optional[str] = None
        pages_bytes = b""
        if raw_pages is not None:
            pages_gz_path = os.path.join(self.raw_root, f"{symbol}_{timeframe}_{feed}_{key_hash}.pages.json.gz")
            pages_bytes = json.dumps(list(raw_pages), sort_keys=True, separators=(",", ":")).encode("utf-8")
            pages_sha = hashlib.sha256(pages_bytes).hexdigest()

        raw_bytes = json.dumps(list(raw_bars), sort_keys=True, separators=(",", ":")).encode("utf-8")
        raw_sha = hashlib.sha256(raw_bytes).hexdigest()

        sanitized = _sanitize_request_metadata(request_metadata)
        req_ids = tuple(str(x) for x in sanitized.get("request_ids", ()))
        page_tokens = tuple(str(x) for x in sanitized.get("page_tokens", ()))

        w_gz = win_long_path(gz_path)
        w_meta = win_long_path(meta_path)
        if os.path.isfile(w_gz) and os.path.isfile(w_meta):
            with open(w_meta, encoding="utf-8") as fh:
                existing_meta = json.load(fh)
            if existing_meta.get("raw_sha256") != raw_sha:
                raise FileExistsError(f"Immutable RAW archive conflict at {gz_path}: existing SHA != new SHA")
            return RawArchiveRecord(
                symbol=existing_meta["symbol"],
                instrument_id=existing_meta["instrument_id"],
                feed=existing_meta["feed"],
                timeframe=existing_meta["timeframe"],
                requested_start_utc=existing_meta["requested_start_utc"],
                requested_end_utc=existing_meta["requested_end_utc"],
                raw_gz_path=existing_meta["raw_gz_path"],
                meta_path=existing_meta["meta_path"],
                raw_sha256=existing_meta["raw_sha256"],
                row_count=int(existing_meta["row_count"]),
                provider=existing_meta.get("provider", "alpaca"),
                endpoint=existing_meta.get("endpoint", "/v2/stocks/bars"),
                schema_version=existing_meta.get("schema_version", RAW_ARCHIVE_SCHEMA_VERSION),
                retrieval_timestamp_utc=existing_meta.get("retrieval_timestamp_utc", ""),
                pagination_complete=bool(existing_meta.get("pagination_complete", True)),
                pages_fetched=int(existing_meta.get("pages_fetched", 1)),
                response_status=int(existing_meta.get("response_status", 200)),
                request_ids=tuple(existing_meta.get("request_ids", ())),
                page_tokens=tuple(existing_meta.get("page_tokens", ())),
                raw_pages_gz_path=existing_meta.get("raw_pages_gz_path"),
                raw_pages_sha256=existing_meta.get("raw_pages_sha256"),
            )

        tmp_gz = f"{w_gz}.{os.getpid()}.{threading.get_ident()}.tmp"
        with gzip.open(tmp_gz, "wb", compresslevel=6) as gfh:
            gfh.write(raw_bytes)
        os.replace(tmp_gz, w_gz)

        if pages_gz_path is not None:
            w_pgz = win_long_path(pages_gz_path)
            tmp_pgz = f"{w_pgz}.{os.getpid()}.{threading.get_ident()}.tmp"
            with gzip.open(tmp_pgz, "wb", compresslevel=6) as pfh:
                pfh.write(pages_bytes)
            os.replace(tmp_pgz, w_pgz)

        rec = RawArchiveRecord(
            symbol=symbol,
            instrument_id=instrument_id,
            feed=feed,
            timeframe=timeframe,
            requested_start_utc=requested_start_utc.astimezone(timezone.utc).isoformat(),
            requested_end_utc=requested_end_utc.astimezone(timezone.utc).isoformat(),
            raw_gz_path=gz_path,
            meta_path=meta_path,
            raw_sha256=raw_sha,
            row_count=len(raw_bars),
            provider=str(sanitized.get("provider", "alpaca")),
            endpoint=str(sanitized.get("endpoint", "/v2/stocks/bars")),
            schema_version=RAW_ARCHIVE_SCHEMA_VERSION,
            retrieval_timestamp_utc=str(sanitized.get("retrieval_timestamp_utc") or datetime.now(timezone.utc).isoformat()),
            pagination_complete=bool(sanitized.get("pagination_complete", True)),
            pages_fetched=int(sanitized.get("pages_fetched", 1)),
            response_status=int(sanitized.get("response_status", 200)),
            request_ids=req_ids,
            page_tokens=page_tokens,
            raw_pages_gz_path=pages_gz_path,
            raw_pages_sha256=pages_sha,
        )
        tmp_meta = f"{w_meta}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp_meta, "w", encoding="utf-8") as mfh:
            meta_doc = asdict(rec)
            meta_doc["request_ids"] = list(req_ids)
            meta_doc["page_tokens"] = list(page_tokens)
            meta_doc["historical_symbol"] = symbol
            if sanitized:
                meta_doc["request_metadata"] = sanitized
            json.dump(meta_doc, mfh, indent=2, sort_keys=True)
        os.replace(tmp_meta, w_meta)
        return rec

    def load_record(
        self,
        *,
        symbol: str,
        instrument_id: str,
        requested_start_utc: datetime,
        requested_end_utc: datetime,
        feed: str = "sip",
        timeframe: str = "5m",
    ) -> Optional[RawArchiveRecord]:
        """The archived record for one request window (read-only), or None when it was never archived. Paths
        recorded at write time are rebased onto this archive's root when the dataset has since been moved."""
        key_payload = {
            "instrument_id": instrument_id,
            "symbol": symbol,
            "feed": feed,
            "timeframe": timeframe,
            "start": requested_start_utc.astimezone(timezone.utc).isoformat(),
            "end": requested_end_utc.astimezone(timezone.utc).isoformat(),
        }
        key_hash = hashlib.sha256(json.dumps(key_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]
        meta_path = os.path.join(self.raw_root, f"{symbol}_{timeframe}_{feed}_{key_hash}.meta.json")
        if not os.path.isfile(win_long_path(meta_path)):
            return None
        with open(win_long_path(meta_path), encoding="utf-8") as fh:
            m = json.load(fh)

        def _rebase(p: Optional[str]) -> Optional[str]:
            if not p or os.path.isfile(win_long_path(p)):
                return p
            return os.path.join(self.raw_root, os.path.basename(p.replace("\\", "/")))

        return RawArchiveRecord(
            symbol=m["symbol"],
            instrument_id=m["instrument_id"],
            feed=m["feed"],
            timeframe=m["timeframe"],
            requested_start_utc=m["requested_start_utc"],
            requested_end_utc=m["requested_end_utc"],
            raw_gz_path=str(_rebase(m["raw_gz_path"])),
            meta_path=meta_path,
            raw_sha256=m["raw_sha256"],
            row_count=int(m["row_count"]),
            provider=m.get("provider", "alpaca"),
            endpoint=m.get("endpoint", "/v2/stocks/bars"),
            schema_version=m.get("schema_version", RAW_ARCHIVE_SCHEMA_VERSION),
            retrieval_timestamp_utc=m.get("retrieval_timestamp_utc", ""),
            pagination_complete=bool(m.get("pagination_complete", True)),
            pages_fetched=int(m.get("pages_fetched", 1)),
            response_status=int(m.get("response_status", 200)),
            request_ids=tuple(m.get("request_ids", ())),
            page_tokens=tuple(m.get("page_tokens", ())),
            raw_pages_gz_path=_rebase(m.get("raw_pages_gz_path")),
            raw_pages_sha256=m.get("raw_pages_sha256"),
        )

    def read_raw_bars(self, gz_path: str, expected_sha256: str) -> Tuple[Dict[str, Any], ...]:
        with gzip.open(win_long_path(gz_path), "rb") as gfh:
            raw_bytes = gfh.read()
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if actual_sha != expected_sha256:
            raise ValueError(f"RAW archive SHA mismatch at {gz_path}: {actual_sha} != {expected_sha256}")
        return tuple(json.loads(raw_bytes.decode("utf-8")))

    def read_raw_pages(self, pages_gz_path: str, expected_sha256: str) -> Tuple[Dict[str, Any], ...]:
        with gzip.open(win_long_path(pages_gz_path), "rb") as gfh:
            pages_bytes = gfh.read()
        actual_sha = hashlib.sha256(pages_bytes).hexdigest()
        if actual_sha != expected_sha256:
            raise ValueError(f"RAW pages archive SHA mismatch at {pages_gz_path}: {actual_sha} != {expected_sha256}")
        return tuple(json.loads(pages_bytes.decode("utf-8")))


@dataclass(frozen=True)
class AggregationReport:
    target_timeframe: str
    source_candle_count: int
    output_candle_count: int
    source_start_utc: Optional[str]
    source_end_utc: Optional[str]
    partial_bucket_count: int
    aggregation_sha256: str


def aggregate_context_bars(
    candles_5m: Sequence[CanonicalCandle],
    *,
    target_timeframe: str,
    calendar: USEquityCalendarAdapter,
    partial_policy: str = "REJECT",
) -> Tuple[Tuple[CanonicalCandle, ...], AggregationReport]:
    """Deterministically aggregate validated 5m candles into 15m or 1h context candles."""
    if target_timeframe not in ("15m", "1h"):
        raise ValueError(f"target_timeframe must be '15m' or '1h' (got {target_timeframe!r})")
    if not candles_5m:
        empty_sha = _partition_content_hash(())
        return (), AggregationReport(target_timeframe, 0, 0, None, None, 0, empty_sha)

    agg = resample_candles(
        candles_5m,
        target_timeframe,
        partial_policy=partial_policy,
        calendar=calendar.inner,
    )
    partial_cnt = sum(1 for c in agg if "partial_resample_bucket" in c.quality_flags)
    src_starts = [c.timestamp_start_utc for c in candles_5m]
    src_ends = [c.timestamp_end_utc for c in candles_5m]
    agg_sha = _partition_content_hash(agg)
    return tuple(agg), AggregationReport(
        target_timeframe=target_timeframe,
        source_candle_count=len(candles_5m),
        output_candle_count=len(agg),
        source_start_utc=min(src_starts).isoformat(),
        source_end_utc=max(src_ends).isoformat(),
        partial_bucket_count=partial_cnt,
        aggregation_sha256=agg_sha,
    )


@dataclass(frozen=True)
class CompactionReport:
    output_path: str
    output_sha256: str
    input_partition_count: int
    input_row_count: int
    output_row_count: int
    exact_duplicates_removed: int
    conflicting_duplicates_count: int
    invalid_duplicates_count: int
    quarantined_keys: Tuple[str, ...]
    content_hash: str
    feeds: Tuple[str, ...]
    adjustment_modes: Tuple[str, ...]


def compact_parquet_partitions_detailed(
    partition_paths: Sequence[str],
    output_path: str,
    *,
    expected_input_sha256s: Optional[Mapping[str, str]] = None,
    conflict_policy: str = "FAIL",
) -> CompactionReport:
    """Compact immutable Parquet partitions with deterministic deduplication, conflict detection, and integrity checks."""
    if conflict_policy not in ("FAIL", "QUARANTINE"):
        raise ValueError(f"conflict_policy must be 'FAIL' or 'QUARANTINE' (got {conflict_policy!r})")
    candles: List[CanonicalCandle] = []
    for p in partition_paths:
        if expected_input_sha256s is not None and p in expected_input_sha256s:
            actual_p_sha = compute_file_sha256(p)
            if actual_p_sha != expected_input_sha256s[p]:
                raise ValueError(f"Input partition hash mismatch for {p}: {actual_p_sha} != {expected_input_sha256s[p]}")
        candles.extend(read_candles_parquet(p))

    feeds = tuple(sorted({c.provider_feed for c in candles}))
    adj_modes = tuple(sorted({c.adjustment_mode for c in candles}))
    if len(feeds) > 1:
        raise ValueError(f"Compaction refuses mixed feeds across partitions: {feeds}")
    if len(adj_modes) > 1:
        raise ValueError(f"Compaction refuses mixed adjustment_modes across partitions: {adj_modes}")

    by_key: Dict[Tuple[str, str, datetime, str, str], CanonicalCandle] = {}
    exact_dups = 0
    conflict_dups = 0
    invalid_dups = 0
    quarantined: List[str] = []

    def _econ_sig(c: CanonicalCandle) -> Tuple[Any, ...]:
        return (c.open, c.high, c.low, c.close, c.volume, c.provider_symbol)

    for c in candles:
        if c.open <= 0 or c.high <= 0 or c.low <= 0 or c.close <= 0 or c.high < c.low or c.volume < 0:
            invalid_dups += 1
            if conflict_policy == "FAIL":
                raise ValueError(f"Invalid candle encountered during compaction: {c.instrument_id}@{c.timestamp_start_utc.isoformat()}")
            quarantined.append(f"INVALID:{c.instrument_id}@{c.timestamp_start_utc.isoformat()}")
            continue
        key = (c.instrument_id, c.timeframe, c.timestamp_start_utc, c.adjustment_mode, c.provider_feed)
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = c
        elif _econ_sig(existing) == _econ_sig(c):
            exact_dups += 1
        else:
            conflict_dups += 1
            if conflict_policy == "FAIL":
                raise ValueError(f"Conflicting duplicate candle at key {key}")
            quarantined.append(f"CONFLICT:{c.instrument_id}@{c.timestamp_start_utc.isoformat()}")

    ordered = sorted(by_key.values(), key=lambda c: (c.instrument_id, c.timestamp_start_utc, c.adjustment_mode))
    write_candles_parquet(ordered, output_path)
    out_sha = compute_file_sha256(output_path)
    return CompactionReport(
        output_path=output_path,
        output_sha256=out_sha,
        input_partition_count=len(partition_paths),
        input_row_count=len(candles),
        output_row_count=len(ordered),
        exact_duplicates_removed=exact_dups,
        conflicting_duplicates_count=conflict_dups,
        invalid_duplicates_count=invalid_dups,
        quarantined_keys=tuple(quarantined),
        content_hash=_partition_content_hash(ordered),
        feeds=feeds,
        adjustment_modes=adj_modes,
    )


def rejected_counts_by_reason(rejected: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    """Rejected raw records counted by reason (sorted, deterministic)."""
    out: Dict[str, int] = {}
    for r in rejected:
        k = str(r.get("reason") or "UNKNOWN")
        out[k] = out.get(k, 0) + 1
    return dict(sorted(out.items()))


class ChunkBoundaryConflictError(ValueError):
    """Two chunks hold different records for the same canonical key. Carries every conflict for investigation."""

    def __init__(self, conflicts: Sequence[Mapping[str, Any]]) -> None:
        self.conflicts = tuple(dict(c) for c in conflicts)
        first = self.conflicts[0] if self.conflicts else {}
        super().__init__(
            f"{len(self.conflicts)} conflicting duplicate key(s) across chunks; first: {json.dumps(first, sort_keys=True, default=str)}"
        )


@dataclass(frozen=True)
class ChunkMergeReport:
    """What merging per-chunk candles into one series did: nothing is dropped without being counted here."""
    input_rows: int
    output_rows: int
    identical_duplicates_removed: int
    conflicting_keys: int
    quarantined_records: int
    duplicate_keys: Tuple[Dict[str, Any], ...]
    conflicts: Tuple[Dict[str, Any], ...]
    conflict_policy: str
    content_hash: str


def canonical_candle_key(c: CanonicalCandle) -> Tuple[str, str, datetime, str, str]:
    """Canonical uniqueness key: permanent instrument identity, timeframe, UTC bar start (+ adjustment and feed, which
    are never mixed in one dataset but keep keys distinct if they ever were)."""
    return (c.instrument_id, c.timeframe, c.timestamp_start_utc, c.adjustment_mode, c.provider_feed)


def _candle_record_signature(c: CanonicalCandle) -> Tuple[Any, ...]:
    """Everything that makes two records for one key the same observation (provenance ids excluded: the same bar
    retrieved in two chunks carries two different source snapshot ids)."""
    return (c.timestamp_end_utc, c.trading_date, c.trading_session, c.session_id, c.provider_symbol, c.open, c.high,
            c.low, c.close, c.volume, c.trade_count, c.quote_volume, c.quality_status)


def merge_chunk_candles(
    chunks: Sequence[Tuple[str, Sequence[CanonicalCandle]]],
    *,
    conflict_policy: str = "FAIL",
) -> Tuple[Tuple[CanonicalCandle, ...], ChunkMergeReport]:
    """Merge per-chunk candle series (``(chunk_label, candles)``) into one series unique by ``canonical_candle_key``.

    Identical records for one key (the same bar returned at the boundary of two adjacent chunks) are kept once, from
    the earliest chunk label, and counted. Records that differ are never resolved silently: ``FAIL`` raises
    ChunkBoundaryConflictError listing every conflict; ``QUARANTINE`` drops EVERY record of a conflicting key (no
    winner is picked) and reports them. Output order and content do not depend on input order."""
    if conflict_policy not in ("FAIL", "QUARANTINE"):
        raise ValueError(f"conflict_policy must be 'FAIL' or 'QUARANTINE' (got {conflict_policy!r})")
    by_key: Dict[Tuple[str, str, datetime, str, str], List[Tuple[str, CanonicalCandle]]] = {}
    n_in = 0
    for label, cands in sorted(chunks, key=lambda kv: kv[0]):
        for c in cands:
            n_in += 1
            by_key.setdefault(canonical_candle_key(c), []).append((label, c))

    out: List[CanonicalCandle] = []
    dup_keys: List[Dict[str, Any]] = []
    conflicts: List[Dict[str, Any]] = []
    identical_removed = 0
    quarantined = 0
    for key in sorted(by_key):
        recs = by_key[key]
        if len(recs) == 1:
            out.append(recs[0][1])
            continue
        sigs = {_candle_record_signature(c) for _, c in recs}
        info = {
            "instrument_id": key[0], "timeframe": key[1], "timestamp_start_utc": key[2].isoformat(),
            "chunks": [lbl for lbl, _ in recs],
        }
        if len(sigs) == 1:
            identical_removed += len(recs) - 1
            dup_keys.append({**info, "resolution": "IDENTICAL_KEPT_ONCE", "kept_from": recs[0][0]})
            out.append(recs[0][1])
        else:
            conflicts.append({
                **info,
                "resolution": "QUARANTINED" if conflict_policy == "QUARANTINE" else "FAILED",
                "records": [
                    {"chunk": lbl, "open": str(c.open), "high": str(c.high), "low": str(c.low), "close": str(c.close),
                     "volume": str(c.volume), "trading_session": c.trading_session,
                     "timestamp_end_utc": c.timestamp_end_utc.isoformat(), "source_record_id": c.source_record_id}
                    for lbl, c in recs
                ],
            })
            quarantined += len(recs)
    if conflicts and conflict_policy == "FAIL":
        raise ChunkBoundaryConflictError(conflicts)
    merged = tuple(out)
    return merged, ChunkMergeReport(
        input_rows=n_in,
        output_rows=len(merged),
        identical_duplicates_removed=identical_removed,
        conflicting_keys=len(conflicts),
        quarantined_records=quarantined,
        duplicate_keys=tuple(dup_keys),
        conflicts=tuple(conflicts),
        conflict_policy=conflict_policy,
        content_hash=_partition_content_hash(merged),
    )


def compact_parquet_partitions(partition_paths: Sequence[str], output_path: str) -> Tuple[str, str, int]:
    """Compact multiple immutable Parquet partitions into one sorted, deduplicated Zstd Parquet file."""
    rep = compact_parquet_partitions_detailed(partition_paths, output_path, conflict_policy="FAIL")
    return rep.output_path, rep.output_sha256, rep.output_row_count


@dataclass(frozen=True)
class ReproducibilityReport:
    reproducible: bool
    dataset_id: str
    dataset_version: str
    expected_content_hash: str
    replayed_content_hash: str
    details: str
    content_identity_ok: bool = False
    file_byte_identity_ok: bool = False
    transformation_identity_ok: bool = False
    chart_parity_ok: Optional[bool] = None
    stage_checks: Tuple[str, ...] = ()


def persist_three_layer_datasets(
    *,
    raw_archive: RawProviderArchive,
    canonical_root: str,
    research_root: str,
    instrument_id: str,
    symbol: str,
    exchange: str,
    asset_class: str = "EQUITY",
    expected_historical_tickers: Optional[Sequence[str]] = None,
    raw_bars: Sequence[Mapping[str, Any]],
    calendar: USEquityCalendarAdapter,
    requested_start_utc: datetime,
    requested_end_utc: datetime,
    dataset_id: str,
    dataset_version: str,
    universe_version: str,
    feed: str = "sip",
    adjustment_mode: AdjustmentMode = AdjustmentMode.RAW,
    corporate_actions: Sequence[CorporateActionEvent] = (),
    partial_policy: str = "REJECT",
    request_metadata: Optional[Mapping[str, Any]] = None,
    raw_pages: Optional[Sequence[Mapping[str, Any]]] = None,
    corporate_action_coverage_complete: Optional[bool] = None,
    require_verified_calendar: bool = True,
    partition_granularity: str = "day",
    download_tracker: Optional[Any] = None,
    chunk_ids: Sequence[str] = (),
    normalization_semantics: str = NORMALIZATION_SEMANTICS_V1_LEGACY,
) -> Tuple[RawArchiveRecord, QualityReport, DatasetManifest, Dict[str, DatasetManifest]]:
    """Persist RAW -> CANONICAL (5m) -> RESEARCH (5m/15m/1h) partitioned by exchange/feed/adjustment/version.

    The raw payload is archived exactly as returned (bars outside the requested window included); only the
    canonical/research layers apply ``normalization_semantics``."""
    if feed != "sip":
        raise ValueError(f"Canonical/research partitions require feed='sip' (got {feed!r}); never mix IEX and SIP")

    raw_rec = raw_archive.write_raw(
        symbol=symbol,
        instrument_id=instrument_id,
        feed=feed,
        timeframe="5m",
        requested_start_utc=requested_start_utc,
        requested_end_utc=requested_end_utc,
        raw_bars=raw_bars,
        request_metadata=request_metadata,
        raw_pages=raw_pages,
    )
    q_report, norm_5m, rej_5m = measure_and_normalize_raw_bars(
        raw_bars,
        instrument_id=instrument_id,
        symbol=symbol,
        exchange=exchange,
        asset_class=asset_class,
        expected_historical_tickers=expected_historical_tickers,
        calendar=calendar,
        requested_start_utc=requested_start_utc,
        requested_end_utc=requested_end_utc,
        provider="alpaca",
        feed=feed,
        timeframe="5m",
        dataset_version=dataset_version,
        adjustment_mode="RAW",
        source_snapshot_id=raw_rec.raw_sha256[:16],
        require_verified_calendar=require_verified_calendar,
        normalization_semantics=normalization_semantics,
    )

    can_store = CanonicalCandleStore(
        canonical_root=os.path.join(canonical_root, f"feed={feed}", f"exchange={exchange}"),
        manifest_root=os.path.join(canonical_root, "manifests"),
    )
    q_summary = {
        "quality_report_id": q_report.report_id,
        "quality_report_sha256": q_report.report_sha256,
        "point_in_time_universe_version": universe_version,
        "corporate_action_version": CORPORATE_ACTION_POLICY_VERSION,
        "exchange_membership": exchange,
        "feed": feed,
        "out_of_order_count": q_report.out_of_order_count,
        "duplicate_count": q_report.duplicate_count,
        "invalid_ohlcv_count": q_report.invalid_ohlcv_count,
        "missing_expected_bars": q_report.missing_expected_bars,
        "feed_mismatch_count": q_report.feed_mismatch_count,
        "historical_symbol_mismatch_count": q_report.historical_symbol_mismatch_count,
        "content_digest": _partition_content_hash(norm_5m),
    }
    if normalization_semantics != NORMALIZATION_SEMANTICS_V1_LEGACY:
        # provenance of the rules this chunk was normalized under, and every rejection by reason
        q_summary.update(
            {
                "normalization_semantics": q_report.normalization_semantics,
                "session_rules_version": q_report.session_rules_version,
                "session_rules_fingerprint": q_report.session_rules_fingerprint,
                "calendar_version": q_report.calendar_version,
                "rejected_by_reason": rejected_counts_by_reason(rej_5m),
                "out_of_window_count": q_report.out_of_window_count,
                "session_violation_count": q_report.session_violation_count,
                "original_row_count": q_report.original_row_count,
                "valid_unique_row_count": q_report.valid_unique_row_count,
            }
        )
    can_man = can_store.write_partitioned(
        norm_5m,
        dataset_id=f"{dataset_id}_can_5m",
        dataset_version=dataset_version,
        requested_start_utc=requested_start_utc,
        requested_end_utc=requested_end_utc,
        duplicate_count=q_report.duplicate_count,
        invalid_count=q_report.invalid_ohlcv_count + q_report.impossible_ohlc_count + q_report.invalid_timestamp_count,
        missing_timestamps_count=q_report.missing_expected_bars,
        pagination_complete=raw_rec.pagination_complete,
        quality_summary=q_summary,
        partition_granularity=partition_granularity,
    )

    if download_tracker is not None and chunk_ids:
        from .download_tracker import ChunkState, complete_chunk_lifecycle

        can_man_path = os.path.join(canonical_root, "manifests", can_man.dataset_id, f"{can_man.dataset_version}.json")
        if len(chunk_ids) == 1:
            complete_chunk_lifecycle(
                download_tracker,
                chunk_id=chunk_ids[0],
                raw_record=raw_rec,
                quality_report=q_report,
                rejected_records=rej_5m,
                normalized_candles=norm_5m,
                canonical_manifest_path=can_man_path,
            )
        else:
            for cid in chunk_ids:
                download_tracker.transition_chunk(cid, ChunkState.RAW_ARCHIVED, reason=f"raw_sha256={raw_rec.raw_sha256}")
                download_tracker.transition_chunk(cid, ChunkState.NORMALIZED, reason=f"normalized={len(norm_5m)}")
                download_tracker.transition_chunk(cid, ChunkState.RECONCILED, reason=f"manifest={can_man.dataset_id}")
                download_tracker.transition_chunk(cid, ChunkState.VALIDATED, reason=f"quality={q_report.report_sha256}")
                download_tracker.transition_chunk(cid, ChunkState.COMPLETE, reason="multi_mapping_verified")

    ca_res = apply_corporate_actions(
        norm_5m,
        corporate_actions,
        adjustment_mode=adjustment_mode,
        as_of_utc=requested_end_utc,
        dataset_version=dataset_version,
        has_complete_event_coverage=corporate_action_coverage_complete,
    )
    res_5m = ca_res.candles
    res_15m, agg_15m = aggregate_context_bars(res_5m, target_timeframe="15m", calendar=calendar, partial_policy=partial_policy)
    res_1h, agg_1h = aggregate_context_bars(res_5m, target_timeframe="1h", calendar=calendar, partial_policy=partial_policy)

    research_store = CanonicalCandleStore(
        canonical_root=os.path.join(research_root, f"feed={feed}", f"adj={adjustment_mode.value}", f"exchange={exchange}"),
        manifest_root=os.path.join(research_root, "manifests"),
    )
    research_manifests: Dict[str, DatasetManifest] = {}
    ca_meta = {
        "adjustment_mode": adjustment_mode.value,
        "mapping_version": ca_res.mapping_version,
        "corporate_actions_sha256": ca_res.result_sha256,
        "applied_action_ids": list(ca_res.applied_action_ids),
        "partial_policy": partial_policy,
    }
    for tf, tf_candles, extra in (
        ("5m", res_5m, {"parent_dataset_version": dataset_version, "content_digest": _partition_content_hash(res_5m)}),
        ("15m", res_15m, {"parent_dataset_version": dataset_version, "aggregation": asdict(agg_15m), "content_digest": agg_15m.aggregation_sha256}),
        ("1h", res_1h, {"parent_dataset_version": dataset_version, "aggregation": asdict(agg_1h), "content_digest": agg_1h.aggregation_sha256}),
    ):
        research_manifests[tf] = research_store.write_partitioned(
            tf_candles,
            dataset_id=f"{dataset_id}_res_{tf}",
            dataset_version=dataset_version,
            requested_start_utc=requested_start_utc,
            requested_end_utc=requested_end_utc,
            duplicate_count=q_report.duplicate_count,
            invalid_count=q_report.invalid_ohlcv_count,
            missing_timestamps_count=q_report.missing_expected_bars,
            pagination_complete=raw_rec.pagination_complete,
            quality_summary={**q_summary, **ca_meta, **extra},
            partition_granularity=partition_granularity,
        )

    return raw_rec, q_report, can_man, research_manifests


def replay_dataset(
    *,
    raw_archive: RawProviderArchive,
    raw_record: RawArchiveRecord,
    exchange: str,
    asset_class: str = "EQUITY",
    expected_historical_tickers: Optional[Sequence[str]] = None,
    calendar: USEquityCalendarAdapter,
    expected_manifest: DatasetManifest,
    feed: str = "sip",
    expected_quality_report: Optional[QualityReport] = None,
    corporate_actions: Sequence[CorporateActionEvent] = (),
    adjustment_mode: AdjustmentMode = AdjustmentMode.RAW,
    research_manifests: Optional[Mapping[str, DatasetManifest]] = None,
    partial_policy: str = "REJECT",
    chart_image_path: Optional[str] = None,
    expected_chart_image_sha256: Optional[str] = None,
    manifest_path: Optional[str] = None,
    require_verified_calendar: bool = True,
) -> ReproducibilityReport:
    """Re-run the complete RAW -> Quality -> Canonical 5m -> Corporate Actions -> 15m/1h -> Manifest -> Chart chain."""
    checks: List[str] = []
    raw_bars = raw_archive.read_raw_bars(raw_record.raw_gz_path, raw_record.raw_sha256)
    checks.append("RAW_SHA_OK")
    if raw_record.raw_pages_gz_path and raw_record.raw_pages_sha256:
        pages = raw_archive.read_raw_pages(raw_record.raw_pages_gz_path, raw_record.raw_pages_sha256)
        reconstructed_from_pages: List[Dict[str, Any]] = []
        for pg in pages:
            body = pg.get("response_body") or {}
            pg_feed = body.get("feed")
            if pg_feed is not None and str(pg_feed).lower() != feed.lower():
                return ReproducibilityReport(
                    reproducible=False,
                    dataset_id=expected_manifest.dataset_id,
                    dataset_version=expected_manifest.dataset_version,
                    expected_content_hash=raw_record.raw_sha256,
                    replayed_content_hash="",
                    details=f"RAW_PAGE_FEED_MISMATCH:{pg_feed}!={feed}",
                    content_identity_ok=False,
                    file_byte_identity_ok=False,
                    transformation_identity_ok=False,
                    stage_checks=tuple(checks + ["RAW_PAGE_FEED_MISMATCH"]),
                )
            bars_map = body.get("bars") or {}
            for sym_k, sym_bars in bars_map.items():
                for b in sym_bars:
                    row = dict(b)
                    row.setdefault("S", sym_k)
                    reconstructed_from_pages.append(row)
        pages_bars_sha = hashlib.sha256(
            json.dumps(reconstructed_from_pages, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        if pages_bars_sha != raw_record.raw_sha256:
            return ReproducibilityReport(
                reproducible=False,
                dataset_id=expected_manifest.dataset_id,
                dataset_version=expected_manifest.dataset_version,
                expected_content_hash=raw_record.raw_sha256,
                replayed_content_hash=pages_bars_sha,
                details="RAW_PAGES_RECONCILIATION_MISMATCH",
                content_identity_ok=False,
                file_byte_identity_ok=False,
                transformation_identity_ok=False,
                stage_checks=tuple(checks + ["RAW_PAGES_RECONCILIATION_MISMATCH"]),
            )
        checks.append("RAW_PAGES_RECONCILED_OK")

    req_start = datetime.fromisoformat(raw_record.requested_start_utc)
    req_end = datetime.fromisoformat(raw_record.requested_end_utc)
    # replay under the normalization semantics the dataset recorded (absent => written before v2 existed)
    semantics = str((expected_manifest.quality_summary or {}).get("normalization_semantics") or NORMALIZATION_SEMANTICS_V1_LEGACY)
    checks.append(f"SEMANTICS:{semantics}")
    q_rep, norm_5m, _ = measure_and_normalize_raw_bars(
        raw_bars,
        instrument_id=raw_record.instrument_id,
        symbol=raw_record.symbol,
        exchange=exchange,
        asset_class=asset_class,
        expected_historical_tickers=expected_historical_tickers,
        calendar=calendar,
        requested_start_utc=req_start,
        requested_end_utc=req_end,
        provider="alpaca",
        feed=feed,
        timeframe="5m",
        dataset_version=expected_manifest.dataset_version,
        adjustment_mode="RAW",
        source_snapshot_id=raw_record.raw_sha256[:16],
        require_verified_calendar=require_verified_calendar,
        normalization_semantics=semantics,
    )

    if expected_quality_report is not None and q_rep.report_sha256 != expected_quality_report.report_sha256:
        return ReproducibilityReport(
            reproducible=False,
            dataset_id=expected_manifest.dataset_id,
            dataset_version=expected_manifest.dataset_version,
            expected_content_hash=expected_quality_report.report_sha256,
            replayed_content_hash=q_rep.report_sha256,
            details="QUALITY_REPORT_HASH_MISMATCH",
            content_identity_ok=False,
            file_byte_identity_ok=False,
            transformation_identity_ok=False,
            stage_checks=tuple(checks + ["QUALITY_REPORT_MISMATCH"]),
        )
    exp_q_sha = expected_manifest.quality_summary.get("quality_report_sha256")
    if exp_q_sha and q_rep.report_sha256 != exp_q_sha:
        return ReproducibilityReport(
            reproducible=False,
            dataset_id=expected_manifest.dataset_id,
            dataset_version=expected_manifest.dataset_version,
            expected_content_hash=str(exp_q_sha),
            replayed_content_hash=q_rep.report_sha256,
            details="MANIFEST_QUALITY_HASH_MISMATCH",
            content_identity_ok=False,
            file_byte_identity_ok=False,
            transformation_identity_ok=False,
            stage_checks=tuple(checks + ["QUALITY_REPORT_MISMATCH"]),
        )
    checks.append("QUALITY_OK")

    replayed_hash = _partition_content_hash(norm_5m)
    expected_hash = str(expected_manifest.quality_summary.get("content_digest", ""))
    content_ok = replayed_hash == expected_hash
    if not content_ok:
        return ReproducibilityReport(
            reproducible=False,
            dataset_id=expected_manifest.dataset_id,
            dataset_version=expected_manifest.dataset_version,
            expected_content_hash=expected_hash,
            replayed_content_hash=replayed_hash,
            details=f"CANONICAL_HASH_MISMATCH:{expected_hash}!={replayed_hash}",
            content_identity_ok=False,
            file_byte_identity_ok=False,
            transformation_identity_ok=False,
            stage_checks=tuple(checks + ["CANONICAL_MISMATCH"]),
        )
    checks.append("CANONICAL_5M_OK")

    file_ok = True
    if manifest_path is not None:
        try:
            verify_manifest(manifest_path)
            checks.append("MANIFEST_FILES_OK")
        except Exception as exc:
            file_ok = False
            checks.append(f"MANIFEST_FILES_FAIL:{exc}")

    trans_ok = True
    if research_manifests is not None:
        try:
            ca_res = apply_corporate_actions(
                norm_5m,
                corporate_actions,
                adjustment_mode=adjustment_mode,
                as_of_utc=req_end,
                dataset_version=expected_manifest.dataset_version,
            )
            res_5m = ca_res.candles
            res_15m, agg_15m = aggregate_context_bars(res_5m, target_timeframe="15m", calendar=calendar, partial_policy=partial_policy)
            res_1h, agg_1h = aggregate_context_bars(res_5m, target_timeframe="1h", calendar=calendar, partial_policy=partial_policy)
            checks_map = {
                "5m": _partition_content_hash(res_5m),
                "15m": agg_15m.aggregation_sha256,
                "1h": agg_1h.aggregation_sha256,
            }
            for tf, replayed_tf_hash in checks_map.items():
                if tf in research_manifests:
                    rman = research_manifests[tf]
                    exp_tf = str(rman.quality_summary.get("content_digest", ""))
                    if exp_tf != replayed_tf_hash:
                        trans_ok = False
                        checks.append(f"RESEARCH_{tf}_MISMATCH")
                    exp_ca_sha = rman.quality_summary.get("corporate_actions_sha256")
                    if exp_ca_sha and exp_ca_sha != ca_res.result_sha256:
                        trans_ok = False
                        checks.append(f"CA_SHA_MISMATCH_{tf}")
            if trans_ok:
                checks.append("RESEARCH_CA_AGG_OK")
        except Exception as exc:
            trans_ok = False
            checks.append(f"TRANSFORMATION_ERROR:{exc}")

    chart_ok: Optional[bool] = None
    if chart_image_path is not None and expected_chart_image_sha256 is not None:
        actual_img_sha = compute_file_sha256(chart_image_path)
        chart_ok = actual_img_sha == expected_chart_image_sha256
        checks.append("CHART_IMAGE_OK" if chart_ok else "CHART_IMAGE_MISMATCH")

    all_ok = content_ok and file_ok and trans_ok and (chart_ok is not False)
    return ReproducibilityReport(
        reproducible=all_ok,
        dataset_id=expected_manifest.dataset_id,
        dataset_version=expected_manifest.dataset_version,
        expected_content_hash=expected_hash,
        replayed_content_hash=replayed_hash,
        details="MATCH" if all_ok else ";".join(checks),
        content_identity_ok=content_ok,
        file_byte_identity_ok=file_ok,
        transformation_identity_ok=trans_ok,
        chart_parity_ok=chart_ok,
        stage_checks=tuple(checks),
    )

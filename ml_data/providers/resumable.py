"""Resumable, chunked bar retrieval over any HistoricalBarsProvider.

Checkpoints hold only request fingerprints, chunk status, counts and content hashes (never prices), so they do not
persist provider market data. Where fetched bars go is the caller's ``sink``; a persistent sink must call
``policy.require_persistent_storage`` itself. File-backed checkpoints reuse ``storage.checkpoints``.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Protocol

from .contracts import BarsRequest, BarsResult, HistoricalBarsProvider, PaginationIncompleteError, ProviderError, canonical_sha256
from .policy import authorize_bars_request
from .transport import call_with_retries, plan_time_chunks

UTC = timezone.utc


def request_fingerprint(provider_id: str, adapter_version: str, request: BarsRequest) -> str:
    return canonical_sha256({"provider_id": provider_id, "adapter_version": adapter_version, "request": request.to_dict()})


class CheckpointBackend(Protocol):
    def load(self, key_fields: Dict[str, Any]) -> Optional[Dict[str, Any]]: ...

    def save(self, key_fields: Dict[str, Any], state: Dict[str, Any]) -> Any: ...


class InMemoryCheckpointBackend:
    def __init__(self) -> None:
        self._d: Dict[str, Dict[str, Any]] = {}

    def load(self, key_fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        doc = self._d.get(canonical_sha256(key_fields))
        return None if doc is None else {"key_fields": key_fields, "state": dict(doc)}

    def save(self, key_fields: Dict[str, Any], state: Dict[str, Any]) -> str:
        k = canonical_sha256(key_fields)
        self._d[k] = dict(state)
        return k


@dataclass(frozen=True)
class ChunkReport:
    start_utc: str
    end_utc: str
    fingerprint: str
    status: str            # COMPLETE | SKIPPED_ALREADY_COMPLETE | FAILED
    bars: int
    content_sha256: Optional[str]
    error_category: Optional[str] = None
    error: Optional[str] = None


class ResumableBarsFetcher:
    def __init__(self, provider: HistoricalBarsProvider, checkpoints: CheckpointBackend, *,
                 now_fn: Callable[[], datetime], sleeper: Callable[[float], None]) -> None:
        self.provider, self.checkpoints, self.now_fn, self.sleeper = provider, checkpoints, now_fn, sleeper

    def run(self, request: BarsRequest, *, chunk: timedelta, sink: Callable[[BarsResult], None],
            stop_on_error: bool = True) -> List[ChunkReport]:
        d = self.provider.descriptor
        authorize_bars_request(d, request, now_utc=self.now_fn())  # whole range first: fail before any chunk
        out: List[ChunkReport] = []
        for s, e in plan_time_chunks(request.start_utc, request.end_utc, chunk):
            sub = replace(request, start_utc=s, end_utc=e)
            fp = request_fingerprint(d.provider_id, d.adapter_version, sub)
            key = {"fingerprint": fp}
            prev = self.checkpoints.load(key)
            if prev and prev["state"].get("status") == "COMPLETE":
                st = prev["state"]
                out.append(ChunkReport(s.isoformat(), e.isoformat(), fp, "SKIPPED_ALREADY_COMPLETE", st["bars"], st["content_sha256"]))
                continue
            try:
                res = call_with_retries(lambda: self.provider.fetch_bars(sub), d.rate_limit, sleeper=self.sleeper)
                if not res.pagination_complete:
                    raise PaginationIncompleteError("provider returned an incomplete result")
                sink(res)
                n = sum(len(v) for v in res.bars_by_symbol.values())
                h = res.content_sha256()
                self.checkpoints.save(key, {"status": "COMPLETE", "bars": n, "content_sha256": h})
                out.append(ChunkReport(s.isoformat(), e.isoformat(), fp, "COMPLETE", n, h))
            except ProviderError as exc:
                self.checkpoints.save(key, {"status": "FAILED", "bars": 0, "content_sha256": None, "error_category": exc.category.value})
                out.append(ChunkReport(s.isoformat(), e.isoformat(), fp, "FAILED", 0, None, exc.category.value, str(exc)[:300]))
                if stop_on_error:
                    break
        return out

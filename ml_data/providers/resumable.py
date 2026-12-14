"""Resumable, chunked bar retrieval over any HistoricalBarsProvider.

Checkpoints hold only request fingerprints, chunk status, counts and content hashes (never prices), so they do not
persist provider market data. Where fetched bars go is the caller's ``sink``; a persistent sink must call
``policy.require_persistent_storage`` itself. File-backed checkpoints reuse ``storage.checkpoints``.

Durable mode (Downloader Readiness V2): pass ``durable_sink`` (``DurableSink``: ``commit`` / ``committed``) instead
of ``sink``. Delivery is at-least-once into an idempotent sink:

* the chunk ID is the request fingerprint, which is deterministic;
* the checkpoint is saved COMPLETE only after ``commit`` returned a durable, clean acknowledgement;
* on restart, a chunk whose checkpoint is missing but whose ledger entry exists is repaired from the ledger without a
  network request (REPAIRED_FROM_LEDGER);
* a COMPLETE checkpoint without a ledger entry is not trusted: the chunk is fetched again;
* a COMPLETE checkpoint whose ledger entry is not clean (quarantined after the checkpoint was written, e.g. a re-check
  refetch that crashed before its own checkpoint) is not trusted either: the chunk is reported CONFLICT from the
  ledger, without a request, and the run stops (R4-01);
* conflicts and DQ failures stop the run (fail closed).

Network providers must expose a ``rate_limiter`` owned by the run's ``RateLimiterRegistry``.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Collection, Dict, List, Optional, Protocol

from .contracts import (BarsRequest, BarsResult, HistoricalBarsProvider, PaginationIncompleteError, ProviderError,
                        ProviderPolicyError, canonical_sha256)
from .policy import authorize_bars_request
from .transport import call_with_retries, plan_time_chunks

UTC = timezone.utc


def request_fingerprint(provider_id: str, adapter_version: str, request: BarsRequest) -> str:
    return canonical_sha256({"provider_id": provider_id, "adapter_version": adapter_version, "request": request.to_dict()})


class DurableSink(Protocol):
    def commit(self, chunk_id: str, result: BarsResult) -> Any: ...

    def committed(self, chunk_id: str) -> Optional[Any]: ...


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
    status: str            # COMPLETE | SKIPPED_ALREADY_COMPLETE | REPAIRED_FROM_LEDGER | FAILED | FAILED_DQ | CONFLICT
    bars: int
    content_sha256: Optional[str]
    error_category: Optional[str] = None
    error: Optional[str] = None


class ResumableBarsFetcher:
    def __init__(self, provider: HistoricalBarsProvider, checkpoints: CheckpointBackend, *,
                 now_fn: Callable[[], datetime], sleeper: Callable[[float], None], limiter_registry: Any = None) -> None:
        from .rate_limit import require_shared_limiter

        self.provider, self.checkpoints, self.now_fn, self.sleeper = provider, checkpoints, now_fn, sleeper
        self.limiter = require_shared_limiter(provider, limiter_registry,
                                              network_required=provider.descriptor.network_required)

    def run(self, request: BarsRequest, *, chunk: timedelta, sink: Optional[Callable[[BarsResult], None]] = None,
            stop_on_error: bool = True, durable_sink: Optional[DurableSink] = None,
            on_event: Optional[Callable[[str, str], None]] = None,
            refetch: Collection[str] = ()) -> List[ChunkReport]:
        if (sink is None) == (durable_sink is None):
            raise ProviderPolicyError("give exactly one of sink / durable_sink")
        d = self.provider.descriptor
        store_root = getattr(getattr(durable_sink, "store", None), "root", None)
        authorize_bars_request(
            d,
            request,
            now_utc=self.now_fn(),
            require_storage_rights=(durable_sink is not None),
            storage_root=store_root,
            storage_formats=("parquet", "sqlite_normalized", "json_raw_envelope") if durable_sink is not None else (),
        )  # whole range first: fail before any chunk
        ev = on_event or (lambda name, fp: None)
        out: List[ChunkReport] = []
        for s, e in plan_time_chunks(request.start_utc, request.end_utc, chunk):
            sub = replace(request, start_utc=s, end_utc=e)
            fp = request_fingerprint(d.provider_id, d.adapter_version, sub)
            key = {"fingerprint": fp}
            prev = self.checkpoints.load(key)
            ledger = durable_sink.committed(fp) if durable_sink is not None else None
            if fp in refetch:
                ev("refetch_requested", fp)          # explicit re-check: ignore checkpoint and ledger shortcuts
            elif prev and prev["state"].get("status") == "COMPLETE":
                st = prev["state"]
                if durable_sink is None or (ledger is not None and ledger.clean):
                    out.append(ChunkReport(s.isoformat(), e.isoformat(), fp, "SKIPPED_ALREADY_COMPLETE", st["bars"], st["content_sha256"]))
                    continue
                if ledger is not None:                   # stale COMPLETE over a quarantined ledger: fail closed
                    ev("checkpoint_over_unclean_ledger", fp)
                    self.checkpoints.save(key, {"status": "CONFLICT", "bars": 0, "content_sha256": ledger.content_sha256,
                                                "ack_outcome": ledger.outcome, "dq_report_sha256": ledger.dq_report_sha256,
                                                "from_ledger": True})
                    out.append(ChunkReport(s.isoformat(), e.isoformat(), fp, "CONFLICT", 0, ledger.content_sha256,
                                           "CONFLICT", ledger.outcome))
                    if stop_on_error:
                        break
                    continue
                ev("checkpoint_without_ledger", fp)     # not trusted: fetch again (at-least-once)
            elif ledger is not None and ledger.clean and fp not in refetch:
                # acknowledged before a crash, checkpoint lost: repair from the durable ledger without a request
                n = ledger.inserted + ledger.identical
                self.checkpoints.save(key, {"status": "COMPLETE", "bars": n, "content_sha256": ledger.content_sha256,
                                            "repaired_from_ledger": True})
                out.append(ChunkReport(s.isoformat(), e.isoformat(), fp, "REPAIRED_FROM_LEDGER", n, ledger.content_sha256))
                continue
            try:
                res = call_with_retries(lambda: self.provider.fetch_bars(sub), d.rate_limit, sleeper=self.sleeper,
                                        limiter=self.limiter)
                if not res.pagination_complete:
                    raise PaginationIncompleteError("provider returned an incomplete result")
                n = sum(len(v) for v in res.bars_by_symbol.values())
                h = res.content_sha256()
                if durable_sink is None:
                    sink(res)  # type: ignore[misc]
                else:
                    ack = durable_sink.commit(fp, res)
                    ev("acked", fp)
                    if not (ack.durable and ack.clean):
                        status = "FAILED_DQ" if not ack.durable else "CONFLICT"
                        self.checkpoints.save(key, {"status": status, "bars": 0, "content_sha256": h,
                                                    "ack_outcome": ack.outcome, "dq_report_sha256": ack.dq_report_sha256})
                        out.append(ChunkReport(s.isoformat(), e.isoformat(), fp, status, n, h, status, ack.outcome))
                        if stop_on_error:
                            break
                        continue
                self.checkpoints.save(key, {"status": "COMPLETE", "bars": n, "content_sha256": h})
                ev("checkpointed", fp)
                out.append(ChunkReport(s.isoformat(), e.isoformat(), fp, "COMPLETE", n, h))
            except ProviderError as exc:
                self.checkpoints.save(key, {"status": "FAILED", "bars": 0, "content_sha256": None, "error_category": exc.category.value})
                out.append(ChunkReport(s.isoformat(), e.isoformat(), fp, "FAILED", 0, None, exc.category.value, str(exc)[:300]))
                if stop_on_error:
                    break
        return out

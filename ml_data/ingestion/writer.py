"""The durable sink of the resumable fetcher: identity resolution, then DQ, then raw write, then normalized commit.

``IngestionWriter`` implements the ``DurableSink`` protocol of ``providers.resumable``:

* ``commit(chunk_id, result) -> Ack``: assess (DQ), resolve identities, write the raw envelope, then apply the rows in
  one transaction. A DQ FAIL records the report and the delivery but commits no bars (fail closed); the ``Ack`` then
  has ``durable=False`` and the fetcher does not mark the chunk complete;
* ``committed(chunk_id) -> Optional[Ack]``: the durable ledger entry, used on restart to repair a checkpoint without
  refetching.

Storage rights are checked once, at construction: persistent provider data needs PERMITTED storage rights from the
descriptor (owner decision O-2 for Alpaca is still open, so an Alpaca descriptor is refused).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

from ..providers.contracts import BarsResult, ProviderDescriptor
from ..providers.policy import authorize_bars_request, require_persistent_storage
from .identity import StaticIdentityResolver
from .quality import AUTHORITATIVE_GAP_SOURCES, DEFAULT_THRESHOLDS, DQThresholds, GapEvidence, assess_batch
from .store import Ack, IngestionStore, bar_row

UTC = timezone.utc


class IngestionWriter:
    def __init__(self, store: IngestionStore, *, descriptor: ProviderDescriptor, run_id: str, calendar_id: str,
                 identities: StaticIdentityResolver, thresholds: DQThresholds = DEFAULT_THRESHOLDS,
                 evidence: Sequence[GapEvidence] = (),
                 evidence_sources: Sequence[str] = AUTHORITATIVE_GAP_SOURCES,
                 now_utc: Optional[datetime] = None,
                 evidence_base_dir: Optional[str] = None) -> None:
        self.o2_verification = require_persistent_storage(
            descriptor,
            purpose="ingestion raw + normalized layers",
            now_utc=now_utc,
            storage_root=getattr(store, "root", None),
            storage_formats=("parquet", "sqlite_normalized", "json_raw_envelope"),
            evidence_base_dir=evidence_base_dir,
        )
        self.store, self.descriptor, self.run_id = store, descriptor, run_id
        self.calendar_id, self.identities, self.thresholds = calendar_id, identities, thresholds
        self.evidence = tuple(evidence)
        self.evidence_sources = tuple(evidence_sources)
        self._now_utc = now_utc
        self._evidence_base_dir = evidence_base_dir
        self.recheck_chunks: List[str] = []
        self.reports: List[Dict[str, Any]] = []

    def commit(self, chunk_id: str, result: BarsResult) -> Ack:
        req = result.request
        if self.descriptor.provider_id.strip().lower() == "alpaca":
            authorize_bars_request(
                self.descriptor,
                req,
                now_utc=self._now_utc if self._now_utc is not None else datetime.now(UTC),
                require_storage_rights=True,
                storage_root=getattr(self.store, "root", None),
                storage_formats=("parquet", "sqlite_normalized", "json_raw_envelope"),
                evidence_base_dir=self._evidence_base_dir,
            )
        idents, unresolved = self.identities.resolve_all(req.symbols, req.start_utc, req.end_utc)
        report = assess_batch(result, calendar_id=self.calendar_id, thresholds=self.thresholds,
                              evidence=self.evidence, unresolved_symbols=unresolved,
                              evidence_sources=self.evidence_sources)
        self.reports.append(report)
        if report["status"] == "PASS" and report["recheck_required"]:
            self.recheck_chunks.append(chunk_id)
        rows: List[Dict[str, Any]] = []
        if report["status"] == "PASS":
            slots = _session_classes(report, result)
            for sym in sorted(result.bars_by_symbol):
                for b in result.bars_by_symbol[sym]:
                    rows.append(bar_row(b, idents[sym], slots.get((sym, b.start_utc.isoformat()), "REGULAR")))
        return self.store.commit(chunk_id=chunk_id, run_id=self.run_id, result=result, rows=rows, report=report)

    def committed(self, chunk_id: str) -> Optional[Ack]:
        return self.store.committed(chunk_id)


def _session_classes(report: Mapping[str, Any], result: BarsResult) -> Dict[Any, str]:
    """REGULAR for bars on the verified regular grid, EXTENDED for pre/post-market bars (a PASS report has no others)."""
    from .quality import expected_grid

    req = result.request
    slots, _days, _ext = expected_grid(report["calendar_id"], req.start_utc, req.end_utc, req.timeframe)
    grid = {t.isoformat() for t in slots}
    return {(s, b.start_utc.isoformat()): ("REGULAR" if b.start_utc.isoformat() in grid else "EXTENDED")
            for s in result.bars_by_symbol for b in result.bars_by_symbol[s]}

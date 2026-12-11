"""Ingestion run orchestration, storage layout and run manifests (Downloader Readiness V2, section 10).

Layout under one root (temporary storage only unless the owner authorizes otherwise):

    raw/                    immutable provider envelopes (content-addressed)
    normalized/             ingestion.sqlite3 (bars, chunk ledger, deliveries, conflicts, quality reports, raw index)
    corporate_actions/      versioned corporate-action snapshots and adjustment tables
    listing/                point-in-time listing-history snapshots
    quality/                one JSON DQ report per delivery (report_sha256.json)
    checkpoints/            fetcher checkpoints (no prices)
    run_manifests/          one immutable manifest per run (<run_id>.json + .sha256)
    source_metadata/        provider descriptors, rate-limit budgets, identity-mapping versions
    evidence/               operator evidence (free-form, hashed by the evidence package, never by the run)

A run manifest is written atomically (temp, fsync, replace) and only once: a second write with different content
raises. It is checked for secrets before it is written.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from ..providers.contracts import (PROVIDER_CONTRACT_VERSION, BarsRequest, HistoricalBarsProvider, RequestValidationError,
                                   canonical_sha256)
from ..providers.policy import authorize_bars_request, require_persistent_storage
from ..providers.rate_limit import RATE_LIMIT_MODULE_VERSION, RateLimiterRegistry
from ..providers.resumable import ResumableBarsFetcher
from ._fsutil import read_text_with_retry, replace_with_retry
from .checkpoints import FaultableCheckpointStore
from .identity import StaticIdentityResolver
from .quality import AUTHORITATIVE_GAP_SOURCES, DEFAULT_THRESHOLDS, DQ_VERSION, DQThresholds, GapEvidence
from .store import STORE_SCHEMA_VERSION, IngestionStore, _is_under
from .writer import IngestionWriter

UTC = timezone.utc
RUN_MANIFEST_VERSION = "ingestion-run-manifest-1.0.0"
LAYOUT_DIRS = ("raw", "normalized", "corporate_actions", "listing", "quality", "checkpoints", "run_manifests",
               "source_metadata", "evidence")
_SECRET_PATTERNS = (
    re.compile(r"(?i)secret[_-]?key\s*[\"':=]+\s*[\"']?[A-Za-z0-9/+]{12,}"),
    re.compile(r"(?i)\"(api[_-]?key|key[_-]?id|password|token|authorization)\"\s*:\s*\"[^\"]{6,}\""),
    re.compile(r"\b(PK|AK|CK)[A-Z0-9]{16,}\b"),
    re.compile(r"(?i)APCA-API-(KEY|SECRET)"),
)


class ManifestSecretError(RuntimeError):
    pass


class ManifestImmutableError(RuntimeError):
    pass


def ensure_layout(root: Path) -> Dict[str, str]:
    out = {}
    for d in LAYOUT_DIRS:
        (root / d).mkdir(parents=True, exist_ok=True)
        out[d] = str(root / d)
    return out


def scan_for_secrets(text: str) -> List[str]:
    return [p.pattern for p in _SECRET_PATTERNS if p.search(text)]


def write_once_json(path: Path, doc: Mapping[str, Any]) -> str:
    """Atomic, write-once JSON with a sibling .sha256 file. Identical rewrite is a no-op; different content raises."""
    text = json.dumps(doc, indent=2, sort_keys=True)
    hits = scan_for_secrets(text)
    if hits:
        raise ManifestSecretError(f"refusing to write {path.name}: secret-like content ({len(hits)} pattern(s))")
    sha = canonical_sha256(doc)

    def same() -> bool:
        return canonical_sha256(json.loads(read_text_with_retry(path))) == sha

    if path.exists():
        if not same():
            raise ManifestImmutableError(f"{path} exists with different content (manifests are immutable)")
        return sha
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    replace_with_retry(str(tmp), str(path), same_content=same)
    if not same():                      # a concurrent writer won the race with different content
        raise ManifestImmutableError(f"{path} exists with different content (manifests are immutable)")
    side = path.with_name(path.name + ".sha256")
    stmp = side.with_name(side.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    with open(stmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(sha + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    replace_with_retry(str(stmp), str(side), same_content=lambda: read_text_with_retry(side).strip() == sha)
    return sha


def verify_run_manifest(path: Path) -> bool:
    doc = json.loads(read_text_with_retry(path))
    side = read_text_with_retry(path.with_name(path.name + ".sha256")).strip()
    return canonical_sha256(doc) == side


class IngestionRun:
    """One bounded ingestion run: shared limiter registry, durable writer, resumable fetcher, manifest."""

    def __init__(self, root: str, *, run_id: str, provider: HistoricalBarsProvider, registry: RateLimiterRegistry,
                 identities: StaticIdentityResolver, calendar_id: str, code_version: str,
                 now_fn: Callable[[], datetime], sleeper: Callable[[float], None],
                 thresholds: DQThresholds = DEFAULT_THRESHOLDS, evidence: Sequence[GapEvidence] = (),
                 evidence_sources: Sequence[str] = AUTHORITATIVE_GAP_SOURCES,
                 owner_authorization_ref: Optional[str] = None,
                 evidence_base_dir: Optional[str] = None,
                 store_fault_hook: Optional[Callable[[str], None]] = None,
                 checkpoint_fault_hook: Optional[Callable[[str], None]] = None,
                 fetch_event_hook: Optional[Callable[[str, str], None]] = None) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", run_id):
            raise ValueError("run_id must be [A-Za-z0-9_.-]{1,80}")
        self.root = Path(root)
        self._evidence_base_dir = evidence_base_dir
        self._o2_verification = require_persistent_storage(
            provider.descriptor,
            purpose="ingestion run initialization",
            now_utc=now_fn(),
            storage_root=self.root,
            storage_formats=("parquet", "sqlite_normalized", "json_raw_envelope"),
            evidence_base_dir=evidence_base_dir,
        )
        self.store = IngestionStore(root, owner_authorization_ref=owner_authorization_ref, fault_hook=store_fault_hook)
        self.dirs = ensure_layout(self.root)
        self.run_id, self.provider, self.registry = run_id, provider, registry
        self.identities, self.calendar_id, self.code_version = identities, calendar_id, code_version
        self.now_fn, self.thresholds = now_fn, thresholds
        self.fetch_event_hook = fetch_event_hook
        self.writer = IngestionWriter(self.store, descriptor=provider.descriptor, run_id=run_id, calendar_id=calendar_id,
                                      identities=identities, thresholds=thresholds, evidence=evidence,
                                      evidence_sources=evidence_sources, now_utc=now_fn(),
                                      evidence_base_dir=evidence_base_dir)
        self.checkpoints = FaultableCheckpointStore(self.dirs["checkpoints"], fault_hook=checkpoint_fault_hook)
        self.fetcher = ResumableBarsFetcher(provider, self.checkpoints, now_fn=now_fn, sleeper=sleeper,
                                            limiter_registry=registry)

    def execute(self, request: BarsRequest, *, chunk: timedelta, recheck: bool = False) -> Dict[str, Any]:
        """``recheck=True`` re-fetches the chunks the store lists as ``recheck_required``; a matching superset is
        backfilled (``RECHECK_BACKFILLED``), anything else is quarantined as usual."""
        started = self.now_fn().astimezone(UTC).isoformat()
        d = self.provider.descriptor
        authorize_bars_request(
            d,
            request,
            now_utc=self.now_fn(),
            require_storage_rights=True,
            storage_root=self.root,
            storage_formats=("parquet", "sqlite_normalized", "json_raw_envelope"),
            evidence_base_dir=self._evidence_base_dir,
        )
        asof_binding = self._bind_asof_to_identity(request)
        write_once_json(Path(self.dirs["source_metadata"]) / f"descriptor_{d.sha256}.json", d.to_dict())
        write_once_json(Path(self.dirs["source_metadata"]) / f"identity_{self.identities.version_sha256}.json",
                        {"identity_mapping_sha256": self.identities.version_sha256})
        refetch = set(self.store.recheck_required_chunks()) if recheck else set()
        reports = self.fetcher.run(request, chunk=chunk, durable_sink=self.writer, on_event=self.fetch_event_hook,
                                   refetch=refetch)
        for rep in self.writer.reports:
            write_once_json(Path(self.dirs["quality"]) / f"{rep['report_sha256']}.json", rep)
        statuses = [r.status for r in reports]
        bad = [s for s in statuses if s not in ("COMPLETE", "SKIPPED_ALREADY_COMPLETE", "REPAIRED_FROM_LEDGER")]
        n_planned = len(_plan(request, chunk))
        status = ("COMPLETE" if not bad and len(reports) == n_planned else
                  "CONFLICT" if "CONFLICT" in bad else "FAILED_DQ" if "FAILED_DQ" in bad else
                  "FAILED" if bad else "PARTIAL")
        manifest = {
            "manifest_version": RUN_MANIFEST_VERSION, "run_id": self.run_id, "status": status,
            "started_utc": started, "finished_utc": self.now_fn().astimezone(UTC).isoformat(),
            "code_version": self.code_version,
            "module_versions": {"provider_contract": PROVIDER_CONTRACT_VERSION, "store_schema": STORE_SCHEMA_VERSION,
                                "dq": DQ_VERSION, "rate_limit": RATE_LIMIT_MODULE_VERSION},
            "provider": {"provider_id": d.provider_id, "adapter_version": d.adapter_version, "plan": d.plan,
                         "is_paid": d.is_paid, "network_required": d.network_required, "descriptor_sha256": d.sha256,
                         "storage_rights": d.licence.storage_rights.value,
                         "storage_confirmation_ref": d.licence.owner_confirmation_ref,
                         "o2_authorization": (
                             {
                                 "authorization_id": self._o2_verification.authorization_id,
                                 "canonical_json_sha256": self._o2_verification.canonical_json_sha256,
                                 "retention_policy": self._o2_verification.retention_policy,
                             } if self._o2_verification is not None else None
                         )},
            "request": request.to_dict(), "chunk_seconds": int(chunk.total_seconds()), "chunks_planned": n_planned,
            "calendar_id": self.calendar_id, "identity_mapping_sha256": self.identities.version_sha256,
            "identity_asof_binding": asof_binding,
            "dq_thresholds": self.thresholds.to_dict(),
            "dq_evidence_sources": sorted(self.writer.evidence_sources),
            "dq_evidence_sources_is_default": tuple(self.writer.evidence_sources) == tuple(AUTHORITATIVE_GAP_SOURCES),
            "rate_limits": self.registry.snapshot(),
            "chunks": [asdict(r) for r in reports],
            "quality_report_sha256s": sorted({r["report_sha256"] for r in self.writer.reports}),
            "dq_recheck_required": sorted(set(self.store.recheck_required_chunks())
                                          & {r.fingerprint for r in reports}),   # durable, not per-process
            "store": {"counts": self.store.counts(), "bars_digest": self.store.bars_digest(),
                      "schema_version": STORE_SCHEMA_VERSION},
            "storage": {"root_is_temporary": _is_under(self.root, Path(tempfile.gettempdir())),   # from the path
                        "owner_authorization_ref": self.store.owner_authorization_ref, "layout": list(LAYOUT_DIRS)},
            "secrets": "none recorded (manifest is scanned before writing)",
        }
        write_once_json(Path(self.dirs["run_manifests"]) / f"{self.run_id}.json", manifest)
        return manifest


    def _bind_asof_to_identity(self, request: BarsRequest) -> Dict[str, Any]:
        """Phase 2.4 (R1-02, R1-03). A network provider's request must carry an explicit ``asof`` date, and for every
        symbol whose identity resolves over the request range, the asof date must fall inside that identity's validity
        interval: the provider maps the ticker as of ``asof``, so the ticker must name the same security on that date.
        Unresolved symbols are left to the writer (CRITICAL DQ, never committed)."""
        if request.asof is None:
            if self.provider.descriptor.network_required:
                raise RequestValidationError("network ingestion requires an explicit historical asof date (R1-02)")
            return {"asof": None, "symbols": {}}
        # asof names a New York date: the identity must cover that whole NY day (R4: not UTC midnight)
        ny = ZoneInfo("America/New_York")
        day_start = datetime(request.asof.year, request.asof.month, request.asof.day, tzinfo=ny).astimezone(UTC)
        nxt = request.asof + timedelta(days=1)
        day_end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=ny).astimezone(UTC)
        out: Dict[str, Any] = {}
        for sym in request.symbols:
            ident = self.identities.resolve(sym, request.start_utc, request.end_utc)
            if ident is None:
                out[sym] = "UNRESOLVED"
                continue
            if not (ident.valid_from_utc <= day_start and (ident.valid_to_utc is None or day_end <= ident.valid_to_utc)):
                raise RequestValidationError(
                    f"asof {request.asof.isoformat()} is outside the identity validity of {sym} -> {ident.security_id} "
                    f"[{ident.valid_from_utc.isoformat()}, {ident.valid_to_utc.isoformat() if ident.valid_to_utc else 'open'})"
                    " (R1-03: the ticker may name a different security on the asof date)")
            out[sym] = ident.security_id
        return {"asof": request.asof.isoformat(), "symbols": out}


def _plan(request: BarsRequest, chunk: timedelta):
    from ..providers.transport import plan_time_chunks

    return plan_time_chunks(request.start_utc, request.end_utc, chunk)

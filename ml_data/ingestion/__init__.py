"""Durable, idempotent, offline-testable ingestion layer (Downloader Readiness V2).

It builds on the B1 provider contracts (``ml_data.providers``) and the storage helpers (``ml_data.storage``). No
module here performs network I/O; providers are injected. Nothing here is authorised for real-data ingestion until
the owner grants it (owner decision O-2 and an explicit authorization reference).
"""
from .identity import StaticIdentityResolver, SymbolIdentity
from .quality import DEFAULT_THRESHOLDS, DQ_VERSION, DQThresholds, GapCause, GapEvidence, Severity, assess_batch
from .store import STORE_SCHEMA_VERSION, Ack, IngestionStore, StoreLocationError
from .writer import IngestionWriter

__all__ = ["Ack", "DEFAULT_THRESHOLDS", "DQThresholds", "DQ_VERSION", "GapCause", "GapEvidence", "IngestionStore",
           "IngestionWriter", "STORE_SCHEMA_VERSION", "Severity", "StaticIdentityResolver", "StoreLocationError",
           "SymbolIdentity", "assess_batch"]

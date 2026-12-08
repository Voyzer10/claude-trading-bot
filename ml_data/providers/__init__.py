"""B1 common provider interface (free-first policy).

Provider-independent contracts, fail-closed policy, transport helpers and deterministic fakes. Provider-specific
code lives in its own module (``alpaca_adapter``) and is imported only by callers that need it.
"""
from .contracts import (
    CANONICAL_ADJUSTMENTS,
    CANONICAL_TIMEFRAMES,
    PROVIDER_CONTRACT_VERSION,
    BarsRequest,
    BarsResult,
    CapabilityDeclaration,
    CapabilityUnavailableError,
    DataKind,
    EntitlementError,
    EntitlementStatus,
    ErrorCategory,
    HistoricalBarsProvider,
    HistoricalQuotesProvider,
    HistoricalTradesProvider,
    HoldoutAccessError,
    LicenceError,
    LicenceTerms,
    MalformedResponseError,
    PaginationIncompleteError,
    PermanentProviderError,
    ProviderBar,
    ProviderDescriptor,
    ProviderError,
    ProviderPolicyError,
    RateLimitedError,
    RateLimitPolicy,
    ReferenceDataProvider,
    ReferenceDataset,
    RequestValidationError,
    SecurityMetadataProvider,
    SecurityRecord,
    StorageRights,
    TransientProviderError,
)
from .policy import DEVELOPMENT_CUTOFF_UTC, authorize_bars_request, require_persistent_storage, storage_permitted
from .symbols import normalize_symbol, to_provider_symbol

__all__ = [
    "BarsRequest", "BarsResult", "CANONICAL_ADJUSTMENTS", "CANONICAL_TIMEFRAMES", "CapabilityDeclaration",
    "CapabilityUnavailableError", "DEVELOPMENT_CUTOFF_UTC", "DataKind", "EntitlementError", "EntitlementStatus",
    "ErrorCategory", "HistoricalBarsProvider", "HistoricalQuotesProvider", "HistoricalTradesProvider", "HoldoutAccessError",
    "LicenceError", "LicenceTerms", "MalformedResponseError", "PROVIDER_CONTRACT_VERSION", "PaginationIncompleteError",
    "PermanentProviderError", "ProviderBar", "ProviderDescriptor", "ProviderError", "ProviderPolicyError", "RateLimitedError",
    "RateLimitPolicy", "ReferenceDataProvider", "ReferenceDataset", "RequestValidationError", "SecurityMetadataProvider",
    "SecurityRecord", "StorageRights", "TransientProviderError", "authorize_bars_request", "normalize_symbol",
    "require_persistent_storage", "storage_permitted", "to_provider_symbol",
]

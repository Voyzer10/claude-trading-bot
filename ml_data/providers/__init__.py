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
    CorporateAction,
    CorporateActionsProvider,
    DataKind,
    EntitlementError,
    EntitlementStatus,
    ErrorCategory,
    HistoricalBarsProvider,
    HistoricalQuotesProvider,
    HistoricalTradesProvider,
    HoldoutAccessError,
    LatencyMode,
    LicenceError,
    LicenceTerms,
    ListingEvent,
    ListingHistoryProvider,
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
    Support,
    TransientProviderError,
    normalize_asof_date,
)
from .policy import DEVELOPMENT_CUTOFF_UTC, authorize_bars_request, authorize_date_range, require_persistent_storage, storage_permitted
from .symbols import normalize_symbol, to_provider_symbol

__all__ = [
    "BarsRequest", "BarsResult", "CANONICAL_ADJUSTMENTS", "CANONICAL_TIMEFRAMES", "CapabilityDeclaration",
    "CapabilityUnavailableError", "CorporateAction", "CorporateActionsProvider", "DEVELOPMENT_CUTOFF_UTC", "DataKind", "EntitlementError", "EntitlementStatus",
    "ErrorCategory", "HistoricalBarsProvider", "HistoricalQuotesProvider", "HistoricalTradesProvider", "HoldoutAccessError",
    "LatencyMode", "LicenceError", "LicenceTerms", "ListingEvent", "ListingHistoryProvider", "MalformedResponseError", "PROVIDER_CONTRACT_VERSION", "PaginationIncompleteError",
    "PermanentProviderError", "ProviderBar", "ProviderDescriptor", "ProviderError", "ProviderPolicyError", "RateLimitedError",
    "RateLimitPolicy", "ReferenceDataProvider", "ReferenceDataset", "RequestValidationError", "SecurityMetadataProvider",
    "SecurityRecord", "StorageRights", "Support", "TransientProviderError", "authorize_bars_request", "authorize_date_range", "normalize_asof_date", "normalize_symbol",
    "require_persistent_storage", "storage_permitted", "to_provider_symbol",
]

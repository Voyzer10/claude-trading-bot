"""Fail-closed request and storage policy for provider adapters (free-first policy, holdout seal)."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from .contracts import (
    BarsRequest,
    CapabilityDeclaration,
    CapabilityUnavailableError,
    DataKind,
    EntitlementError,
    EntitlementStatus,
    HoldoutAccessError,
    LicenceError,
    ProviderDescriptor,
    ProviderPolicyError,
    StorageRights,
    require_utc,
)

UTC = timezone.utc
# The 2026+ partition is sealed. No authorisation mechanism exists at the provider layer, so requests whose end
# reaches it are refused outright (a future, separately authorised flow must add its own gate).
DEVELOPMENT_CUTOFF_UTC = datetime(2026, 1, 1, tzinfo=UTC)
_USABLE_ENTITLEMENTS = frozenset({EntitlementStatus.CONFIRMED, EntitlementStatus.ASSUMED_FROM_PUBLIC_DOCS})


def require_free_provider(descriptor: ProviderDescriptor) -> None:
    if descriptor.is_paid:
        raise ProviderPolicyError(f"{descriptor.provider_id}: paid providers are not allowed under the free-first policy")


def authorize_bars_request(descriptor: ProviderDescriptor, request: BarsRequest, *, now_utc: datetime) -> CapabilityDeclaration:
    """Return the matching capability or raise. Never truncates or widens a request silently."""
    require_free_provider(descriptor)
    cap = descriptor.capability(DataKind.BARS)
    if cap.entitlement not in _USABLE_ENTITLEMENTS:
        raise EntitlementError(f"{descriptor.provider_id} BARS entitlement is {cap.entitlement.value}")
    if request.timeframe not in cap.timeframes:
        raise CapabilityUnavailableError(f"timeframe {request.timeframe!r} not declared (declared {cap.timeframes})")
    if request.feed not in cap.feeds:
        raise CapabilityUnavailableError(f"feed {request.feed!r} not declared (declared {cap.feeds})")
    if request.adjustment not in cap.adjustments:
        raise CapabilityUnavailableError(f"adjustment {request.adjustment!r} not declared (declared {cap.adjustments})")
    start_cov = datetime.combine(cap.coverage_start, datetime.min.time(), tzinfo=UTC)
    if request.start_utc < start_cov:
        raise CapabilityUnavailableError(
            f"start {request.start_utc.isoformat()} precedes declared coverage start {cap.coverage_start.isoformat()}")
    now = require_utc(now_utc, "now_utc")
    if request.end_utc > now - cap.coverage_end_lag:
        raise CapabilityUnavailableError(f"end {request.end_utc.isoformat()} is inside the provider's restricted recent window")
    if request.end_utc > DEVELOPMENT_CUTOFF_UTC:
        raise HoldoutAccessError(f"end {request.end_utc.isoformat()} reaches the sealed 2026+ partition")
    return cap


def require_persistent_storage(descriptor: ProviderDescriptor, *, purpose: str) -> None:
    """Persistent writes of provider data (raw pages, checkpoints with payloads, canonical files) need PERMITTED rights."""
    lic = descriptor.licence
    if lic.storage_rights is not StorageRights.PERMITTED:
        raise LicenceError(
            f"{descriptor.provider_id}: persistent storage for {purpose!r} refused "
            f"(storage_rights={lic.storage_rights.value}; owner confirmation required)")


def storage_permitted(descriptor: ProviderDescriptor) -> bool:
    return descriptor.licence.storage_rights is StorageRights.PERMITTED


def describe_refusal(exc: Exception) -> Optional[str]:
    return getattr(getattr(exc, "category", None), "value", None)

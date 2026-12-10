"""Fail-closed request and storage policy for provider adapters (free-first policy, holdout seal)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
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
    RequestValidationError,
    StorageRights,
    Support,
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
    if (request.asof is not None or request.require_asof) and cap.asof_support is not Support.SUPPORTED:
        raise CapabilityUnavailableError(
            f"{descriptor.provider_id} BARS does not support historical asof symbol mapping "
            f"(asof_support={cap.asof_support.value})")
    now = require_utc(now_utc, "now_utc")
    if request.asof is not None and request.asof >= DEVELOPMENT_CUTOFF_UTC.date():
        # R1-07 / R2-17: an asof date inside the sealed 2026+ partition is holdout access, whatever the wall clock says
        raise HoldoutAccessError(f"asof {request.asof.isoformat()} is inside the sealed 2026+ partition")
    if request.asof is not None and request.asof > now.date():
        raise RequestValidationError(
            f"asof {request.asof.isoformat()} cannot be in the future relative to {now.date().isoformat()}")
    _check_range(descriptor, cap, request.start_utc, request.end_utc, now)
    return cap


def _check_range(descriptor: ProviderDescriptor, cap: CapabilityDeclaration, start_utc: datetime, end_utc: datetime,
                 now_utc: datetime) -> None:
    if end_utc > DEVELOPMENT_CUTOFF_UTC:
        raise HoldoutAccessError(f"end {end_utc.isoformat()} reaches the sealed 2026+ partition")
    if cap.coverage_start is None:
        raise CapabilityUnavailableError(f"{descriptor.provider_id} {cap.kind.value} coverage start is UNKNOWN")
    start_cov = datetime.combine(cap.coverage_start, datetime.min.time(), tzinfo=UTC)
    if start_utc < start_cov:
        raise CapabilityUnavailableError(
            f"start {start_utc.isoformat()} precedes declared coverage start {cap.coverage_start.isoformat()}")
    if cap.coverage_end is not None and end_utc > datetime.combine(cap.coverage_end + timedelta(days=1), datetime.min.time(), tzinfo=UTC):
        raise CapabilityUnavailableError(f"end {end_utc.isoformat()} is after declared coverage end {cap.coverage_end.isoformat()}")
    now = require_utc(now_utc, "now_utc")
    if end_utc > now - cap.coverage_end_lag:
        raise CapabilityUnavailableError(f"end {end_utc.isoformat()} is inside the provider's restricted recent window")


def authorize_date_range(descriptor: ProviderDescriptor, kind: DataKind, start: date, end: date, *,
                         now_utc: datetime) -> CapabilityDeclaration:
    """Fail-closed check for date-ranged non-bar kinds (listing history, corporate actions, reference data)."""
    require_free_provider(descriptor)
    cap = descriptor.capability(kind)
    if cap.entitlement not in _USABLE_ENTITLEMENTS:
        raise EntitlementError(f"{descriptor.provider_id} {kind.value} entitlement is {cap.entitlement.value}")
    if end < start:
        raise RequestValidationError("end before start")
    s = datetime.combine(start, datetime.min.time(), tzinfo=UTC)
    e = datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=UTC)
    _check_range(descriptor, cap, s, e, now_utc)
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

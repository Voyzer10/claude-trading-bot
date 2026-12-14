"""Fail-closed request and storage policy for provider adapters (free-first policy, holdout seal)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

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


def _is_alpaca_provider(descriptor: ProviderDescriptor) -> bool:
    return descriptor.provider_id.strip().lower() == "alpaca"


def require_free_provider(descriptor: ProviderDescriptor) -> None:
    if descriptor.is_paid:
        raise ProviderPolicyError(f"{descriptor.provider_id}: paid providers are not allowed under the free-first policy")


def authorize_bars_request(
    descriptor: ProviderDescriptor,
    request: BarsRequest,
    *,
    now_utc: datetime,
    require_storage_rights: bool = False,
    storage_root: Optional[Union[str, Path]] = None,
    storage_formats: Sequence[str] = (),
    evidence_base_dir: Optional[Union[str, Path]] = None,
    audit_sink: Optional[List[Dict[str, Any]]] = None,
) -> CapabilityDeclaration:
    """Return the matching capability or raise. Never truncates or widens a request silently."""
    require_free_provider(descriptor)
    if descriptor.licence.storage_rights in (StorageRights.REVOKED, StorageRights.EXPIRED, StorageRights.PROHIBITED):
        raise LicenceError(
            f"{descriptor.provider_id}: request refused because storage_rights={descriptor.licence.storage_rights.value}"
        )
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
    if require_storage_rights or (
        _is_alpaca_provider(descriptor) and descriptor.licence.authorization_record_path is not None
    ):
        require_persistent_storage(
            descriptor,
            purpose=f"bars_request:{request.feed}:{request.timeframe}",
            now_utc=now,
            request=request,
            storage_root=storage_root,
            storage_formats=storage_formats,
            evidence_base_dir=evidence_base_dir,
            audit_sink=audit_sink,
        )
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


def require_persistent_storage(
    descriptor: ProviderDescriptor,
    *,
    purpose: str,
    now_utc: Optional[datetime] = None,
    request: Optional[BarsRequest] = None,
    storage_root: Optional[Union[str, Path]] = None,
    storage_formats: Sequence[str] = (),
    evidence_base_dir: Optional[Union[str, Path]] = None,
    audit_sink: Optional[List[Dict[str, Any]]] = None,
) -> Optional[Any]:
    """Persistent writes of provider data require verified storage rights.

    For Alpaca, ``StorageRights.APPROVED`` paired with a disk-verified archived O-2 authorization bundle is
    strictly required; ``PERMITTED`` or unbacked confirmation strings fail closed (R6-10).
    """
    lic = descriptor.licence
    now = require_utc(now_utc, "now_utc") if now_utc is not None else datetime.now(UTC)
    if _is_alpaca_provider(descriptor):
        if lic.storage_rights is not StorageRights.APPROVED:
            raise LicenceError(
                f"{descriptor.provider_id}: persistent storage for {purpose!r} refused "
                f"(storage_rights={lic.storage_rights.value}; verified archived O-2 authorization required)"
            )
        if not (lic.authorization_record_path or "").strip() or not (lic.authorization_manifest_sha256 or "").strip():
            raise LicenceError(
                f"{descriptor.provider_id}: persistent storage for {purpose!r} refused "
                "(missing archived O-2 authorization_record_path or manifest SHA-256 proof)"
            )
        from .o2_authorization import verify_o2_authorization

        res = verify_o2_authorization(
            lic.authorization_record_path,  # type: ignore[arg-type]
            now_utc=now,
            expected_authorization_id=lic.owner_confirmation_ref,
            expected_provider="alpaca",
            base_dir=evidence_base_dir or lic.evidence_base_dir,
            requested_feeds=(request.feed,) if request is not None else (),
            requested_intervals=(request.timeframe,) if request is not None else (),
            requested_adjustments=(request.adjustment,) if request is not None else (),
            request_start_utc=request.start_utc if request is not None else None,
            request_end_utc=request.end_utc if request is not None else None,
            requested_storage_formats=storage_formats,
            requested_storage_root=storage_root,
            audit_sink=audit_sink,
        )
        if res.canonical_json_sha256 != lic.authorization_manifest_sha256:
            raise LicenceError(
                "O-2 descriptor authorization_manifest_sha256 does not match verified archived record"
            )
        return res

    if lic.storage_rights not in (StorageRights.PERMITTED, StorageRights.APPROVED):
        raise LicenceError(
            f"{descriptor.provider_id}: persistent storage for {purpose!r} refused "
            f"(storage_rights={lic.storage_rights.value}; owner confirmation required)")
    if lic.authorization_record_path:
        from .o2_authorization import verify_o2_authorization

        return verify_o2_authorization(
            lic.authorization_record_path,
            now_utc=now,
            expected_authorization_id=lic.owner_confirmation_ref,
            expected_provider=descriptor.provider_id,
            base_dir=evidence_base_dir or lic.evidence_base_dir,
            requested_feeds=(request.feed,) if request is not None else (),
            requested_intervals=(request.timeframe,) if request is not None else (),
            requested_adjustments=(request.adjustment,) if request is not None else (),
            request_start_utc=request.start_utc if request is not None else None,
            request_end_utc=request.end_utc if request is not None else None,
            requested_storage_formats=storage_formats,
            requested_storage_root=storage_root,
            audit_sink=audit_sink,
        )
    return None


def storage_permitted(descriptor: ProviderDescriptor, *, now_utc: Optional[datetime] = None) -> bool:
    try:
        require_persistent_storage(descriptor, purpose="storage_permitted", now_utc=now_utc)
        return True
    except (LicenceError, ProviderPolicyError, RequestValidationError):
        return False


def describe_refusal(exc: Exception) -> Optional[str]:
    return getattr(getattr(exc, "category", None), "value", None)

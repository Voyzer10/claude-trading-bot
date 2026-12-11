"""Fail-closed verifier for archived O-2 Alpaca storage & retention authorization records.

No self-attested string (such as ``storage_confirmation_ref="O2_APPROVED"``) may unlock persistent storage.
Every persistent Alpaca storage or bounded pilot authorization must resolve and verify an archived record bundle
(``.json``, paired ``.md``, and ``.sha256`` integrity manifest) against 16 mandatory validation criteria:

1. Record triplet files exist (regular files, no symlinks, no path traversal).
2. ``authorization_id`` matches ``O2_AUTH_ID_PATTERN``, manifest, and optional expected ID.
3. ``owner_approval_status == "APPROVED"`` and ``storage_rights == "APPROVED"``.
4. Genuine non-placeholder owner approval metadata (``owner_approved_by``, valid ``owner_decision_date``,
   ``owner_approval_attestation``).
5. Not revoked (``revoked is False``, ``revoked_utc is None``, status != ``REVOKED``).
6. Time-valid and not expired (tz-aware UTC ``effective_utc <= now_utc < expires_utc``).
7. Canonical JSON SHA-256, raw file SHA-256, and Markdown SHA-256 match the ``.sha256`` manifest.
8. Provider scope matches (``alpaca`` by default).
9. Feed scope covers all requested feeds.
10. Interval scope covers all requested intervals.
11. Adjustment scope covers all requested adjustments.
12. Date range is strictly bounded before the sealed ``2026-01-01`` holdout and covers the request range.
13. Storage format scope covers all requested storage formats.
14. Storage destination/root matches authorized roots (blocking escapes and repo/holdout writes).
15. Retention policy & non-redistribution rules are valid (indefinite retention requires ``provider_permission_ref``).
16. Referenced source evidence files exist without traversal/symlinks and match their pinned SHA-256 hashes.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Mapping, Optional, Sequence, Tuple, Union
from zoneinfo import ZoneInfo

from .contracts import (
    HoldoutAccessError,
    LicenceError,
    RequestValidationError,
    StorageRights,
    canonical_sha256,
    require_utc,
)

UTC = timezone.utc
NY_TZ = ZoneInfo("America/New_York")
O2_SCHEMA_VERSION = "o2-storage-authorization-1.0.0"
O2_MANIFEST_VERSION = "o2-authorization-manifest-1.0.0"
O2_AUTH_ID_PATTERN = r"O2-AUTH-\d{4}-\d{2}-\d{2}-[A-Za-z0-9_.-]{3,64}"
O2_DEFAULT_AUTH_REL_PATH = "local_market_data/authorizations/alpaca/O2_ALPACA_STORAGE_RETENTION_AUTHORIZATION.json"
ALLOWED_RETENTION_POLICIES = frozenset({
    "ACTIVE_SUBSCRIPTION_WITH_5BD_TERMINATION_DELETE",
    "INDEFINITE_PROVIDER_CONFIRMED",
})
_PLACEHOLDER_VALUES = frozenset({
    "", "PENDING", "DRAFT", "PROPOSED", "TBD", "NONE", "NULL", "N/A", "NA", "UNKNOWN",
    "OWNER_REQUIRED", "PENDING_OWNER_APPROVAL", "TO_BE_DETERMINED", "PLACEHOLDER",
})
_SECRET_PATTERNS = (
    re.compile(r"(?i)secret[_-]?key\s*[\"':=]+\s*[\"']?[A-Za-z0-9/+]{12,}"),
    re.compile(r"(?i)\"(api[_-]?key|key[_-]?id|password|token|authorization|private[_-]?key|bearer)\"\s*:\s*\"[^\"]{6,}\""),
    re.compile(r"\b(PK|AK|CK)[A-Z0-9]{16,}\b"),
    re.compile(r"(?i)APCA-API-(KEY|SECRET)"),
)
_AUDIT_LOG_MAX = 1000
_AUDIT_LOG: Deque[Dict[str, Any]] = deque(maxlen=_AUDIT_LOG_MAX)


@dataclass(frozen=True)
class O2VerificationResult:
    authorization_id: str
    storage_rights: StorageRights
    record_path: str
    manifest_path: str
    canonical_json_sha256: str
    markdown_sha256: str
    provider: str
    allowed_feeds: Tuple[str, ...]
    allowed_intervals: Tuple[str, ...]
    allowed_adjustments: Tuple[str, ...]
    date_start: date
    date_end: date
    allowed_storage_formats: Tuple[str, ...]
    allowed_storage_roots: Tuple[str, ...]
    retention_policy: str
    redistribution_allowed: bool
    effective_utc: datetime
    expires_utc: datetime
    verified_at_utc: datetime
    audit_event: Dict[str, Any]
    proof_digest: str


def get_o2_audit_log() -> Tuple[Dict[str, Any], ...]:
    """Return bounded audit events recorded during O-2 verification checks."""
    return tuple(_AUDIT_LOG)


def clear_o2_audit_log() -> None:
    """Clear in-process O-2 verification audit log (for isolated tests)."""
    _AUDIT_LOG.clear()


def _record_audit(
    *,
    outcome: str,
    authorization_id: Optional[str],
    storage_rights: StorageRights,
    reason: str,
    now_utc: datetime,
    record_path: str,
    canonical_json_sha256: Optional[str] = None,
    audit_sink: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    event: Dict[str, Any] = {
        "event": "o2_authorization_verification",
        "outcome": outcome,
        "authorization_id": authorization_id,
        "storage_rights": storage_rights.value,
        "reason": reason[:240],
        "verified_at_utc": now_utc.isoformat(),
        "record_path": record_path,
        "canonical_json_sha256": canonical_json_sha256,
    }
    _AUDIT_LOG.append(event)
    if audit_sink is not None:
        audit_sink.append(event)
    return event


def _fail(
    msg: str,
    *,
    now_utc: datetime,
    record_path: str,
    authorization_id: Optional[str] = None,
    storage_rights: StorageRights = StorageRights.NOT_CONFIRMED,
    canonical_json_sha256: Optional[str] = None,
    audit_sink: Optional[List[Dict[str, Any]]] = None,
    exc_cls: type[Exception] = LicenceError,
) -> None:
    _record_audit(
        outcome="REFUSED",
        authorization_id=authorization_id,
        storage_rights=storage_rights,
        reason=msg,
        now_utc=now_utc,
        record_path=record_path,
        canonical_json_sha256=canonical_json_sha256,
        audit_sink=audit_sink,
    )
    err = exc_cls(msg)
    setattr(err, "storage_rights", storage_rights)
    raise err


def _check_no_traversal_or_symlink(path: Path, *, label: str) -> None:
    raw = str(path)
    if ".." in Path(raw).parts:
        raise LicenceError(f"{label} must not contain '..' path traversal components: {raw!r}")
    # Check existing path prefixes for symlink redirection.
    cur = Path(path.anchor) if path.is_absolute() else Path(".")
    for part in path.parts:
        if part == path.anchor:
            continue
        cur = cur / part
        if cur.exists() and cur.is_symlink():
            raise LicenceError(f"{label} must not traverse a symlink: {cur}")


def _resolve_contained_path(
    candidate: Union[str, Path],
    *,
    base_dir: Optional[Path],
    label: str,
) -> Path:
    if not isinstance(candidate, (str, Path)) or not str(candidate).strip():
        raise LicenceError(f"{label} must be a non-empty path")
    p = Path(candidate)
    _check_no_traversal_or_symlink(p, label=label)
    if not p.is_absolute() and base_dir is not None:
        p = base_dir / p
    _check_no_traversal_or_symlink(p, label=label)
    resolved = p.resolve(strict=False)
    if base_dir is not None:
        base_res = base_dir.resolve(strict=False)
        if os.name == "nt":
            if Path(os.path.normcase(str(resolved))) != Path(os.path.normcase(str(base_res))) and not str(
                os.path.normcase(str(resolved))
            ).startswith(os.path.normcase(str(base_res)) + os.sep):
                raise LicenceError(f"{label} escapes authorized base directory {base_res}: {resolved}")
        else:
            try:
                resolved.relative_to(base_res)
            except ValueError as exc:
                raise LicenceError(f"{label} escapes authorized base directory {base_res}: {resolved}") from exc
    return resolved


def _is_under_safe(path: Path, parent: Path) -> bool:
    try:
        pr = path.resolve(strict=False)
        par = parent.resolve(strict=False)
        if os.name == "nt":
            pr_n = os.path.normcase(str(pr))
            par_n = os.path.normcase(str(par))
            return pr_n == par_n or pr_n.startswith(par_n + os.sep)
        pr.relative_to(par)
        return True
    except (OSError, ValueError):
        return False


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _parse_iso_utc(raw: Any, *, field_name: str) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise LicenceError(f"O-2 field {field_name!r} must be a non-empty ISO UTC timestamp string")
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError as exc:
        raise LicenceError(f"O-2 field {field_name!r} has invalid ISO timestamp {raw!r}") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise LicenceError(f"O-2 field {field_name!r} must include an explicit UTC timezone offset")
    return require_utc(dt, field_name)


def _parse_iso_date(raw: Any, *, field_name: str) -> date:
    if not isinstance(raw, str) or not raw.strip():
        raise LicenceError(f"O-2 field {field_name!r} must be a non-empty YYYY-MM-DD date string")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw.strip()):
        raise LicenceError(f"O-2 field {field_name!r} must use strict YYYY-MM-DD format (got {raw!r})")
    try:
        return date.fromisoformat(raw.strip())
    except ValueError as exc:
        raise LicenceError(f"O-2 field {field_name!r} has invalid date {raw!r}") from exc


def _ny_midnight_utc(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=NY_TZ).astimezone(UTC)


def _check_no_secrets(text: str, *, label: str) -> None:
    for pat in _SECRET_PATTERNS:
        if pat.search(text):
            raise LicenceError(f"{label} failed secret hygiene check (credential-like pattern detected)")


def _infer_repo_base(json_path: Path, explicit_base: Optional[Union[str, Path]]) -> Optional[Path]:
    if explicit_base is not None:
        return _resolve_contained_path(explicit_base, base_dir=None, label="evidence_base_dir")
    for anc in json_path.parents:
        if anc.name == "local_market_data":
            return anc.parent
    return json_path.parent


def _resolve_triplet_paths(
    authorization_path: Union[str, Path],
    *,
    base_dir: Optional[Path],
) -> Tuple[Path, Path, Path]:
    if not isinstance(authorization_path, (str, Path)) or not str(authorization_path).strip():
        raise LicenceError("O-2 authorization_path must be a real file path (bare strings cannot unlock storage)")
    raw_str = str(authorization_path).strip()
    p = Path(raw_str)
    if p.suffix.lower() not in (".json", ".md"):
        raise LicenceError(
            f"O-2 authorization_path must point to a .json or .md archived record file (got {raw_str!r})"
        )
    resolved = _resolve_contained_path(p, base_dir=base_dir, label="authorization_path")
    if resolved.suffix.lower() == ".md":
        json_path = resolved.with_suffix(".json")
        md_path = resolved
    else:
        json_path = resolved
        md_path = resolved.with_suffix(".md")
    manifest_path = json_path.with_suffix(".sha256")
    for path_item, lbl in (
        (json_path, "authorization JSON record"),
        (md_path, "authorization Markdown record"),
        (manifest_path, "authorization SHA-256 manifest"),
    ):
        _check_no_traversal_or_symlink(path_item, label=lbl)
        if not path_item.exists() or not path_item.is_file():
            raise LicenceError(f"missing O-2 {lbl}: {path_item}")
    return json_path, md_path, manifest_path


def verify_o2_authorization(
    authorization_path: Union[str, Path],
    *,
    now_utc: datetime,
    expected_authorization_id: Optional[str] = None,
    expected_provider: str = "alpaca",
    base_dir: Optional[Union[str, Path]] = None,
    requested_feeds: Sequence[str] = (),
    requested_intervals: Sequence[str] = (),
    requested_adjustments: Sequence[str] = (),
    request_start_utc: Optional[datetime] = None,
    request_end_utc: Optional[datetime] = None,
    requested_storage_formats: Sequence[str] = (),
    requested_storage_root: Optional[Union[str, Path]] = None,
    audit_sink: Optional[List[Dict[str, Any]]] = None,
) -> O2VerificationResult:
    """Strictly validate an archived O-2 authorization bundle against all 16 security & governance criteria."""
    now = require_utc(now_utc, "now_utc")
    raw_label = str(authorization_path) if authorization_path is not None else "<None>"
    base_path: Optional[Path] = None
    if base_dir is not None:
        try:
            base_path = _resolve_contained_path(base_dir, base_dir=None, label="base_dir")
        except LicenceError as exc:
            _fail(str(exc), now_utc=now, record_path=raw_label, audit_sink=audit_sink)

    try:
        json_path, md_path, manifest_path = _resolve_triplet_paths(authorization_path, base_dir=base_path)
    except LicenceError as exc:
        _fail(str(exc), now_utc=now, record_path=raw_label, audit_sink=audit_sink)

    try:
        json_bytes = json_path.read_bytes()
        md_bytes = md_path.read_bytes()
        manifest_bytes = manifest_path.read_bytes()
    except OSError as exc:
        _fail(f"unable to read O-2 authorization bundle: {exc}", now_utc=now, record_path=str(json_path), audit_sink=audit_sink)

    try:
        json_text = json_bytes.decode("utf-8")
        md_text = md_bytes.decode("utf-8")
        manifest_text = manifest_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        _fail(f"O-2 authorization bundle must be valid UTF-8: {exc}", now_utc=now, record_path=str(json_path), audit_sink=audit_sink)

    try:
        _check_no_secrets(json_text, label="O-2 JSON record")
        _check_no_secrets(md_text, label="O-2 Markdown record")
        _check_no_secrets(manifest_text, label="O-2 manifest")
    except LicenceError as exc:
        _fail(str(exc), now_utc=now, record_path=str(json_path), audit_sink=audit_sink)

    try:
        doc = json.loads(json_text)
        manifest = json.loads(manifest_text)
    except json.JSONDecodeError as exc:
        _fail(f"O-2 authorization JSON/manifest parse failed: {exc}", now_utc=now, record_path=str(json_path), audit_sink=audit_sink)

    if not isinstance(doc, dict) or not isinstance(manifest, dict):
        _fail("O-2 authorization JSON and manifest must both be JSON objects", now_utc=now, record_path=str(json_path), audit_sink=audit_sink)

    if doc.get("schema_version") != O2_SCHEMA_VERSION:
        _fail(
            f"O-2 schema_version mismatch: expected {O2_SCHEMA_VERSION!r}, got {doc.get('schema_version')!r}",
            now_utc=now,
            record_path=str(json_path),
            audit_sink=audit_sink,
        )
    if manifest.get("schema_version") != O2_MANIFEST_VERSION:
        _fail(
            f"O-2 manifest schema_version mismatch: expected {O2_MANIFEST_VERSION!r}, got {manifest.get('schema_version')!r}",
            now_utc=now,
            record_path=str(json_path),
            audit_sink=audit_sink,
        )

    # Criterion 2: authorization_id format and consistency
    auth_id = doc.get("authorization_id")
    if not isinstance(auth_id, str) or not re.fullmatch(O2_AUTH_ID_PATTERN, auth_id):
        _fail(
            f"O-2 authorization_id {auth_id!r} does not match required pattern {O2_AUTH_ID_PATTERN}",
            now_utc=now,
            record_path=str(json_path),
            authorization_id=str(auth_id) if auth_id is not None else None,
            audit_sink=audit_sink,
        )
    if manifest.get("authorization_id") != auth_id:
        _fail(
            f"O-2 manifest authorization_id {manifest.get('authorization_id')!r} != record authorization_id {auth_id!r}",
            now_utc=now,
            record_path=str(json_path),
            authorization_id=auth_id,
            audit_sink=audit_sink,
        )
    if expected_authorization_id is not None and auth_id != expected_authorization_id:
        _fail(
            f"O-2 authorization_id mismatch: expected {expected_authorization_id!r}, got {auth_id!r}",
            now_utc=now,
            record_path=str(json_path),
            authorization_id=auth_id,
            audit_sink=audit_sink,
        )

    # Criterion 7: cryptographic SHA-256 manifest integrity
    actual_jcanon = canonical_sha256(doc)
    actual_jfile = _sha256_bytes(json_bytes)
    actual_md = _sha256_bytes(md_bytes)
    if (
        manifest.get("record_file") != json_path.name
        or manifest.get("canonical_json_sha256") != actual_jcanon
        or manifest.get("record_file_sha256") != actual_jfile
        or doc.get("markdown_record") != md_path.name
        or manifest.get("markdown_record") != md_path.name
        or doc.get("markdown_sha256") != actual_md
        or manifest.get("markdown_sha256") != actual_md
    ):
        _fail(
            "O-2 authorization SHA-256 manifest verification failed (tampered or unmanifested record/markdown)",
            now_utc=now,
            record_path=str(json_path),
            authorization_id=auth_id,
            canonical_json_sha256=actual_jcanon,
            audit_sink=audit_sink,
        )

    # Criterion 5: revocation check
    status_upper = str(doc.get("owner_approval_status") or "").strip().upper()
    rights_upper = str(doc.get("storage_rights") or "").strip().upper()
    if doc.get("revoked") is True or doc.get("revoked_utc") is not None or status_upper == "REVOKED" or rights_upper == "REVOKED":
        _fail(
            f"O-2 authorization {auth_id} is REVOKED (reason={doc.get('revoked_reason')!r})",
            now_utc=now,
            record_path=str(json_path),
            authorization_id=auth_id,
            storage_rights=StorageRights.REVOKED,
            canonical_json_sha256=actual_jcanon,
            audit_sink=audit_sink,
        )

    # Criterion 6: effective / expiry timestamps
    try:
        effective_utc = _parse_iso_utc(doc.get("effective_utc"), field_name="effective_utc")
        expires_utc = _parse_iso_utc(doc.get("expires_utc"), field_name="expires_utc")
    except (LicenceError, RequestValidationError, ValueError) as exc:
        _fail(
            str(exc),
            now_utc=now,
            record_path=str(json_path),
            authorization_id=auth_id,
            canonical_json_sha256=actual_jcanon,
            audit_sink=audit_sink,
        )
    if expires_utc <= effective_utc:
        _fail(
            "O-2 authorization expires_utc must be strictly after effective_utc",
            now_utc=now,
            record_path=str(json_path),
            authorization_id=auth_id,
            canonical_json_sha256=actual_jcanon,
            audit_sink=audit_sink,
        )
    if now >= expires_utc or status_upper == "EXPIRED" or rights_upper == "EXPIRED":
        _fail(
            f"O-2 authorization {auth_id} is EXPIRED (expires_utc={expires_utc.isoformat()}, now={now.isoformat()})",
            now_utc=now,
            record_path=str(json_path),
            authorization_id=auth_id,
            storage_rights=StorageRights.EXPIRED,
            canonical_json_sha256=actual_jcanon,
            audit_sink=audit_sink,
        )
    if now < effective_utc:
        _fail(
            f"O-2 authorization {auth_id} is not yet effective until {effective_utc.isoformat()}",
            now_utc=now,
            record_path=str(json_path),
            authorization_id=auth_id,
            storage_rights=StorageRights.NOT_CONFIRMED,
            canonical_json_sha256=actual_jcanon,
            audit_sink=audit_sink,
        )

    # Criteria 3 & 4: explicit APPROVED status & genuine owner approval metadata
    if doc.get("owner_approval_status") != "APPROVED" or doc.get("storage_rights") != "APPROVED":
        _fail(
            f"O-2 authorization {auth_id} is not approved "
            f"(owner_approval_status={doc.get('owner_approval_status')!r}, storage_rights={doc.get('storage_rights')!r})",
            now_utc=now,
            record_path=str(json_path),
            authorization_id=auth_id,
            storage_rights=StorageRights.NOT_CONFIRMED,
            canonical_json_sha256=actual_jcanon,
            audit_sink=audit_sink,
        )
    approved_by = doc.get("owner_approved_by")
    if (
        not isinstance(approved_by, str)
        or len(approved_by.strip()) < 3
        or approved_by.strip().upper() in _PLACEHOLDER_VALUES
    ):
        _fail(
            "O-2 authorization missing valid non-placeholder owner_approved_by",
            now_utc=now,
            record_path=str(json_path),
            authorization_id=auth_id,
            canonical_json_sha256=actual_jcanon,
            audit_sink=audit_sink,
        )
    try:
        decision_date = _parse_iso_date(doc.get("owner_decision_date"), field_name="owner_decision_date")
    except LicenceError as exc:
        _fail(
            str(exc),
            now_utc=now,
            record_path=str(json_path),
            authorization_id=auth_id,
            canonical_json_sha256=actual_jcanon,
            audit_sink=audit_sink,
        )
    if decision_date > now.date():
        _fail(
            f"O-2 owner_decision_date {decision_date.isoformat()} cannot be in the future relative to {now.date().isoformat()}",
            now_utc=now,
            record_path=str(json_path),
            authorization_id=auth_id,
            canonical_json_sha256=actual_jcanon,
            audit_sink=audit_sink,
        )
    attestation = doc.get("owner_approval_attestation")
    if (
        not isinstance(attestation, str)
        or len(attestation.strip()) < 12
        or attestation.strip().upper() in _PLACEHOLDER_VALUES
    ):
        _fail(
            "O-2 authorization missing genuine non-placeholder owner_approval_attestation",
            now_utc=now,
            record_path=str(json_path),
            authorization_id=auth_id,
            canonical_json_sha256=actual_jcanon,
            audit_sink=audit_sink,
        )

    # Criterion 16: evidence references must exist without traversal and match SHA-256
    evidence = doc.get("evidence_references")
    if not isinstance(evidence, list) or not evidence:
        _fail(
            "O-2 authorization must include non-empty evidence_references",
            now_utc=now,
            record_path=str(json_path),
            authorization_id=auth_id,
            canonical_json_sha256=actual_jcanon,
            audit_sink=audit_sink,
        )
    ev_base = _infer_repo_base(json_path, base_path)
    for item in evidence:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not isinstance(item.get("sha256"), str):
            _fail(
                "O-2 evidence reference entry must be an object with 'path' and 'sha256'",
                now_utc=now,
                record_path=str(json_path),
                authorization_id=auth_id,
                canonical_json_sha256=actual_jcanon,
                audit_sink=audit_sink,
            )
        try:
            ev_path = _resolve_contained_path(item["path"], base_dir=ev_base, label=f"evidence file {item.get('id', item['path'])}")
        except LicenceError as exc:
            _fail(
                str(exc),
                now_utc=now,
                record_path=str(json_path),
                authorization_id=auth_id,
                canonical_json_sha256=actual_jcanon,
                audit_sink=audit_sink,
            )
        if not ev_path.exists() or not ev_path.is_file():
            _fail(
                f"O-2 referenced evidence file missing: {item['path']}",
                now_utc=now,
                record_path=str(json_path),
                authorization_id=auth_id,
                canonical_json_sha256=actual_jcanon,
                audit_sink=audit_sink,
            )
        ev_sha = _sha256_bytes(ev_path.read_bytes())
        if ev_sha != item["sha256"].strip().lower():
            _fail(
                f"O-2 evidence file SHA-256 mismatch for {item['path']}",
                now_utc=now,
                record_path=str(json_path),
                authorization_id=auth_id,
                canonical_json_sha256=actual_jcanon,
                audit_sink=audit_sink,
            )

    # Criteria 8-15: strict scope validation
    scope = doc.get("scope")
    agreement = doc.get("agreement")
    if not isinstance(scope, dict) or not isinstance(agreement, dict):
        _fail(
            "O-2 authorization must declare 'scope' and 'agreement' objects",
            now_utc=now,
            record_path=str(json_path),
            authorization_id=auth_id,
            canonical_json_sha256=actual_jcanon,
            audit_sink=audit_sink,
        )

    provider = scope.get("provider")
    if provider != expected_provider:
        _fail(
            f"O-2 authorization provider {provider!r} != expected {expected_provider!r}",
            now_utc=now,
            record_path=str(json_path),
            authorization_id=auth_id,
            canonical_json_sha256=actual_jcanon,
            audit_sink=audit_sink,
        )

    def _str_tuple(key: str) -> Tuple[str, ...]:
        val = scope.get(key)
        if not isinstance(val, list) or not val or not all(isinstance(x, str) and x.strip() for x in val):
            _fail(
                f"O-2 scope.{key} must be a non-empty list of strings",
                now_utc=now,
                record_path=str(json_path),
                authorization_id=auth_id,
                canonical_json_sha256=actual_jcanon,
                audit_sink=audit_sink,
            )
        return tuple(x.strip() for x in val)  # type: ignore[union-attr]

    allowed_feeds = _str_tuple("allowed_feeds")
    allowed_intervals = _str_tuple("allowed_intervals")
    allowed_adjustments = _str_tuple("allowed_adjustments")
    allowed_formats = _str_tuple("allowed_storage_formats")
    allowed_roots = _str_tuple("allowed_storage_roots")

    for req_f in requested_feeds:
        if req_f not in allowed_feeds:
            _fail(
                f"O-2 authorization {auth_id} does not permit feed {req_f!r} (allowed={allowed_feeds})",
                now_utc=now,
                record_path=str(json_path),
                authorization_id=auth_id,
                canonical_json_sha256=actual_jcanon,
                audit_sink=audit_sink,
            )
    for req_i in requested_intervals:
        if req_i not in allowed_intervals:
            _fail(
                f"O-2 authorization {auth_id} does not permit interval {req_i!r} (allowed={allowed_intervals})",
                now_utc=now,
                record_path=str(json_path),
                authorization_id=auth_id,
                canonical_json_sha256=actual_jcanon,
                audit_sink=audit_sink,
            )
    for req_a in requested_adjustments:
        if req_a not in allowed_adjustments:
            _fail(
                f"O-2 authorization {auth_id} does not permit adjustment {req_a!r} (allowed={allowed_adjustments})",
                now_utc=now,
                record_path=str(json_path),
                authorization_id=auth_id,
                canonical_json_sha256=actual_jcanon,
                audit_sink=audit_sink,
            )
    for req_fmt in requested_storage_formats:
        if req_fmt not in allowed_formats:
            _fail(
                f"O-2 authorization {auth_id} does not permit storage format {req_fmt!r} (allowed={allowed_formats})",
                now_utc=now,
                record_path=str(json_path),
                authorization_id=auth_id,
                canonical_json_sha256=actual_jcanon,
                audit_sink=audit_sink,
            )

    # Criterion 12: date range & 2026+ holdout isolation
    try:
        d_start = _parse_iso_date(scope.get("date_start"), field_name="scope.date_start")
        d_end = _parse_iso_date(scope.get("date_end"), field_name="scope.date_end")
    except LicenceError as exc:
        _fail(str(exc), now_utc=now, record_path=str(json_path), authorization_id=auth_id, canonical_json_sha256=actual_jcanon, audit_sink=audit_sink)
    if d_end < d_start:
        _fail("O-2 scope.date_end cannot precede scope.date_start", now_utc=now, record_path=str(json_path), authorization_id=auth_id, canonical_json_sha256=actual_jcanon, audit_sink=audit_sink)
    if d_end >= date(2026, 1, 1) or scope.get("holdout_cutoff_exclusive") != "2026-01-01" or scope.get("excludes_2026_plus_holdout") is not True:
        _fail(
            "O-2 authorization attempts to cover or weaken the sealed 2026+ holdout partition",
            now_utc=now,
            record_path=str(json_path),
            authorization_id=auth_id,
            canonical_json_sha256=actual_jcanon,
            audit_sink=audit_sink,
            exc_cls=HoldoutAccessError,
        )
    if request_start_utc is not None or request_end_utc is not None:
        cutoff = datetime(2026, 1, 1, tzinfo=UTC)
        min_start = datetime.combine(d_start, datetime.min.time(), tzinfo=UTC)
        max_end = min(cutoff, _ny_midnight_utc(d_end + timedelta(days=1)))
        if request_start_utc is not None:
            rs = require_utc(request_start_utc, "request_start_utc")
            if rs >= cutoff:
                _fail(
                    f"request start {rs.isoformat()} enters sealed 2026+ holdout partition",
                    now_utc=now,
                    record_path=str(json_path),
                    authorization_id=auth_id,
                    canonical_json_sha256=actual_jcanon,
                    audit_sink=audit_sink,
                    exc_cls=HoldoutAccessError,
                )
            if rs < min_start:
                _fail(
                    f"request start {rs.isoformat()} precedes O-2 authorized date_start {d_start.isoformat()}",
                    now_utc=now,
                    record_path=str(json_path),
                    authorization_id=auth_id,
                    canonical_json_sha256=actual_jcanon,
                    audit_sink=audit_sink,
                )
        if request_end_utc is not None:
            re_dt = require_utc(request_end_utc, "request_end_utc")
            if re_dt > cutoff:
                _fail(
                    f"request end {re_dt.isoformat()} enters sealed 2026+ holdout partition",
                    now_utc=now,
                    record_path=str(json_path),
                    authorization_id=auth_id,
                    canonical_json_sha256=actual_jcanon,
                    audit_sink=audit_sink,
                    exc_cls=HoldoutAccessError,
                )
            if re_dt > max_end:
                _fail(
                    f"request end {re_dt.isoformat()} exceeds O-2 authorized date_end {d_end.isoformat()}",
                    now_utc=now,
                    record_path=str(json_path),
                    authorization_id=auth_id,
                    canonical_json_sha256=actual_jcanon,
                    audit_sink=audit_sink,
                )

    # Criterion 14: destination / storage root validation (block unsafe allowed_roots & check containment)
    for r in allowed_roots:
        if r == "TEMP":
            continue
        try:
            root_res = _resolve_contained_path(r, base_dir=None, label="allowed_storage_roots entry")
        except LicenceError as exc:
            _fail(str(exc), now_utc=now, record_path=str(json_path), authorization_id=auth_id, canonical_json_sha256=actual_jcanon, audit_sink=audit_sink)
        in_git_repo = (
            not _is_under_safe(root_res, Path(tempfile.gettempdir()))
            and any((anc / ".git").exists() for anc in (root_res, *root_res.parents))
        )
        if in_git_repo or any(tok in str(root_res).lower() for tok in ("holdout", "sealed_2026")):
            _fail(
                f"O-2 allowed_storage_roots entry points inside a git repository or holdout location: {root_res}",
                now_utc=now,
                record_path=str(json_path),
                authorization_id=auth_id,
                canonical_json_sha256=actual_jcanon,
                audit_sink=audit_sink,
            )

    if requested_storage_root is not None:
        try:
            dest_res = _resolve_contained_path(requested_storage_root, base_dir=None, label="requested_storage_root")
        except LicenceError as exc:
            _fail(str(exc), now_utc=now, record_path=str(json_path), authorization_id=auth_id, canonical_json_sha256=actual_jcanon, audit_sink=audit_sink)
        temp_ok = "TEMP" in allowed_roots and _is_under_safe(dest_res, Path(tempfile.gettempdir()))
        explicit_ok = any(
            r != "TEMP" and _is_under_safe(dest_res, Path(r))
            for r in allowed_roots
        )
        if not (temp_ok or explicit_ok):
            _fail(
                f"O-2 storage root {dest_res} is not permitted by allowed_storage_roots={allowed_roots}",
                now_utc=now,
                record_path=str(json_path),
                authorization_id=auth_id,
                canonical_json_sha256=actual_jcanon,
                audit_sink=audit_sink,
            )

    # Criterion 15: redistribution prohibition & retention scope rules
    redistribution_allowed = scope.get("redistribution_allowed")
    if redistribution_allowed is not False:
        _fail(
            "O-2 authorization for Alpaca must enforce redistribution_allowed=false",
            now_utc=now,
            record_path=str(json_path),
            authorization_id=auth_id,
            canonical_json_sha256=actual_jcanon,
            audit_sink=audit_sink,
        )
    retention_policy = scope.get("retention_policy")
    if not isinstance(retention_policy, str) or retention_policy not in ALLOWED_RETENTION_POLICIES:
        _fail(
            f"O-2 retention_policy {retention_policy!r} is not recognized in {sorted(ALLOWED_RETENTION_POLICIES)}",
            now_utc=now,
            record_path=str(json_path),
            authorization_id=auth_id,
            canonical_json_sha256=actual_jcanon,
            audit_sink=audit_sink,
        )
    if retention_policy == "INDEFINITE_PROVIDER_CONFIRMED":
        prov_ref = agreement.get("provider_permission_ref")
        if (
            not isinstance(prov_ref, str)
            or len(prov_ref.strip()) < 4
            or prov_ref.strip().upper() in _PLACEHOLDER_VALUES
            or scope.get("retention_scope_status") != "CONFIRMED"
        ):
            _fail(
                "O-2 indefinite retention requires archived provider_permission_ref and retention_scope_status='CONFIRMED'",
                now_utc=now,
                record_path=str(json_path),
                authorization_id=auth_id,
                canonical_json_sha256=actual_jcanon,
                audit_sink=audit_sink,
            )

    audit_event = _record_audit(
        outcome="APPROVED",
        authorization_id=auth_id,
        storage_rights=StorageRights.APPROVED,
        reason=f"All 16 O-2 verification checks passed (retention_policy={retention_policy})",
        now_utc=now,
        record_path=str(json_path),
        canonical_json_sha256=actual_jcanon,
        audit_sink=audit_sink,
    )
    proof_digest = canonical_sha256({
        "authorization_id": auth_id,
        "canonical_json_sha256": actual_jcanon,
        "markdown_sha256": actual_md,
        "provider": provider,
        "allowed_feeds": list(allowed_feeds),
        "allowed_intervals": list(allowed_intervals),
        "allowed_adjustments": list(allowed_adjustments),
        "date_start": d_start.isoformat(),
        "date_end": d_end.isoformat(),
        "allowed_storage_formats": list(allowed_formats),
        "allowed_storage_roots": list(allowed_roots),
        "retention_policy": retention_policy,
    })
    return O2VerificationResult(
        authorization_id=auth_id,
        storage_rights=StorageRights.APPROVED,
        record_path=str(json_path),
        manifest_path=str(manifest_path),
        canonical_json_sha256=actual_jcanon,
        markdown_sha256=actual_md,
        provider=str(provider),
        allowed_feeds=allowed_feeds,
        allowed_intervals=allowed_intervals,
        allowed_adjustments=allowed_adjustments,
        date_start=d_start,
        date_end=d_end,
        allowed_storage_formats=allowed_formats,
        allowed_storage_roots=allowed_roots,
        retention_policy=retention_policy,
        redistribution_allowed=False,
        effective_utc=effective_utc,
        expires_utc=expires_utc,
        verified_at_utc=now,
        audit_event=audit_event,
        proof_digest=proof_digest,
    )

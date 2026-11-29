"""Authoritative Step 1/Step 2/Phase 2B provenance verification boundaries for Prediction Contract v1.0.0.

Nothing here fabricates registry records, manifests, snapshots, or label definitions. Unresolved or mismatched
references always fail closed to UNVERIFIED.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import TYPE_CHECKING, Any, Dict, Iterable, Mapping, Optional, Protocol, Sequence, Tuple, runtime_checkable

from ..charts.hashing import is_sha256_hex, sha256_hex, sha256_of_payload
from ..charts.png import validate_chart_png
from ..charts.snapshot import (
    POINT_IN_TIME_BASIS,
    STATUS_MODEL_READY,
    ChartSnapshotManifest,
    DataSnapshot,
    RendererInfo,
    build_data_snapshot,
    compute_chart_snapshot_id,
    dataset_manifest_identity,
    verify_chart_snapshot,
)
from ..charts.spec import AVAILABILITY_AS_KNOWN, ChartSpec, parse_utc
from ..instruments.identity import compute_spec_hash, normalize_decimal_str
from ..instruments.schemas import Instrument, InstrumentSpecVersion
from ..labels.config import LabelConfig
from ..storage.canonical_schema import CANONICAL_SCHEMA_VERSION, CanonicalCandle
from ..storage.dataset_registry import DatasetRegistry
from ..storage.manifests import DatasetManifest
from ._records import DT, SHA, STR, Record, _check
from .exceptions import PredictionContractError
from .reason_codes import DataQualityCode as DQ, ValidationFailureCode as V

if TYPE_CHECKING:
    from .prediction import Prediction


class VerificationStatus(str, Enum):
    VERIFIED = "VERIFIED"
    UNVERIFIED = "UNVERIFIED"


# ---------------------------------------------------------------------------------------------- Instrument verification

@runtime_checkable
class InstrumentResolver(Protocol):
    """Read-only interface over Step 1 InstrumentRegistry or an authoritative specification source."""

    def get(self, instrument_id: str) -> Optional[Instrument]: ...

    def get_spec_history(self, instrument_id: str) -> Sequence[InstrumentSpecVersion]: ...


@dataclass(frozen=True)
class StaticInstrumentResolver:
    """In-memory authoritative instrument & spec-history resolver backed by real Step 1 objects."""

    instruments: Mapping[str, Instrument]
    spec_histories: Mapping[str, Sequence[InstrumentSpecVersion]]

    def get(self, instrument_id: str) -> Optional[Instrument]:
        return self.instruments.get(instrument_id)

    def get_spec_history(self, instrument_id: str) -> Sequence[InstrumentSpecVersion]:
        return tuple(self.spec_histories.get(instrument_id, ()))


@dataclass(frozen=True)
class InstrumentVerificationResult:
    """Result of verifying a Prediction against an authoritative Step 1 registry/resolver."""

    status: VerificationStatus
    instrument_id: str
    version_id: Optional[int]
    spec_hash: Optional[str]
    verified_currency: Optional[str]
    verified_calendar_id: Optional[str]
    verified_timezone: Optional[str]
    verified_segment: Optional[str]
    options_late_close: bool
    recorded_at_utc: Optional[datetime]
    effective_from_utc: Optional[datetime]
    effective_to_utc: Optional[datetime]
    issues: Tuple[str, ...] = ()

    @property
    def is_verified(self) -> bool:
        return self.status is VerificationStatus.VERIFIED


def _unverified_instrument(prediction: "Prediction", *issues: str) -> InstrumentVerificationResult:
    return InstrumentVerificationResult(
        status=VerificationStatus.UNVERIFIED,
        instrument_id=prediction.instrument_id,
        version_id=None,
        spec_hash=None,
        verified_currency=None,
        verified_calendar_id=None,
        verified_timezone=None,
        verified_segment=None,
        options_late_close=False,
        recorded_at_utc=None,
        effective_from_utc=None,
        effective_to_utc=None,
        issues=tuple(issues),
    )


def verify_instrument_specification(
    prediction: "Prediction",
    resolver: Optional[Any],
) -> InstrumentVerificationResult:
    """Bind Prediction.inputs specification to an exact Instrument & InstrumentSpecVersion in Step 1 registry."""
    from .prediction import CALENDAR_TIMEZONES, SessionKind, canonical_calendar, parse_us_index_future_root

    if resolver is None:
        return _unverified_instrument(prediction, "INSTRUMENT_REGISTRY_UNAVAILABLE")

    get_fn = getattr(resolver, "get", None)
    hist_fn = getattr(resolver, "get_spec_history", None)
    if not callable(get_fn) or not callable(hist_fn):
        return _unverified_instrument(prediction, "INVALID_INSTRUMENT_RESOLVER")

    try:
        inst = get_fn(prediction.instrument_id)
    except Exception:  # noqa: BLE001
        return _unverified_instrument(prediction, "INSTRUMENT_LOOKUP_ERROR")
    if not isinstance(inst, Instrument):
        return _unverified_instrument(prediction, "UNKNOWN_INSTRUMENT")
    if inst.instrument_id != prediction.instrument_id:
        return _unverified_instrument(prediction, "INSTRUMENT_ID_MISMATCH")

    issues: list[str] = []
    if inst.market.value != prediction.market:
        issues.append(f"MARKET_MISMATCH:{inst.market.value}!={prediction.market}")
    if inst.segment.value != prediction.segment:
        issues.append(f"SEGMENT_MISMATCH:{inst.segment.value}!={prediction.segment}")

    # Verify US index futures metadata product_root when populated by Step 1 discovery
    if prediction.segment == "US_FUTURES":
        prod_root = (inst.metadata or {}).get("product_root")
        sym_tok = prediction.instrument_id.split("#")[0].split(":")[-1]
        parsed_root = parse_us_index_future_root(sym_tok)
        if parsed_root is None:
            issues.append(f"US_FUTURES_UNSUPPORTED_SYMBOL:{sym_tok}")
        elif prod_root is not None and str(prod_root).strip().upper() != parsed_root:
            issues.append(f"US_FUTURES_ROOT_MISMATCH:{prod_root}!={parsed_root}")

    try:
        history = list(hist_fn(prediction.instrument_id))
    except Exception:  # noqa: BLE001
        return _unverified_instrument(prediction, "SPEC_HISTORY_LOOKUP_ERROR")

    sv: Optional[InstrumentSpecVersion] = None
    for cand in history:
        if isinstance(cand, InstrumentSpecVersion) and cand.version_id == prediction.inputs.instrument_spec_version_id:
            sv = cand
            break
    if sv is None:
        issues.append(f"UNKNOWN_SPEC_VERSION:{prediction.inputs.instrument_spec_version_id}")
        return _unverified_instrument(prediction, *issues)

    if sv.instrument_id != prediction.instrument_id:
        issues.append(f"SPEC_VERSION_OWNER_MISMATCH:{sv.instrument_id}")

    try:
        recomputed_step1 = compute_spec_hash(dict(sv.specification))
    except (TypeError, ValueError):
        issues.append("UNHASHABLE_REGISTRY_SPEC")
        recomputed_step1 = ""

    if not recomputed_step1 or recomputed_step1 != sv.spec_hash:
        issues.append("REGISTRY_SPEC_HASH_MISMATCH")
    if sv.spec_hash != prediction.inputs.instrument_spec_hash:
        issues.append("PREDICTION_SPEC_HASH_MISMATCH")
    if dict(sv.specification) != dict(prediction.inputs.instrument_specification):
        issues.append("SPECIFICATION_CONTENT_MISMATCH")

    # Authoritative field checks across registry Instrument + InstrumentSpecVersion + Prediction
    spec = sv.specification
    auth_cur = spec.get("price_currency")
    if not isinstance(auth_cur, str) or not auth_cur or auth_cur != inst.price_currency:
        issues.append("PRICE_CURRENCY_UNVERIFIED")
    elif prediction.costs is not None and prediction.costs.price_currency != auth_cur:
        issues.append(f"COST_CURRENCY_MISMATCH:{prediction.costs.price_currency}!={auth_cur}")

    auth_cal = canonical_calendar(spec.get("trading_calendar"))
    inst_cal = canonical_calendar(inst.trading_calendar)
    if auth_cal != inst_cal:
        issues.append(f"SPEC_CALENDAR_MISMATCH:{auth_cal}!={inst_cal}")
    if prediction.horizon.session_kind is SessionKind.EXCHANGE_SESSION:
        h_cal = canonical_calendar(prediction.horizon.calendar_id)
        if auth_cal is None or auth_cal != h_cal:
            issues.append(f"HORIZON_CALENDAR_MISMATCH:{auth_cal}!={h_cal}")

    auth_tz = spec.get("timezone")
    if not isinstance(auth_tz, str) or auth_tz != inst.timezone:
        issues.append(f"TIMEZONE_MISMATCH:{auth_tz}!={inst.timezone}")
    else:
        expected_tz = CALENDAR_TIMEZONES.get(canonical_calendar(prediction.horizon.calendar_id) or "")
        if expected_tz is not None and auth_tz != expected_tz:
            issues.append(f"CALENDAR_TIMEZONE_MISMATCH:{auth_tz}!={expected_tz}")

    if spec.get("segment") != inst.segment.value:
        issues.append(f"SPEC_SEGMENT_MISMATCH:{spec.get('segment')}!={inst.segment.value}")

    # Timing compatibility (effective window and recorded_at vs availability_mode)
    rec_utc = sv.recorded_at.astimezone(_UTC)
    if rec_utc != prediction.inputs.instrument_spec_recorded_at_utc:
        issues.append("SPEC_RECORDED_AT_MISMATCH")
    if sv.effective_from is not None and sv.effective_from.astimezone(_UTC) > prediction.decision_timestamp_utc:
        issues.append("SPEC_NOT_YET_EFFECTIVE")
    if sv.effective_to is not None and prediction.decision_timestamp_utc >= sv.effective_to.astimezone(_UTC):
        issues.append("SPEC_REVISION_EXPIRED")
    if prediction.is_live_faithful and rec_utc > prediction.decision_timestamp_utc:
        issues.append("SPEC_RECORDED_AFTER_DECISION")

    # Determine authoritative options_late_close from Step 1 instrument metadata (or its underlying)
    late_close = bool((inst.metadata or {}).get("options_late_close", False))
    if not late_close and inst.underlying_instrument_id:
        try:
            und = get_fn(inst.underlying_instrument_id)
        except Exception:  # noqa: BLE001
            und = None
        if isinstance(und, Instrument):
            late_close = bool((und.metadata or {}).get("options_late_close", False))

    if issues:
        return _unverified_instrument(prediction, *issues)

    return InstrumentVerificationResult(
        status=VerificationStatus.VERIFIED,
        instrument_id=inst.instrument_id,
        version_id=sv.version_id,
        spec_hash=sv.spec_hash,
        verified_currency=auth_cur,
        verified_calendar_id=auth_cal,
        verified_timezone=auth_tz,
        verified_segment=inst.segment.value,
        options_late_close=late_close,
        recorded_at_utc=rec_utc,
        effective_from_utc=sv.effective_from.astimezone(_UTC) if sv.effective_from else None,
        effective_to_utc=sv.effective_to.astimezone(_UTC) if sv.effective_to else None,
        issues=(),
    )


def verify_currency_binding(
    prediction: "Prediction",
    *,
    instrument_verification: Optional[InstrumentVerificationResult],
) -> Optional[str]:
    """Return authoritative verified price_currency iff instrument specification is registry-verified."""
    if instrument_verification is None or not instrument_verification.is_verified:
        return None
    cur = instrument_verification.verified_currency
    if not cur:
        return None
    if prediction.costs is not None and prediction.costs.price_currency != cur:
        return None
    return cur


def verify_calendar_selection(
    prediction: "Prediction",
    *,
    instrument_verification: Optional[InstrumentVerificationResult],
) -> Optional[str]:
    """Return authoritative verified canonical calendar_id iff instrument specification is registry-verified."""
    from .prediction import SessionKind, canonical_calendar

    if instrument_verification is None or not instrument_verification.is_verified:
        return None
    cal = canonical_calendar(instrument_verification.verified_calendar_id)
    h_cal = canonical_calendar(prediction.horizon.calendar_id)
    if prediction.horizon.session_kind is SessionKind.EXCHANGE_SESSION:
        if cal is None or cal != h_cal:
            return None
        return cal
    if cal is not None and cal != h_cal:
        return None
    return h_cal


# ---------------------------------------------------------------------------------------------- Snapshot provenance

from datetime import timezone as _tz

_UTC = _tz.utc


@runtime_checkable
class ImageBytesResolver(Protocol):
    """Narrow read-only interface for resolving immutable rendered PNG bytes."""

    def resolve_image_bytes(
        self,
        chart_snapshot_id: str,
        image_path: Optional[str] = None,
    ) -> Optional[bytes]: ...


@dataclass(frozen=True)
class StaticImageBytesResolver:
    """In-memory authoritative map from chart_snapshot_id (and optional image_path) to PNG bytes."""

    images: Mapping[str, bytes] = field(default_factory=dict)

    def resolve_image_bytes(
        self,
        chart_snapshot_id: str,
        image_path: Optional[str] = None,
    ) -> Optional[bytes]:
        if chart_snapshot_id in self.images:
            return self.images[chart_snapshot_id]
        if image_path is not None and image_path in self.images:
            return self.images[image_path]
        return None


@dataclass(frozen=True)
class ResolvedDataSnapshot:
    """Authoritative Step 2 DataSnapshot paired with its Phase 1 DatasetManifest and canonical candles."""

    data_snapshot: DataSnapshot
    dataset_manifest: Optional[DatasetManifest] = None
    visible_candles: Optional[Sequence[CanonicalCandle]] = None
    warmup_candles: Sequence[CanonicalCandle] = ()
    session_context_candles: Sequence[CanonicalCandle] = ()
    calendar: Any = None
    instrument_spec_version: Optional[InstrumentSpecVersion] = None


@dataclass(frozen=True)
class ResolvedChartSnapshot:
    """Authoritative Step 2 ChartSnapshotManifest paired with ChartSpec, RendererInfo, and image bytes."""

    manifest: ChartSnapshotManifest
    spec: Optional[ChartSpec] = None
    renderer: Optional[RendererInfo] = None
    image_bytes: Optional[bytes] = None
    image_root: Optional[str] = None
    image_resolver: Optional[Any] = None


@runtime_checkable
class SnapshotResolver(Protocol):
    """Narrow read-only resolver for Step 2 DataSnapshot and ChartSnapshotManifest artifacts."""

    def resolve_data_snapshot(self, data_snapshot_id: str) -> Optional[ResolvedDataSnapshot]: ...

    def resolve_chart_snapshot(self, chart_snapshot_id: str) -> Optional[ResolvedChartSnapshot]: ...


class AuthoritativeSnapshotStore:
    """Authoritative in-memory/DatasetRegistry-backed resolver of real Step 2 snapshots & manifests."""

    def __init__(
        self,
        *,
        dataset_registry: Optional[DatasetRegistry] = None,
        image_resolver: Optional[Any] = None,
    ) -> None:
        self._data: Dict[str, ResolvedDataSnapshot] = {}
        self._charts: Dict[str, ResolvedChartSnapshot] = {}
        self._dataset_registry = dataset_registry
        self._image_resolver = image_resolver

    def add_data_snapshot(
        self,
        data_snapshot: DataSnapshot,
        *,
        dataset_manifest: Optional[DatasetManifest] = None,
        visible_candles: Optional[Sequence[CanonicalCandle]] = None,
        warmup_candles: Sequence[CanonicalCandle] = (),
        session_context_candles: Sequence[CanonicalCandle] = (),
        calendar: Any = None,
        instrument_spec_version: Optional[InstrumentSpecVersion] = None,
        snapshot_id: Optional[str] = None,
    ) -> None:
        man = dataset_manifest
        if man is None and self._dataset_registry is not None:
            raw_man = self._dataset_registry.get_manifest(data_snapshot.dataset_id, data_snapshot.dataset_version)
            if isinstance(raw_man, dict):
                man = DatasetManifest(**raw_man)
        key = snapshot_id or data_snapshot.data_snapshot_id
        self._data[key] = ResolvedDataSnapshot(
            data_snapshot=data_snapshot,
            dataset_manifest=man,
            visible_candles=visible_candles,
            warmup_candles=warmup_candles,
            session_context_candles=session_context_candles,
            calendar=calendar,
            instrument_spec_version=instrument_spec_version,
        )

    def add_chart_snapshot(
        self,
        manifest: ChartSnapshotManifest,
        *,
        spec: Optional[ChartSpec] = None,
        renderer: Optional[RendererInfo] = None,
        image_bytes: Optional[bytes] = None,
        image_root: Optional[str] = None,
        image_resolver: Optional[Any] = None,
        snapshot_id: Optional[str] = None,
    ) -> None:
        key = snapshot_id or manifest.chart_snapshot_id
        self._charts[key] = ResolvedChartSnapshot(
            manifest=manifest,
            spec=spec,
            renderer=renderer,
            image_bytes=image_bytes,
            image_root=image_root,
            image_resolver=image_resolver if image_resolver is not None else self._image_resolver,
        )

    def resolve_data_snapshot(self, data_snapshot_id: str) -> Optional[ResolvedDataSnapshot]:
        return self._data.get(data_snapshot_id)

    def resolve_chart_snapshot(self, chart_snapshot_id: str) -> Optional[ResolvedChartSnapshot]:
        return self._charts.get(chart_snapshot_id)

    def resolve_image_bytes(
        self,
        chart_snapshot_id: str,
        image_path: Optional[str] = None,
    ) -> Optional[bytes]:
        entry = self._charts.get(chart_snapshot_id)
        if entry is not None and entry.image_bytes is not None:
            return entry.image_bytes
        if self._image_resolver is not None:
            fn = getattr(self._image_resolver, "resolve_image_bytes", None)
            if callable(fn):
                return fn(chart_snapshot_id, image_path)
        return None


@dataclass(frozen=True)
class SnapshotVerificationResult:
    """Result of verifying Prediction.inputs snapshot IDs against authoritative Step 2 snapshots/manifests."""

    status: VerificationStatus
    verified_data_snapshot_ids: Tuple[str, ...]
    verified_chart_snapshot_ids: Tuple[str, ...]
    issues: Tuple[str, ...] = ()

    @property
    def is_verified(self) -> bool:
        return self.status is VerificationStatus.VERIFIED


def _unverified_snapshots(*issues: str) -> SnapshotVerificationResult:
    return SnapshotVerificationResult(
        status=VerificationStatus.UNVERIFIED,
        verified_data_snapshot_ids=(),
        verified_chart_snapshot_ids=(),
        issues=tuple(issues),
    )


def _resolve_chart_image_bytes(
    centry: ResolvedChartSnapshot,
    *,
    cs_id: str,
    cs: ChartSnapshotManifest,
    image_resolver: Optional[Any],
    snapshot_resolver: Any,
) -> Optional[bytes]:
    if centry.image_bytes is not None:
        return centry.image_bytes
    for res in (centry.image_resolver, image_resolver, snapshot_resolver):
        if res is None:
            continue
        fn = getattr(res, "resolve_image_bytes", None)
        if callable(fn):
            try:
                raw = fn(cs_id, cs.image_path)
            except TypeError:
                raw = fn(cs_id)
            if raw is not None:
                return raw
    if centry.image_root is not None and cs.image_path is not None:
        path = cs.image_path if os.path.isabs(cs.image_path) else os.path.join(centry.image_root, cs.image_path)
        if os.path.isfile(path):
            with open(path, "rb") as fh:
                return fh.read()
    return None


def verify_snapshot_provenance(
    prediction: "Prediction",
    resolver: Optional[Any],
    *,
    instrument_verification: Optional[InstrumentVerificationResult] = None,
    calendar: Any = None,
    image_resolver: Optional[Any] = None,
) -> SnapshotVerificationResult:
    """Verify every referenced Step 2 data and chart snapshot by full identity/bytes recomputation."""
    from .prediction import canonical_calendar

    if resolver is None:
        return _unverified_snapshots("SNAPSHOT_RESOLVER_UNAVAILABLE")

    res_ds_fn = getattr(resolver, "resolve_data_snapshot", None)
    res_cs_fn = getattr(resolver, "resolve_chart_snapshot", None)
    if not callable(res_ds_fn) or not callable(res_cs_fn):
        return _unverified_snapshots("INVALID_SNAPSHOT_RESOLVER")

    issues: list[str] = []
    verified_data: Dict[str, DataSnapshot] = {}
    inp = prediction.inputs

    for ds_id in inp.data_snapshot_ids:
        resolved = res_ds_fn(ds_id)
        if resolved is None:
            issues.append(f"UNRESOLVED_DATA_SNAPSHOT:{ds_id}")
            continue
        if isinstance(resolved, DataSnapshot):
            entry = ResolvedDataSnapshot(data_snapshot=resolved)
        elif isinstance(resolved, ResolvedDataSnapshot):
            entry = resolved
        else:
            issues.append(f"INVALID_DATA_SNAPSHOT_ENTRY:{ds_id}")
            continue

        ds = entry.data_snapshot
        if not isinstance(ds, DataSnapshot):
            issues.append(f"INVALID_DATA_SNAPSHOT_OBJECT:{ds_id}")
            continue
        if not is_sha256_hex(ds.data_snapshot_id) or ds.data_snapshot_id != ds_id:
            issues.append(f"DATA_SNAPSHOT_ID_MISMATCH:{ds_id}")
        if ds.point_in_time_basis != POINT_IN_TIME_BASIS.get(ds.availability_mode):
            issues.append(f"DATA_SNAPSHOT_BASIS_MISMATCH:{ds_id}")
        if ds.availability_mode != inp.availability_mode:
            issues.append(f"DATA_SNAPSHOT_AVAILABILITY_MISMATCH:{ds.availability_mode}!={inp.availability_mode}")
        if prediction.is_live_faithful and ds.availability_mode != AVAILABILITY_AS_KNOWN:
            issues.append(f"RESEARCH_SNAPSHOT_IN_LIVE_PREDICTION:{ds_id}")
        if ds.instrument_id != prediction.instrument_id or ds.market != prediction.market or ds.segment != prediction.segment:
            issues.append(f"DATA_SNAPSHOT_INSTRUMENT_MISMATCH:{ds_id}")
        if ds.decision_timestamp_utc != prediction.decision_timestamp_utc:
            issues.append(f"DATA_SNAPSHOT_DECISION_MISMATCH:{ds_id}")
        if not ds.visible_start_utc < ds.visible_end_utc <= prediction.decision_timestamp_utc:
            issues.append(f"DATA_SNAPSHOT_WINDOW_LOOKAHEAD:{ds_id}")
        if ds.last_visible_event_time_utc > prediction.decision_timestamp_utc or ds.last_visible_event_time_utc > inp.max_input_event_time_utc:
            issues.append(f"DATA_SNAPSHOT_EVENT_TIME_MISMATCH:{ds_id}")
        expected_known = ds.instrument_spec_recorded_at_utc <= ds.decision_timestamp_utc
        if ds.instrument_spec_known_at_decision != expected_known:
            issues.append(f"DATA_SNAPSHOT_SPEC_KNOWN_FLAG_TAMPERED:{ds_id}")
        if ds.instrument_spec_version_id != inp.instrument_spec_version_id or ds.instrument_spec_hash != inp.instrument_spec_hash:
            issues.append(f"DATA_SNAPSHOT_SPEC_REVISION_MISMATCH:{ds_id}")
        if ds.instrument_spec_recorded_at_utc != inp.instrument_spec_recorded_at_utc:
            issues.append(f"DATA_SNAPSHOT_SPEC_RECORDED_AT_MISMATCH:{ds_id}")
        if instrument_verification is not None and instrument_verification.is_verified:
            if ds.instrument_spec_version_id != instrument_verification.version_id or ds.instrument_spec_hash != instrument_verification.spec_hash:
                issues.append(f"DATA_SNAPSHOT_REGISTRY_SPEC_MISMATCH:{ds_id}")
        if canonical_calendar(ds.calendar_id) != canonical_calendar(prediction.horizon.calendar_id) or ds.calendar_version != prediction.horizon.calendar_version:
            issues.append(f"DATA_SNAPSHOT_CALENDAR_MISMATCH:{ds_id}")
        if prediction.is_live_faithful:
            if ds.last_visible_received_at_utc > prediction.decision_timestamp_utc or ds.last_visible_received_at_utc > inp.max_input_received_at_utc:
                issues.append(f"DATA_SNAPSHOT_RECEIVED_TIME_MISMATCH:{ds_id}")
            if not ds.instrument_spec_known_at_decision:
                issues.append(f"DATA_SNAPSHOT_SPEC_UNKNOWN_AT_DECISION:{ds_id}")

        man = entry.dataset_manifest
        if man is None:
            issues.append(f"MISSING_DATASET_MANIFEST:{ds_id}")
        elif not isinstance(man, DatasetManifest):
            issues.append(f"INVALID_DATASET_MANIFEST:{ds_id}")
        else:
            try:
                man_sha, part_shas = dataset_manifest_identity(man)
                parse_utc(man.created_at_utc, "DatasetManifest.created_at_utc", required=True)
            except Exception as exc:  # noqa: BLE001
                issues.append(f"TAMPERED_DATASET_MANIFEST:{ds_id}:{exc}")
            else:
                if man_sha != ds.dataset_manifest_sha256:
                    issues.append(f"DATASET_MANIFEST_SHA_MISMATCH:{ds_id}")
                if part_shas != ds.source_file_sha256s:
                    issues.append(f"DATASET_PARTITION_SHA_MISMATCH:{ds_id}")
                if man.dataset_id != ds.dataset_id or man.dataset_version != ds.dataset_version:
                    issues.append(f"DATASET_ID_VERSION_MISMATCH:{ds_id}")
                if man.schema_version != CANONICAL_SCHEMA_VERSION:
                    issues.append(f"DATASET_SCHEMA_MISMATCH:{ds_id}")
                if prediction.instrument_id not in man.instrument_ids:
                    issues.append(f"DATASET_INSTRUMENT_MISSING:{ds_id}")
                if bool(man.pagination_complete) != ds.dataset_pagination_complete:
                    issues.append(f"DATASET_PAGINATION_MISMATCH:{ds_id}")
                if not set(ds.source_snapshot_ids) <= set(man.source_snapshot_ids):
                    issues.append(f"DATASET_SOURCE_SNAPSHOT_MISMATCH:{ds_id}")

        # Mandatory DataSnapshot identity recomputation from canonical candles and manifest
        if entry.visible_candles is None or len(entry.visible_candles) == 0:
            issues.append(f"MISSING_DATA_SNAPSHOT_CANDLES:{ds_id}")
        elif isinstance(man, DatasetManifest):
            sv = entry.instrument_spec_version
            if sv is not None:
                if not isinstance(sv, InstrumentSpecVersion):
                    issues.append(f"INVALID_DATA_SNAPSHOT_SPEC_VERSION:{ds_id}")
                    sv = None
                elif sv.instrument_id != prediction.instrument_id or sv.version_id != inp.instrument_spec_version_id or sv.spec_hash != inp.instrument_spec_hash:
                    issues.append(f"DATA_SNAPSHOT_ENTRY_SPEC_MISMATCH:{ds_id}")
                    sv = None
            else:
                sv = InstrumentSpecVersion(
                    version_id=inp.instrument_spec_version_id,
                    instrument_id=prediction.instrument_id,
                    effective_from=instrument_verification.effective_from_utc if instrument_verification else None,
                    effective_to=instrument_verification.effective_to_utc if instrument_verification else None,
                    spec_hash=inp.instrument_spec_hash,
                    specification=dict(inp.instrument_specification),
                    recorded_at=inp.instrument_spec_recorded_at_utc,
                )
            if sv is not None:
                try:
                    rebuilt = build_data_snapshot(
                        instrument_id=prediction.instrument_id,
                        timeframe=ds.timeframe,
                        decision_timestamp_utc=ds.decision_timestamp_utc,
                        availability_mode=ds.availability_mode,
                        visible_candles=entry.visible_candles,
                        warmup_candles=entry.warmup_candles,
                        dataset_manifest=man,
                        instrument_spec_version=sv,
                        session_context_candles=entry.session_context_candles,
                        calendar=entry.calendar if entry.calendar is not None else calendar,
                    )
                    if rebuilt.data_snapshot_id != ds.data_snapshot_id:
                        issues.append(f"DATA_SNAPSHOT_REHASH_MISMATCH:{ds_id}")
                    elif rebuilt != ds:
                        issues.append(f"TAMPERED_DATA_SNAPSHOT_FIELDS:{ds_id}")
                except Exception as exc:  # noqa: BLE001
                    issues.append(f"DATA_SNAPSHOT_REBUILD_FAILED:{ds_id}:{exc}")

        verified_data[ds_id] = ds

    verified_charts: list[str] = []
    for cs_id in inp.chart_snapshot_ids:
        cresolved = res_cs_fn(cs_id)
        if cresolved is None:
            issues.append(f"UNRESOLVED_CHART_SNAPSHOT:{cs_id}")
            continue
        if isinstance(cresolved, ChartSnapshotManifest):
            centry = ResolvedChartSnapshot(manifest=cresolved)
        elif isinstance(cresolved, ResolvedChartSnapshot):
            centry = cresolved
        else:
            issues.append(f"INVALID_CHART_SNAPSHOT_ENTRY:{cs_id}")
            continue

        cs = centry.manifest
        if not isinstance(cs, ChartSnapshotManifest):
            issues.append(f"INVALID_CHART_MANIFEST_OBJECT:{cs_id}")
            continue
        try:
            ChartSnapshotManifest.from_dict(cs.to_dict())
        except Exception as exc:  # noqa: BLE001
            issues.append(f"TAMPERED_CHART_MANIFEST:{cs_id}:{exc}")
            continue

        if cs.chart_snapshot_id != cs_id:
            issues.append(f"CHART_SNAPSHOT_ID_MISMATCH:{cs_id}")
        linked_ds = verified_data.get(cs.data_snapshot_id)
        if linked_ds is None:
            issues.append(f"CHART_TO_DATA_SNAPSHOT_UNLINKED:{cs_id}:{cs.data_snapshot_id}")
            continue

        if cs.instrument_id != prediction.instrument_id or cs.instrument_id != linked_ds.instrument_id:
            issues.append(f"CHART_INSTRUMENT_MISMATCH:{cs_id}")
        if cs.availability_mode != inp.availability_mode or cs.availability_mode != linked_ds.availability_mode:
            issues.append(f"CHART_AVAILABILITY_MISMATCH:{cs_id}")
        if cs.decision_timestamp_utc != prediction.decision_timestamp_utc or cs.decision_timestamp_utc != linked_ds.decision_timestamp_utc:
            issues.append(f"CHART_DECISION_MISMATCH:{cs_id}")
        if cs.dataset_manifest_sha256 != linked_ds.dataset_manifest_sha256:
            issues.append(f"CHART_DATASET_MANIFEST_MISMATCH:{cs_id}")
        if cs.instrument_spec_version_id != linked_ds.instrument_spec_version_id or cs.instrument_spec_hash != linked_ds.instrument_spec_hash:
            issues.append(f"CHART_SPEC_MISMATCH:{cs_id}")
        if cs.instrument_spec_recorded_at_utc != linked_ds.instrument_spec_recorded_at_utc:
            issues.append(f"CHART_SPEC_RECORDED_AT_MISMATCH:{cs_id}")
        if cs.visible_start_utc != linked_ds.visible_start_utc or cs.visible_end_utc != linked_ds.visible_end_utc:
            issues.append(f"CHART_VISIBLE_WINDOW_MISMATCH:{cs_id}")
        if cs.last_visible_event_time_utc != linked_ds.last_visible_event_time_utc or cs.last_visible_received_at_utc != linked_ds.last_visible_received_at_utc:
            issues.append(f"CHART_CUTOFF_MISMATCH:{cs_id}")
        if canonical_calendar(cs.calendar_id) != canonical_calendar(linked_ds.calendar_id) or cs.calendar_version != linked_ds.calendar_version:
            issues.append(f"CHART_CALENDAR_MISMATCH:{cs_id}")
        if prediction.is_live_faithful:
            if cs.last_visible_received_at_utc > prediction.decision_timestamp_utc or not cs.instrument_spec_known_at_decision:
                issues.append(f"CHART_NOT_LIVE_FAITHFUL:{cs_id}")
            if cs.render_status != STATUS_MODEL_READY:
                issues.append(f"CHART_NOT_MODEL_READY:{cs_id}:{cs.render_status}")

        # Mandatory ChartSnapshotManifest identity recomputation from ChartSpec, DataSnapshot, RendererInfo & Theme
        if not isinstance(centry.spec, ChartSpec):
            issues.append(f"MISSING_CHART_SPEC:{cs_id}")
        if not isinstance(centry.renderer, RendererInfo):
            issues.append(f"MISSING_CHART_RENDERER:{cs_id}")
        if isinstance(centry.spec, ChartSpec) and isinstance(centry.renderer, RendererInfo):
            if centry.spec.spec_hash() != cs.chart_spec_hash:
                issues.append(f"CHART_SPEC_HASH_MISMATCH:{cs_id}")
            try:
                expected_cid = compute_chart_snapshot_id(
                    data_snapshot_id=linked_ds.data_snapshot_id,
                    chart_spec_hash=centry.spec.spec_hash(),
                    renderer=centry.renderer,
                    theme_id=centry.spec.theme_id,
                    theme_version=centry.spec.theme_version,
                )
                if expected_cid != cs.chart_snapshot_id:
                    issues.append(f"CHART_ID_REHASH_MISMATCH:{cs_id}")
                verify_chart_snapshot(cs, spec=centry.spec, data_snapshot=linked_ds, renderer=centry.renderer)
            except Exception as exc:  # noqa: BLE001
                issues.append(f"CHART_VERIFY_FAILED:{cs_id}:{exc}")

        # Mandatory image SHA-256 verification when chart image is recorded or model input is live-faithful
        if cs.image_sha256 is not None or prediction.is_live_faithful:
            if cs.image_sha256 is None:
                issues.append(f"MISSING_CHART_IMAGE_SHA:{cs_id}")
            else:
                raw_img = _resolve_chart_image_bytes(
                    centry,
                    cs_id=cs_id,
                    cs=cs,
                    image_resolver=image_resolver,
                    snapshot_resolver=resolver,
                )
                if raw_img is None:
                    issues.append(f"MISSING_CHART_IMAGE_BYTES:{cs_id}")
                elif not isinstance(raw_img, (bytes, bytearray)):
                    issues.append(f"INVALID_CHART_IMAGE_BYTES:{cs_id}")
                else:
                    img_b = bytes(raw_img)
                    if sha256_hex(img_b) != cs.image_sha256:
                        issues.append(f"CHART_IMAGE_SHA_MISMATCH:{cs_id}")
                    if len(img_b) != cs.image_size_bytes:
                        issues.append(f"CHART_IMAGE_SIZE_MISMATCH:{cs_id}")
                    try:
                        validate_chart_png(img_b, width_px=cs.width_px, height_px=cs.height_px)
                    except Exception as exc:  # noqa: BLE001
                        issues.append(f"CHART_IMAGE_INVALID:{cs_id}:{exc}")

        verified_charts.append(cs_id)

    if issues:
        return _unverified_snapshots(*issues)

    return SnapshotVerificationResult(
        status=VerificationStatus.VERIFIED,
        verified_data_snapshot_ids=tuple(verified_data),
        verified_chart_snapshot_ids=tuple(verified_charts),
        issues=(),
    )


# ---------------------------------------------------------------------------------------------- Label definition

def compute_label_definition_sha256(config: LabelConfig) -> str:
    """Deterministic SHA-256 over a Phase 2B LabelConfig definition."""
    if not isinstance(config, LabelConfig):
        raise PredictionContractError(V.INVALID_TYPE, "config must be a LabelConfig")
    cp = config.cost_profile
    cp_doc = (
        {
            "profile_id": cp.profile_id,
            "version": cp.version,
            "fee_bps": normalize_decimal_str(cp.fee_bps),
            "fixed_fee_per_order": normalize_decimal_str(cp.fixed_fee_per_order),
            "per_contract_fee": normalize_decimal_str(cp.per_contract_fee),
            "slippage_bps": normalize_decimal_str(cp.slippage_bps),
            "spread_half_bps": normalize_decimal_str(cp.spread_half_bps),
            "tax_bps": normalize_decimal_str(cp.tax_bps),
        }
        if cp is not None
        else None
    )
    payload = {
        "config_id": config.config_id,
        "config_version": config.config_version,
        "method": config.method,
        "horizons_bars": list(config.horizons_bars),
        "neutral_threshold_bps": normalize_decimal_str(config.neutral_threshold_bps),
        "take_profit_bps": normalize_decimal_str(config.take_profit_bps) if config.take_profit_bps is not None else None,
        "stop_loss_bps": normalize_decimal_str(config.stop_loss_bps) if config.stop_loss_bps is not None else None,
        "side": config.side,
        "cost_profile": cp_doc,
        "require_same_session": config.require_same_session,
    }
    return sha256_of_payload(payload)


@dataclass(frozen=True)
class LabelDefinitionArtifact(Record):
    """Versioned, effective-dated label definition reference bound to Phase 2B LabelConfig."""

    label_definition_id: str
    label_definition_version: str
    artifact_sha256: str
    effective_from_utc: datetime
    available_at_utc: datetime

    FIELDS = {
        "label_definition_id": STR,
        "label_definition_version": STR,
        "artifact_sha256": SHA,
        "effective_from_utc": DT,
        "available_at_utc": DT,
    }

    def _validate(self) -> None:
        if self.effective_from_utc > self.available_at_utc:
            raise PredictionContractError(
                V.TIMESTAMP_ORDER,
                "label definition effective_from_utc must not be after available_at_utc",
            )

    @classmethod
    def from_label_config(
        cls,
        config: LabelConfig,
        *,
        effective_from_utc: datetime,
        available_at_utc: datetime,
    ) -> "LabelDefinitionArtifact":
        return cls(
            label_definition_id=config.config_id,
            label_definition_version=config.config_version,
            artifact_sha256=compute_label_definition_sha256(config),
            effective_from_utc=effective_from_utc,
            available_at_utc=available_at_utc,
        )


@runtime_checkable
class LabelDefinitionResolver(Protocol):
    def resolve_label_definition(
        self,
        label_definition_id: str,
        label_definition_version: Optional[str] = None,
    ) -> Optional[LabelDefinitionArtifact]: ...


@dataclass(frozen=True)
class StaticLabelDefinitionResolver:
    """Authoritative in-memory map of versioned LabelDefinitionArtifact records."""

    artifacts: Sequence[LabelDefinitionArtifact] = field(default_factory=tuple)

    def resolve_label_definition(
        self,
        label_definition_id: str,
        label_definition_version: Optional[str] = None,
    ) -> Optional[LabelDefinitionArtifact]:
        for a in self.artifacts:
            if a.label_definition_id == label_definition_id and (
                label_definition_version is None or a.label_definition_version == label_definition_version
            ):
                return a
        for a in self.artifacts:
            if a.label_definition_id == label_definition_id:
                return a
        return None


@dataclass(frozen=True)
class LabelVerificationResult:
    """Authoritative label-definition verification result."""

    status: VerificationStatus
    label_definition_id: str
    label_definition_version: str
    artifact_sha256: Optional[str]
    issues: Tuple[str, ...] = ()

    @property
    def is_verified(self) -> bool:
        return self.status is VerificationStatus.VERIFIED


def verify_label_definition(
    prediction: "Prediction",
    resolver_or_artifact: Optional[Any] = None,
) -> bool:
    """Verify ModelProvenance's label-definition identity, version, hash and point-in-time availability."""
    m = prediction.model
    d = prediction.decision_timestamp_utc
    if prediction.is_live_faithful:
        if m.label_definition_effective_from_utc > d or m.label_definition_available_at_utc > d:
            raise PredictionContractError(
                DQ.LOOKAHEAD_LABEL_DEFINITION,
                "label definition became effective/available after the decision timestamp",
            )
    if resolver_or_artifact is None:
        return False

    if isinstance(resolver_or_artifact, LabelDefinitionArtifact):
        art = resolver_or_artifact
    else:
        fn = getattr(resolver_or_artifact, "resolve_label_definition", None)
        if not callable(fn):
            raise PredictionContractError(V.LABEL_DEFINITION_MISMATCH, "invalid label_definition resolver")
        art = fn(m.label_definition_id, m.label_definition_version)
        if art is None:
            raise PredictionContractError(
                V.LABEL_DEFINITION_MISMATCH,
                f"unresolved label definition {m.label_definition_id}@{m.label_definition_version}",
            )
    if not isinstance(art, LabelDefinitionArtifact):
        raise PredictionContractError(V.LABEL_DEFINITION_MISMATCH, "resolved label definition has invalid type")
    if art.label_definition_id != m.label_definition_id:
        raise PredictionContractError(
            V.LABEL_DEFINITION_MISMATCH,
            f"label_definition_id mismatch: {m.label_definition_id} != {art.label_definition_id}",
        )
    if art.label_definition_version != m.label_definition_version:
        raise PredictionContractError(
            V.LABEL_DEFINITION_MISMATCH,
            f"label_definition_version mismatch: {m.label_definition_version} != {art.label_definition_version}",
        )
    if art.artifact_sha256 != m.label_definition_artifact_sha256:
        raise PredictionContractError(
            V.LABEL_DEFINITION_MISMATCH,
            "label_definition_artifact_sha256 does not match the registered artifact",
        )
    if art.effective_from_utc != m.label_definition_effective_from_utc or art.available_at_utc != m.label_definition_available_at_utc:
        raise PredictionContractError(
            V.LABEL_DEFINITION_MISMATCH,
            "label definition availability timestamps do not match the registered artifact",
        )
    return True


def verify_label_definition_provenance(
    prediction: "Prediction",
    resolver_or_artifact: Optional[Any] = None,
) -> LabelVerificationResult:
    """Fail-closed label-definition verification returning VerificationStatus for RiskAssessment."""
    m = prediction.model
    if resolver_or_artifact is None:
        return LabelVerificationResult(
            status=VerificationStatus.UNVERIFIED,
            label_definition_id=m.label_definition_id,
            label_definition_version=m.label_definition_version,
            artifact_sha256=None,
            issues=("LABEL_RESOLVER_UNAVAILABLE",),
        )
    try:
        ok = verify_label_definition(prediction, resolver_or_artifact)
    except PredictionContractError as exc:
        return LabelVerificationResult(
            status=VerificationStatus.UNVERIFIED,
            label_definition_id=m.label_definition_id,
            label_definition_version=m.label_definition_version,
            artifact_sha256=None,
            issues=(f"{exc.code}:{exc}",),
        )
    if not ok:
        return LabelVerificationResult(
            status=VerificationStatus.UNVERIFIED,
            label_definition_id=m.label_definition_id,
            label_definition_version=m.label_definition_version,
            artifact_sha256=None,
            issues=("LABEL_DEFINITION_UNVERIFIED",),
        )
    return LabelVerificationResult(
        status=VerificationStatus.VERIFIED,
        label_definition_id=m.label_definition_id,
        label_definition_version=m.label_definition_version,
        artifact_sha256=m.label_definition_artifact_sha256,
        issues=(),
    )

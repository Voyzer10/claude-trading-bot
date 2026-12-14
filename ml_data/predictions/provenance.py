"""Authoritative Step 1/Step 2/Phase 2B provenance verification boundaries for Prediction Contract v1.0.0.

Nothing here fabricates registry records, manifests, snapshots, or label definitions. Unresolved or mismatched
references always fail closed to UNVERIFIED.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation, localcontext
from enum import Enum
from typing import TYPE_CHECKING, Any, Dict, Iterable, Mapping, Optional, Protocol, Sequence, Tuple, runtime_checkable

from ..charts.hashing import canonical_json, is_sha256_hex, sha256_hex, sha256_of_payload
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
from ..simulator.config import CostProfile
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


# ---------------------------------------------------------------------------------------------- ML Artifact Provenance

def compute_cost_profile_sha256(profile: CostProfile) -> str:
    """Deterministic SHA-256 over a Phase 1 CostProfile's configuration fields."""
    if not isinstance(profile, CostProfile):
        raise PredictionContractError(V.INVALID_TYPE, "cost_profile must be a Phase 1 CostProfile")
    payload = {
        "profile_id": profile.profile_id,
        "version": profile.version,
        "fee_bps": normalize_decimal_str(profile.fee_bps),
        "fixed_fee_per_order": normalize_decimal_str(profile.fixed_fee_per_order),
        "per_contract_fee": normalize_decimal_str(profile.per_contract_fee),
        "slippage_bps": normalize_decimal_str(profile.slippage_bps),
        "spread_half_bps": normalize_decimal_str(profile.spread_half_bps),
        "tax_bps": normalize_decimal_str(profile.tax_bps),
        "description": profile.description,
    }
    return sha256_of_payload(payload)


_BPS_DIV = Decimal("10000")
_COST_QUANTUM = Decimal("1e-12")
_COST_TOL = Decimal("1e-12")


def derive_round_trip_costs_from_profile(
    profile: CostProfile,
    *,
    expected_entry_price: Decimal,
    segment: str,
    contract_multiplier: Decimal = Decimal("1"),
    assumed_order_quantity: Optional[Decimal] = None,
) -> Dict[str, Optional[Decimal]]:
    """Derive exact round-trip per-unit costs from a Phase 1 CostProfile.

    Formulas (matching ml_data/simulator/costs.py per-side schedule doubled for entry+exit round-trip):
    - spread_cost_per_unit   = 2 * P * (spread_half_bps / 10000)
    - slippage_cost_per_unit = 2 * P * (slippage_bps / 10000)
    - fee_cost_per_unit      = 2 * (P * (fee_bps / 10000)
                                    + per_contract_fee / contract_multiplier
                                    + fixed_fee_per_order / (assumed_order_quantity * contract_multiplier))
      (assumed_order_quantity > 0 is mandatory whenever fixed_fee_per_order > 0 or per_contract_fee > 0)
    - tax_cost_per_unit      = 2 * P * (tax_bps / 10000) when segment starts with 'IN_' or tax_bps > 0, else None
    """
    if not isinstance(profile, CostProfile):
        raise PredictionContractError(V.INVALID_TYPE, "profile must be a Phase 1 CostProfile")
    if expected_entry_price <= 0:
        raise PredictionContractError(V.INVALID_PRICE, "expected_entry_price must be > 0")
    if contract_multiplier <= 0:
        raise PredictionContractError(V.INVALID_COST, "contract_multiplier must be > 0")
    needs_qty = profile.fixed_fee_per_order > 0 or profile.per_contract_fee > 0
    if needs_qty and (assumed_order_quantity is None or assumed_order_quantity <= 0):
        raise PredictionContractError(
            V.INVALID_COST,
            "assumed_order_quantity > 0 is required when CostProfile specifies fixed_fee_per_order or per_contract_fee",
        )
    with localcontext() as ctx:
        ctx.prec = 34
        p = expected_entry_price
        spread = (Decimal("2") * p * (profile.spread_half_bps / _BPS_DIV)).quantize(_COST_QUANTUM, rounding=ROUND_HALF_EVEN)
        slippage = (Decimal("2") * p * (profile.slippage_bps / _BPS_DIV)).quantize(_COST_QUANTUM, rounding=ROUND_HALF_EVEN)
        per_side_fee = p * (profile.fee_bps / _BPS_DIV)
        if needs_qty:
            assert assumed_order_quantity is not None
            per_side_fee += (profile.per_contract_fee / contract_multiplier) + (
                profile.fixed_fee_per_order / (assumed_order_quantity * contract_multiplier)
            )
        fee = (Decimal("2") * per_side_fee).quantize(_COST_QUANTUM, rounding=ROUND_HALF_EVEN)
        tax: Optional[Decimal] = None
        if segment.startswith("IN_") or profile.tax_bps > 0:
            tax = (Decimal("2") * p * (profile.tax_bps / _BPS_DIV)).quantize(_COST_QUANTUM, rounding=ROUND_HALF_EVEN)
        return {
            "spread_cost_per_unit": spread,
            "slippage_cost_per_unit": slippage,
            "fee_cost_per_unit": fee,
            "tax_cost_per_unit": tax,
        }


def canonical_feature_payload_bytes(payload: Mapping[str, Any]) -> bytes:
    """Serialize a canonical feature payload mapping into deterministic UTF-8 JSON bytes."""
    if not isinstance(payload, Mapping):
        raise PredictionContractError(V.INVALID_TYPE, "feature payload must be a mapping")
    return canonical_json(dict(payload)).encode("utf-8")


@dataclass(frozen=True)
class ModelArtifact:
    model_id: str
    model_version: str
    artifact_sha256: str
    training_data_end_utc: datetime
    trained_at_utc: datetime
    available_at_utc: datetime

    def __post_init__(self) -> None:
        _check(STR, self.model_id, "ModelArtifact.model_id")
        _check(STR, self.model_version, "ModelArtifact.model_version")
        _check(SHA, self.artifact_sha256, "ModelArtifact.artifact_sha256")
        td = _check(DT, self.training_data_end_utc, "ModelArtifact.training_data_end_utc")
        tr = _check(DT, self.trained_at_utc, "ModelArtifact.trained_at_utc")
        av = _check(DT, self.available_at_utc, "ModelArtifact.available_at_utc")
        if not (td <= tr <= av):
            raise PredictionContractError(V.TIMESTAMP_ORDER, "ModelArtifact requires training_data_end <= trained_at <= available_at")


@dataclass(frozen=True)
class FeatureSetArtifact:
    feature_set_id: str
    feature_set_version: str
    artifact_sha256: str
    available_at_utc: datetime

    def __post_init__(self) -> None:
        _check(STR, self.feature_set_id, "FeatureSetArtifact.feature_set_id")
        _check(STR, self.feature_set_version, "FeatureSetArtifact.feature_set_version")
        _check(SHA, self.artifact_sha256, "FeatureSetArtifact.artifact_sha256")
        _check(DT, self.available_at_utc, "FeatureSetArtifact.available_at_utc")


def compute_feature_snapshot_id(
    *,
    feature_set_id: str,
    feature_set_version: str,
    feature_payload_sha256: str,
    data_snapshot_ids: Sequence[str],
    chart_snapshot_ids: Sequence[str],
    as_of_utc: Optional[datetime],
    available_at_utc: Optional[datetime],
    schema_version: str = "1.0.0",
) -> str:
    """Compute canonical SHA-256 attestation digest for a FeatureSnapshotArtifact."""
    return sha256_of_payload(
        {
            "schema_version": schema_version,
            "feature_set_id": feature_set_id,
            "feature_set_version": feature_set_version,
            "feature_payload_sha256": feature_payload_sha256,
            "data_snapshot_ids": sorted(data_snapshot_ids),
            "chart_snapshot_ids": sorted(chart_snapshot_ids),
            "as_of_utc": as_of_utc.isoformat() if as_of_utc is not None else None,
            "available_at_utc": available_at_utc.isoformat() if available_at_utc is not None else None,
        }
    )


@dataclass(frozen=True)
class FeatureSnapshotArtifact:
    feature_snapshot_id: str
    feature_set_id: str
    feature_set_version: str
    feature_payload_sha256: str
    data_snapshot_ids: Tuple[str, ...]
    chart_snapshot_ids: Tuple[str, ...] = ()
    as_of_utc: Optional[datetime] = None
    available_at_utc: Optional[datetime] = None
    schema_version: str = "1.0.0"

    def __post_init__(self) -> None:
        _check(STR, self.schema_version, "FeatureSnapshotArtifact.schema_version")
        _check(SHA, self.feature_snapshot_id, "FeatureSnapshotArtifact.feature_snapshot_id")
        _check(STR, self.feature_set_id, "FeatureSnapshotArtifact.feature_set_id")
        _check(STR, self.feature_set_version, "FeatureSnapshotArtifact.feature_set_version")
        _check(SHA, self.feature_payload_sha256, "FeatureSnapshotArtifact.feature_payload_sha256")
        object.__setattr__(self, "data_snapshot_ids", tuple(sorted(self.data_snapshot_ids)))
        object.__setattr__(self, "chart_snapshot_ids", tuple(sorted(self.chart_snapshot_ids)))
        for s in self.data_snapshot_ids + self.chart_snapshot_ids:
            _check(SHA, s, "FeatureSnapshotArtifact.snapshot_id")
        if self.as_of_utc is not None:
            object.__setattr__(self, "as_of_utc", _check(DT, self.as_of_utc, "FeatureSnapshotArtifact.as_of_utc"))
        if self.available_at_utc is not None:
            object.__setattr__(self, "available_at_utc", _check(DT, self.available_at_utc, "FeatureSnapshotArtifact.available_at_utc"))


@dataclass(frozen=True)
class DecisionPolicyArtifact:
    decision_policy_id: str
    decision_policy_version: str
    artifact_sha256: str
    effective_from_utc: datetime
    policy_spec: Optional[Mapping[str, Any]] = None

    def __post_init__(self) -> None:
        _check(STR, self.decision_policy_id, "DecisionPolicyArtifact.decision_policy_id")
        _check(STR, self.decision_policy_version, "DecisionPolicyArtifact.decision_policy_version")
        _check(SHA, self.artifact_sha256, "DecisionPolicyArtifact.artifact_sha256")
        _check(DT, self.effective_from_utc, "DecisionPolicyArtifact.effective_from_utc")


@dataclass(frozen=True)
class CalibrationArtifact:
    method: str
    method_version: str
    artifact_sha256: str
    fitted_on_dataset_id: str
    fitted_until_utc: datetime
    available_at_utc: datetime

    def __post_init__(self) -> None:
        _check(STR, self.method, "CalibrationArtifact.method")
        _check(STR, self.method_version, "CalibrationArtifact.method_version")
        _check(SHA, self.artifact_sha256, "CalibrationArtifact.artifact_sha256")
        _check(STR, self.fitted_on_dataset_id, "CalibrationArtifact.fitted_on_dataset_id")
        ft = _check(DT, self.fitted_until_utc, "CalibrationArtifact.fitted_until_utc")
        av = _check(DT, self.available_at_utc, "CalibrationArtifact.available_at_utc")
        if av < ft:
            raise PredictionContractError(V.TIMESTAMP_ORDER, "CalibrationArtifact requires available_at >= fitted_until")


@dataclass(frozen=True)
class CostModelArtifact:
    cost_model_id: str
    cost_model_version: str
    cost_profile: CostProfile
    config_sha256: str
    effective_from_utc: datetime

    def __post_init__(self) -> None:
        _check(STR, self.cost_model_id, "CostModelArtifact.cost_model_id")
        _check(STR, self.cost_model_version, "CostModelArtifact.cost_model_version")
        if not isinstance(self.cost_profile, CostProfile):
            raise PredictionContractError(V.INVALID_TYPE, "CostModelArtifact.cost_profile must be a CostProfile")
        _check(SHA, self.config_sha256, "CostModelArtifact.config_sha256")
        _check(DT, self.effective_from_utc, "CostModelArtifact.effective_from_utc")


DYNAMIC_COST_EVIDENCE_POLICY_VERSION = "1.0.0"
DEFAULT_DYNAMIC_COST_MAX_AGE_SECONDS: Dict[str, int] = {
    "spread_cost_per_unit": 60,
    "slippage_cost_per_unit": 60,
    "fee_cost_per_unit": 86400,
    "tax_cost_per_unit": 86400,
    "borrow_cost_per_unit": 86400,
    "funding_cost_per_unit": 28800,
}


@dataclass(frozen=True)
class DynamicCostFreshnessPolicy:
    """Bounded, versioned freshness policy for dynamic cost observations."""

    policy_version: str = DYNAMIC_COST_EVIDENCE_POLICY_VERSION
    max_age_seconds_by_field: Mapping[str, int] = field(
        default_factory=lambda: dict(DEFAULT_DYNAMIC_COST_MAX_AGE_SECONDS)
    )

    def __post_init__(self) -> None:
        _check(STR, self.policy_version, "DynamicCostFreshnessPolicy.policy_version")
        for k, v in self.max_age_seconds_by_field.items():
            if not isinstance(k, str) or not k:
                raise PredictionContractError(V.INVALID_TYPE, "max_age_seconds_by_field keys must be non-empty strings")
            if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
                raise PredictionContractError(V.INVALID_TYPE, f"max_age_seconds for {k} must be a positive int")

    def max_age_for(self, cost_field: str) -> Optional[int]:
        return self.max_age_seconds_by_field.get(cost_field)


DEFAULT_DYNAMIC_COST_FRESHNESS_POLICY = DynamicCostFreshnessPolicy()


def compute_dynamic_cost_evidence_sha256(
    *,
    evidence_id: str,
    evidence_version: str,
    instrument_id: str,
    cost_field: str,
    source: str,
    observed_at_utc: datetime,
    currency: str,
    units: str,
    value_per_unit: Decimal,
    source_payload: Mapping[str, Any],
) -> str:
    """Canonical SHA-256 over a dynamic cost evidence record and its immutable source payload."""
    return sha256_of_payload(
        {
            "evidence_id": evidence_id,
            "evidence_version": evidence_version,
            "instrument_id": instrument_id,
            "cost_field": cost_field,
            "source": source,
            "observed_at_utc": observed_at_utc.isoformat(),
            "currency": currency,
            "units": units,
            "value_per_unit": normalize_decimal_str(value_per_unit),
            "source_payload": dict(source_payload),
        }
    )


@dataclass(frozen=True)
class DynamicCostEvidenceRecord:
    """Authoritative dynamic-cost observation record resolved from an external/application evidence store."""

    evidence_id: str
    evidence_version: str
    instrument_id: str
    cost_field: str
    source: str
    observed_at_utc: datetime
    currency: str
    units: str
    value_per_unit: Decimal
    source_payload: Mapping[str, Any]
    evidence_sha256: str

    def __post_init__(self) -> None:
        _check(STR, self.evidence_id, "DynamicCostEvidenceRecord.evidence_id")
        _check(STR, self.evidence_version, "DynamicCostEvidenceRecord.evidence_version")
        _check(STR, self.instrument_id, "DynamicCostEvidenceRecord.instrument_id")
        _check(STR, self.cost_field, "DynamicCostEvidenceRecord.cost_field")
        _check(STR, self.source, "DynamicCostEvidenceRecord.source")
        obs = _check(DT, self.observed_at_utc, "DynamicCostEvidenceRecord.observed_at_utc")
        object.__setattr__(self, "observed_at_utc", obs)
        _check(STR, self.currency, "DynamicCostEvidenceRecord.currency")
        _check(STR, self.units, "DynamicCostEvidenceRecord.units")
        if isinstance(self.value_per_unit, (bool, float, int)) or not isinstance(self.value_per_unit, Decimal):
            raise PredictionContractError(V.INVALID_TYPE, "DynamicCostEvidenceRecord.value_per_unit must be a Decimal")
        if not self.value_per_unit.is_finite():
            raise PredictionContractError(V.NON_FINITE_NUMBER, "DynamicCostEvidenceRecord.value_per_unit must be finite")
        if not isinstance(self.source_payload, Mapping):
            raise PredictionContractError(V.INVALID_TYPE, "DynamicCostEvidenceRecord.source_payload must be a mapping")
        _check(SHA, self.evidence_sha256, "DynamicCostEvidenceRecord.evidence_sha256")


@runtime_checkable
class DynamicCostEvidenceResolver(Protocol):
    """Typed, read-only interface resolving authoritative dynamic-cost evidence records."""

    def resolve_dynamic_cost_evidence(
        self,
        *,
        instrument_id: str,
        cost_field: str,
        evidence_sha256: str,
    ) -> Optional[DynamicCostEvidenceRecord]: ...


@dataclass(frozen=True)
class StaticDynamicCostEvidenceResolver:
    """TEST-ONLY in-memory DynamicCostEvidenceResolver. Production must inject an application-controlled store."""

    records: Sequence[DynamicCostEvidenceRecord] = field(default_factory=tuple)

    def resolve_dynamic_cost_evidence(
        self,
        *,
        instrument_id: str,
        cost_field: str,
        evidence_sha256: str,
    ) -> Optional[DynamicCostEvidenceRecord]:
        for r in self.records:
            if r.instrument_id == instrument_id and r.cost_field == cost_field and r.evidence_sha256 == evidence_sha256:
                return r
        return None


@runtime_checkable
class FeaturePayloadResolver(Protocol):
    """Typed, read-only interface retrieving raw canonical feature payload bytes by feature_snapshot_id."""

    def resolve_feature_payload(self, feature_snapshot_id: str) -> Optional[bytes]: ...


@dataclass(frozen=True)
class StaticFeaturePayloadResolver:
    """TEST-ONLY in-memory FeaturePayloadResolver. Production must inject an application-controlled store."""

    payloads: Mapping[str, bytes] = field(default_factory=dict)

    def resolve_feature_payload(self, feature_snapshot_id: str) -> Optional[bytes]:
        raw = self.payloads.get(feature_snapshot_id)
        return raw if isinstance(raw, bytes) else None


@runtime_checkable
class PredictionArtifactResolver(Protocol):
    """Typed, read-only interface resolving ML model, feature, policy, calibration, and cost artifacts."""

    def resolve_model(self, model_id: str, model_version: str) -> Optional[ModelArtifact]: ...

    def resolve_feature_set(self, feature_set_id: str, feature_set_version: str) -> Optional[FeatureSetArtifact]: ...

    def resolve_feature_snapshot(self, feature_snapshot_id: str) -> Optional[FeatureSnapshotArtifact]: ...

    def resolve_feature_payload(self, feature_snapshot_id: str) -> Optional[bytes]: ...

    def resolve_decision_policy(self, decision_policy_id: str, decision_policy_version: str) -> Optional[DecisionPolicyArtifact]: ...

    def resolve_direction_calibrator(self, method: str, method_version: str, artifact_sha256: str) -> Optional[CalibrationArtifact]: ...

    def resolve_outcome_calibrator(self, method: str, method_version: str, artifact_sha256: str) -> Optional[CalibrationArtifact]: ...

    def resolve_cost_model(self, cost_model_id: str, cost_model_version: str) -> Optional[CostModelArtifact]: ...

    def resolve_dynamic_cost_evidence(
        self,
        *,
        instrument_id: str,
        cost_field: str,
        evidence_sha256: str,
    ) -> Optional[DynamicCostEvidenceRecord]: ...


@dataclass(frozen=True)
class StaticPredictionArtifactResolver:
    """TEST-ONLY in-memory PredictionArtifactResolver. Production must inject an application-controlled resolver."""

    models: Sequence[ModelArtifact] = field(default_factory=tuple)
    feature_sets: Sequence[FeatureSetArtifact] = field(default_factory=tuple)
    feature_snapshots: Sequence[FeatureSnapshotArtifact] = field(default_factory=tuple)
    feature_payloads: Mapping[str, bytes] = field(default_factory=dict)
    decision_policies: Sequence[DecisionPolicyArtifact] = field(default_factory=tuple)
    direction_calibrators: Sequence[CalibrationArtifact] = field(default_factory=tuple)
    outcome_calibrators: Sequence[CalibrationArtifact] = field(default_factory=tuple)
    cost_models: Sequence[CostModelArtifact] = field(default_factory=tuple)
    dynamic_cost_evidence: Sequence[DynamicCostEvidenceRecord] = field(default_factory=tuple)

    def resolve_model(self, model_id: str, model_version: str) -> Optional[ModelArtifact]:
        for a in self.models:
            if a.model_id == model_id and a.model_version == model_version:
                return a
        return None

    def resolve_feature_set(self, feature_set_id: str, feature_set_version: str) -> Optional[FeatureSetArtifact]:
        for a in self.feature_sets:
            if a.feature_set_id == feature_set_id and a.feature_set_version == feature_set_version:
                return a
        return None

    def resolve_feature_snapshot(self, feature_snapshot_id: str) -> Optional[FeatureSnapshotArtifact]:
        for a in self.feature_snapshots:
            if a.feature_snapshot_id == feature_snapshot_id:
                return a
        return None

    def resolve_feature_payload(self, feature_snapshot_id: str) -> Optional[bytes]:
        raw = self.feature_payloads.get(feature_snapshot_id)
        return raw if isinstance(raw, bytes) else None

    def resolve_decision_policy(self, decision_policy_id: str, decision_policy_version: str) -> Optional[DecisionPolicyArtifact]:
        for a in self.decision_policies:
            if a.decision_policy_id == decision_policy_id and a.decision_policy_version == decision_policy_version:
                return a
        return None

    def resolve_direction_calibrator(self, method: str, method_version: str, artifact_sha256: str) -> Optional[CalibrationArtifact]:
        for a in self.direction_calibrators:
            if a.method == method and a.method_version == method_version and a.artifact_sha256 == artifact_sha256:
                return a
        return None

    def resolve_outcome_calibrator(self, method: str, method_version: str, artifact_sha256: str) -> Optional[CalibrationArtifact]:
        for a in self.outcome_calibrators:
            if a.method == method and a.method_version == method_version and a.artifact_sha256 == artifact_sha256:
                return a
        return None

    def resolve_cost_model(self, cost_model_id: str, cost_model_version: str) -> Optional[CostModelArtifact]:
        for a in self.cost_models:
            if a.cost_model_id == cost_model_id and a.cost_model_version == cost_model_version:
                return a
        return None

    def resolve_dynamic_cost_evidence(
        self,
        *,
        instrument_id: str,
        cost_field: str,
        evidence_sha256: str,
    ) -> Optional[DynamicCostEvidenceRecord]:
        for r in self.dynamic_cost_evidence:
            if r.instrument_id == instrument_id and r.cost_field == cost_field and r.evidence_sha256 == evidence_sha256:
                return r
        return None


@dataclass(frozen=True)
class ArtifactVerificationResult:
    """Immutable result of verifying all ML/policy/calibration/cost artifacts against PredictionArtifactResolver."""

    status: VerificationStatus
    model_verified: bool
    feature_set_verified: bool
    feature_snapshot_verified: bool
    decision_policy_verified: bool
    direction_calibrator_verified: bool
    outcome_calibrator_verified: bool
    cost_model_verified: bool
    issues: Tuple[str, ...] = ()

    @property
    def is_verified(self) -> bool:
        return self.status is VerificationStatus.VERIFIED


def verify_prediction_artifacts(
    prediction: "Prediction",
    resolver: Optional[Any] = None,
    *,
    payload_resolver: Optional[Any] = None,
    dynamic_cost_resolver: Optional[Any] = None,
    dynamic_cost_policy: Optional[DynamicCostFreshnessPolicy] = None,
) -> ArtifactVerificationResult:
    """Verify model, feature-set, feature-snapshot, decision-policy, calibrators, and cost model against resolver."""
    from .prediction import Direction, ProbabilityKind

    if resolver is None or not isinstance(resolver, PredictionArtifactResolver):
        return ArtifactVerificationResult(
            status=VerificationStatus.UNVERIFIED,
            model_verified=False,
            feature_set_verified=False,
            feature_snapshot_verified=False,
            decision_policy_verified=False,
            direction_calibrator_verified=False,
            outcome_calibrator_verified=False,
            cost_model_verified=False,
            issues=("ARTIFACT_RESOLVER_UNAVAILABLE",),
        )

    d = prediction.decision_timestamp_utc
    m = prediction.model
    issues: list[str] = []

    # 1. Model artifact
    mod_ok = False
    mod = resolver.resolve_model(m.model_id, m.model_version)
    if not isinstance(mod, ModelArtifact):
        issues.append(f"UNRESOLVED_MODEL:{m.model_id}@{m.model_version}")
    elif (
        mod.model_id != m.model_id
        or mod.model_version != m.model_version
        or mod.artifact_sha256 != m.model_artifact_sha256
        or mod.training_data_end_utc != m.training_data_end_utc
        or mod.trained_at_utc != m.model_trained_at_utc
        or mod.available_at_utc != m.model_available_at_utc
    ):
        issues.append("MODEL_ARTIFACT_MISMATCH")
    elif mod.training_data_end_utc > d or mod.available_at_utc > d:
        issues.append("MODEL_ARTIFACT_UNAVAILABLE_AT_DECISION")
    else:
        mod_ok = True

    # 2. Feature-set artifact
    fs_ok = False
    fs = resolver.resolve_feature_set(m.feature_set_id, m.feature_set_version)
    if not isinstance(fs, FeatureSetArtifact):
        issues.append(f"UNRESOLVED_FEATURE_SET:{m.feature_set_id}@{m.feature_set_version}")
    elif (
        fs.feature_set_id != m.feature_set_id
        or fs.feature_set_version != m.feature_set_version
        or fs.artifact_sha256 != m.feature_set_artifact_sha256
        or fs.available_at_utc != m.feature_set_available_at_utc
    ):
        issues.append("FEATURE_SET_MISMATCH")
    elif fs.available_at_utc > d:
        issues.append("FEATURE_SET_UNAVAILABLE_AT_DECISION")
    else:
        fs_ok = True

    # 3. Feature snapshot artifact (actual payload bytes + canonical digest + mandatory point-in-time timestamps for LIVE_FAITHFUL)
    fsnap_ok = False
    fsnap = resolver.resolve_feature_snapshot(m.feature_snapshot_id)
    if not isinstance(fsnap, FeatureSnapshotArtifact):
        issues.append(f"UNRESOLVED_FEATURE_SNAPSHOT:{m.feature_snapshot_id}")
    elif fsnap.schema_version != "1.0.0":
        issues.append(f"FEATURE_SNAPSHOT_INVALID_SCHEMA_VERSION:{fsnap.schema_version}")
    else:
        raw_payload: Optional[bytes] = None
        if payload_resolver is not None:
            if not isinstance(payload_resolver, FeaturePayloadResolver):
                issues.append("FEATURE_PAYLOAD_RESOLVER_INVALID")
            else:
                raw_payload = payload_resolver.resolve_feature_payload(fsnap.feature_snapshot_id)
        else:
            raw_payload = resolver.resolve_feature_payload(fsnap.feature_snapshot_id)

        if raw_payload is None or not isinstance(raw_payload, bytes):
            issues.append("FEATURE_PAYLOAD_UNAVAILABLE")
        else:
            actual_payload_sha256 = sha256_hex(raw_payload)
            if actual_payload_sha256 != fsnap.feature_payload_sha256:
                issues.append("FEATURE_PAYLOAD_DIGEST_MISMATCH")
            elif (
                fsnap.feature_snapshot_id
                != compute_feature_snapshot_id(
                    feature_set_id=fsnap.feature_set_id,
                    feature_set_version=fsnap.feature_set_version,
                    feature_payload_sha256=actual_payload_sha256,
                    data_snapshot_ids=fsnap.data_snapshot_ids,
                    chart_snapshot_ids=fsnap.chart_snapshot_ids,
                    as_of_utc=fsnap.as_of_utc,
                    available_at_utc=fsnap.available_at_utc,
                    schema_version=fsnap.schema_version,
                )
            ):
                issues.append("FEATURE_SNAPSHOT_DIGEST_MISMATCH")
            elif (
                fsnap.feature_snapshot_id != m.feature_snapshot_id
                or fsnap.feature_set_id != m.feature_set_id
                or fsnap.feature_set_version != m.feature_set_version
                or fsnap.data_snapshot_ids != prediction.inputs.data_snapshot_ids
                or fsnap.chart_snapshot_ids != prediction.inputs.chart_snapshot_ids
            ):
                issues.append("FEATURE_SNAPSHOT_PROVENANCE_MISMATCH")
            elif prediction.is_live_faithful and (fsnap.as_of_utc is None or fsnap.available_at_utc is None):
                issues.append("FEATURE_SNAPSHOT_TIMESTAMPS_MISSING")
            elif fsnap.as_of_utc is None or fsnap.as_of_utc != prediction.inputs.feature_snapshot_as_of_utc:
                issues.append("FEATURE_SNAPSHOT_AS_OF_MISMATCH")
            elif fsnap.as_of_utc > d or (fsnap.available_at_utc is not None and fsnap.available_at_utc > d):
                issues.append("FEATURE_SNAPSHOT_UNAVAILABLE_AT_DECISION")
            else:
                fsnap_ok = True

    # 4. Decision policy artifact
    dp_ok = False
    dp = resolver.resolve_decision_policy(m.decision_policy_id, m.decision_policy_version)
    if not isinstance(dp, DecisionPolicyArtifact):
        issues.append(f"UNRESOLVED_DECISION_POLICY:{m.decision_policy_id}@{m.decision_policy_version}")
    elif (
        dp.decision_policy_id != m.decision_policy_id
        or dp.decision_policy_version != m.decision_policy_version
        or dp.artifact_sha256 != m.decision_policy_artifact_sha256
        or dp.effective_from_utc != m.decision_policy_effective_from_utc
        or (dp.policy_spec is not None and sha256_of_payload(dict(dp.policy_spec)) != dp.artifact_sha256)
    ):
        issues.append("DECISION_POLICY_MISMATCH")
    elif dp.effective_from_utc > d:
        issues.append("DECISION_POLICY_NOT_EFFECTIVE")
    else:
        dp_ok = True

    # 5. Direction calibration artifact
    dcal_ok = False
    dcal_ref = prediction.direction_probabilities.calibration
    if prediction.direction_probabilities.kind is not ProbabilityKind.CALIBRATED or dcal_ref is None:
        issues.append("DIRECTION_CALIBRATION_MISSING")
    else:
        dcal = resolver.resolve_direction_calibrator(dcal_ref.method, dcal_ref.method_version, dcal_ref.artifact_sha256)
        if not isinstance(dcal, CalibrationArtifact):
            issues.append(f"UNRESOLVED_DIRECTION_CALIBRATOR:{dcal_ref.method}@{dcal_ref.method_version}")
        elif (
            dcal.method != dcal_ref.method
            or dcal.method_version != dcal_ref.method_version
            or dcal.artifact_sha256 != dcal_ref.artifact_sha256
            or dcal.fitted_on_dataset_id != dcal_ref.fitted_on_dataset_id
            or dcal.fitted_until_utc != dcal_ref.fitted_until_utc
            or dcal.available_at_utc != dcal_ref.available_at_utc
        ):
            issues.append("DIRECTION_CALIBRATOR_MISMATCH")
        elif dcal.fitted_until_utc > d or dcal.available_at_utc > d:
            issues.append("DIRECTION_CALIBRATOR_UNAVAILABLE_AT_DECISION")
        else:
            dcal_ok = True

    # 6. Outcome calibration & 7. Cost model (required for directional predictions)
    ocal_ok = False
    cost_ok = False
    if prediction.direction is Direction.NO_TRADE:
        ocal_ok = True
        cost_ok = True
    else:
        ocal_ref = prediction.outcome_probabilities.calibration if prediction.outcome_probabilities else None
        if prediction.outcome_probabilities is None or prediction.outcome_probabilities.kind is not ProbabilityKind.CALIBRATED or ocal_ref is None:
            issues.append("OUTCOME_CALIBRATION_MISSING")
        else:
            ocal = resolver.resolve_outcome_calibrator(ocal_ref.method, ocal_ref.method_version, ocal_ref.artifact_sha256)
            if not isinstance(ocal, CalibrationArtifact):
                issues.append(f"UNRESOLVED_OUTCOME_CALIBRATOR:{ocal_ref.method}@{ocal_ref.method_version}")
            elif (
                ocal.method != ocal_ref.method
                or ocal.method_version != ocal_ref.method_version
                or ocal.artifact_sha256 != ocal_ref.artifact_sha256
                or ocal.fitted_on_dataset_id != ocal_ref.fitted_on_dataset_id
                or ocal.fitted_until_utc != ocal_ref.fitted_until_utc
                or ocal.available_at_utc != ocal_ref.available_at_utc
            ):
                issues.append("OUTCOME_CALIBRATOR_MISMATCH")
            elif ocal.fitted_until_utc > d or ocal.available_at_utc > d:
                issues.append("OUTCOME_CALIBRATOR_UNAVAILABLE_AT_DECISION")
            else:
                ocal_ok = True

        ca = prediction.costs
        if ca is None:
            issues.append("COST_ASSUMPTIONS_MISSING")
        else:
            cm = resolver.resolve_cost_model(ca.cost_model_id, ca.cost_model_version)
            if not isinstance(cm, CostModelArtifact):
                issues.append(f"UNRESOLVED_COST_MODEL:{ca.cost_model_id}@{ca.cost_model_version}")
            elif (
                cm.cost_model_id != ca.cost_model_id
                or cm.cost_model_version != ca.cost_model_version
                or cm.cost_profile.profile_id != ca.cost_model_id
                or cm.cost_profile.version != ca.cost_model_version
                or cm.config_sha256 != compute_cost_profile_sha256(cm.cost_profile)
                or ca.cost_profile_config_sha256 != cm.config_sha256
                or cm.effective_from_utc != ca.cost_model_effective_from_utc
            ):
                issues.append("COST_MODEL_MISMATCH")
            elif cm.effective_from_utc > d:
                issues.append("COST_MODEL_NOT_EFFECTIVE")
            elif prediction.entry is None:
                issues.append("COST_ENTRY_REFERENCE_MISSING")
            elif ca.price_currency != prediction.inputs.instrument_specification.get("price_currency"):
                issues.append("COST_CURRENCY_MISMATCH")
            else:
                raw_mult = prediction.inputs.instrument_specification.get("contract_multiplier")
                try:
                    mult = Decimal(str(raw_mult)) if raw_mult is not None else Decimal("1")
                except (InvalidOperation, ValueError):
                    mult = Decimal("0")
                if mult <= 0:
                    issues.append("COST_MULTIPLIER_INVALID")
                elif (cm.cost_profile.fixed_fee_per_order > 0 or cm.cost_profile.per_contract_fee > 0) and (
                    ca.assumed_order_quantity is None or ca.assumed_order_quantity <= 0
                ):
                    issues.append("COST_ASSUMED_QUANTITY_MISSING")
                else:
                    derived = derive_round_trip_costs_from_profile(
                        cm.cost_profile,
                        expected_entry_price=prediction.entry.expected_entry_price,
                        segment=prediction.segment,
                        contract_multiplier=mult,
                        assumed_order_quantity=ca.assumed_order_quantity,
                    )
                    dyn_map = {di.cost_field: di for di in ca.dynamic_inputs}
                    expected_unit = f"{ca.price_currency}_PER_UNIT"
                    policy = dynamic_cost_policy if isinstance(dynamic_cost_policy, DynamicCostFreshnessPolicy) else DEFAULT_DYNAMIC_COST_FRESHNESS_POLICY
                    cost_issues: list[str] = []

                    # Dynamic input invariants, authoritative resolution, SHA recomputation, instrument binding, and freshness
                    for di in ca.dynamic_inputs:
                        if di.units != expected_unit:
                            cost_issues.append(f"COST_DYNAMIC_UNIT_MISMATCH:{di.cost_field}")
                            continue
                        if getattr(ca, di.cost_field) != di.value_per_unit:
                            cost_issues.append(f"COST_DYNAMIC_VALUE_MISMATCH:{di.cost_field}")
                            continue
                        if prediction.is_live_faithful and di.observed_at_utc > d:
                            cost_issues.append(f"COST_DYNAMIC_LOOKAHEAD:{di.cost_field}")
                            continue
                        if dynamic_cost_resolver is not None:
                            if not isinstance(dynamic_cost_resolver, DynamicCostEvidenceResolver):
                                cost_issues.append(f"COST_DYNAMIC_RESOLVER_INVALID:{di.cost_field}")
                                continue
                            rec = dynamic_cost_resolver.resolve_dynamic_cost_evidence(
                                instrument_id=prediction.instrument_id,
                                cost_field=di.cost_field,
                                evidence_sha256=di.evidence_sha256,
                            )
                        else:
                            rec = resolver.resolve_dynamic_cost_evidence(
                                instrument_id=prediction.instrument_id,
                                cost_field=di.cost_field,
                                evidence_sha256=di.evidence_sha256,
                            )
                        if not isinstance(rec, DynamicCostEvidenceRecord):
                            cost_issues.append(f"COST_DYNAMIC_EVIDENCE_UNRESOLVED:{di.cost_field}")
                            continue
                        expected_sha = compute_dynamic_cost_evidence_sha256(
                            evidence_id=rec.evidence_id,
                            evidence_version=rec.evidence_version,
                            instrument_id=rec.instrument_id,
                            cost_field=rec.cost_field,
                            source=rec.source,
                            observed_at_utc=rec.observed_at_utc,
                            currency=rec.currency,
                            units=rec.units,
                            value_per_unit=rec.value_per_unit,
                            source_payload=rec.source_payload,
                        )
                        if rec.evidence_sha256 != expected_sha or rec.evidence_sha256 != di.evidence_sha256:
                            cost_issues.append(f"COST_DYNAMIC_EVIDENCE_DIGEST_MISMATCH:{di.cost_field}")
                            continue
                        if (
                            rec.instrument_id != prediction.instrument_id
                            or rec.cost_field != di.cost_field
                            or rec.source != di.source
                            or rec.observed_at_utc != di.observed_at_utc
                            or rec.currency != ca.price_currency
                            or rec.units != di.units
                            or rec.value_per_unit != di.value_per_unit
                        ):
                            cost_issues.append(f"COST_DYNAMIC_EVIDENCE_FIELD_MISMATCH:{di.cost_field}")
                            continue
                        if prediction.is_live_faithful:
                            if rec.observed_at_utc > d:
                                cost_issues.append(f"COST_DYNAMIC_LOOKAHEAD:{di.cost_field}")
                                continue
                            max_age = policy.max_age_for(di.cost_field)
                            if max_age is None or (d - rec.observed_at_utc).total_seconds() > max_age:
                                cost_issues.append(f"COST_DYNAMIC_EVIDENCE_STALE:{di.cost_field}")
                                continue

                    # Static fee & slippage must match derived CostProfile amounts
                    if ca.fee_cost_per_unit is None or abs(ca.fee_cost_per_unit - derived["fee_cost_per_unit"]) > _COST_TOL:  # type: ignore[operator]
                        cost_issues.append("COST_FEE_MISMATCH")
                    if ca.slippage_cost_per_unit is None or abs(ca.slippage_cost_per_unit - derived["slippage_cost_per_unit"]) > _COST_TOL:  # type: ignore[operator]
                        cost_issues.append("COST_SLIPPAGE_MISMATCH")

                    # Spread: static CostProfile if spread_half_bps > 0 (or conservative dynamic input),
                    # or mandatory dynamic spread evidence when spread_half_bps == 0 for LIVE_FAITHFUL (even if 0).
                    if cm.cost_profile.spread_half_bps > 0:
                        if "spread_cost_per_unit" in dyn_map:
                            if ca.spread_cost_per_unit is None or ca.spread_cost_per_unit < derived["spread_cost_per_unit"] - _COST_TOL:  # type: ignore[operator]
                                cost_issues.append("COST_SPREAD_UNDERSTATED")
                        elif ca.spread_cost_per_unit is None or abs(ca.spread_cost_per_unit - derived["spread_cost_per_unit"]) > _COST_TOL:  # type: ignore[operator]
                            cost_issues.append("COST_SPREAD_MISMATCH")
                    else:
                        if prediction.is_live_faithful:
                            if ca.spread_cost_per_unit is None or "spread_cost_per_unit" not in dyn_map:
                                cost_issues.append("COST_SPREAD_EVIDENCE_MISSING")
                        elif ca.spread_cost_per_unit is not None and ca.spread_cost_per_unit > 0 and "spread_cost_per_unit" not in dyn_map:
                            cost_issues.append("COST_SPREAD_EVIDENCE_MISSING")

                    # Tax: static CostProfile when applicable
                    if derived["tax_cost_per_unit"] is not None:
                        if ca.tax_cost_per_unit is None or abs(ca.tax_cost_per_unit - derived["tax_cost_per_unit"]) > _COST_TOL:  # type: ignore[operator]
                            cost_issues.append("COST_TAX_MISMATCH")
                    elif ca.tax_cost_per_unit is not None and ca.tax_cost_per_unit > 0 and "tax_cost_per_unit" not in dyn_map:
                        cost_issues.append("COST_TAX_EVIDENCE_MISSING")

                    # Borrow (US_EQUITY SHORT) & Funding (CRYPTO_PERPETUALS) require dynamic evidence when applicable/present
                    if (prediction.segment == "US_EQUITY" and prediction.direction is Direction.SHORT) or (
                        ca.borrow_cost_per_unit is not None and ca.borrow_cost_per_unit > 0
                    ):
                        if "borrow_cost_per_unit" not in dyn_map:
                            cost_issues.append("COST_BORROW_EVIDENCE_MISSING")
                    if prediction.segment == "CRYPTO_PERPETUALS" or ca.funding_cost_per_unit is not None:
                        if "funding_cost_per_unit" not in dyn_map:
                            cost_issues.append("COST_FUNDING_EVIDENCE_MISSING")

                    if cost_issues:
                        issues.extend(cost_issues)
                    else:
                        cost_ok = True

    all_ok = mod_ok and fs_ok and fsnap_ok and dp_ok and dcal_ok and ocal_ok and cost_ok
    return ArtifactVerificationResult(
        status=VerificationStatus.VERIFIED if all_ok else VerificationStatus.UNVERIFIED,
        model_verified=mod_ok,
        feature_set_verified=fs_ok,
        feature_snapshot_verified=fsnap_ok,
        decision_policy_verified=dp_ok,
        direction_calibrator_verified=dcal_ok,
        outcome_calibrator_verified=ocal_ok,
        cost_model_verified=cost_ok,
        issues=tuple(issues),
    )
